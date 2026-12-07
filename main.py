#
# This file is part of the TelemFFB distribution (https://github.com/walmis/TelemFFB).
# Copyright (c) 2023 Valmantas Palikša.
# Copyright (c) 2023 Micah Frisby
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, version 3.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
# General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.
#

"""
TelemFFB Main Application Entry Point

This module orchestrates the startup and initialization of the TelemFFB application,
which provides force feedback telemetry for flight simulation devices.

Application Flow:
1. Command line argument parsing and initial setup
2. Master/child instance determination and mutex checking
3. Device configuration and USB PID/VID setup
4. Theme and styling configuration
5. Configuration file path setup
6. Device connection and firmware validation
7. Logging system initialization
8. Core component initialization (TelemManager, SimListeners, MainWindow)
9. IPC network setup for multi-instance communication
10. Window display and final setup
11. Background initialization tasks
12. Application event loop
13. Cleanup on exit
"""

import sys
# import faulthandler
# faulthandler.enable()

# Before PyQt6 loads its older C++ runtime: MOZA_SDK.dll needs the newer one
from telemffb.hw.msvc_runtime import prefer_system_runtime
prefer_system_runtime()

from PyQt6.QtGui import QIcon, QColor, QFont

from telemffb.CmdLineArgs import CmdLineArgs

if sys.argv[0].lower().endswith("updater.exe"):
    import updater
    updater.main()
    sys.exit()

import argparse
import html
import logging
import os
import re
import shutil
import time
import subprocess
import threading
import traceback
from datetime import datetime
from typing import List, Optional

from PyQt6 import QtCore, QtWidgets, QtGui
from PyQt6.QtCore import QCoreApplication, Qt, QTimer
from PyQt6.QtWidgets import QApplication, QMessageBox, QPlainTextEdit


import resources
import telemffb.globals as G
from telemffb import match_history
import telemffb.utils as utils
import telemffb.xmlutils as xmlutils
from telemffb.hw.ffb_rhino import DeviceInfo, FFBRhino, HapticEffect
from telemffb.hw.button_devices import ButtonDeviceManager
from telemffb.hw.moza_base_mode import MozaBaseModeController
from telemffb.IPCNetworkThread import IPCNetworkThread
from telemffb.ui.widgets.LogWindow import LogWindow
from telemffb.ui.widgets.TooltipWrapFilter import TooltipWrapFilter
from telemffb.MainWindow import MainWindow
from telemffb.SettingsManager import SettingsManager
from telemffb.telem.SimTelemListener import SimListenerManager
from telemffb.ui.dialogs.ConfiguratorDialog import ConfiguratorDialog
from telemffb.ui.dialogs.directlink_notice import with_download_link
from telemffb.telem.TelemManager import TelemManager
from telemffb.state.app_state import AppState
from telemffb.state.effect_levels_controller import EffectLevelsController
from telemffb.utils import (AnsiColors, LoggingFilter, exit_application,
                            upload_vpconf_profile)
from telemffb.namedmutex import NamedMutex
import telemffb.api_server as api_server
import telemffb.telem.DcsSettingsChannel as dcs_settings
import styles
from telemffb.ui.theme import tokens
resources # used
mutex = None

def send_test_message():
    if G.ipc_instance.running:
        if G.master_instance:
            G.ipc_instance.send_broadcast_message("TEST MESSAGE TO ALL")
        else:
            G.ipc_instance.send_message("TEST MESSAGE")

def _launch_children():
    if not G.system_settings.autolaunchMaster:
        return
    if not G.master_instance:
        return
    
    master_port = G.ipc_instance.local_port
    try:
        utils.check_launch_instance("joystick", master_port)
        utils.check_launch_instance("pedals", master_port)
        utils.check_launch_instance("collective", master_port)
        utils.check_launch_instance("trimwheel", master_port)

    except Exception:
        logging.exception("Error during Auto-Launch sequence")


#: Held for this process's lifetime so the dinput8 tap wrapper can tell which
#: devices TelemFFB is managing.  Must stay referenced - closing a handle
#: retracts that beacon.
beacons = []

#: Must match the names built in the wrapper (TelemFFB-DInput-Tap,
#: src/telemffb_presence.cpp).  The per-device beacon is the real signal; the
#: coarse one is a fallback for devices whose USB ids the wrapper cannot read.
TELEMFFB_RUNNING_BEACON = r"Local\TelemFFB_Running"
TELEMFFB_DEVICE_BEACON = r"Local\TelemFFB_Dev_{vid:04X}_{pid:04X}"


def _publish_beacons():
    """Announce which device this instance is driving, for the tap wrapper.

    The wrapper's 'sink' and 'tap' rules hand a device over to TelemFFB, so
    they only make sense for a device TelemFFB is actually managing.  It
    checks for the matching beacon once as the game starts and otherwise
    leaves that device's own force feedback alone - which is what keeps a
    wrapper left behind in a game folder, or a stale rule naming a device
    nobody manages, from silently swallowing the game's forces.

    Keyed on USB vendor/product id because that is the one identifier both
    sides share: the wrapper reads it from DirectInput, while TelemFFB may
    hold the device over raw HID (a VPforce device using the tap for gain
    tuning) or over DirectInput, and only the latter has an instance GUID.

    Named mutexes are used rather than a file or registry flag because
    Windows releases them when the process ends for any reason, crashes
    included, so there is no stale state to clean up.
    """
    names = [TELEMFFB_RUNNING_BEACON]
    if G.device_info is not None:
        names.append(TELEMFFB_DEVICE_BEACON.format(
            vid=G.device_info.vendor_id, pid=G.device_info.product_id))
    published = {b.name for b in beacons}
    for name in names:
        if name in published:
            continue   # already claimed (a live device switch re-publishes)
        try:
            beacons.append(NamedMutex(name))
            logging.info(f"Published beacon '{name}' for the DirectInput tap wrapper")
        except Exception:
            # Non-fatal: the wrapper simply stays inert for that device, and
            # everything not involving the tap keeps working.
            logging.exception(f"Unable to publish the beacon '{name}'")


def _check_master_instance_mutex():
    """
    Check if another master instance is already running.

    Uses a named mutex to ensure only one master instance can run at a time.
    Displays warning dialog and exits if another master is detected.

    Flow: Mutex check -> Warning dialog if conflict -> Exit if needed
    """
    msg_box = QMessageBox()
    msg_box.setIcon(QMessageBox.Icon.Warning)
    msg_box.setWindowTitle("TelemFFB is already running")
    msg_box.setText(
        "TelemFFB is already running and cannot be started.  If you don't see the 'VP' icon in the system tray, "
        "check the task manager for possible hung instances."
    )
    msg_box.setWindowIcon(QIcon(':/image/vpforceicon.png'))
    global mutex
    try:
        mutex = NamedMutex("VPforce_TelemFFB_Master_Instance", acquired=True, timeout=1)
        if not mutex.acquired:
            msg_box.exec()
            sys.exit(1)
    except WindowsError:
        msg_box.exec()
        sys.exit(1)

def _setup_device_configuration():
    """
    Configure device type and USB VID/PID based on args or system settings.

    Flow:
    1. If no device specified in args, use system settings mapping
    2. Map device type to USB PID from configuration
    3. Set global device variables for use throughout application
    """
    if G.args.device is None:
        dev_mapping = {1: "joystick", 2: "pedals", 3: "collective", 4: "trimwheel"}
        master_rb = G.system_settings.masterInstance
        devname = dev_mapping.get(master_rb, "joystick")
            
        G.device_usbpid = '2055'
        G.device_type = 'joystick'
        
        devpath = G.system_settings.get(f'devpath_{devname}', None)
        if devpath:
            G.device_devpath = devpath
            # a DirectInput device selection is stored as 'dinput:{GUID}'
            if str(devpath).startswith('dinput:'):
                G.device_di_guid = str(devpath)[len('dinput:'):]

        G.device_usbpid = str(G.system_settings.get(utils.device_pid_key(devname), "2055"))
        G.device_type = devname


        if not G.device_usbpid: # check empty string
            G.device_usbpid = '2055'

        G.args.type = G.device_type
    else:
        if G.args.type is None:
            G.device_type = 'joystick'
            G.args.type = G.device_type
        else:
            G.device_type = str.lower(G.args.type)

        devpath = G.system_settings.get(f'devpath_{G.device_type}', None)
        G.device_devpath = devpath
        if devpath and str(devpath).startswith('dinput:'):
            G.device_di_guid = str(devpath)[len('dinput:'):]
        G.device_usbpid = G.args.device.split(":")[1]
        
    assert isinstance(G.device_usbpid, str), "Device USB PID must be a string"

def _check_directinput_support():
    """Turn DirectInput support off if the bridge DLL is not usable, and
    ask for an update when it works but is older than this TelemFFB needs.

    The DLL is distributed separately from TelemFFB, so an install can lose
    it - to an update, a move, or a beta build reaching its expiry. The
    setting only lists DirectInput devices in System Settings, and without
    the DLL that list is empty with nothing to say why. An instance already
    assigned a [DI] device fails to connect whatever the setting says, and
    connects again once the DLL is usable.
    """
    if G.child_instance:
        # one report per launch: the master owns the setting, and four
        # instances each raising the same dialog helps nobody
        return
    if not G.system_settings.get('enableDirectInput', False):
        return
    from telemffb.hw.ffb_dinput import bridge_availability
    available, reason = bridge_availability()
    if available:
        if reason:
            logging.warning(f"DirectLink update required: {reason.splitlines()[0]}")
            QMessageBox.warning(getattr(G, 'main_window', None), "DirectLink Update Required", with_download_link(reason))
        return

    G.system_settings.setValue('enableDirectInput', False)
    logging.error(f"DirectLink for TelemFFB turned off: {reason.splitlines()[0]}")
    QMessageBox.warning(
        getattr(G, 'main_window', None), "DirectLink Disabled", with_download_link(
            reason
            + "\n\nDirectLink integration has been disabled.  A [DI] device that "
            "is already assigned will not be able to connect until DirectLink is renistalled.\n\n"
            "Re-enable in System Settings > System > Integrations after installing."))


def _setup_theme_and_styling(app):
    """
    Configure application theme and styling based on system settings.

    Flow:
    1. Read theme preference (light/dark/system)
    2. Set Qt color scheme accordingly
    3. Create custom palette with accent colors
    4. Apply dark mode palette if needed
    5. Apply custom stylesheets
    """
    theme_setting = G.system_settings.get('themeId', 2)

    if G.args.darkmode:
        theme_setting = 1

    if G.args.lightmode:
        theme_setting = 0

    match theme_setting:
        case 0: # Light Mode
            app.styleHints().setColorScheme(Qt.ColorScheme.Light)
            G.useDarkMode = False
        case 1: # Dark Mode
            app.styleHints().setColorScheme(Qt.ColorScheme.Dark)
            G.useDarkMode = True
        case 2: # System Controlled
            windows_mode = app.styleHints().colorScheme()
            if windows_mode == Qt.ColorScheme.Light:
                app.styleHints().setColorScheme(Qt.ColorScheme.Light)
                G.useDarkMode = False
            else:
                app.styleHints().setColorScheme(Qt.ColorScheme.Dark)
                G.useDarkMode = True

    # Create and set custom palette with accent color
    palette = app.palette()
    accent_color = QtGui.QColor('#9430ad')
    palette.setColor(QtGui.QPalette.ColorRole.Highlight, accent_color)
    palette.setColor(QtGui.QPalette.ColorRole.HighlightedText, QtGui.QColor('white'))
    palette.setColor(QtGui.QPalette.ColorRole.Link, accent_color)
    app.setPalette(palette)

    if G.useDarkMode:
        _apply_dark_mode_palette(app, palette)

    _apply_custom_stylesheet(app)

def _apply_dark_mode_palette(app, palette):
    """Apply dark mode color palette."""
    # Base colors with updated ColorRole enums
    palette.setColor(QtGui.QPalette.ColorRole.Window, QColor(53, 53, 53))
    palette.setColor(QtGui.QPalette.ColorRole.WindowText, QtGui.QColor("#dddddd"))
    # Rich-text links in labels and message boxes take this role: the
    # accent itself sinks into the dark ground, so they get the lightened
    # accent the stylesheet's link-style labels already use.
    palette.setColor(QtGui.QPalette.ColorRole.Link, QtGui.QColor(tokens.PURPLE_HOVER))
    palette.setColor(QtGui.QPalette.ColorRole.LinkVisited, QtGui.QColor(tokens.PURPLE_HOVER))
    palette.setColor(QtGui.QPalette.ColorRole.Base, QColor(35, 35, 35))
    palette.setColor(QtGui.QPalette.ColorRole.AlternateBase, QColor(53, 53, 53))
    palette.setColor(QtGui.QPalette.ColorRole.ToolTipBase, QtGui.QColor('#dddddd'))
    palette.setColor(QtGui.QPalette.ColorRole.ToolTipText, QtGui.QColor('#dddddd'))
    palette.setColor(QtGui.QPalette.ColorRole.Text, QtGui.QColor("#cccccc"))
    palette.setColor(QtGui.QPalette.ColorRole.Button, QColor(53, 53, 53))
    palette.setColor(QtGui.QPalette.ColorRole.ButtonText, QtGui.QColor('#dddddd'))
    palette.setColor(QtGui.QPalette.ColorRole.BrightText, QtGui.QColor('red'))

    # Disabled colors
    palette.setColor(QtGui.QPalette.ColorGroup.Disabled, QtGui.QPalette.ColorRole.WindowText, QColor(127, 127, 127))
    palette.setColor(QtGui.QPalette.ColorGroup.Disabled, QtGui.QPalette.ColorRole.Text, QColor(127, 127, 127))
    palette.setColor(QtGui.QPalette.ColorGroup.Disabled, QtGui.QPalette.ColorRole.ButtonText, QColor(127, 127, 127))
    palette.setColor(QtGui.QPalette.ColorRole.ToolTipBase, QColor(43, 43, 43))  # or #2b2b2b
    palette.setColor(QtGui.QPalette.ColorRole.ToolTipText, QtGui.QColor('#dddddd'))

    app.setPalette(palette)

def _apply_custom_stylesheet(app):
    """Apply custom stylesheet based on theme mode."""
    if G.useDarkMode:
        app.setStyleSheet(styles.DARK_MODE_STYLESHEET)
    else:
        app.setStyleSheet(styles.LIGHT_MODE_STYLESHEET)

def _determine_master_instance_status():
    """
    Determine if this instance should be the master based on device type.

    Flow:
    1. Map device types to indices
    2. Compare current device with configured master device
    3. Set master instance flag accordingly

    The master instance coordinates child instances and provides system tray interface.
    """
    index_dict = {
        'joystick': 1,
        'pedals': 2,
        'collective': 3,
        'trimwheel': 4
    }
    master_index = G.system_settings.get('masterInstance', 1)
    if index_dict[G.device_type] == master_index:
        G.master_instance = True
    else:
        G.master_instance = False

def _setup_config_paths():
    """
    Setup configuration file paths based on build type and mode.

    Flow:
    1. Set defaults path from resources
    2. Configure logo based on build type and theme
    3. Setup userconfig paths for dev vs production
    4. Handle dev userconfig copying if needed
    """
    G.defaults_path = utils.get_resource_path('defaults.xml', prefer_root=True)

    if G.dev_build:
        G.vpf_logo = ":/image/DEVlogo.png"
        if G.dev_userconfig:
            _setup_dev_userconfig_paths()
        else:
            _setup_standard_config_paths()
    elif G.beta_build:
        G.vpf_logo = ":/image/BETAlogo.png"
        _setup_standard_config_paths()
        _backup_userconfig_for_beta()

    else:
        _setup_standard_config_paths()


def _backup_userconfig_for_beta():
    """Snapshot the user's config before a beta build touches it.

    Betas can write settings the release version does not understand, so a
    frozen beta keeps a one-time copy of the config as it was BEFORE the
    beta first ran - an easy path back to the release version.

    Only the master instance writes it (children share the same file), and
    only if the backup does not already exist: on later runs the live config
    may already carry beta edits, and overwriting would destroy the very
    snapshot this exists to preserve.
    """
    if not getattr(sys, 'frozen', False) or not G.master_instance:
        return
    try:
        if not os.path.isfile(G.userconfig_path):
            return  # fresh install, nothing to preserve
        tag = re.sub(r'[<>:"/\\|?*]', '_', G.beta_build_str).strip()
        stem = os.path.splitext(utils.USERCONFIG_FILENAME)[0]
        backup_path = os.path.join(
            G.userconfig_rootpath, f'{stem}_pre-{tag}_backup.xml')
        if os.path.exists(backup_path):
            return  # already snapshotted before this beta's first run
        shutil.copy2(G.userconfig_path, backup_path)
        logging.info(f"Beta build: backed up pre-beta user config to {backup_path}")
    except OSError as e:
        # Never block startup over a backup failure.
        logging.error(f"Beta build: could not back up user config: {e}")

def _setup_dev_userconfig_paths():
    """Development userconfig paths: the config lives beside the code, seeded
    from the real one.  Every generation the real folder holds is copied
    across when the dev folder lacks it, so a dev start goes through the
    same carry-forward as a production one."""
    real_userconfig_path = os.path.join(os.environ['LOCALAPPDATA'], "VPForce-TelemFFB")

    if getattr(sys, 'frozen', False):
        G.userconfig_rootpath = os.path.dirname(sys.executable)
    else:
        G.userconfig_rootpath = os.path.dirname(os.path.abspath(__file__))

    G.userconfig_path = os.path.join(G.userconfig_rootpath, utils.USERCONFIG_FILENAME)
    for name in (utils.USERCONFIG_FILENAME, *utils.PREVIOUS_USERCONFIG_FILENAMES):
        dev_copy = os.path.join(G.userconfig_rootpath, name)
        real = os.path.join(real_userconfig_path, name)
        if not os.path.isfile(dev_copy) and os.path.exists(real):
            shutil.copy(real, dev_copy)


def _setup_standard_config_paths():
    """Setup standard configuration paths."""
    G.userconfig_rootpath = os.path.join(os.environ['LOCALAPPDATA'], "VPForce-TelemFFB")
    G.userconfig_path = os.path.join(G.userconfig_rootpath, utils.USERCONFIG_FILENAME)

def _device_is_configured() -> bool:
    """True if any STORED system setting assigns this instance's device
    (PID or device path, instance-scoped or global).

    A first launch has neither — G.device_usbpid then only holds the
    built-in default (2055), which is wrong for any DIY/non-default
    device. In that state the connection attempt is skipped entirely (no
    error dialog) and the System Settings dialog opens for first-time
    setup instead.
    """
    pid_key = utils.device_pid_key(G.device_type)
    path_key = f'devpath_{G.device_type}'
    for key in (pid_key, path_key,
                f'{G.device_type}/{pid_key}', f'{G.device_type}/{path_key}'):
        if G.system_settings.value(key) not in (None, ''):
            return True
    return False


def _initialize_device_connection():
    """
    Initialize connection to the Rhino device and check firmware.
    
    Flow:
    1. Parse USB VID/PID from configuration
    2. Enumerate all available Rhino devices
    3. Attempt to connect to specified device
    4. Validate firmware version meets requirements
    5. Extract device identity and serial number
    
    Returns:
        tuple: (device_object, serial_number, firmware_version)
    """
    min_firmware_version = 'v1.0.18'
    dev_serial = None
    dev_firmware_version = 'ERROR'
    dev = None

    # try:
    #     vid_pid = [int(x, 16) for x in G.device_usbvidpid.split(":")]
    # except Exception:
    #     return dev, dev_serial, dev_firmware_version

    # First-launch probe BEFORE auto-assign below writes devpath settings:
    # only pre-existing stored configuration counts as "configured".
    device_configured = _device_is_configured()

    devs = _enumerate_and_log_devices()

    # Attempt to auto-assign unconfigured devpath_* settings based on discovered devices
    _auto_assign_devices(devs)
    _record_device_identity(devs)

    if G.args.device is None and not device_configured:
        # Nothing stored for this device: don't guess at the default PID
        # and raise a connection error on a brand-new install. The
        # System Settings dialog opens later in startup
        # (_check_system_settings_required) regardless of whether the
        # auto-assign above identified the device — first launch always
        # gets the settings page so the user can review and save all
        # preferences.
        auto_assigned = G.system_settings.value(
            f'devpath_{G.device_type}') not in (None, '')
        G.first_launch_autoconfig = auto_assigned
        if auto_assigned:
            logging.warning(
                f"First launch: no stored configuration for "
                f"'{G.device_type}'; the device was auto-configured by "
                "name. Skipping connection — System Settings will open "
                "for the user to review and save.")
        else:
            logging.warning(
                f"First launch: no stored configuration for "
                f"'{G.device_type}' and the device could not be "
                "determined by name from the connected devices. Skipping "
                "connection — System Settings will open for setup.")
        return dev, dev_serial, dev_firmware_version

    dev, dev_serial, dev_firmware_version = _open_device_and_derive(
        min_firmware_version)
    if dev is None:
        # the configured device may simply not be plugged in yet; connect
        # unattended when it appears
        device_retry_ticker.start()
    return dev, dev_serial, dev_firmware_version


def _prime_device_input(dev, context: str) -> None:
    """Read input reports from ``dev`` until ``get_input()`` returns one, or
    500 ms pass.  For callers that hold the main thread, where the device's
    read timer cannot run.  Uses ``pump_input``, which raises no button
    events.
    """
    try:
        deadline = time.perf_counter() + 0.5
        while dev.get_input() is None and time.perf_counter() < deadline:
            dev.pump_input()
            time.sleep(0.005)
        if dev.get_input() is None:
            logging.warning(f"{context}: no input report within 500ms of open")
    except Exception:
        logging.exception(f"{context}: input pump failed")


def _open_device_and_derive(min_firmware_version='v1.0.18', show_error=True):
    """Open the device named by the identity globals and derive the rest.

    The shared core of startup and the live device switch: opens by
    G.device_di_guid / G.device_usbpid, wires the device signals to the
    main window, and fills every G.device_* value that describes the open
    device.  Returns (device, serial, firmware_version); device is None
    when the open fails.  A device that is present but will not open shows
    the connection-error dialog unless ``show_error`` is False (background
    retries must not pop modals); an absent one never does.
    """
    dev = None
    dev_serial = None
    dev_firmware_version = 'ERROR'

    # An absent device (unplugged or powered off) is an expected state, not
    # a fault: a log line, the device panel's status, and the retry ticker
    # the caller starts.  Only a device that is present but will not open
    # is an error.
    try:
        pid = int(G.device_usbpid, 16)
    except (TypeError, ValueError):
        pid = 0
    if not _device_present(G.device_di_guid, pid):
        logging.info(f"The configured '{G.device_type}' device is not "
                     f"connected: {_device_description()}; waiting for it")
        if utils.hidhide_running():
            logging.info("HidHide is running: if this device is on its hidden "
                         "list, TelemFFB sees it only when on HidHide's "
                         "allowed applications")
        G.device_connection_status = False
        return dev, dev_serial, dev_firmware_version

    try:
        if G.device_di_guid:
            dev = HapticEffect.open_dinput(G.device_di_guid)
        else:
            # By exact path when one is known - a PID-only open cannot
            # tell identical devices apart (two of the same side stick).
            # A stale path (device moved to another USB port) falls back
            # to the PID open that was always used, so port moves keep
            # working the way they did.
            dev = None
            if G.device_devpath:
                try:
                    dev = HapticEffect.open(pid=int(G.device_usbpid, 16),
                                            path=str(G.device_devpath))
                except Exception:
                    logging.info(
                        "Open by stored device path failed; falling back "
                        f"to PID {G.device_usbpid}")
            if dev is None:
                dev = HapticEffect.open(pid=int(G.device_usbpid, 16))

        def connect_signals():
            # Deferred one event-loop pass so startup can build the main
            # window first - but by the time this fires the world may
            # have moved on: no window at all (headless, tests), or the
            # device already replaced by a newer switch.  An exception
            # in a Qt-invoked callback is fatal (PyQt turns it into
            # qFatal, killing the process with 0xC0000409 and no
            # traceback), so refuse quietly instead of assuming.
            mw = getattr(G, 'main_window', None)
            if mw is None:
                logging.warning(
                    "Deferred device-signal hookup skipped: no main "
                    "window - device status and button events will not "
                    "reach the UI")
                return
            if getattr(HapticEffect, 'device', None) is not dev:
                logging.info(
                    "Deferred device-signal hookup skipped: the device "
                    "was replaced before the hookup fired; the "
                    "replacement device gets its own")
                return
            dev.deviceConnected.connect(mw.update_device_status)
            dev.buttonPressed.connect(mw.get_active_buttons)
            dev.buttonReleased.connect(mw.get_active_buttons)
        # Use QTimer.singleShot to connect signals after event loop starts
        # (at startup the main window does not exist yet)
        QTimer.singleShot(0, connect_signals)

        G.device_info = dev.info
        G.device_capabilities = dev.caps
        dev.deviceReconnected.connect(_replay_device_setup)

        if G.args.reset:
            dev.reset_effects()
        dev_firmware_version = dev.get_firmware_version()
        G.device_firmware_version = dev_firmware_version
        dev_serial = dev.serial
        # kept as a global: the startup locals freeze whatever this was at
        # launch, and a live device switch must update what exit-time and
        # startup-deferred consumers (vpconf pushes) see
        G.device_serial = dev_serial

        if dev_firmware_version:
            logging.info(f"Rhino Firmware: {dev_firmware_version}")
            _check_firmware_version(dev_firmware_version, min_firmware_version)

        G.device_ident = dev.info.ident
        G.device_connection_status = True

    except Exception as e:
        G.device_connection_status = False
        logging.exception(f"Opening the '{G.device_type}' device failed")
        # the one warning for the zombie state: the device panel stays red
        # and the retry ticker auto-opens the device when it appears, so no
        # manual restart is needed
        if show_error:
            _warn_cannot_connect(
                f"Unable to open the {G.device_type} device:<br>"
                f"{html.escape(_device_description())}<br>Error: {html.escape(str(e))}<br><br>"
                "TelemFFB will open the device automatically when it is connected.<br>"
                "Please open the System Settings and verify the device configuration is correct")

    return dev, dev_serial, dev_firmware_version


def _replay_device_setup():
    """Replay one-shot device setup after a hot-unplug recovery.

    Connected to ``deviceReconnected``.  Effect playback does not
    need a manual restart here: the offline-safe effect writers in
    ffb_rhino detect the dead->alive transition and re-send pending
    effect configuration on the next telemetry frame.  This only covers
    the one-shot items that do not replay per frame.  The deadzone is
    force-re-applied below: its per-frame write is transition-gated, so a
    steady configured value would never re-send itself after the firmware
    lost it on the power cycle.  The VPConf profile is re-pushed too:
    firmware holds it in RAM only, so the power cycle wiped it - the
    profile the current context should hold is resolved by
    _recovery_vpconf_profile().  Configurator gains are re-read last,
    after the re-push, so they reflect the restored profile.
    """
    dev = HapticEffect.device
    if dev is None:
        return
    _refresh_device_identity(dev)
    try:
        dev.set_deadzone(0)
    except Exception:
        pass  # transient; the force-apply below restores the configured value
    # Force-apply the current deadzone: the MixIn's per-frame write only
    # fires on a value transition, so the value the firmware lost on the
    # power cycle comes back here, not on the next telemetry frame.
    telem = getattr(G, 'telem_manager', None)
    aircraft = getattr(telem, 'currentAircraft', None) if telem is not None else None
    if aircraft is not None and hasattr(aircraft, 'ac_update_deadzone'):
        aircraft.ac_update_deadzone(force=True)
    profile = _recovery_vpconf_profile()
    pushed = False
    if profile:
        logging.info(f"Re-pushing VPConf profile after recovery: {profile}")
        try:
            # the push latches the gains itself, once the Configurator has
            # applied them; reading here would race it
            upload_vpconf_profile(profile, dev.serial)
            pushed = True
        except Exception:
            logging.exception("Unable to re-push VPConf profile after recovery")
    if not pushed:
        # nothing was applied, so the device is on whatever it came back with
        try:
            gains = dev.get_gains()
            G.vpconf_configurator_gains = gains
            utils.log_device_gains("device recovery", gains)
        except Exception:
            logging.exception("Exception")


def _refresh_device_identity(dev):
    """Fill in the device details the open could not read.

    A device being unplugged can still open for a moment; startup then
    records an empty serial and no firmware version, and the reconnect
    that follows is the first chance to read them.  Known values are
    kept.  The main window's firmware label and device labels follow.
    """
    try:
        G.device_info = dev.info
        G.device_ident = dev.info.ident
        if not getattr(G, 'device_serial', None):
            G.device_serial = dev.serial
        if (dev.caps.has_firmware_version
                and getattr(G, 'device_firmware_version', None) in (None, '', 'ERROR')):
            version = dev.get_firmware_version()
            if version:
                G.device_firmware_version = version
                logging.info(f"Rhino Firmware: {version}")
    except Exception:
        logging.exception("Unable to read the device details after recovery")
    main_window = getattr(G, 'main_window', None)
    if main_window is not None:
        try:
            main_window.refresh_device_identity()
        except Exception:
            logging.exception("Device identity refresh failed")


def _recovery_vpconf_profile():
    """The VPConf profile the device should hold after a power-cycle
    recovery - the same resolution _handle_vpconf_setup applies on an
    aircraft change, so the pre-unplug state comes back.

    Priority: the active aircraft's own profile, then the global default
    (enabled and configured), then the last successfully pushed profile
    (e.g. the startup push).  None when nothing was ever configured.
    """
    telem = getattr(G, 'telem_manager', None)
    cfg = getattr(telem, 'currentAircraftConfig', None)
    if isinstance(cfg, dict) and cfg.get('vpconf'):
        return cfg['vpconf']
    if G.system_settings.get('enableVPConfGlobalDefault', False):
        path = G.system_settings.get('pathVPConfStartup', '')
        if path:
            return path
    return G.current_vpconf_profile


def _configured_device_selection():
    """The saved selection for this instance's role: ``(devpath, pid)``,
    read from the settings (main thread)."""
    devpath = str(G.system_settings.get(
        f'devpath_{G.device_type}', '') or '')
    try:
        pid = int(str(G.system_settings.get(
            utils.device_pid_key(G.device_type), '') or '2055'), 16)
    except (TypeError, ValueError):
        pid = 0x2055
    return devpath, pid


def _device_present(di_guid, pid) -> bool:
    """Whether a device with this identity is currently enumerable,
    without opening it: the DirectInput device ``di_guid`` when one is
    given, else a VPforce device with product ID ``pid``.  A failed
    enumeration reads as absent."""
    try:
        if di_guid:
            from telemffb.hw.ffb_dinput import DInputFFBDevice
            return any(d.guid == di_guid for d in DInputFFBDevice.enumerate())
        return any(d.product_id == pid for d in FFBRhino.enumerate())
    except Exception:
        return False


def _configured_device_present(devpath=None, pid=None) -> bool:
    """Whether the device this instance's saved selection names is
    currently enumerable.  ``devpath`` and ``pid`` are the selection when
    the caller has read it already (a worker thread must not read the
    settings); otherwise it is read here."""
    try:
        if devpath is None:
            devpath, pid = _configured_device_selection()
    except Exception:
        return False
    if not devpath:
        return False
    di_guid = devpath[len('dinput:'):] if devpath.startswith('dinput:') else None
    return _device_present(di_guid, pid)


def _device_description() -> str:
    """The device this instance is opening, for messages: the stored name
    and USB ids of the role's slot, else the identity the open uses."""
    try:
        entry = utils.absent_device_entry(G.system_settings.get, G.device_type)
        if entry is not None and entry.ident:
            return f"{entry.ident} ({entry.vidpid()})"
    except Exception:
        logging.debug("stored device identity unavailable", exc_info=True)
    if G.device_di_guid:
        return f"DirectInput device {G.device_di_guid}"
    return f"VPforce device with PID {G.device_usbpid}"


def _warn_cannot_connect(text):
    """The connection-error dialog, titled with this instance's role and
    parented to whatever the user is looking at (the System Settings
    dialog during a live switch, the main window otherwise) so it appears
    over the app, not centered on the monitor; at startup neither exists
    yet and None is all there is.  ``text`` is rich text: the box renders
    it as such on sight of its tags, so line breaks are <br> and anything
    dynamic in it is html-escaped by the caller."""
    parent = QApplication.activeWindow() or getattr(G, 'main_window', None)
    QMessageBox.warning(parent, f"Cannot connect to FFB device ({G.device_type.capitalize()})", text)


class _StartupGate:
    """Starts the sim listeners once the version check has resolved and the
    device is ready: open, first input report delivered, startup device init
    finished.  No device counts as ready.  If the gate has not resolved
    after READY_FALLBACK_MS the listeners start anyway, with a warning.
    """
    INPUT_POLL_MS = 5
    INPUT_WAIT_MS = 500
    READY_FALLBACK_MS = 15000       # beyond the startup vpconf push's own wait

    def __init__(self):
        self._version_checked = False
        self._device_ready = False
        self._started = False
        self._input_timer = None
        self._input_deadline = 0.0
        self._fallback = None

    def arm_fallback(self):
        self._fallback = QTimer()
        self._fallback.setSingleShot(True)
        self._fallback.timeout.connect(self._fallback_fired)
        self._fallback.start(self.READY_FALLBACK_MS)

    def version_checked(self):
        self._version_checked = True
        self._maybe_start()

    def device_init_done(self, dev):
        """Main thread.  Marks the device ready once ``get_input()`` returns
        a report, polling for up to INPUT_WAIT_MS; ``None`` is ready at once."""
        if dev is None:
            self._device_ready = True
            self._maybe_start()
            return
        self._input_deadline = time.perf_counter() + self.INPUT_WAIT_MS / 1000.0
        self._check_input(dev)
        if not self._device_ready:
            self._input_timer = QTimer()
            self._input_timer.timeout.connect(lambda: self._check_input(dev))
            self._input_timer.start(self.INPUT_POLL_MS)

    def _check_input(self, dev):
        try:
            have_input = dev.get_input() is not None
        except Exception:
            have_input = True          # a device that cannot answer is not worth a wait
        if not have_input and time.perf_counter() < self._input_deadline:
            return
        if self._input_timer is not None:
            self._input_timer.stop()
            self._input_timer = None
        if not have_input:
            logging.warning(f"Startup: no input report from the device within "
                            f"{self.INPUT_WAIT_MS}ms; starting the sim listeners anyway")
        self._device_ready = True
        self._maybe_start()

    def _fallback_fired(self):
        if self._started:
            return
        logging.warning("Startup: readiness gate did not resolve "
                        f"(version check {self._version_checked}, device {self._device_ready}); "
                        "starting the sim listeners anyway")
        self._start()

    def _maybe_start(self):
        if self._version_checked and self._device_ready:
            self._start()

    def _start(self):
        if self._started:
            return
        self._started = True
        if self._fallback is not None:
            self._fallback.stop()
        if self._input_timer is not None:
            self._input_timer.stop()
            self._input_timer = None
        logging.info("Startup: application ready, starting the sim listeners")
        G.sim_listeners.start_all()


startup_gate = _StartupGate()


class _DeviceRetryTicker:
    """Reconnects an instance that has a saved device selection but no open
    device.

    A device that was opened successfully heals itself after an unplug (the
    device object's own reconnect loop); a device whose OPEN failed leaves
    no object and therefore no watcher - historically the user had to know
    that saving System Settings again was the retry button.  This ticker
    closes that gap: while the instance is device-less it checks every
    couple of seconds whether the configured device has appeared, and only
    then runs the switch primitive - quietly, since a background retry must
    never pop the connection-error dialog.  Started by every failed open
    (startup and live switch alike); stops itself the moment a device is
    connected, however that came about.

    The presence check enumerates devices, and a DirectInput enumeration
    opens every force feedback device on the PC through its driver, which
    a slow device can hold for seconds and which resets the effects some
    bases hold in another instance; so the check enumerates only when the
    set of USB devices present has changed, on a worker thread, one at a
    time, and the switch runs on the main thread when the result arrives.
    """
    INTERVAL_MS = 2000
    #: Tests check inline.
    CHECK_THREADED = True

    def __init__(self):
        self._timer = None
        self._check = None
        self._usb_watch = utils.UsbDeviceWatch()
        self._found = False

    def _presence(self, devpath, pid) -> bool:
        """The configured device's presence: enumerated when the devices
        present have changed since the last check, else the last answer."""
        if self._usb_watch.changed():
            self._found = _configured_device_present(devpath, pid)
        return self._found

    def start(self):
        if self._timer is None:
            # created lazily: a QTimer wants the Qt application, which does
            # not exist when this module is merely imported
            self._timer = QTimer()
            self._timer.timeout.connect(self._tick)
        if not self._timer.isActive():
            logging.info("Device watcher: waiting for the configured "
                         f"'{G.device_type}' device to appear")
            self._timer.start(self.INTERVAL_MS)

    def stop(self):
        if self._timer is not None and self._timer.isActive():
            self._timer.stop()

    def _tick(self):
        if G.device_connection_status:
            self.stop()            # connected by other means
            return
        devpath, pid = _configured_device_selection()
        if not devpath:
            self.stop()            # nothing selected: nothing to wait for
            return
        if not self.CHECK_THREADED:
            self._checked(self._presence(devpath, pid))
            return
        if self._check is not None and self._check.is_alive():
            return                 # the previous check has not come back yet

        def check():
            found = self._presence(devpath, pid)
            utils.schedule_on_main_thread(lambda: self._checked(found))

        self._check = threading.Thread(
            target=check, daemon=True, name='device-retry presence check')
        self._check.start()

    def _checked(self, found):
        """The presence check's result (main thread): connect when the
        configured device has appeared."""
        if not found:
            return
        if G.device_connection_status:
            self.stop()            # connected while the check ran
            return
        logging.info("Device watcher: configured device appeared - connecting")
        if switch_to_device(show_error=False):
            self.stop()
        # on failure the switch already re-armed this ticker; the device
        # enumerated but would not open (e.g. still initializing) - the
        # next tick tries again


device_retry_ticker = _DeviceRetryTicker()


class _MainThreadWatchdog:
    """Names the culprit when the UI freezes.

    A blocked main thread leaves no log signature at all - the freeze
    the user sees is silence in the file.  A half-second heartbeat runs
    on the main event loop; a daemon thread watches it, and when the
    beat goes stale it dumps every thread's stack into the log at ERROR,
    once per stall.  Costs one timer tick and one sleeping thread.

    Windows runs modal loops of its own - a held title-bar button, a
    window drag, a native menu - during which it hands nothing to Qt, so
    the heartbeat stops though nothing of ours is stuck.  Those leave the
    main thread parked on ``app.exec()`` with no Python frame above it;
    a stall in our code always has one.  ``event_loop_frame`` is main()'s
    frame, set just before ``app.exec()``, and a stale beat with the main
    thread sitting exactly there is not reported.
    """

    STALL_SECS = 3.0
    THREAD_NAME = 'main-thread-watchdog'

    def __init__(self):
        import threading
        self._beat = time.monotonic()
        self.event_loop_frame = None
        self._timer = QTimer()
        self._timer.timeout.connect(self._on_beat)
        self._timer.start(500)
        self._reported = False
        threading.Thread(target=self._watch, daemon=True,
                         name=self.THREAD_NAME).start()

    def _on_beat(self):
        self._beat = time.monotonic()

    def _watch(self):
        while True:
            time.sleep(1.0)
            try:
                self._check()
            except Exception:
                # never let the diagnostic become a problem itself -
                # interpreter teardown can fail even the logging call
                pass

    def _check(self):
        """One watch iteration: report a fresh stall, note a recovery."""
        import threading
        age = time.monotonic() - self._beat
        if age >= self.STALL_SECS and not self._reported:
            frames = sys._current_frames()
            main_frame = frames.get(threading.main_thread().ident)
            if main_frame is not None and main_frame is getattr(self, 'event_loop_frame', None):
                return          # inside the OS, not inside our code
            self._reported = True
            try:
                # The stalled thread first and labeled, every thread by
                # name, and this thread left out: it is the one taking the
                # dump and can never be the cause.
                names = {t.ident: t.name for t in threading.enumerate()}
                main_id = threading.main_thread().ident
                order = ([main_id] if main_id in frames else []) + \
                        [i for i in frames if i != main_id and names.get(i) != self.THREAD_NAME]
                dump = []
                for thread_id in order:
                    stack = ''.join(traceback.format_stack(frames[thread_id]))
                    label = f"Thread {thread_id} {names.get(thread_id, '?')}"
                    if thread_id == main_id:
                        label += " - the stalled main thread"
                    dump.append(f'{label}:\n{stack}')
                logging.error(
                    f"Main thread stalled for {age:.1f}s - stacks of "
                    "all threads follow\n" + '\n'.join(dump))
            except Exception:
                logging.exception('Watchdog stack dump failed')
        elif age < 1.0 and self._reported:
            logging.error('Main thread recovered from the stall')
            self._reported = False


def _pid_from_devpath(devpath: str):
    """The USB product id embedded in a HID device path, as the hex string
    G.device_usbpid carries ('2054'), or None for paths without one (a
    dinput: GUID)."""
    m = re.search(r'PID_([0-9A-Fa-f]{4})', devpath)
    return m.group(1).lower() if m else None


def switch_to_device(devpath=None, show_error=True) -> bool:
    """Live device switch: re-acquire this instance's device, no restart.

    The hot-swap primitive.  Without ``devpath``, the caller has already
    SAVED the new selection for this instance's role and this re-reads it.
    With ``devpath``, that exact device is acquired instead - the
    per-aircraft ephemeral swap: nothing is read from or written to the
    stored settings, which keep naming the user's primary device, and a
    later parameterless call (or a restart) returns to it.

    Either way the old device is torn down completely - every effect
    destroyed on the hardware, the poll and reconnect machinery stopped -
    the new one opens through the same core as startup, and the
    identity-derived state (beacons, UI, the loaded aircraft's capability
    gates) is brought in line.  Telemetry is held for the duration so no
    effect code runs against a half-switched device.

    Beacons are only ever ADDED: a beacon says "TelemFFB took
    responsibility for this device's FFB role this session", and a game
    that latched onto the old device's tap at launch keeps that
    arrangement until the game restarts.

    Returns True when the new device is open; on failure the instance is
    left device-less (connection status false), exactly like a failed
    startup open - the user fixes the selection and tries again (an
    ephemeral caller falls back to a parameterless call instead).
    """
    old_dev = HapticEffect.device
    old_name = getattr(getattr(old_dev, 'info', None), 'product_string', None)
    logging.info(f"Live device switch: releasing "
                 f"'{old_name or 'no device'}' for '{G.device_type}'")
    G.telem_manager.set_paused(True)
    # The pause only stops NEW frames; a frame in flight (or one already
    # buffered) would keep writing effects to the device being torn down.
    # Hold the frame lock for the whole switch so nothing runs against a
    # half-switched device; on a wedged telemetry thread, proceed rather
    # than hang (the old, racy behavior - with a warning).
    hold = getattr(G.telem_manager, 'frame_hold', None)
    frame_lock = hold() if callable(hold) else None
    frames_held = False
    if frame_lock is not None:
        frames_held = frame_lock.acquire(timeout=2.0)
        if not frames_held:
            logging.warning("Device switch: telemetry frame lock not "
                            "acquired within 2s - switching anyway")
    try:
        # 1. Effects die first, while the old device can still be written:
        #    they would otherwise keep rendering on hardware nobody drives.
        try:
            freed = HapticEffect.destroy_all()
            if freed:
                logging.info(f"Device switch: freed {freed} effect(s)")
        except Exception:
            logging.exception("Device switch: unable to free effects")
        effects = getattr(G, 'effects', None)
        if effects is not None:
            effects.clear()

        # 2. Release the old device and its keep-alive machinery.
        if old_dev is not None:
            try:
                old_dev.shutdown()
            except Exception:
                logging.exception("Device switch: old device shutdown failed")
        HapticEffect.device = None
        G.device_connection_status = False

        # 3. The identity to acquire.  An explicit devpath (the ephemeral
        #    swap) carries its own PID in the HID path; the stored pid key
        #    describes the primary, which may be a different device.
        if devpath is None:
            # re-derive the stored identity for this role (the dialog
            # saved it before asking for the switch)
            devpath = G.system_settings.get(f'devpath_{G.device_type}', None)
            pid = str(G.system_settings.get(
                utils.device_pid_key(G.device_type), '') or '2055')
        else:
            pid = _pid_from_devpath(str(devpath)) or str(G.system_settings.get(
                utils.device_pid_key(G.device_type), '') or '2055')
        G.device_devpath = devpath
        G.device_di_guid = None
        if devpath and str(devpath).startswith('dinput:'):
            G.device_di_guid = str(devpath)[len('dinput:'):]
        G.device_usbpid = pid

        # 4. Open through the same core as startup.
        dev, _, _ = _open_device_and_derive(show_error=show_error)
        main_window = getattr(G, 'main_window', None)
        if dev is None:
            # the device status icon and firmware label only hear about
            # state through the device object's signals, and a failed open
            # has no object - show the disconnected state explicitly
            if main_window is not None:
                main_window.refresh_device_identity()
            # watch for the configured device to appear and finish the
            # job unattended (replug, powered hub, late USB init)
            device_retry_ticker.start()
            return False
        device_retry_ticker.stop()

        # this stack holds the main thread, so the read timer cannot
        # deliver the first input report; the frame guard in TelemManager
        # covers whatever window remains
        _prime_device_input(dev, "Device switch")

        # 5. Beacon for the new device (additive; see docstring), UI, and
        #    the loaded aircraft's capability gates.
        _publish_beacons()
        if main_window is not None:
            main_window.refresh_device_identity()
        G.force_reload_aircraft_trigger = True
        G.telem_manager.currentAircraftName = None
        logging.info(f"Live device switch complete: now driving "
                     f"'{dev.info.product_string}'")
        return True
    finally:
        if frames_held:
            frame_lock.release()
        G.telem_manager.set_paused(False)


def _on_device_swap_requested(devpath: str):
    """Per-aircraft device swap, on the main thread (queued from the
    telemetry thread - the device's read timer must live here).  An empty
    devpath means back to the stored primary.  A failed ephemeral open
    falls back to the primary rather than leaving the instance
    device-less mid-session; never a modal - the wrong-but-working
    device beats a dead one."""
    if devpath:
        if switch_to_device(devpath=devpath, show_error=False):
            return
        logging.warning("Per-aircraft device swap could not open the "
                        "requested device - falling back to the primary")
    switch_to_device(show_error=False)


# Registered on G so the System Settings dialog can trigger a live switch
# without importing this entry-script module (which would re-execute it).
G.switch_to_device = switch_to_device


def _enumerate_and_log_devices() -> List[DeviceInfo]:
    """Enumerate and log available Rhino devices."""
    devs = FFBRhino.enumerate()
    logging.info("Available Rhino Devices:")
    logging.info("-------")
    for devinfo in devs:
        devinfo : DeviceInfo
        logging.info(f"* {devinfo.vendor_id:04X}:{devinfo.product_id:04X} - {devinfo.product_string} - {devinfo.serial_number}")
        logging.info(f"* Path:{devinfo.path}")
        logging.info(f"*")
        if G.master_instance:
            G.instance_dev_dict[devinfo.product_id] = devinfo

    logging.info("-------")
    if utils.hidhide_running():
        logging.info("HidHide is running: a device on its hidden list is not "
                     "listed unless TelemFFB is on its allowed applications")
    return devs


def _auto_assign_devices(devs: List[DeviceInfo]):
    """Auto-assign system_settings devpath_* entries for unassigned device slots.

    This inspects the enumerated devices and, for each device whose
    `ident` or `product_string` indicates a known role (Joystick, Pedals,
    Collective, Trimwheel), it will assign the system setting key
    `devpath_<role>` to the device path if that key is not already set.

    Only runs assignments when this process is the master instance to avoid
    races between multiple instances. Assignments are written via
    `G.system_settings.setValue` so they persist in the system settings.
    """
    try:
        if not G.master_instance:
            return

        # Map normalized role keywords to devpath keys
        role_keywords = {
            'joystick': ['joystick'],
            'pedals': ['pedal', 'pedals'],
            'collective': ['collective'],
            'trimwheel': ['trimwheel', 'trim']
        }

        # VID:PID fallback mapping (product_id hex -> role)
        vidpid_role_map = {
            0x2055: 'joystick',
            0x2054: 'pedals',
            0x2053: 'collective',
            0x2052: 'trimwheel',
        }

        # Paths already holding a role (stored settings): a device may hold
        # at most ONE role. Without this, a device whose role was assigned
        # on a previous launch falls straight through the name pass (its
        # own role reads as "existing") and the PID fallback re-assigns
        # the SAME device into a different empty slot — field case: pedals
        # stored as devpath_pedals on first launch, then re-assigned to
        # devpath_trimwheel by the 0x2052 fallback on the next one.
        assigned_paths = set()
        for role in role_keywords:
            p = G.system_settings.get(f'devpath_{role}', None)
            if p:
                assigned_paths.add(str(p))

        # Build reverse lookup from product_string/ident to role
        for devinfo in devs:
            try:
                # DeviceInfo.ident property exists and returns cleaned product string
                ident = devinfo.ident
                # prefer ident (configurator name) if present
                label = ident.lower()
                devpath = devinfo.path.decode()

                if devpath in assigned_paths:
                    continue

                assigned = False
                for role, keywords in role_keywords.items():
                    key = f'devpath_{role}'
                    # Only assign if not already configured
                    existing = G.system_settings.get(key, None) is not None
                    if existing:
                        continue

                    for kw in keywords:
                        if kw in label:
                            logging.info(f"Auto-assigning {key} -> {devpath} (matched '{kw}' in '{label}')")
                            try:
                                G.system_settings.setValue(key, devpath)
                                assigned_paths.add(devpath)
                                if role == G.device_type:
                                    G.device_devpath = devpath
                            except Exception:
                                logging.exception(f"Failed to set system setting {key}")
                            # once assigned for this device, don't try other roles
                            assigned = True
                            break
                    if assigned:
                        # move to next device if already assigned by name match
                        break

                # If not matched by product string/name, try VID:PID mapping —
                # but never for a device whose NAME identifies a known role:
                # if its named slot is taken, re-routing it by PID into a
                # different role would contradict what the device says it is.
                if not assigned and not any(
                        kw in label for kws in role_keywords.values() for kw in kws):
                    try:
                        pid = int(devinfo.product_id)
                        role = vidpid_role_map.get(pid, None)
                        if role:
                            key = f'devpath_{role}'
                            existing = G.system_settings.get(key, None) is not None
                            if not existing:
                                logging.info(f"Auto-assigning {key} -> {devpath} (matched pid 0x{pid:04X})")
                                try:
                                    G.system_settings.setValue(key, devpath)
                                    assigned_paths.add(devpath)
                                    if role == G.device_type:
                                        G.device_devpath = devpath
                                except Exception:
                                    logging.exception(f"Failed to set system setting {key}")
                    except Exception:
                        logging.exception("Error matching device by pid for auto-assign")
            except Exception:
                logging.exception("Error while attempting to auto-assign device")

    except Exception:
        logging.exception("_auto_assign_devices failure")

def _record_device_identity(devs: List[DeviceInfo]):
    """Write the ids and name of each configured device, where missing.

    Every install that predates these keys - and every slot the auto-assign
    above has ever filled, since it writes only the path - holds a
    ``devpath_`` and nothing else.  The ids are what a tap rule is keyed
    on and what lets one be written while the device is switched off; the
    name is how a dialog shows the device.  Either gap would otherwise
    persist until the user happened to reselect the device in the settings
    dialog, and looks like TelemFFB not recognizing hardware that works.

    Healed here, once, from the devices just enumerated - HID, and
    DirectInput when that support is on.  Master only, as with every other
    settings write at startup.  Only empty keys are written: see
    ``recover_device_identity``.
    """
    if not G.master_instance:
        return
    try:
        # ``devs`` holds the VPforce devices only.  The ids and name of a
        # slot that holds a DirectInput device come from the DirectInput
        # listing instead.  That listing opens every force feedback
        # device on the PC through its driver and can block, so it runs
        # only when a slot holds a DirectInput device.
        listed = list(devs)
        if utils.dinput_slot_configured(G.system_settings):
            listed += utils.directinput_selection_devices(G.system_settings)
        updates = utils.recover_device_identity(G.system_settings, listed)
        for key, value in updates.items():
            logging.info(f"Recording {key} = {value!r} for a configured device")
            G.system_settings.setValue(key, value)
    except Exception:
        logging.exception("_record_device_identity failure")


def _check_firmware_version(dev_firmware_version, min_firmware_version):
    """Check if device firmware version meets minimum requirements."""
    minver = re.sub(r'\D', '', min_firmware_version)
    devver = re.sub(r'\D', '', dev_firmware_version)
    if devver < minver:
        msg = QMessageBox()
        msg.setIcon(QMessageBox.Icon.Warning)
        msg.setWindowTitle("Outdated Firmware")
        msg.setTextFormat(Qt.TextFormat.RichText)  # Enable HTML formatting
        msg.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        msg.setText(
            f"This version of TelemFFB requires Rhino Firmware version <b>{minver}</b> or later.<br><br>"
            f"The current version installed is <b>{devver}</b>.<br><br>"
            "Please update to avoid errors.<br>"
            '<a href="https://vpforcecontrols.com/usb/rhino/">Web USB Updater</a>'
        )
        msg.setStandardButtons(QMessageBox.StandardButton.Ok)
        msg.exec()

def _setup_logging_level():
    """Configure logging level based on system settings."""
    utils.apply_log_level(G.system_settings.get('logLevel', 'INFO'))

def _convert_user_config():
    """
    Converts user config from legacy single user profile to multi-user profile capabilities.
    """
    if G.master_instance:
        xmlutils.update_vars(G.device_type, G.userconfig_path, G.defaults_path)
        xmlutils.update_roots()
        utils.convert_legacy_userconfig(G.userconfig_path)
        utils.migrate_il2_korea_userconfig(G.userconfig_path, G.defaults_path)
        utils.migrate_axis_control_userconfig(G.userconfig_path)
        xmlutils.update_roots()


def _initialize_settings_manager():
    """
    Initialize the settings manager with error handling for corrupted config.

    Flow:
    1. Initialize the xml root trees in XML Utils - is kept up to date when config changes
    1. Update XML variables with current device/paths
    2. Attempt to create settings manager
    3. If corruption detected, offer backup/reset option
    4. Create new default config if user agrees
    """
    xmlutils.update_vars(G.device_type, G.userconfig_path, G.defaults_path)
    xmlutils.update_roots()
    try:
        G.settings_mgr = SettingsManager(datasource="Global", device=G.device_type,
                                      userconfig_path=G.userconfig_path,
                                      defaults_path=G.defaults_path,
                                      system_settings=G.system_settings)
    except Exception:
        logging.exception("Error Reading user config file..")
        _handle_corrupted_config()

def _handle_corrupted_config():
    """Handle corrupted configuration file with user interaction."""
    ans = QMessageBox.question(None, "User Config Error",
                             "There was an error reading the userconfig.  The file is likely corrupted.\n\n"
                             "Do you want to back-up the existing config and create a new default (empty) config?\n\n"
                             "If you chose No, TelemFFB will exit.")
    if ans == QMessageBox.StandardButton.Yes:
        timestamp = datetime.now().strftime('%Y%m%d_%H%M')
        backup_file = os.path.join(G.userconfig_rootpath,
                                 f'userconfig_{os.environ["USERNAME"]}_{timestamp}_corrupted.bak')

        shutil.copy(G.userconfig_path, backup_file)
        logging.debug(f"Backup created: {backup_file}")

        os.remove(G.userconfig_path)
        utils.create_empty_userxml_file(G.userconfig_path)
        match_history.reset()

        logging.info(f"User config Reset:  Backup file created: {backup_file}")
        G.settings_mgr = SettingsManager(datasource="Global", device=G.device_type,
                                      userconfig_path=G.userconfig_path,
                                      defaults_path=G.defaults_path,
                                      system_settings=G.system_settings)
        QMessageBox.information(None, "New Userconfig created", f"A backup has been created: {backup_file}\n")
    else:
        QCoreApplication.instance().quit()
        return

def _setup_ipc_and_connections():
    """
    Setup IPC network thread and connect all signals.

    Flow:
    1. Create IPC network thread for inter-instance communication
    2. Connect all IPC signals to appropriate handlers
    3. Start IPC thread for message processing

    Enables master-child coordination and remote control capabilities.
    """
    G.ipc_instance = IPCNetworkThread(dstport=G.args.masterport)
    G.ipc_instance.child_keepalive_signal.connect(G.main_window.update_child_status)
    G.ipc_instance.child_exception_signal.connect(G.main_window.on_child_exception)
    # child_status_signal is no longer connected here: the IPC thread now
    # reports a child's vpconf/gain-override state straight to AppState
    # (IPCNetworkThread._report_child_status), which repaints the scope
    # status indicators itself when the derived view actually changes.
    G.ipc_instance.exit_signal.connect(exit_application)
    G.ipc_instance.restart_sim_signal.connect(G.sim_listeners.restart_all)
    G.ipc_instance.show_signal.connect(G.main_window.show)
    G.ipc_instance.hide_signal.connect(G.main_window.hide)
    G.ipc_instance.showlog_signal.connect(G.log_window.show)
    if G.master_instance:
        # Children ask the master to open settings when their device is
        # unassigned; nothing asks a child to open its own.
        G.ipc_instance.show_settings_signal.connect(G.main_window.open_system_settings_dialog)
    G.ipc_instance.show_adv_spr_signal.connect(G.main_window.settings_layout.advanced_spring_button_clicked)
    G.ipc_instance.show_adv_g_signal.connect(G.main_window.settings_layout.advanced_g_button_clicked)
    G.ipc_instance.show_trim_cal_signal.connect(G.main_window.open_trim_calibration_dialog)
    G.ipc_instance.child_trim_cal_prompt_changed.connect(G.main_window.on_child_trim_cal_prompt_changed)
    G.ipc_instance.show_cfg_ovds_signal.connect(G.main_window.settings_layout.configurator_button_clicked)
    G.ipc_instance.erase_cfg_ovds_signal.connect(G.main_window.settings_layout.erase_configurator_overrides)
    G.ipc_instance.reload_caller_signal.connect(G.main_window.settings_layout.reload_caller)
    G.ipc_instance.reload_aircraft_signal.connect(G.main_window.force_reload_aircraft)
    # master saved a new device selection for this instance's role: switch live
    G.ipc_instance.reacquire_device_signal.connect(switch_to_device)
    G.ipc_instance.toggle_offline_mode_signal.connect(G.main_window.toggle_offline_mode)
    G.ipc_instance.set_offline_sim_signal.connect(G.main_window.offline_editor.mirror_sim)
    G.ipc_instance.set_offline_class_signal.connect(G.main_window.offline_editor.mirror_class)
    G.ipc_instance.set_offline_ac_signal.connect(G.main_window.offline_editor.mirror_aircraft)
    G.ipc_instance.set_offline_profile_signal.connect(G.main_window.offline_editor.mirror_profile)
    G.ipc_instance.show_offline_model_signal.connect(G.main_window.load_single_offline_model)
    # effect preview on a child's device: children run it, the master is told
    G.ipc_instance.preview_signal.connect(G.main_window.preview.start_child)
    G.ipc_instance.preview_stop_signal.connect(G.main_window.preview.stop)
    G.ipc_instance.preview_done_signal.connect(G.main_window.preview.on_child_done)
    # effect levels and mute come from the master; only a child's IPC
    # thread emits these
    G.ipc_instance.effect_levels_signal.connect(G.effect_levels.apply_master_levels)
    G.ipc_instance.effect_mute_signal.connect(G.effect_levels.apply_master_mute)
    # the master's mute button binding sees each child's buttons and status
    G.ipc_instance.child_buttons_signal.connect(G.effect_levels.on_device_buttons)
    G.ipc_instance.child_keepalive_signal.connect(G.effect_levels.on_device_status)
    G.ipc_instance.start()


def _start_button_devices():
    """Start reading the generic HID controllers that supply buttons.

    Master only, once IPC is up: each change is stored in
    ``G.button_states`` and relayed to the children.  A failure is logged
    and leaves ``G.button_devices`` None; it never blocks startup.
    """
    if not G.master_instance:
        return
    try:
        manager = ButtonDeviceManager()
        manager.start()
        G.button_devices = manager
    except Exception:
        logging.exception("Button devices: could not start reading generic controllers")
        G.button_devices = None


def _sim_connected_events():
    G.sim_listeners.allStarted.connect(G.telem_manager.reset_sim_connected)
    G.telem_manager.first_frame_received.connect(G.sim_listeners.stop_inactive)
    # When the first frame from a (new) sim arrives, flip the status widget to Running.
    # first_frame_received fires once per restart cycle (reset_sim_connected resets the flag),
    # so this fires on initial startup AND after each sim_exited → restart_all() cycle.
    # on_first_sim_frame guards against clobbering an error the same frame raised.
    G.telem_manager.first_frame_received.connect(G.main_window.on_first_sim_frame)
    G.telem_manager.first_frame_received.connect(api_server.on_first_frame)
    G.telem_manager.first_frame_received.connect(dcs_settings.on_first_frame)
    G.telem_manager.sim_exited.connect(lambda src: G.sim_listeners.restart_all())
    G.telem_manager.sim_exited.connect(G.main_window.on_sim_exited)
    G.telem_manager.sim_exited.connect(api_server.on_sim_exited)
    G.telem_manager.sim_exited.connect(dcs_settings.on_sim_exited)
    G.telem_manager.aircraftUpdated.connect(dcs_settings.on_aircraft_updated)

def _handle_window_display(headless_mode):
    """Handle initial window display based on configuration."""
    if not headless_mode:
        if G.args.minimize or G.system_settings.get('masterStartMin', False):
            G.main_window.showMinimized()
        elif G.master_instance and G.system_settings.get('startToTray', False):
            # Don't show window, tray message will pop during 'setup_master_instance'->'tray.build'
            pass
        else:
            G.main_window.show()

def _check_version_update():
    """Check for version updates if not release or dev build."""
    G.main_window.updates.start()

def _check_system_settings_required():
    """Check if system settings dialog should be opened."""

    dev_cap = G.device_type.capitalize()
    if G.first_launch_autoconfig is not None:
        # First launch (no stored device configuration): the settings page
        # always opens so the user can review device assignments and the
        # rest of their preferences, whether or not auto-config succeeded.
        if G.first_launch_autoconfig:
            msg = (f"First launch: the {dev_cap} device was automatically "
                   "configured from the connected devices.\n\n"
                   "Please review the device assignment and your other "
                   "preferences in System Settings, then save to complete "
                   "setup.")
        else:
            msg = (f"First launch: the {dev_cap} device could not be "
                   "determined by name from the connected devices.\n\n"
                   "Please assign your device and review your preferences "
                   "in System Settings.")
        QMessageBox.information(None, "System Settings Required", msg)
        if G.child_instance:
            G.ipc_instance.send_message("SHOW SETTINGS")
        else:
            G.main_window.open_system_settings_dialog()
        return

    if G.device_devpath is None:
        QMessageBox.information(None, "System Settings Required",
                                f"VPforce Device for {G.device_type} is not assigned.  Please assign a device in System Settings.")
        if G.child_instance:
            G.ipc_instance.send_message("SHOW SETTINGS")
        else:
            G.main_window.open_system_settings_dialog()

def _setup_async_initialization(dev : FFBRhino, dev_serial):
    """Setup background initialization that doesn't block main window appearance."""
    @utils.threaded()
    def init_async():
        try:
            _init_device_async(dev)
        finally:
            # on failure too, or the sim listeners never start
            utils.schedule_on_main_thread(lambda: startup_gate.device_init_done(dev))

    init_async()


def _init_device_async(dev):
    """Worker thread.  Reads the Configurator gains and pushes the startup
    vpconf profile.  The sim listeners wait for this (see _StartupGate)."""
    try:
        if dev:
            G.startup_configurator_gains = dev.get_gains()
            utils.log_device_gains("startup", G.startup_configurator_gains)
    except Exception:
        logging.exception("Unable to get configurator slider values from device")

    device_has_gains = G.device_capabilities is None or G.device_capabilities.has_gains
    pushed_startup_vpconf = False
    if G.system_settings.enableVPConfStartup:
        if not device_has_gains:
            logging.info("Startup vpconf profile configured but this device has no Configurator gains; skipping")
        else:
            logging.info(f'Starting async "startup vpconf" config push: {G.system_settings.pathVPConfStartup}')
            try:
                # wait: the push has its own thread, and the gate treats
                # this init as finished only once the profile is on the device
                upload_vpconf_profile(G.system_settings.pathVPConfStartup,
                                      getattr(G, 'device_serial', None), wait=True)
                pushed_startup_vpconf = True
            except Exception:
                logging.exception("Unable to set VPConfigurator startup profile")

    # A push latches these itself when the Configurator has applied the
    # profile; reading here would race it and store pre-push values.
    if not pushed_startup_vpconf:
        try:
            if dev:
                G.vpconf_configurator_gains = dev.get_gains()
        except Exception:
            logging.exception("Unable to get configurator slider values from device")

    # Reachable only if the gate's fallback started the listeners before
    # this init finished: reload the aircraft so its vpconf / configurator
    # overrides land on top of the startup push.
    tm = G.telem_manager
    if tm is not None and tm.currentAircraftName is not None:
        logging.info("Async device init finished after an aircraft was already "
                     "loaded; forcing a config reload to re-apply its settings/overrides")
        G.force_reload_aircraft_trigger = True
        tm.currentAircraftName = None


def _cleanup_on_exit(dev_serial):
    """
    Handle cleanup operations when application exits.

    Flow:
    1. Stop reading generic button controllers (master)
    2. Notify child instances to close
    3. Stop IPC communication
    4. Release any X-Plane axis override this instance holds
    5. Stop all simulation listeners
    6. Quit telemetry manager
    7. Apply exit VPConfigurator profile if configured
    8. Reset device gains to startup values if configured
    9. Delete the top-level windows while the QApplication is alive
    """
    # before IPC stops, so a held button's release still reaches the children
    if G.button_devices is not None:
        try:
            G.button_devices.stop()
        except Exception:
            logging.exception("Button devices: stopping the readers failed")

    if G.plot_process is not None:
        G.plot_process.stop()

    if G.ipc_instance:
        G.ipc_instance.notify_close_children()
        G.ipc_instance.stop()

    # Give X-Plane its axis back before we go.  The override datarefs live in
    # the sim, so one left latched outlives this process and leaves the user's
    # physical control inert until they clear it from the plugin menu.  Done
    # before the listeners stop, while the aircraft object is still current.
    try:
        _aircraft = G.telem_manager.currentAircraft if G.telem_manager else None
        _release = getattr(_aircraft, "release_xp_axis_override", None)
        if callable(_release):
            _release()
    except Exception:
        logging.exception("Unable to release X-Plane axis override on exit")

    G.sim_listeners.stop_all()
    G.telem_manager.quit()
    MozaBaseModeController.shutdown_instance()

    device_has_gains = G.device_capabilities is None or G.device_capabilities.has_gains
    if G.system_settings.enableVPConfExit and device_has_gains:
        try:
            # wait: the restore below has to land after the profile, and the
            # device is released a few lines down
            upload_vpconf_profile(G.system_settings.pathVPConfExit,
                                  getattr(G, 'device_serial', None), wait=True)
        except Exception:
            logging.error("Unable to set VPConfigurator exit profile")

    if G.system_settings.enableResetGainsExit and device_has_gains:
        # documented as leaving the device as TelemFFB found it, so this is the
        # last write of the session
        try:
            G.gain_override_dialog.set_gains_from_object(G.startup_configurator_gains)
            # read back rather than echo what we wrote: this is the last state
            # the device is left in
            utils.log_device_gains("exit restore")
        except Exception:
            logging.exception("Unable to restore the startup gains on exit")
        
    if HapticEffect.device:
        # Hand the device back clean: effects we allocated would otherwise
        # keep rendering after we are gone (the process exiting does not
        # free them).  Each is released individually so effects the sim
        # created on the same device are left alone.
        try:
            freed = HapticEffect.destroy_all()
            if freed:
                logging.info(f"Exit: freed {freed} effect(s) from the device")
        except Exception:
            logging.error("Unable to free effects on exit.. device likely disconnected")

        try:
            HapticEffect.device.set_deadzone(0) #ensure deadzone is set back to configurator value on exit
        except Exception:
            logging.error("Unable to reset device deadzone.. device likely disconnected")

        # Release the device properly rather than letting the process die
        # with it: the DirectInput release path device-resets first, which
        # is the ONLY thing that clears effects a driver glitch orphaned
        # away from their interfaces - those kept rendering on the hardware
        # after exit (a stranded constant force held the stick forward).
        try:
            shutdown = getattr(HapticEffect.device, 'shutdown', None)
            if shutdown is not None:
                shutdown()
        except Exception:
            logging.error("Unable to release the device on exit")

    _release_windows()

    if G.restart_requested:
        _relaunch_when_released()


def _release_windows():
    """Delete the top-level windows while the QApplication is alive.  A
    window left to interpreter teardown can be destroyed after the
    application, which faults inside sip (exit code 0xC0000005)."""
    # stdout and stderr feed the log window through a queued signal; a
    # message queued against a deleted widget would raise inside a slot
    for stream in ("stdout", "stderr"):
        redirect = getattr(sys, stream)
        if isinstance(redirect, utils.OutLog):
            setattr(sys, stream, redirect.out)
    app = QApplication.instance()
    if app is not None:
        app.processEvents()
    for name in ("main_window", "log_window"):
        window = getattr(G, name, None)
        setattr(G, name, None)
        if window is None:
            continue
        try:
            window.close()
            window.deleteLater()
        except RuntimeError:
            pass    # already deleted
    if app is not None:
        app.processEvents()


#: How long a restart waits for the children to exit before starting anyway.
#: One that missed the quit message exits on its own after three missed
#: keepalives, about three seconds.
RESTART_CHILD_WAIT_S = 10.0


def _relaunch_when_released():
    """Start TelemFFB again once the new copy can take everything over: the
    device went back above, the children have exited, and the master mutex
    is let go here rather than at process exit.  The new copy then starts
    exactly as one launched by hand, with nothing to wait for."""
    deadline = time.monotonic() + RESTART_CHILD_WAIT_S
    for role, proc in list(G.launched_instances.items()):
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            logging.warning(f"Restart: the {role} instance has not exited; starting anyway")
        except Exception:
            logging.exception(f"Restart: unable to wait for the {role} instance")
    if mutex is not None:
        try:
            mutex.release()
            mutex.close()
        except OSError:
            logging.exception("Restart: unable to release the master instance mutex")
    try:
        utils.relaunch()
    except Exception:
        logging.exception("Restart: unable to start TelemFFB again")

def _init_excepthooks():
    orig_stdout = sys.stdout
    # Configure global exception handler for better error reporting
    def excepthook(exc_type, exc_value, exc_tb):
        if exc_type == KeyboardInterrupt:
            utils.exit_application()
            return
        # Log the unhandled exception including the full traceback via the logging module
        logging.getLogger().error("Uncaught exception", exc_info=(exc_type, exc_value, exc_tb))
        # Also write the formatted traceback to stdout for the in-app log window.
        # stackprinter adds source context + local variable values; falls back to
        # the standard traceback if unavailable.
        tb = utils.format_exception_stackprinter((exc_type, exc_value, exc_tb))
        orig_stdout.write(f"{AnsiColors.BRIGHT_REDBG}[{G.device_type}]{AnsiColors.WHITE}{tb}{AnsiColors.END}")
        # Optionally exit the Qt application:
        # QtWidgets.QApplication.quit()
    sys.excepthook = excepthook

    # Configure threading exception handler to catch exceptions in threads (Python 3.8+)
    # This must be set up AFTER logging is initialized so the handler can log properly
    def threading_excepthook(args):
        """Handle uncaught exceptions in threads."""
        exc_type = args.exc_type
        exc_value = args.exc_value
        exc_tb = args.exc_traceback
        thread = args.thread
        
        # Log the exception - this will be captured by ExceptionTracker
        logging.getLogger().error(
            f"Uncaught exception in thread {thread.name}",
            exc_info=(exc_type, exc_value, exc_tb)
        )
        # Also write to stdout for visibility in log window (stackprinter adds
        # source context + local variable values; falls back to std traceback).
        tb = utils.format_exception_stackprinter((exc_type, exc_value, exc_tb))
        orig_stdout.write(
            f"{AnsiColors.BRIGHT_REDBG}[{G.device_type}] Exception in thread {thread.name}{AnsiColors.WHITE}\n{tb}{AnsiColors.END}"
        )
    
    # Set threading exception hook (available in Python 3.8+)
    import threading
    if hasattr(threading, 'excepthook'):
        threading.excepthook = threading_excepthook

def main():
    """
    Main application entry point and initialization flow.

    This function orchestrates the complete startup sequence:
    - Sets up Qt application and basic configuration
    - Determines master/child instance status
    - Initializes device connections and validates firmware
    - Sets up logging, telemetry, and UI components
    - Starts background services and displays the main window
    - Handles the application event loop until exit
    """
    # ============================================================================
    # PHASE 1: Qt Application and Basic Setup
    # ============================================================================
    #QApplication.setAttribute(QtCore.Qt.ApplicationAttribute. AA_EnableHighDpiScaling, True) #enable highdpi scaling
    #QApplication.setAttribute(QtCore.Qt.ApplicationAttribute.AA_UseHighDpiPixmaps, True)  #use highdpi icons

    dev : FFBRhino = None

    # Before anything in startup logs: everything from here to
    # _init_logging is buffered rather than lost.
    utils.begin_early_logging()

    # Initialize Qt application with Fusion style for consistent cross-platform appearance
    app = QApplication(sys.argv)
    app.setStyle('fusion')  # Set Fusion style
    app.setFont(QFont('Segoe UI', 10))
    app.setWindowIcon(QIcon(':/image/vpforceicon.png'))
    # long plain tooltips wrap, wherever they are set (parented: lives with the app)
    app.installEventFilter(TooltipWrapFilter(app))

    # ============================================================================
    # PHASE 2: Command Line Arguments and Instance Management
    # ============================================================================
    # Parse command line arguments to determine device type, ports, and operation mode
    G.args = CmdLineArgs.parse()
    G.is_exe = getattr(sys, 'frozen', False)

    # The telemetry plot process: another instance's plot window, fed over a
    # socket, and nothing else of the startup below (no mutex, no device).
    if G.args.plot_window:
        from telemffb.plot.app import run as run_plot_process
        sys.exit(run_plot_process(app, G.args))

    # Refuse to run from unsafe locations (Desktop, drive roots, Downloads,
    # ...).  The auto-updater backs up and replaces TelemFFB's own entries
    # in the folder containing the executable, so the program needs a
    # folder of its own.
    if G.is_exe:
        unsafe_reason = utils.unsafe_install_location_reason(os.path.dirname(sys.executable))
        if unsafe_reason:
            QMessageBox.critical(
                None, "Unsafe Install Location",
                f"TelemFFB cannot run from this location: it is installed directly on {unsafe_reason}.\n\n"
                "TelemFFB must live in its own dedicated folder (for example C:\\TelemFFB, "
                "or a 'TelemFFB' folder on your Desktop). The auto-updater replaces the "
                "TelemFFB files in the folder that contains VPforce-TelemFFB.exe.\n\n"
                "Please move all TelemFFB files into their own folder and start it from there.")
            sys.exit(1)

    headless_mode = G.args.headless
    G.master_instance = not G.args.child

    # Ensure only one master instance can run at a time using named mutex
    if G.master_instance:
        if not G.allow_multi_instance:
            _check_master_instance_mutex()

    # ============================================================================
    # PHASE 3: System Configuration and Device Setup
    # ============================================================================
    # Set child instance flag and load system-wide settings
    G.child_instance = G.args.child
    G.system_settings = utils.SystemSettings()
    migrated = G.system_settings.migrate_instance_scoped_globals()
    if G.system_settings.migrate_il2_korea_enable():
        logging.info(f"IL-2 Korea enable switch set from the IL2 switch and the Korea path: "
                     f"{bool(G.system_settings.get('enableIL2K'))}")
    if migrated:
        logging.info(f"Migrated instance-scoped copies of global settings to "
                     f"global: {', '.join(migrated)}")

    # Configure application theme (light/dark/system) and apply custom styling
    _setup_theme_and_styling(app)

    # Determine device type and USB VID/PID based on args or system settings
    _setup_device_configuration()

    # Determine if this instance should be the master based on device type
    _determine_master_instance_status()

    # ============================================================================
    # PHASE 4: Version Info and Path Setup
    # ============================================================================
    sys.path.insert(0, '')
    # sys.path.append('/simconnect')

    # Get application version and initialize device serial tracking
    version = utils.get_version()
    dev_serial = None

    # Setup configuration file paths (dev vs production, userconfig locations)
    _setup_config_paths()

    # a first start on this generation carries the previous config forward;
    # the conversions below then run on the copy
    utils.copy_legacy_config_to_new(G.userconfig_path)

    # check if userconfig exists.  If not, create empty one
    utils.create_empty_userxml_file(G.userconfig_path)

    # Determine if running from executable or source for logging
    if G.is_exe:
        appmode = 'Executable'
    else:
        appmode = 'Source'

    _init_excepthooks()

    # ============================================================================
    # PHASE 5: Logging and Debug Setup
    # ============================================================================
    # Log startup banner with version and configuration info
    logging.info("**************************************")
    logging.info("**************************************")
    logging.info(f"*****    TelemFFB version {version}: starting up from {appmode}:  Args= {G.args.__dict__}")
    logging.info("**************************************")
    logging.info("**************************************")

    # Setup teleplot integration for real-time plotting if specified
    if G.args.teleplot:
        logging.info(f"Using {G.args.teleplot} for plotting")
        utils.teleplot.configure(G.args.teleplot)



    # ============================================================================
    # PHASE 6: UI and Logging Window Setup
    # ============================================================================
    # Apply final styling and create log window for debug output
    _apply_custom_stylesheet(app)

    # Initialize log window and redirect stdout/stderr for capture
    G.log_window = LogWindow()
    _init_logging(G.log_window.widget)
    G.log_window.pause_button.clicked.connect(sys.stdout.toggle_pause)

    # ============================================================================
    # PHASE 6.5: Exception Tracking Setup
    # ============================================================================
    # Initialize exception tracker for logging and user notification
    from telemffb.ExceptionTracker import ExceptionTracker
    G.exception_tracker = ExceptionTracker()
    
    # Add exception tracking handler to the logger
    exception_handler = G.exception_tracker.get_handler()
    logging.getLogger().addHandler(exception_handler)
    
    logging.info("Exception tracking initialized")

    # ============================================================================
    # PHASE 7: Convert Legacy userconfig to new format
    # ============================================================================
    _convert_user_config()

    # ============================================================================
    # PHASE 8: Settings and Configuration Management
    # ============================================================================
    # Initialize settings manager with error handling for corrupted configs
    _initialize_settings_manager()

    logging.info(f"TelemFFB (version {version}) Starting")

    # Set logging level based on system settings
    _setup_logging_level()

    # Effect levels: this instance's own levels are in place before the
    # device opens, so the first effect created is already scaled
    G.effect_levels = EffectLevelsController()

    # ============================================================================
    # PHASE 9: Device Connection and Firmware Validation
    # ============================================================================
    # Connect to Rhino FFB device and validate firmware version
    dev, dev_serial, dev_firmware_version = _initialize_device_connection()

    # Tell the dinput8 tap wrapper which device we are driving.  Published
    # here rather than earlier because it is keyed on the device's USB ids,
    # which are only known once the device is open (see _publish_beacons).
    _publish_beacons()


    # ============================================================================
    # PHASE 10: Core Component Initialization
    # ============================================================================
    # App-state model: created before anything that writes to it (the
    # telemetry manager and the main window both do, from their own
    # threads). Identity is fixed for the lifetime of this instance.
    G.app_state = AppState()
    G.app_state.set_own_device_type(G.device_type)
    G.app_state.set_master(G.master_instance)

    # Initialize telemetry manager for handling sim data
    G.telem_manager = TelemManager()
    # queued explicitly: the request comes from the telemetry thread and
    # the swap must run here on the main thread (PyQt gives the proxy for
    # a plain-callable queued connection the affinity of the connecting
    # thread - this one)
    G.telem_manager.deviceSwapRequested.connect(
        _on_device_swap_requested,
        QtCore.Qt.ConnectionType.QueuedConnection)
    G.telem_manager.start()

    # Initialize simulation listener manager for multiple sim support
    G.sim_listeners = SimListenerManager()

    # Create main application window
    G.main_window = MainWindow()

    # UI freezes leave no log signature; this dumps all stacks when the
    # event loop stalls, so the next one names its culprit
    G.main_thread_watchdog = _MainThreadWatchdog()

    # ============================================================================
    # PHASE 11: Inter-Process Communication Setup
    # ============================================================================
    # Setup IPC for master-child instance communication and connect all signals
    _setup_ipc_and_connections()

    # Generic controllers as button sources (master only)
    _start_button_devices()



    # Connect sim start/stop signals
    _sim_connected_events()

    # ============================================================================
    # PHASE 12: Child Instance Management (Master Only)
    # ============================================================================
    # Launch child instances if this is the master and auto-launch is enabled
    _launch_children()

    # ============================================================================
    # PHASE 12: Window Display and UI Presentation
    # ============================================================================
    # Show main window based on configuration (minimized, tray, normal)
    _handle_window_display(headless_mode)

    # The sim listeners start from the gate: version check resolved (or
    # skipped) and device ready, which phase 14's async init reports.
    G.main_window.updates.version_check_complete.connect(startup_gate.version_checked)

    # Check for version updates in background (non-release builds)
    _check_version_update()

    # Setup master-specific features (system tray, etc.)
    if G.master_instance:
        G.main_window.setup_master_instance()

    # Prompt for system settings if no devices are configured
    _check_system_settings_required()

    # DirectLink's setting and the tap files are not per instance, so the
    # check and both offers are master only
    if G.master_instance:
        try:
            _check_directinput_support()
        except Exception:
            logging.exception("DirectLink: startup check failed")
        try:
            from telemffb.ui.dialogs.TapRepairDialog import offer_wrapper_repairs
            offer_wrapper_repairs(G.main_window)
        except Exception:
            logging.exception("DirectInput tap: startup repair offer failed")
        try:
            from telemffb.ui.dialogs.TapUpdateDialog import offer_wrapper_updates
            offer_wrapper_updates(G.main_window)
        except Exception:
            logging.exception("DirectInput tap: startup update offer failed")

    # ============================================================================
    # PHASE 14: Background Initialization
    # ============================================================================
    # Arm the fallback now:
    startup_gate.arm_fallback()
    # Start background tasks that don't block UI appearance
    _setup_async_initialization(dev, dev_serial)

    # Zombie-state recovery: the configured board was absent at startup.
    # The phase-9 retry ticker (self-stopping) opens it automatically
    # when it appears; re-arm it here as a belt-and-braces no-op.
    if dev is None:
        device_retry_ticker.start()

    # ============================================================================
    # PHASE 15: Service Startup and Event Loop
    # ============================================================================
    # The sim listeners start from startup_gate (phase 12) once the loop runs.

    # Enter Qt application event loop - application runs until user exits.
    # The watchdog tells a native modal loop from a stall by whether the
    # main thread is sitting exactly here.
    G.main_thread_watchdog.event_loop_frame = sys._getframe()
    app.exec()

    # ============================================================================
    # PHASE 16: Cleanup and Shutdown
    # ============================================================================
    # Perform cleanup operations when application exits
    _cleanup_on_exit(dev_serial)

def _init_logging(log_widget : QPlainTextEdit):
    log_folder = os.path.join(os.environ['LOCALAPPDATA'], "VPForce-TelemFFB", 'log')

    # Capture original streams so logging StreamHandlers can write to the
    # real console. We still route stdout/stderr to the UI via OutLog, but
    # ensure the logging StreamHandler writes to the original streams to
    # avoid duplicate writes through OutLog -> original_out.
    orig_stdout = sys.stdout
    orig_stderr = sys.stderr

    sys.stdout = utils.OutLog(log_widget, orig_stdout)
    sys.stderr = utils.OutLog(log_widget, orig_stderr)

    if not os.path.exists(log_folder):
        os.makedirs(log_folder)

    date_str = datetime.now().strftime("%Y%m%d")

    logname = "".join(["TelemFFB", "_", G.device_type, "_", date_str, ".log"])
    log_file = os.path.join(log_folder, logname)

    # Create a logger instance
    logger = logging.getLogger()
    logger.setLevel(logging.DEBUG)

    logging.addLevelName(logging.DEBUG, f'{AnsiColors.GREEN}DEBUG{AnsiColors.END}')
    logging.addLevelName(logging.INFO, f'{AnsiColors.BLUE}INFO{AnsiColors.END}')
    logging.addLevelName(logging.ERROR, f'{AnsiColors.REDBG}{AnsiColors.WHITE}ERROR{AnsiColors.END}')
    logging.addLevelName(logging.WARNING, f'{AnsiColors.YELLOW}WARNING{AnsiColors.END}')

    # remove ansi escape strings
    class AnsiRemoverFormatter(logging.Formatter):
        def format(self, record):
            s = super().format(record)
            p = utils.parseAnsiText(s)
            return "".join([txt[0] for txt in p])


    class _ValueColorFilter(logging.Filter):
        """Logging filter that colorizes numeric and boolean literals in the log record's message.

        This filter wraps matched tokens in ANSI color codes. It is safe to add to a logger
        because it does not modify the record object except for the 'msg' and 'message' text.
        The regex is conservative to avoid matching inside words.
        """
        import re
        _re_float = re.compile(r"(?<![\w.-])(-?\d+\.\d+)(?![\w.])")
        _re_int = re.compile(r"(?<![\w.-])(-?\d+)(?![\w.])")
        _re_bool = re.compile(r"\b(True|False)\b")



        def filter(self, record: logging.LogRecord) -> bool:
            try:
                msg = str(record.getMessage())
            except Exception:
                # If formatting fails, leave record untouched
                return True
            # ANSI color codes used for simple terminal highlighting of values in log messages
            # These are intentionally lightweight and only applied when the terminal supports ANSI.
            _ANSI_RESET = "\x1b[0m"
            _ANSI_BLUE = "\x1b[34m"   # integers
            _ANSI_CYAN = "\x1b[36m"   # floats
            _ANSI_MAGENTA = "\x1b[35m" # booleans
            # First colorize floats, then ints (so we don't double-color the float's integer part)
            msg = self._re_float.sub(lambda m: f"{_ANSI_CYAN}{m.group(1)}{_ANSI_RESET}", msg)
            msg = self._re_int.sub(lambda m: f"{_ANSI_BLUE}{m.group(1)}{_ANSI_RESET}", msg)
            msg = self._re_bool.sub(lambda m: f"{_ANSI_MAGENTA}{m.group(1)}{_ANSI_RESET}", msg)

            # Expand custom bracket tags like [b]...[/b], [i], [u], [dim], and colors [red]...[/red]
            # into ANSI SGR sequences so terminals that support ANSI will render them.
            def _expand_bracket_tags(s: str) -> str:
                if not s:
                    return s

                open_map = {
                    'b': '\x1b[1m',      # bold
                    'i': '\x1b[3m',      # italic
                    'u': '\x1b[4m',      # underline
                    'dim': '\x1b[2m',    # faint/dim
                    'reset': '\x1b[0m',
                    'black': '\x1b[30m',
                    'red': '\x1b[31m',
                    'green': '\x1b[32m',
                    'yellow': '\x1b[33m',
                    'blue': '\x1b[34m',
                    'magenta': '\x1b[35m',
                    'cyan': '\x1b[36m',
                    'white': '\x1b[97m',
                    'gray': '\x1b[90m',
                }

                close_map = {
                    'b': '\x1b[22m',
                    'i': '\x1b[23m',
                    'u': '\x1b[24m',
                    'dim': '\x1b[22m',
                    'reset': '\x1b[0m',
                    'black': '\x1b[39m',
                    'red': '\x1b[39m',
                    'green': '\x1b[39m',
                    'yellow': '\x1b[39m',
                    'blue': '\x1b[39m',
                    'magenta': '\x1b[39m',
                    'cyan': '\x1b[39m',
                    'white': '\x1b[39m',
                    'gray': '\x1b[39m',
                }

                def repl(m: re.Match) -> str:
                    slash = m.group(1)
                    tag = (m.group(2) or '').lower()
                    if not tag:
                        return m.group(0)
                    if slash:
                        return close_map.get(tag) or m.group(0)
                    else:
                        return open_map.get(tag) or m.group(0)

                return re.sub(r"\[(/?)([a-zA-Z]+)\]", repl, s)

            try:
                msg = _expand_bracket_tags(msg)
            except Exception:
                # keep original message on any failure
                pass

            # assign colored message back to the record. Some logging handlers use record.message
            # or re-format using record.msg and record.args; update both when applicable.
            try:
                record.msg = msg
                # if a formatted 'message' attr exists, update it too
                if hasattr(record, 'message'):
                    record.message = msg
            except Exception:
                # never fail logging
                pass

            return True
        
    # Create a formatter for the log messages
    fmt_string = f'{utils.AnsiColors.DARK_GRAY}%(asctime)s.%(msecs)03d - {G.device_type}{utils.AnsiColors.END} - %(levelname)s - %(message)s'
    formatter = logging.Formatter(fmt_string, datefmt='%Y-%m-%d %H:%M:%S')
    formatter_file = AnsiRemoverFormatter(fmt_string, datefmt='%Y-%m-%d %H:%M:%S')

    # Create a StreamHandler to log messages to the real console (orig_stdout).
    # Important: use the original stdout so the handler doesn't write into OutLog
    # which would then forward back to original stdout and cause duplicate output.
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.DEBUG)
    console_handler.setFormatter(formatter)

    # Create a FileHandler to log messages to the log file
    file_handler = logging.FileHandler(log_file, mode='a', encoding='utf-8')
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter_file)

    # Wrap handlers with a DedupHandler so repeated identical messages are suppressed
    # Clear any pre-existing root handlers to avoid duplicate outputs
    logger.handlers.clear()
    from telemffb.utils import DedupHandler
    dedup = DedupHandler(handlers=[console_handler, file_handler])
    # Attach the dedup handler to the root logger. Individual handlers are still owned by DedupHandler.
    logger.addHandler(dedup)

    # handlers.clear() above dropped the early buffer along with anything
    # else on root; replay what it held into the handlers that will keep it.
    utils.replay_early_logging(dedup)

    # Create a list of keywords to filter
    log_filter_strings = [
        # "unrecognized Miscellaneous Unit in typefor(POSITION)",
        # "Unrecognized event AXIS_CYCLIC_LATERAL_SET",
        # "Unrecognized event AXIS_CYCLIC_LONGITUDINAL_SET",
        # "Unrecognized event ROTOR_AXIS_TAIL_ROTOR_SET",
        # "Unrecognized event AXIS_COLLECTIVE_SET",
    ]

    log_filter = LoggingFilter(log_filter_strings)

    console_handler.addFilter(log_filter)
    file_handler.addFilter(log_filter)

    #console_handler.addFilter(_ValueColorFilter())
    #file_handler.addFilter(_ValueColorFilter())

    logger.addFilter(_ValueColorFilter())

    # DedupHandler wraps the console and file handlers; no need to manipulate
    # logging.getLogger().handlers[0] directly anymore.

    if not G.child_instance:
        try:    # in case other instance tries doing at the same time
            utils.archive_logs(log_folder)
        except Exception: pass


if __name__ == "__main__":
    main()
