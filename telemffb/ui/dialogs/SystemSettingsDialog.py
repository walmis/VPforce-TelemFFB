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


import ipaddress
import json
import html
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Optional

from PyQt6 import QtCore, QtGui, QtWidgets
from PyQt6.QtCore import Qt, QSize
from PyQt6.QtGui import QIntValidator, QIcon, QPixmap, QStandardItem, QStandardItemModel
from PyQt6.QtWidgets import (QAbstractItemView, QButtonGroup, QDialog, QFileDialog, QGroupBox, QHBoxLayout, QLabel,
                             QLineEdit, QMessageBox, QPushButton, QSizePolicy, QStyleOption, QTabWidget,
                             QToolButton, QVBoxLayout, QWidget)

from telemffb import globals as G
from telemffb.tap import msfs_panel_install, xplane_install
from telemffb import utils
from telemffb.app_events import events as app_events
from telemffb.ui.generated.Ui_SystemDialog import Ui_SystemDialog
from telemffb.ui.dialogs.directlink_notice import with_download_link
from telemffb.ui.dialogs.restart_offer import ask_to_restart
from telemffb.ui.panels.ButtonDevicesPanel import ButtonDevicesPanel
from telemffb.ui.panels.TapStatusPanel import TapStatusPanel
from telemffb.tap.tap_install import SIMS_BY_KEY, describe_failures, matches_signature, sim_status
from telemffb.ui.panels.InstanceSettingsPanel import (
    STARTUP_FIELDS, SYSTEM_FIELDS, InstanceSettingsPanel,
)
from telemffb.utils import (
    UsbDeviceWatch, absent_device_entry,
    device_display_name, device_ident_key, device_ids_key, device_name_key, device_pid_key,
    directinput_selection_devices, format_usb_ids, recover_device_identity,
    schedule_on_main_thread, validate_vpconf_profile, HiDpiPixmap,
)
from telemffb.hw.ffb_rhino import DeviceInfo, FFBRhino
from telemffb.ui.widgets.custom_widgets import FFBDeviceListModel, LabeledToggle, svg_icon
from telemffb.ui.theme.tokens import (
    ATTENTION_AMBER_DARK, ATTENTION_AMBER_LIGHT,
)


@dataclass
class _MsfsInstallRow:
    """One MSFS install row's live widgets plus the detection result its
    status is computed against, keyed by override_key in
    SystemSettingsDialog._msfs_install_rows. Browse and Save both need to
    act on a specific row without walking the layout, and status recompute
    (editingFinished, Browse) needs the detected baseline to know whether
    the current text is actually an override."""
    path_edit: QLineEdit
    status_label: QLabel
    install_button: QPushButton
    detected_path: Optional[str]
    detected_installed_version: Optional[str]
    bundled_version: Optional[str]


def _as_bool(value):
    """A stored setting as a boolean.

    SystemSettings.get coerces the common spellings, but a value that
    reaches here any other way - a defaults dict, a raw QSettings read -
    can still be the string "false", and bool("false") is True: the
    obvious reading turns every saved-off switch on.
    """
    if isinstance(value, str):
        return value.strip().lower() not in ("", "false", "0")
    return bool(value)


def _device_path(device) -> str:
    """A selector entry's path as the settings store it."""
    path = getattr(device, 'path', None)
    if isinstance(path, (bytes, bytearray)):
        try:
            return path.decode()
        except Exception:
            return str(path)
    return str(path or '')


def _same_hardware(a, b):
    """Whether two selector entries are one physical device.

    Normally the path settles it.  The exception is a VPforce device listed
    twice when the ``vpforce_as_dinput`` debug flag is on - once natively
    over HID, once as a DirectInput device - under two different paths (a
    HID path and an instance GUID) and with no serial on the DirectInput
    side.  Assigning the native entry to one slot and the DirectInput entry
    to another would be the same stick in two roles, so the two are matched
    on their USB ids when exactly one of them is the DirectInput listing.

    Two physically identical VPforce devices are still told apart: both
    are listed over HID, with their own paths and serials.
    """
    if a is None or b is None:
        return False
    path_a, path_b = getattr(a, 'path', None), getattr(b, 'path', None)
    if path_a is not None and path_a == path_b and \
            getattr(a, 'serial_number', None) == getattr(b, 'serial_number', None):
        return True
    di_a = bool(path_a) and bytes(path_a).startswith(b"dinput:")
    di_b = bool(path_b) and bytes(path_b).startswith(b"dinput:")
    if di_a == di_b:
        return False
    return (getattr(a, 'vendor_id', None), getattr(a, 'product_id', None)) == \
           (getattr(b, 'vendor_id', None), getattr(b, 'product_id', None)) and \
        getattr(a, 'vendor_id', None) not in (None, 0)


#: What the removal question can come back with.  Cancelling is not the
#: same as declining: one keeps the switch where the user just put it, the
#: other puts the switch back.
CLEANUP_REMOVE = "remove"
CLEANUP_LEAVE = "leave"
CLEANUP_CANCELLED = "cancelled"

#: The Integrations toggle explains a separately sold product, so it has
#: more to say than a one-line hint.  Kept here rather than in the .ui:
#: Designer stores a tooltip as a single escaped line, which at this
#: length cannot be read or edited by hand in either the .ui or the
#: generated module.
#:
#: Rich text on purpose - Qt wraps markup and never wraps plain text, so
#: a tooltip this long would otherwise render as one line off the screen.
DINPUT_TOOLTIP = (
    # "DirectInput Force Feedback" is the qualifier, not padding: plenty of
    # force feedback hardware exposes its forces through a proprietary API
    # or not at all, and DirectLink cannot drive those.  Capitalized as
    # Microsoft's own DirectInput SDK documentation writes it.
    "<p><b>DirectLink:</b> Extends TelemFFB to support DirectInput "
    "Force Feedback enabled devices from any manufacturer.</p>"

    "<p>Such devices are listed in the device selectors marked "
    "<b>[DI]</b>, and can be assigned to any role - joystick, pedals, "
    "collective, or trim wheel.  The device then receives the full "
    "effect suite generated by TelemFFB.</p>"

    "<p><b>DirectLink</b> is a separate project and must be installed "
    "before this can be enabled.</p>"

    "<p>DirectInput device support for <b>DCS</b>, <b>IL-2</b> and <b>BMS</b> "
    "also requires the <b>DirectInput Tap</b>, set up on each simulator's page "
    "of the <b>Simulator Setup</b> tab.</p>"
)


class _LiveSettings:
    """Stored settings with the dialog's unsaved switches laid over the top.

    Thin on purpose: it answers ``get`` the way SystemSettings does and
    nothing else, so anything reading settings can be handed one without
    knowing a dialog is open.
    """

    def __init__(self, base, overrides):
        self._base, self._overrides = base, overrides

    def get(self, name, default=None, instance=None):
        if name in self._overrides:
            return self._overrides[name]
        return self._base.get(name, default, instance)


class _ImportedSettings:
    """A settings export file, readable the way SystemSettings is read.

    ``get`` resolves instance-scoped keys first and coerces stored
    booleans the same way, so the dialog's load paths work from a file
    exactly as they do from the registry.  Read-only: an import only
    populates the form, and Save is what writes.
    """

    def __init__(self, flat):
        self._flat = flat

    def get(self, name, default=None, instance=None):
        val = self._flat.get(f"{instance}/{name}") if instance else None
        if val is None:
            val = self._flat.get(name)
        if val is None:
            return default
        if val == "true":
            return 1
        if val == "false":
            return 0
        try:
            return int(val)
        except (TypeError, ValueError):
            return val


def _describe_setting_scope(elem):
    """A user-config entry's scope, phrased for a prompt.

    Presentation, so it lives with the prompt it serves rather than in
    the XML layer that produced the element.
    """
    if elem.tag == 'models':
        return elem.findtext('model') or 'unknown aircraft'
    if elem.tag == 'classSettings':
        return f"{elem.findtext('type') or 'unknown'} (class default)"
    return f"all {elem.findtext('sim') or 'sim'} aircraft (sim default)"


class SystemSettingsDialog(QDialog, Ui_SystemDialog):
    #: List DirectInput devices on a worker thread (see
    #: _list_dinput_devices).  Tests turn it off for a synchronous listing.
    DINPUT_LISTING_THREADED = True

    def __init__(self, parent=None,):
        super(SystemSettingsDialog, self).__init__(parent)
        # pending device path changes (only written on Save).  Created
        # before ANY wiring: state-derivation slots that read it fire as
        # early as load_settings' master-radio click.
        self._pending_devpaths = {}
        # The selectors are built from two listings, kept here as the
        # lists they were last built from (None before the first listing):
        # the VPforce devices, and the DirectInput devices.  The DirectInput
        # listing opens every force feedback device on the PC through its
        # driver and can block, so it is made on a worker thread and fills
        # the selectors when it arrives; the watch lists the VPforce devices
        # on a worker thread while the dialog is open.
        self._vpforce_listing = None
        self._dinput_listing = None
        self._vpforce_scan = None
        self._dinput_scan = None
        self._usb_watch = self.USB_WATCH()
        self._device_watch = QtCore.QTimer(self)
        self._device_watch.setInterval(self.DEVICE_WATCH_MS)
        self._device_watch.timeout.connect(self._watch_devices)
        # The install path each sim path field is known to hold a good
        # value for.  A typed path is only re-checked when it differs from
        # this, so a field the user merely tabbed through asks nothing, and
        # a refused one has somewhere to be put back to.
        self._accepted_paths = {}
        # Community-folder overrides for the MSFS panel installer, keyed by
        # "<version>|<edition>" (or "manual" when nothing was detected at
        # all) - see refresh_msfs_panel_installs().  Applied immediately on
        # Browse, like _accepted_paths, but only reaches settings on Save.
        self._msfs_community_overrides = {}
        # Live per-row widgets, keyed the same way, rebuilt on every
        # refresh_msfs_panel_installs() - see _MsfsInstallRow.
        self._msfs_install_rows = {}
        # X-Plane installs added by hand; detected ones are found afresh on
        # every refresh_xplane_installs(). Saved as xplaneInstalls, and the
        # detected ones removed from the list as xplaneHiddenInstalls.
        self._xplane_added = []
        self._xplane_hidden = []
        self._validating_path = False
        # while an import is populating the form, panels created on the fly
        # read the imported values instead of the store
        self._import_source = None
        self.setupUi(self)
        self.retranslateUi(self)
        self.setWindowTitle(f"System Settings ({G.device_type.capitalize()})")

        # The Devices / Launch Options area is built in code (dynamic device
        # rows do not fit a static .ui); the .ui keeps an empty host layout.
        # bind_to() re-creates every legacy widget name (cb_select_j,
        # rb_master_p, ...) as dialog attributes so the rest of this file -
        # and the test harness - work unchanged.
        from telemffb.ui.panels.DeviceCardsPanel import DeviceCardsPanel
        self.device_cards = DeviceCardsPanel(self)
        self.deviceCardsHostLayout.addWidget(self.device_cards)
        self.device_cards.bind_to(self)
        for card in self.device_cards.cards.values():
            card.primary_row.calibrate_requested.connect(
                lambda r=card.primary_row: self._calibrate_force_frame(r))
        joy_card = self.device_cards.joystick_card
        joy_card.add_requested.connect(self._on_add_joystick_alt)
        joy_card.activate_requested.connect(self._on_activate_joystick_row)
        joy_card.remove_requested.connect(self._on_remove_joystick_alt)
        joy_card.primary_row.icon_changed.connect(
            lambda kind: self._on_device_icon_changed(
                joy_card.primary_row, kind))
        # the visible switches sync through the hidden legacy checkboxes;
        # a changed auto-launch state re-derives the card states (collapse,
        # master-radio gating, window-mode enabling)
        for suffix in 'jpct':
            getattr(self, f'cb_al_enable_{suffix}').toggled.connect(
                self.toggle_device_launch_widgets)

        self.master_button_group = QButtonGroup()
        self.master_button_group.setObjectName(u"master_button_group")
        self.master_button_group.addButton(self.rb_master_j, id=1)
        self.master_button_group.addButton(self.rb_master_p, id=2)
        self.master_button_group.addButton(self.rb_master_c, id=3)
        self.master_button_group.addButton(self.rb_master_t, id=4)

        # depreciate this option
        self.focus_pauseIL2.setChecked(False)
        self.focus_pauseIL2.setVisible(False)

        self.portIL2_K.setToolTip('<qt>UDP port IL-2 Korea sends telemetry to; kept apart from the IL-2 Sturmovik port so TelemFFB can tell the two games apart</qt>')

        # Add tooltips
        self.validateDCS.setToolTip('<qt>If enabled, TelemFFB will automatically install the necessary export script and update the DCS export.lua file</qt>')
        # <qt>: Qt wraps only rich-text tooltips; a long plain one runs off as one line
        self.enableMsfsApiServer.setToolTip('<qt>If enabled, the master instance starts a local HTTP server while MSFS is the active sim, letting the VPforce Settings in-sim toolbar panel view and edit the current aircraft\'s settings</qt>')
        self.validateIL2.setToolTip('<qt>If enabled, TelemFFB will automatically set up the required configuration in IL2 to support telemetry export</qt>')
        # self.focus_pauseIL2.setToolTip('When enabled, TelemFFB will enter a pause state when focus is lost on the IL2 game window. (Enabled by default)\n\nNote: While disabling can aid in adjusting effects in real time, when the IL2 window loses focus, it also loses all inputs.\nThis may result in odd behavior and stuck effects while the window is out of focus.')
        tap_path_tip = ('Only needed if TelemFFB cannot find the install itself.  '
                        'Leave empty to detect it automatically; set it to the '
                        'folder holding the game executable when detection fails, '
                        'for instance after the install was moved by hand.')
        self.pathDCS.setToolTip(tap_path_tip)
        self.lab_pathDCS.setToolTip(tap_path_tip)
        self.pathDCS.setPlaceholderText('Detected automatically')
        self.pathBMS.setToolTip(tap_path_tip)
        self.lab_pathBMS.setToolTip(tap_path_tip)
        self.pathBMS.setPlaceholderText('Detected automatically')
        self.pathIL2.setToolTip('The root path where IL-2 Strumovik is installed')
        self.lab_pathIL2.setToolTip('The root path where IL-2 Strumovik is installed')
        self.pathIL2_K.setToolTip('The root path where IL-2 Korea is installed')
        self.lab_pathIL2_2.setToolTip('The root path where IL-2 Korea is installed')
        self.validateXPLANE.setToolTip('<qt>If enabled, TelemFFB will automatically install the required X-Plane plugin and keep it up to date when it changes</qt>')
        self.enableXplaneApiServer.setToolTip('<qt>If enabled, the master instance starts a local HTTP server while X-Plane is the active sim, letting the TelemFFB Panel plugin view and edit the current aircraft\'s settings</qt>')
        self.addXplaneInstall.setToolTip('<qt>Add an X-Plane install that is not listed: one X-Plane did not record, such as a copied or moved folder</qt>')
        self.cb_logPrune.setToolTip('Auto delete archived logs after time frame')
        from telemffb.hw.ffb_dinput import BRIDGE_DOWNLOAD_LOCATION
        # The address is plain text here on purpose: a tooltip closes the
        # moment the pointer moves, so a link in one can never be clicked.
        # The refusal dialog and the status line below carry the live link.
        self.cb_enable_dinput.setToolTip(
            DINPUT_TOOLTIP + f'<p>Get DirectLink at {BRIDGE_DOWNLOAD_LOCATION}</p>')
        # The status line names the same address; a QLabel opens links
        # only when told to.
        self.lab_dinput_status.setOpenExternalLinks(True)

        style = self.style()  # Grab the current style engine

        # DCS
        DCS_PIXMAP = HiDpiPixmap(':/image/icon_DCS.png')
        self.DCS_ICON_ENABLED, self.DCS_ICON_DISABLED = self.make_icons(DCS_PIXMAP, style)
        self.DCS_TAB = self.simTabWidget.indexOf(self.tab_DCS)
        self.simTabWidget.setTabText(self.DCS_TAB, "")
        self.simTabWidget.setTabIcon(self.DCS_TAB, self.DCS_ICON_DISABLED)

        # MSFS
        MSFS_PIXMAP = HiDpiPixmap(':/image/icon_MSFS.png')
        self.MSFS_ICON_ENABLED, self.MSFS_ICON_DISABLED = self.make_icons(MSFS_PIXMAP, style)
        self.MSFS_TAB = self.simTabWidget.indexOf(self.tab_MSFS)
        self.simTabWidget.setTabText(self.MSFS_TAB, "")
        self.simTabWidget.setTabIcon(self.MSFS_TAB, self.MSFS_ICON_DISABLED)

        # XPLANE
        XPLANE_PIXMAP = HiDpiPixmap(':/image/icon_XPLANE.png')
        self.XPLANE_ICON_ENABLED, self.XPLANE_ICON_DISABLED = self.make_icons(XPLANE_PIXMAP, style)
        self.XPLANE_TAB = self.simTabWidget.indexOf(self.tab_XPLANE)
        self.simTabWidget.setTabText(self.XPLANE_TAB, "")
        self.simTabWidget.setTabIcon(self.XPLANE_TAB, self.XPLANE_ICON_DISABLED)

        # IL2
        IL2_PIXMAP = HiDpiPixmap(':/image/icon_IL2.png') if G.useDarkMode else HiDpiPixmap(':/image/icon_IL2_lm.png')
        self.IL2_ICON_ENABLED, self.IL2_ICON_DISABLED = self.make_icons(IL2_PIXMAP, style)
        self.IL2_TAB = self.simTabWidget.indexOf(self.tab_IL2)
        self.simTabWidget.setTabText(self.IL2_TAB, "")
        self.simTabWidget.setTabIcon(self.IL2_TAB, self.IL2_ICON_DISABLED)

        # BMS
        BMS_PIXMAP = HiDpiPixmap(':/image/icon_BMS.png') if G.useDarkMode else HiDpiPixmap(':/image/icon_BMS_lm.png')
        self.BMS_ICON_ENABLED, self.BMS_ICON_DISABLED = self.make_icons(BMS_PIXMAP, style)
        self.BMS_TAB = self.simTabWidget.indexOf(self.tab_BMS)
        self.simTabWidget.setTabText(self.BMS_TAB, "")
        self.simTabWidget.setTabIcon(self.BMS_TAB, self.BMS_ICON_DISABLED)

        # Optional: set uniform icon size once
        self.simTabWidget.setIconSize(QSize(48, 48))


        tab_format = """
            QTabWidget::pane {
                border: 1px solid transparent;  /* Use theme color */
                padding: 0px;
                margin: 0px;
            }

            QTabBar::tab {
                background: palette(window);      /* Use default theme bg */
                border: 1px solid palette(midlight);
                border-radius: 10px;
                margin: 4px;
                padding: 4px;
                width: 48px;
                height: 48px;
            }

            QTabBar::tab:hover {
                border: 2px solid palette(midlight);
                border-radius: 10px;
            }

            QTabBar::tab:selected {
                border: 3px solid palette(highlight);
                background-color: palette(button);
                border-radius: 10px;
            }
        """
        self.simTabWidget.setStyleSheet(tab_format)

        main_tab_format = """
            QTabWidget::pane {
                border: 1px solid palette(mid);  /* Use theme color */
                padding: 0px;
                margin: 0px;
            }
        """
        self.tabWidget.setStyleSheet(main_tab_format)

        # open on the tab the user last saved from (stored by name, so
        # tab reshuffles never send anyone to the wrong page)
        last = str(G.system_settings.get('sysDialogTab', '') or '')
        self.tabWidget.setCurrentIndex(0)
        for i in range(self.tabWidget.count()):
            if self.tabWidget.widget(i).objectName() == last:
                self.tabWidget.setCurrentIndex(i)
                break
        self.simTabWidget.setCurrentIndex(0)
        

        # Connect signals to slots
        self.cb_logPrune.stateChanged.connect(self.toggle_log_prune_widgets)
        self.enableDCS.stateChanged.connect(self.toggle_dcs_widgets)
        self.enableIL2.stateChanged.connect(self.toggle_il2_widgets)
        self.enableIL2K.stateChanged.connect(self.toggle_il2_widgets)
        self.enableMSFS.stateChanged.connect(self.toggle_msfs_widgets)
        self.enableXPLANE.stateChanged.connect(self.toggle_xplane_widgets)
        self.enableBMS.stateChanged.connect(self.toggle_bms_widgets)
        self.addXplaneInstall.clicked.connect(self.add_xplane_install)
        self.browseIL2.clicked.connect(self.select_il2_directory)
        self.browseIL2_K.clicked.connect(self.select_il2_directory)
        self.browseDCS.clicked.connect(self.select_dcs_directory)
        self.browseBMS.clicked.connect(self.select_bms_directory)
        # a typed path is checked and takes effect as soon as the field is
        # left, so the panel below it answers for the path on screen and
        # not the last one saved
        self.pathDCS.editingFinished.connect(
            lambda: self._on_sim_path_edited('DCS'))
        self.pathBMS.editingFinished.connect(
            lambda: self._on_sim_path_edited('BMS'))
        self.buttonBox.accepted.connect(self.save_settings)
        self._build_settings_menu()
        self.master_button_group.buttonClicked.connect(lambda button: self.change_master_widgets(button))
        self.cb_al_enable.stateChanged.connect(self.toggle_al_widgets)
        self.buttonBox.rejected.connect(self.close)

        self.validateIL2.clicked.connect(self.toggle_il2_path)
        self.validateIL2_K.clicked.connect(self.toggle_il2_path)
        # the tap needs the same path, so opting into it is also a reason
        # to let the field be edited
        for _name in ('enableTap_IL2', 'enableTap_IL2_K'):
            _box = getattr(self, _name, None)
            if _box is not None:
                _box.stateChanged.connect(
                    lambda _state: self.refresh_il2_path_fields())

        self.il2_fwd_model = QStandardItemModel(0, 5, self)
        self.il2_fwd_model.setHorizontalHeaderLabels(["IP", "Port", "Telem", "Motion", "FFB"])
        self.il2_fwd_table.setModel(self.il2_fwd_model)
        self.il2_fwd_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.il2_fwd_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.il2_fwd_table.horizontalHeader().setStretchLastSection(True)
        self.pb_add_dest.clicked.connect(self.add_il2_fwd_dest)
        self.pb_delete_dest.clicked.connect(self.delete_il2_fwd_dest)
        self.il2_fwd_table.selectionModel().selectionChanged.connect(self.update_il2_fwd_delete_enabled)
        self.udp_ip.textChanged.connect(self.update_il2_fwd_add_enabled)
        self.udp_port.textChanged.connect(self.update_il2_fwd_add_enabled)
        self.cb_telem.stateChanged.connect(self.update_il2_fwd_add_enabled)
        self.cb_motion.stateChanged.connect(self.update_il2_fwd_add_enabled)
        self.cb_ffb.stateChanged.connect(self.update_il2_fwd_add_enabled)
        self.il2_fwd_enable.stateChanged.connect(self.toggle_il2_fwd_widgets)

        for button in self.buttonBox.buttons():
            button.setMinimumWidth(60)


        # Set initial state
        # self.toggle_log_prune_widgets()
        # self.toggle_dcs_widgets()
        # self.toggle_il2_widgets()
        # self.toggle_xplane_widgets()
        # self.toggle_msfs_widgets()
        # self.toggle_al_widgets()

        self.parent_window = parent
        # Load settings from the registry and update widget states
        self.current_al_dict = {}

        # only allow dark mode if debug menu visible
        # self.useDarkmode.setVisible(G.system_settings.get('debug', False))
        self.themeButtonGroup.setId(self.rb_LightTheme, 0)
        self.themeButtonGroup.setId(self.rb_DarkTheme, 1)
        self.themeButtonGroup.setId(self.rb_SystemTheme, 2)

        self._build_instance_panels()
        # its own tab after Devices; the panel applies its changes itself,
        # Save and Cancel do not involve it
        self.tab_ButtonDevices = QtWidgets.QWidget()
        self.tab_ButtonDevices.setObjectName("tab_ButtonDevices")
        button_devices_layout = QVBoxLayout(self.tab_ButtonDevices)
        self.button_devices_panel = ButtonDevicesPanel(parent=self.tab_ButtonDevices)
        button_devices_layout.addWidget(self.button_devices_panel)
        self.tabWidget.insertTab(self.tabWidget.indexOf(self.tab_Devices) + 1,
                                 self.tab_ButtonDevices, "Button Devices")

        self.load_settings()

        self.refresh_dinput_status()
        self.toggle_log_prune_widgets()
        self.toggle_dcs_widgets()
        self.toggle_il2_widgets()
        self.toggle_xplane_widgets()
        self.toggle_msfs_widgets()
        self.toggle_al_widgets()

        int_validator = QIntValidator()
        self.tb_logPrune.setValidator(int_validator)

        self.cb_min_enable_j.setObjectName('minimize_j')
        self.cb_min_enable_j.clicked.connect(self.toggle_launchmode_cbs)
        self.cb_min_enable_p.setObjectName('minimize_p')
        self.cb_min_enable_p.clicked.connect(self.toggle_launchmode_cbs)
        self.cb_min_enable_c.setObjectName('minimize_c')
        self.cb_min_enable_c.clicked.connect(self.toggle_launchmode_cbs)
        self.cb_min_enable_t.setObjectName('minimize_t')
        self.cb_min_enable_t.clicked.connect(self.toggle_launchmode_cbs)

        self.cb_headless_j.setObjectName('headless_j')
        self.cb_headless_j.clicked.connect(self.toggle_launchmode_cbs)
        self.cb_headless_p.setObjectName('headless_p')
        self.cb_headless_p.clicked.connect(self.toggle_launchmode_cbs)
        self.cb_headless_c.setObjectName('headless_c')
        self.cb_headless_c.clicked.connect(self.toggle_launchmode_cbs)
        self.cb_headless_t.setObjectName('headless_t')
        self.cb_headless_t.clicked.connect(self.toggle_launchmode_cbs)
        self.setWindowFlags(self.windowFlags() & ~QtCore.Qt.WindowType.WindowContextHelpButtonHint)


        self.cb_select_j._autolaunch_cb = self.cb_al_enable_j
        self.cb_select_p._autolaunch_cb = self.cb_al_enable_p
        self.cb_select_c._autolaunch_cb = self.cb_al_enable_c
        self.cb_select_t._autolaunch_cb = self.cb_al_enable_t

        self.cb_select_j._startmin_cb = self.cb_min_enable_j
        self.cb_select_p._startmin_cb = self.cb_min_enable_p
        self.cb_select_c._startmin_cb = self.cb_min_enable_c
        self.cb_select_t._startmin_cb = self.cb_min_enable_t

        self.cb_select_j._headless_cb = self.cb_headless_j
        self.cb_select_p._headless_cb = self.cb_headless_p
        self.cb_select_c._headless_cb = self.cb_headless_c
        self.cb_select_t._headless_cb = self.cb_headless_t





        if G.master_instance and G.launched_instances:
            self.labelLaunch.setText("Launch Options (Global):")
            # self.labelSim.setText("Sim Setup (Global):")
            # self.labelOther.setText("Other Settings (Per Instance):")

        # Enabling start with windows should force headless mode for children
        self.cb_startToTray.clicked.connect(self.toggle_headless)
        self.cb_startToTray.clicked.connect(self.toggle_start_mode)
        self.cb_masterStartMin.clicked.connect(self.toggle_start_mode)

        self.simTabWidget.tabBar().setExpanding(False)
        self.simTabWidget.tabBar().setUsesScrollButtons(False)
        self.simTabWidget.tabBar().setDocumentMode(True)

        self.select_enabled_sim()


        self._build_tap_panels()

        self.populateUSBSelectors()
        # Runs after the selectors are filled and the saved assignments
        # restored, so it sees what is actually assigned.
        self.toggle_device_launch_widgets()

        # Connected only now, not with the other signals earlier in __init__:
        # this handler repopulates the device selectors, which reach for the
        # companion widgets attached to them above.  The box is ticked while
        # restoring saved settings, so an earlier connection would fire the
        # handler before they exist.
        self.cb_enable_dinput.stateChanged.connect(self.toggle_dinput_support)

    @staticmethod
    def _enumerate_dinput_devices(enabled=None, settings=None):
        """Generic DirectInput FFB devices, prepared for the selector model.

        One definition, shared with startup: the listing is what a stored
        ``dinput:{GUID}`` slot is matched back to, so the two had better
        agree.  ``enabled`` overrides the stored setting so the dialog can
        re-list live as the box is ticked.  ``settings`` is a snapshot of
        the values the listing reads, for a call off the main thread.
        """
        return directinput_selection_devices(
            settings if settings is not None else G.system_settings, enabled)

    def _known_dinput_devices(self, enabled):
        """The DirectInput entries the selectors can show right now: the
        last listing, or nothing while DirectInput is disabled or before a
        listing has arrived."""
        return list(self._dinput_listing or []) if enabled else []

    def _list_dinput_devices(self):
        """Make a DirectInput listing: on the worker thread, whose result
        rebuilds the selectors through _dinput_listed; or inline (tests),
        which only updates the kept listing."""
        if self.DINPUT_LISTING_THREADED:
            self._start_dinput_listing(True)
        else:
            self._dinput_listing = list(self._enumerate_dinput_devices(True))

    def _start_dinput_listing(self, enabled):
        """List the DirectInput devices on a worker thread.  While a
        listing is in progress, no second one is started; its result
        rebuilds the selectors."""
        if self._dinput_scan is not None and self._dinput_scan.is_alive():
            return
        # the settings are read here, on the main thread; the worker gets
        # a copy of the values the listing needs
        snapshot = {
            'enableDirectInput': True,
            'vpforce_as_dinput': G.system_settings.get('vpforce_as_dinput', ''),
        }

        def listing():
            try:
                result = list(self._enumerate_dinput_devices(enabled, snapshot))
            except Exception as e:
                logging.error(f"DirectInput device listing failed: {e}")
                result = []
            schedule_on_main_thread(lambda: self._dinput_listed(result))

        self._dinput_scan = threading.Thread(
            target=listing, daemon=True, name='SystemSettings DirectInput listing')
        self._dinput_scan.start()

    def _dinput_listed(self, result):
        """A DirectInput listing arrived (main thread): rebuild the
        selectors when it differs from the one they were built from."""
        try:
            unchanged = (self._dinput_listing is not None and
                         self._paths_of(result) == self._paths_of(self._dinput_listing))
            self._dinput_listing = list(result)
            if unchanged:
                return
            dinput_on = self.cb_enable_dinput.isChecked()
            self._rebuild_selectors(self._vpforce_listing or [],
                                    self._known_dinput_devices(dinput_on), dinput_on)
            self.toggle_device_launch_widgets()
        except RuntimeError:
            # the dialog was deleted while the listing ran
            pass

    def _refresh_dinput_listing(self):
        """The watch's DirectInput re-listing; the result goes through
        _dinput_listed, which rebuilds only on a change."""
        if not self.cb_enable_dinput.isChecked():
            return
        if self.DINPUT_LISTING_THREADED:
            self._start_dinput_listing(True)
            return
        try:
            self._dinput_listed(list(self._enumerate_dinput_devices(True)))
        except Exception:
            logging.exception("Device watch: listing the DirectInput devices failed")

    #: How often an open dialog checks the USB devices present, so a
    #: device that is plugged in or unplugged shows as such without
    #: reopening it.
    DEVICE_WATCH_MS = 2000
    #: What tells the watch that the devices present have changed; the
    #: listings run only then.  The DirectInput listing opens every force
    #: feedback device this instance does not hold through its driver,
    #: and on some bases that resets the effects of the one it does hold.
    USB_WATCH = UsbDeviceWatch
    #: The watch lists the VPforce devices on a worker thread: a HID open
    #: that a hub stalls must never hold the main thread.  Tests list inline.
    DEVICE_WATCH_THREADED = True

    @staticmethod
    def _paths_of(devices):
        return frozenset(_device_path(device) for device in devices)

    def _watch_devices(self):
        """One watch tick: when the devices present have changed, list
        the VPforce devices (on a worker thread) and hand the result to
        _vpforce_listed, and re-list the DirectInput devices the same
        way.  An unchanged set lists nothing."""
        if not self.isVisible():
            self._device_watch.stop()
            return
        if not self.DEVICE_WATCH_THREADED:
            if self._usb_watch.changed():
                self._vpforce_listed(self._list_vpforce_devices())
                self._refresh_dinput_listing()
            return
        if self._vpforce_scan is not None and self._vpforce_scan.is_alive():
            return      # the previous listing has not come back yet

        def listing():
            if not self._usb_watch.changed():
                return
            result = self._list_vpforce_devices()
            schedule_on_main_thread(lambda: self._vpforce_listed(result))
            schedule_on_main_thread(self._refresh_dinput_listing)

        self._vpforce_scan = threading.Thread(
            target=listing, daemon=True, name='SystemSettings VPforce listing')
        self._vpforce_scan.start()

    @staticmethod
    def _list_vpforce_devices():
        """The VPforce listing, or None when it fails."""
        try:
            return list(FFBRhino.enumerate())
        except Exception:
            logging.exception("Device watch: listing the VPforce devices failed")
            return None

    def _vpforce_listed(self, devices):
        """A VPforce listing arrived (main thread): rebuild the selectors
        when it differs from the one they were built from."""
        if devices is None:
            return
        try:
            if not self.isVisible():
                return
            if self._paths_of(devices) != self._paths_of(self._vpforce_listing or []):
                dinput_on = self.cb_enable_dinput.isChecked()
                self._rebuild_selectors(devices, self._known_dinput_devices(dinput_on), dinput_on)
        except RuntimeError:
            # the dialog was deleted while the listing ran
            pass

    def hideEvent(self, event):
        self._device_watch.stop()
        super().hideEvent(event)

    def populateUSBSelectors(self):
        """List the devices and build the selectors: the VPforce devices
        now, the DirectInput devices from the last listing (the first one
        is started here and fills the selectors when it arrives)."""
        dinput_on = bool(G.system_settings.get('enableDirectInput', False))
        # the devices present now are what these listings describe: the
        # watch re-lists when that set changes
        self._usb_watch.prime()
        if dinput_on and self._dinput_listing is None:
            self._list_dinput_devices()
        self._rebuild_selectors(self._list_vpforce_devices() or [],
                                self._known_dinput_devices(dinput_on), dinput_on)

    def _relist_dinput_devices(self, enabled):
        """The DirectInput box was ticked or cleared: list the DirectInput
        devices afresh when enabled, and rebuild the selectors."""
        if enabled:
            self._list_dinput_devices()
        self._rebuild_selectors(self._vpforce_listing or [],
                                self._known_dinput_devices(enabled), enabled)

    def _rebuild_selectors(self, devices, dinput_devices, dinput_on):
        """Build the device selectors from a VPforce listing and a
        DirectInput listing, and restore the saved or pending selections.
        Main thread only; the listings are kept for the next rebuild."""
        devices = list(devices)
        dinput_devices = list(dinput_devices)
        self._vpforce_listing = devices

        combo_boxes = [self.cb_select_j, self.cb_select_p, self.cb_select_c, self.cb_select_t]
        # kept so the tap code can ask what is connected without knowing
        # which widget holds which role
        self._device_combos = combo_boxes

        # Generic DirectInput FFB devices can serve any FFB role:
        # third-party FFB pedals exist (Brunner and friends), and a
        # modified DirectInput stick makes a collective or a trim wheel.
        # The joystick keeps its native X/Y; other roles get an axis
        # mapping when the hardware's FFB axis is not the one the role
        # addresses.
        # a configured device that is not connected stays listed, from its
        # stored identity, so the slot survives a save and reads as absent
        # rather than cleared; a live listing of the same path replaces it
        extended_model = FFBDeviceListModel(
            devices + dinput_devices
            + self._absent_devices(devices + dinput_devices, dinput_on))
        for cb in combo_boxes:
            cb_model = extended_model
            # Swapping the model emits currentIndexChanged with nothing
            # selected yet.  On a repopulate (the DirectInput toggle) that
            # reaches the handler connected below, which reads it as "device
            # cleared" and wipes this role's launch options - so stay quiet
            # until the saved selection has been restored.
            cb.blockSignals(True)
            cb.setModel(cb_model)
            # Ensure the combobox shows the display role text but we can fetch the DeviceInfo from the model via UserRole
            cb.setModelColumn(0)
            # clear any existing items so the view updates cleanly
            # (when using setModel, clear isn't necessary but keep for safety)
            # store a reference so the model isn't garbage-collected
            cb._ffb_device_model = cb_model

        # Track previous index so we can revert on cancel
        for cb in combo_boxes:
            cb._prev_index = cb.currentIndex()

        # Whatever ends up selected below decides which launch options mean
        # anything; the sync at the end of this method applies that.
        # Try to select initial devices based on saved system settings devpath_{role}
        # mapping of combobox to device role name in settings
        dev_map = {
            self.cb_select_j: 'joystick',
            self.cb_select_p: 'pedals',
            self.cb_select_c: 'collective',
            self.cb_select_t: 'trimwheel',
        }

        for cb, short in dev_map.items():
            try:
                saved_key = f"devpath_{short}"
                # An unsaved pick outranks the saved one.  Re-listing
                # (the DirectInput toggle does it) used to restore from
                # the saved settings alone, so a device chosen a moment
                # ago vanished from the selector while still queued to be
                # written at Save - the selector said one thing and Save
                # did another.
                if saved_key in self._pending_devpaths:
                    saved_path = self._pending_devpaths[saved_key]
                else:
                    saved_path = G.system_settings.get(saved_key, '')
            except Exception:
                saved_path = ''

            if not saved_path:
                continue

            model = cb.model()
            found_index = -1
            # iterate through model rows to find a matching device.path
            row_count = model.rowCount()
            for row in range(row_count):
                item_index = model.index(row, 0)
                dev : DeviceInfo = model.data(item_index, Qt.ItemDataRole.UserRole)
                if dev is None:
                    continue
                # some DeviceInfo objects may expose different path attributes
                dev_path = dev.path
                if dev_path and saved_path and dev_path.decode() == str(saved_path):
                    found_index = row
                    break

            if found_index >= 0:
                # block signals to avoid triggering change handlers
                cb.blockSignals(True)
                cb.setCurrentIndex(found_index)
                cb._prev_index = found_index
                cb.blockSignals(False)


        # the joystick card's alternate rows share the joystick model and
        # restore from their own slots (devpath_joystick_2/_3)
        self._restore_joystick_alternates(extended_model)

        # Handler to enforce uniqueness across combo boxes
        def on_device_changed(index, changed_cb= None):
            # map combobox to role name for persistence
            cb_role_map = {
                self.cb_select_j: 'joystick',
                self.cb_select_p: 'pedals',
                self.cb_select_c: 'collective',
                self.cb_select_t: 'trimwheel',
            }
            # when model includes dummy at 0, index 0 means None
            if changed_cb is None:
                return

            # get selected device object
            model = changed_cb.model()
            dev = None
            if index >= 0:
                dev = model.data(model.index(index, 0), Qt.ItemDataRole.UserRole)

            # if no device selected, persist cleared selection and accept
            if dev is None:
                changed_cb._prev_index = index
                role = cb_role_map.get(changed_cb, None)
                if role:
                    # Clearing a slot is a device change like any other:
                    # a tap rule for what was there is stranded the same
                    # way, and used to be caught only at Save.
                    self._joystick_or_role_changed(changed_cb, role)
                # The user cleared this slot deliberately, so it will not
                # auto-launch.  Its window mode is a preference, not a
                # launch decision - it survives for whenever a device
                # returns.
                changed_cb._autolaunch_cb.setChecked(False)
                self.toggle_device_launch_widgets()
                return

            # check if any other combobox already has this device -
            # including the joystick card's alternate rows
            for other in combo_boxes + self.device_cards.alt_selectors():
                if other is changed_cb:
                    continue
                other_idx = other.currentIndex()
                if other_idx < 0:
                    continue
                other_dev = other.model().data(other.model().index(other_idx, 0), Qt.ItemDataRole.UserRole)
                if _same_hardware(other_dev, dev):
                    # conflict detected
                    msg = QMessageBox(self)
                    msg.setWindowTitle('Device Conflict')
                    msg.setText('The selected device is already assigned to another instance.')
                    msg.setInformativeText('Do you want to override the other assignment (clear it) or cancel this selection?')
                    override_btn = msg.addButton('Override', QMessageBox.ButtonRole.AcceptRole)
                    cancel_btn = msg.addButton('Cancel', QMessageBox.ButtonRole.RejectRole)
                    msg.setDefaultButton(cancel_btn)
                    msg.exec()

                    if msg.clickedButton() == override_btn:
                        # clear other combobox selection (set to index 0 = None)
                        other.setCurrentIndex(0)
                        # The new selection is then committed below exactly
                        # like an unopposed one.  Returning here would leave
                        # it on screen but unstaged: Save takes the pid keys
                        # from the screen and the devpaths from the staged
                        # writes, and the two would disagree.  A device can
                        # hold only one slot, so no second conflict exists.
                        break
                    else:
                        # revert selection on changed_cb
                        # block signals to avoid recursion
                        changed_cb.blockSignals(True)
                        changed_cb.setCurrentIndex(changed_cb._prev_index)
                        changed_cb.blockSignals(False)
                        return

            # no conflicts, commit
            changed_cb._prev_index = index

            # After successful change, persist the selection for this combobox's role
            # map combobox to role name
            cb_role_map = {
                self.cb_select_j: 'joystick',
                self.cb_select_p: 'pedals',
                self.cb_select_c: 'collective',
                self.cb_select_t: 'trimwheel',
            }

            role = cb_role_map.get(changed_cb, None)
            if role:
                self._joystick_or_role_changed(changed_cb, role)

            self.toggle_device_launch_widgets()

        for cb in combo_boxes:
            cb.blockSignals(False)

        # restores above ran with signals blocked; bring the ids
        # readouts in line with what is actually selected
        self.device_cards.refresh_ids_labels()

        # First-launch guidance for the non-VPforce user: their stick can
        # only appear through the DirectInput listing, and that switch
        # lives on the System page.  Shown only while the cards would
        # otherwise be a dead end - no VPforce hardware listed, nothing
        # configured, DirectInput off.
        nothing_stored = not any(self._stored_or_pending(f'devpath_{r}')
                                 for r in self.INSTANCE_ROLES)
        self.device_cards.dinput_hint.setVisible(
            not devices and nothing_stored and not dinput_on)

        # connect signals (once - this method also runs on repopulate)
        if not getattr(self, '_device_signals_connected', False):
            for cb in combo_boxes:
                # use lambda binding to capture cb in the handler
                cb.currentIndexChanged.connect(lambda idx, _cb=cb: on_device_changed(idx, changed_cb=_cb))
            self._device_signals_connected = True

        # the FFB-axis choosers track whatever the restore above landed on
        self._refresh_all_axis_choices()
        self._restore_display_names()

        # Additionally, ensure that when selection is cleared (index 0 / None) the setting is persisted.
        # The on_device_changed handler will call persist after committing the change, but if a selection
        # was reverted by conflict resolution it will also update the persisted value when appropriate.



    def _persist_combobox_selection(self, cb, role_name):
        """Stage a selector's device into the pending writes (devpath, and
        the display identity - ident and USB ids - remembered so rules and
        dialogs can name the device while it is unplugged)."""
        model = cb.model()
        sel_index = cb.currentIndex()
        dev = None
        if sel_index >= 0 and model is not None:
            dev = model.data(model.index(sel_index, 0),
                             Qt.ItemDataRole.UserRole)
        try:
            if dev is None:
                self._pending_devpaths[f'devpath_{role_name}'] = ''
                self._pending_devpaths[device_ident_key(role_name)] = ''
                self._pending_devpaths[device_ids_key(role_name)] = ''
                return
            dev_path = getattr(dev, 'path', None)
            if isinstance(dev_path, (bytes, bytearray)):
                try:
                    dev_path = dev_path.decode()
                except Exception:
                    dev_path = str(dev_path)
            self._pending_devpaths[f'devpath_{role_name}'] = dev_path
            self._pending_devpaths[device_ident_key(role_name)] = str(
                getattr(dev, 'ident', '') or '')
            # taken from the device, not parsed back out of its path: a
            # DirectInput device's path is a GUID and carries no ids
            self._pending_devpaths[device_ids_key(role_name)] = \
                format_usb_ids(getattr(dev, 'vendor_id', 0),
                               getattr(dev, 'product_id', 0))
        except Exception:
            logging.exception('Failed to persist devpath setting')

    #: Roles whose effects address one logical axis, remappable on a
    #: DirectInput device (the joystick stays native X/Y, always).
    AXIS_ROLES = {'pedals': 'p', 'collective': 'c', 'trimwheel': 't'}

    @staticmethod
    def _query_ffb_axes(guid):
        """Force-actuator axes for an UNOPENED device - a seam like
        _enumerate_dinput_devices: tests stub it, the real one loads
        DirectLink.  Safe while another process holds the device (object
        enumeration needs no acquisition)."""
        from telemffb.hw.ffb_dinput import DIBridge
        try:
            return DIBridge().query_ffb_axes(guid)
        except Exception:
            logging.debug('DirectLink axis query failed', exc_info=True)
            return []

    def _refresh_axis_choice(self, role):
        """Show the role's FFB-axis chooser when its selected device is
        DirectInput, filled with the axes the device reports; hide it
        otherwise.  The stored choice (or an unsaved pending one) is
        restored into it."""
        suffix = self.AXIS_ROLES.get(role)
        if suffix is None:
            return
        row = self.device_cards.cards[role].primary_row
        dev = getattr(self, f'cb_select_{suffix}').currentData()
        path = getattr(dev, 'path', b'') or b''
        if isinstance(path, (bytes, bytearray)):
            path = path.decode(errors='replace')
        if not str(path).startswith('dinput:'):
            row.show_axis_choice([])
            return
        from telemffb.hw.ffb_dinput import (ROLE_LOGICAL_AXIS, axis_setting_key,
                                            resolve_axis_map)
        names = self._query_ffb_axes(str(path)[len('dinput:'):])
        # the stored choice belongs to the device it was made FOR - the
        # one saved on disk.  A different selection starts from Auto: its
        # axes are its own.  Cycling back to the saved device restores the
        # stored choice.
        saved_path = str(G.system_settings.get(f'devpath_{role}', '')
                         or '')
        is_saved = str(path) == saved_path
        if is_saved:
            stored = str(self._stored_or_pending(axis_setting_key(role),
                                                 'auto') or 'auto')
        else:
            stored = 'auto'
        inversion = self._role_axis_inversion(
            role, dev, resolve_axis_map(role, stored, names), is_saved)
        inverted = inversion[0 if ROLE_LOGICAL_AXIS.get(role, 'X') == 'X' else 1]
        row.show_axis_choice(names, stored, inverted)

    def _role_axis_inversion(self, role, device, mapping, legacy_applies):
        """(invert_x, invert_y) of the logical axes for ``device`` in
        ``role``: its own value (pending from this session, else stored),
        else the fallbacks.  The role-wide flag of released versions
        counts only for the device saved in the role, the one it was set
        for."""
        from telemffb.hw.ffb_dinput import invert_setting_key, resolve_axis_inversion
        legacy = legacy_applies and bool(
            self._stored_or_pending(invert_setting_key(role), False))
        key = self._axis_inversion_key_for(device, role)
        stored = self._pending_or_stored(key, None) if key else None
        inversion, _ = resolve_axis_inversion(
            stored, getattr(device, 'vendor_id', 0), getattr(device, 'product_id', 0),
            role, mapping, legacy)
        return inversion

    @staticmethod
    def _request_axis_map_reapply_everywhere():
        """A saved axis/invert change reaches every running instance:
        this one directly, the children over IPC."""
        from telemffb.hw.ffb_rhino import HapticEffect
        request = getattr(HapticEffect.device,
                          'request_axis_map_reapply', None)
        if request:
            request()
        ipc = getattr(G, 'ipc_instance', None)
        if G.master_instance and ipc and G.launched_instances:
            ipc.send_broadcast_message('REAPPLY_AXIS_MAP')

    def _refresh_all_axis_choices(self):
        for role in self.AXIS_ROLES:
            try:
                self._refresh_axis_choice(role)
            except Exception:
                logging.exception(f'axis chooser refresh failed ({role})')
        try:
            self._refresh_force_frames()
        except Exception:
            logging.exception('force frame controls refresh failed')

    def _device_rows(self):
        """Every device row on the page: each card's primary row and the
        joystick card's alternates."""
        for card in self.device_cards.cards.values():
            yield card.primary_row
            yield from getattr(card, 'alt_rows', [])

    @staticmethod
    def _di_device_ids(device):
        """(vendor_id, product_id) of a row's selected DirectInput device,
        or None when it is not one (or has no USB ids)."""
        path = getattr(device, 'path', b'') or b''
        if isinstance(path, (bytes, bytearray)):
            path = path.decode(errors='replace')
        if not str(path).startswith('dinput:'):
            return None
        vid = getattr(device, 'vendor_id', 0)
        pid = getattr(device, 'product_id', None)
        if not vid or pid is None:
            return None
        return vid, pid

    @classmethod
    def _force_frame_key_for(cls, device):
        """The force-frame setting key of a row's selected device, or None
        when it is not a DirectInput device (or has no USB ids)."""
        ids = cls._di_device_ids(device)
        if ids is None:
            return None
        from telemffb.hw.ffb_dinput import force_frame_setting_key
        return force_frame_setting_key(*ids)

    @classmethod
    def _effect_limit_key_for(cls, device):
        """The effect-limit setting key of a row's selected device, or
        None when it is not a DirectInput device (or has no USB ids)."""
        ids = cls._di_device_ids(device)
        if ids is None:
            return None
        from telemffb.hw.ffb_dinput import effect_limit_setting_key
        return effect_limit_setting_key(*ids)

    @classmethod
    def _axis_inversion_key_for(cls, device, role='joystick'):
        """The axis-inversion setting key of a row's selected device in
        ``role``, or None when it is not a DirectInput device (or has no
        USB ids)."""
        ids = cls._di_device_ids(device)
        if ids is None:
            return None
        from telemffb.hw.ffb_dinput import axis_inversion_setting_key
        return axis_inversion_setting_key(role, *ids)

    def _pending_or_stored(self, key, default):
        return (self._pending_devpaths[key] if key in self._pending_devpaths
                else G.system_settings.get(key, default))

    def _refresh_force_frames(self):
        """Show each DirectInput device row's stored force frame, axis
        inversion and effect limit (or the pending ones from an earlier
        change this session); hide the controls on every other row."""
        from telemffb.hw.ffb_dinput import (resolve_axis_inversion, resolve_effect_limit,
                                            resolve_force_frame)
        for row in self._device_rows():
            device = row.selector.currentData()
            key = self._force_frame_key_for(device)
            if key is None:
                row.show_force_frame(None)
                row.show_axis_inversion(None)
                row.show_effect_limit(None)
                continue
            # None when nothing is stored (a known device then shows its
            # default); '' is an explicit standard or no limit
            limit, _ = resolve_effect_limit(
                self._pending_or_stored(self._effect_limit_key_for(device), None),
                getattr(device, 'vendor_id', 0), getattr(device, 'product_id', 0))
            row.show_effect_limit(limit or 0)
            frame, _ = resolve_force_frame(self._pending_or_stored(key, None),
                                           getattr(device, 'vendor_id', 0),
                                           getattr(device, 'product_id', 0))
            row.show_force_frame((frame.mirror_x, frame.mirror_y,
                                  frame.reflect, frame.rotate_deg))
            inversion, _ = resolve_axis_inversion(
                self._pending_or_stored(self._axis_inversion_key_for(device), None),
                getattr(device, 'vendor_id', 0), getattr(device, 'product_id', 0))
            row.show_axis_inversion(inversion)

    @staticmethod
    def _is_this_instances_device(device) -> bool:
        """Whether ``device`` is the DirectInput device this instance is
        connected to right now."""
        path = getattr(device, 'path', b'') or b''
        if isinstance(path, (bytes, bytearray)):
            path = path.decode(errors='replace')
        own = getattr(G, 'device_di_guid', None)
        return bool(own) and str(path) == 'dinput:' + str(own)

    @classmethod
    def _force_frame_calibration_blockers(cls, device):
        """Why ``device`` cannot be calibrated right now (empty: it can).
        The run drives the device this instance holds when the row holds
        it; any other DirectInput device is opened for the run under the
        row's role.  A connected simulator is not a blocker: the run takes
        telemetry offline for its duration."""
        from telemffb.hw.ffb_rhino import HapticEffect
        if cls._di_device_ids(device) is None:
            return ["the detection runs on DirectInput devices only"]
        if cls._is_this_instances_device(device) and not HapticEffect.device_alive():
            return ["no FFB device connected"]
        return []

    def _row_role(self, row) -> str:
        """The role ``row``'s device serves: its card's for a primary
        row, the joystick for an alternate."""
        for role, card in self.device_cards.cards.items():
            if row is card.primary_row:
                return role
        return 'joystick'

    def _open_for_calibration(self, device, role):
        """A device object of its own for a run on a device this instance
        does not hold, under ``role`` so its axis map is the role's:
        opened here, released by the caller.  None, with the reason
        shown, when it cannot be opened (held by another instance,
        unplugged) or reports no force feedback axes."""
        from telemffb.hw.ffb_dinput import DInputFFBDevice
        path = getattr(device, 'path', b'') or b''
        if isinstance(path, (bytes, bytearray)):
            path = path.decode(errors='replace')
        guid = str(path)[len('dinput:'):]
        try:
            opened = DInputFFBDevice(guid, role=role)
        except Exception as e:
            QMessageBox.warning(self, "Detect Force Directions",
                                f"Cannot open the device for the detection: {e}")
            return None
        if not opened.force_axes():
            opened.shutdown()
            QMessageBox.warning(self, "Detect Force Directions",
                                "Cannot run the detection: the device reports no "
                                "force feedback axes.")
            return None
        return opened

    @staticmethod
    def _calibration_axis(target, role):
        """The logical axis the run drives: a child role's own axis (its
        effects address one axis, however many the device has, and the
        user knows that axis's directions, not the device's), None for the
        joystick's two-axis run; a refusal string when the joystick's
        device lacks force feedback on X and Y."""
        from telemffb.hw.ffb_dinput import ROLE_LOGICAL_AXIS
        if role != 'joystick':
            return ROLE_LOGICAL_AXIS.get(role, 'X')
        if not {'X', 'Y'} <= set(target.force_axes()):
            return "the joystick needs force feedback on both X and Y"
        return None

    def _quiet_telemetry_for_detection(self):
        """Keep a simulator's forces out of the detection.  With telemetry
        streaming, ask, then pause it for the run (the same pause offline
        editing uses, without the editor); a loaded aircraft's effects are
        stopped and freed under the frame lock, and the aircraft recreates
        them when frames resume.  Returns the callable that resumes
        telemetry, or None when the user declined."""
        from telemffb.hw.ffb_rhino import HapticEffect
        manager = getattr(G, 'telem_manager', None)
        aircraft = getattr(manager, 'currentAircraft', None)
        streaming = aircraft is not None and not getattr(manager, 'pause_state', False)
        restore = None
        if streaming:
            answer = QMessageBox.question(
                self, "Detect Force Directions",
                "A simulator is connected.  Telemetry will be paused while the detection runs.\n\n"
                "Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes)
            if answer != QMessageBox.StandardButton.Yes:
                return None
            manager.set_paused(True)
            restore = lambda: manager.set_paused(False)
        if aircraft is not None:
            lock = manager.frame_hold() if hasattr(manager, 'frame_hold') else None
            held = bool(lock) and lock.acquire(timeout=1.0)
            try:
                try:
                    aircraft.on_timeout()
                except Exception:
                    logging.exception("aircraft on_timeout failed before the detection")
                HapticEffect.destroy_all()
            finally:
                if held:
                    lock.release()
        return restore or (lambda: None)

    def _run_force_frame_calibration(self, device, device_name, axis=None,
                                     role='joystick'):
        """Open the calibration dialog on ``device``; the derived frame
        and inversion, or None when it did not complete."""
        from telemffb.ui.dialogs.ForceFrameCalibrationDialog import (
            ForceFrameCalibrationDialog,
        )
        dialog = ForceFrameCalibrationDialog(device, parent=self,
                                             device_name=device_name,
                                             axis=axis, role=role)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            return dialog.result, dialog.inversion
        return None

    def _calibrate_force_frame(self, row):
        """Calibrate the force frame of the device in ``row`` and put the
        result in the row's controls; Save persists it as any edit.  A
        device this instance does not hold (an alternate joystick, a
        selection not yet saved) is opened for the run and released
        after it."""
        from telemffb.hw.ffb_rhino import HapticEffect
        device = row.selector.currentData()
        reasons = self._force_frame_calibration_blockers(device)
        if reasons:
            QMessageBox.warning(self, "Detect Force Directions",
                                "Cannot run the detection now: " + "; ".join(reasons) + ".")
            return
        restore = self._quiet_telemetry_for_detection()
        if restore is None:
            return
        from telemffb.calibration.force_frame_device import LiveCalibrationDevice
        # no device listing under the run: a selector rebuild would pull
        # the row out from under the result, and the DirectInput listing
        # is a device-level call for the drivers to answer mid-measurement
        self._device_watch.stop()
        role = self._row_role(row)
        opened = None
        outcome = None
        axis = None
        held = None
        try:
            if self._is_this_instances_device(device):
                target = HapticEffect.device
            else:
                opened = target = self._open_for_calibration(device, role)
            # the run reads the role's axis through the row's chooser as
            # shown, which the stored setting only matches after a save
            choice = row.axis_choice_value()
            if target is not None and choice is not None:
                target.set_axis_choice_override(choice)
                if opened is None:
                    held = target
            if target is not None:
                axis = self._calibration_axis(target, role)
                if isinstance(axis, str) and axis not in ('X', 'Y'):
                    QMessageBox.warning(self, "Detect Force Directions",
                                        "Cannot run the detection: " + axis + ".")
                else:
                    outcome = self._run_force_frame_calibration(
                        LiveCalibrationDevice(target), row.selector.currentText(),
                        axis, role)
        finally:
            if held is not None:
                try:
                    held.set_axis_choice_override(None)
                except Exception:
                    logging.exception("could not restore the stored axis choice "
                                      "after the detection")
            if opened is not None:
                opened.shutdown()
            if self.isVisible():
                self._device_watch.start()
            try:
                restore()
            except Exception:
                logging.exception("could not resume telemetry after the detection")
        if outcome is None:
            return
        frame, inversion = outcome
        row.show_force_frame((frame.mirror_x, frame.mirror_y, frame.reflect,
                              frame.rotate_deg))
        if axis is None:
            row.show_axis_inversion(inversion)
        else:
            row.set_role_invert(inversion[0 if axis == 'X' else 1])

    def _slot_rows(self):
        """Every device row with the role its slot stores under: each
        card's primary row, then the joystick card's rows in the order
        the save maps them onto joystick, joystick_2, joystick_3."""
        for role in self.INSTANCE_ROLES:
            card = self.device_cards.cards[role]
            if role != 'joystick':
                yield role, card.primary_row
                continue
            rows = card.rows_by_priority()
            for i, slot_role in enumerate(['joystick', self._alt_role(2), self._alt_role(3)]):
                yield slot_role, rows[i] if i < len(rows) else None

    def _restore_display_names(self):
        """Fill each row's display name from its slot (stored, or pending
        from earlier in this session)."""
        for role, row in self._slot_rows():
            if row is not None:
                row.set_display_name(self._stored_or_pending(device_name_key(role)))

    def _stage_display_names(self):
        """Queue each slot's display name for the save; an empty slot
        clears its name."""
        for role, row in self._slot_rows():
            self._pending_devpaths[device_name_key(role)] = \
                row.display_name() if row is not None else ''

    def _stage_axis_choices(self):
        """Queue each child role's FFB-axis choice and its Invert, the
        Invert under the selected device's key for the role; a hidden
        chooser (not a DirectInput device) leaves the stored values alone
        for the device that set them."""
        from telemffb.hw.ffb_dinput import (ROLE_LOGICAL_AXIS, axis_inversion_to_setting,
                                            axis_setting_key, invert_setting_key)
        for role in self.AXIS_ROLES:
            row = self.device_cards.cards[role].primary_row
            value = row.axis_choice_value()
            if value is not None:
                self._pending_devpaths[axis_setting_key(role)] = value
            inverted = row.axis_invert_value()
            if inverted is None:
                continue
            key = self._axis_inversion_key_for(row.selector.currentData(), role)
            if key is None:
                # no USB ids to key a device value by
                self._pending_devpaths[invert_setting_key(role)] = inverted
                continue
            primary = ROLE_LOGICAL_AXIS.get(role, 'X')
            self._pending_devpaths[key] = axis_inversion_to_setting(
                inverted and primary == 'X', inverted and primary == 'Y')
            # the device's own value replaces the role-wide flag, which
            # would otherwise follow the role onto the next device
            self._pending_devpaths[invert_setting_key(role)] = False

    def _stage_force_frames(self):
        """Queue each shown row's force frame under its device's key; a
        hidden row (not a DirectInput device) leaves the stored value
        alone for the device that set it."""
        from telemffb.hw.ffb_dinput import ForceFrame
        for row in self._device_rows():
            value = row.force_frame_value()
            if value is None:
                continue
            key = self._force_frame_key_for(row.selector.currentData())
            if key is None:
                continue
            self._pending_devpaths[key] = ForceFrame(*value).to_setting()

    def _stage_effect_limits(self):
        """Queue each shown row's effect limit under its device's key ('' for
        no limit); a hidden row (not a DirectInput device) leaves the
        stored value alone for the device that set it."""
        from telemffb.hw.ffb_dinput import effect_limit_to_setting
        for row in self._device_rows():
            value = row.effect_limit_value()
            if value is None:
                continue
            key = self._effect_limit_key_for(row.selector.currentData())
            if key is None:
                continue
            self._pending_devpaths[key] = effect_limit_to_setting(value or None)

    def _stage_axis_inversions(self):
        """Queue each shown row's axis inversion under its device's key; a
        row without the boxes leaves the stored value alone."""
        from telemffb.hw.ffb_dinput import axis_inversion_to_setting
        for row in self._device_rows():
            value = row.axis_inversion_value()
            if value is None:
                continue
            key = self._axis_inversion_key_for(row.selector.currentData())
            if key is None:
                continue
            self._pending_devpaths[key] = axis_inversion_to_setting(*value)

    def _slot_changed(self, cb, role):
        """A slot now holds something else - or nothing.  Record it, and
        let the tap say what that means while the change is still in front
        of the user."""
        # the state the dialog opened in, captured before the first
        # change - the only place the outgoing device's ids exist
        if self._tap_baseline is None:
            self._tap_baseline = self.tap_settings_view()
        self._persist_combobox_selection(cb, role)
        self._refresh_axis_choice(role)
        try:
            self._refresh_force_frames()
        except Exception:
            logging.exception('force frame controls refresh failed')
        # the tap panels describe the devices as much as the folders,
        # so a new selection changes what they should be saying
        self.refresh_tap_panels()
        self._raise_tap_reconcile(self._tap_baseline,
                                  self.tap_settings_view())
        # a different question: not "this rule is stale" but "this
        # device cannot be driven at all without one"
        self._raise_tap_gaps()

    # ------------------------------------------------------------------
    # Joystick alternate devices.  The FIRST card row is always the active
    # device (devpath_joystick - everything downstream keys on it);
    # alternates store under devpath_joystick_2/_3 and become active by
    # SWAPPING their selection into row one.  A save with a swapped device
    # is then an ordinary device change: the live switch, tap reconcile
    # and status-panel refresh all follow from the existing machinery.
    # ------------------------------------------------------------------

    @staticmethod
    def _alt_role(slot: int) -> str:
        """The pseudo-role alternate slot N stores under (devpath_joystick_2
        and friends - the same key helpers apply)."""
        return f'joystick_{slot}'

    @staticmethod
    def _devicon_key(slot: int) -> str:
        return 'devicon_joystick' if slot == 1 else f'devicon_joystick_{slot}'

    def _stored_or_pending(self, key, default=''):
        if key in self._pending_devpaths:
            return self._pending_devpaths[key]
        return G.system_settings.get(key, default) or default

    def _absent_devices(self, listed, dinput_on):
        """Selector entries for the configured devices that are not in
        ``listed``, one per stored path, across the four roles and the
        joystick alternates.  A DirectInput device while DirectInput is
        disabled is unlisted by that switch, not absent, and gets none."""
        present = set()
        for device in listed:
            path = getattr(device, 'path', b'')
            present.add(path.decode(errors='replace') if isinstance(path, (bytes, bytearray)) else str(path))
        absent = []
        for role in list(self.INSTANCE_ROLES) + [self._alt_role(2), self._alt_role(3)]:
            entry = absent_device_entry(self._stored_or_pending, role)
            if entry is None:
                continue
            path = entry.path.decode(errors='replace')
            if path in present:
                continue
            if not dinput_on and entry.path.startswith(b"dinput:"):
                continue
            present.add(path)
            absent.append(entry)
        return absent

    def _select_devpath(self, cb, saved_path):
        """Point a selector at the item whose device path matches, quietly."""
        if not saved_path:
            return
        model = cb.model()
        for row in range(model.rowCount()):
            dev = model.data(model.index(row, 0), Qt.ItemDataRole.UserRole)
            path = getattr(dev, 'path', None)
            if path and path.decode() == str(saved_path):
                cb.blockSignals(True)
                cb.setCurrentIndex(row)
                cb._prev_index = row
                cb.blockSignals(False)
                return

    def _restore_joystick_alternates(self, joystick_model):
        """Build and fill the joystick card's alternate rows from the saved
        (or pending) state.  Runs from populateUSBSelectors, including on a
        repopulate - rows already on screen keep their place."""
        card = self.device_cards.joystick_card
        stored = 0
        for slot in (2, 3):
            if self._stored_or_pending(f'devpath_{self._alt_role(slot)}'):
                stored = slot - 1
        while len(card.alt_rows) < stored:
            self._create_joystick_alt_row()
        for i, row in enumerate(card.alt_rows):
            slot = i + 2
            cb = row.selector
            cb.blockSignals(True)
            cb.setModel(joystick_model)
            cb.setModelColumn(0)
            cb._ffb_device_model = joystick_model
            cb._prev_index = 0
            cb.blockSignals(False)
            self._select_devpath(
                cb, self._stored_or_pending(f'devpath_{self._alt_role(slot)}'))
            row._refresh_ids()
            row.set_device_icon(
                self._stored_or_pending(self._devicon_key(slot), 'stick')
                or 'stick')
        self.device_cards.joystick_card.primary_row.set_device_icon(
            self._stored_or_pending(self._devicon_key(1), 'stick') or 'stick')
        # rows are laid out in storage order from the pending writes, so
        # row one holds the active device and the marker belongs there
        card.set_active_slot(1)

    def _create_joystick_alt_row(self):
        """One new alternate row, wired: selection changes stage into the
        pending writes, conflicts are refused, icons persist per device."""
        card = self.device_cards.joystick_card
        row = card.add_alt_row()
        row.selector.currentIndexChanged.connect(
            lambda _i, r=row: self._on_alt_device_changed(r))
        row.icon_changed.connect(
            lambda kind, r=row: self._on_device_icon_changed(r, kind))
        row.calibrate_requested.connect(
            lambda r=row: self._calibrate_force_frame(r))
        return row

    def _on_add_joystick_alt(self):
        row = self._create_joystick_alt_row()
        cb = row.selector
        model = getattr(self.cb_select_j, '_ffb_device_model', None)
        if model is not None:
            cb.blockSignals(True)
            cb.setModel(model)
            cb.setModelColumn(0)
            cb._ffb_device_model = model
            cb.setCurrentIndex(0)
            cb._prev_index = 0
            cb.blockSignals(False)

    def _alt_slot_of(self, row) -> int:
        return 2 + self.device_cards.joystick_card.alt_rows.index(row)

    def _on_alt_device_changed(self, row):
        cb = row.selector
        index = cb.currentIndex()
        dev = None
        if index >= 0:
            dev = cb.model().data(cb.model().index(index, 0),
                                  Qt.ItemDataRole.UserRole)
        if dev is not None:
            # one device, one slot - the same rule the role selectors keep
            others = [c for c in self._device_combos
                      if c is not cb] + [
                      c for c in self.device_cards.alt_selectors()
                      if c is not cb]
            for other in others:
                oidx = other.currentIndex()
                odev = other.model().data(
                    other.model().index(oidx, 0),
                    Qt.ItemDataRole.UserRole) if oidx >= 0 else None
                if odev is not None and _same_hardware(odev, dev):
                    QMessageBox.information(
                        self, 'Device Conflict',
                        'That device is already assigned to another slot.')
                    cb.blockSignals(True)
                    cb.setCurrentIndex(getattr(cb, '_prev_index', 0))
                    cb.blockSignals(False)
                    return
        cb._prev_index = index
        row._refresh_ids()
        if self.device_cards.joystick_card.active_row() is row:
            self._slot_changed(cb, 'joystick')
        self._persist_joystick_rows()

    def _joystick_or_role_changed(self, cb, role):
        """Route a role selector's change.  For the joystick, whether this
        is 'the active device changed' depends on where the marker sits;
        the whole card re-stages either way."""
        if role != 'joystick':
            self._slot_changed(cb, role)
            return
        card = self.device_cards.joystick_card
        if card.active_row() is card.primary_row:
            self._slot_changed(cb, 'joystick')
        self._persist_joystick_rows()

    def _on_device_icon_changed(self, row, kind):
        self._persist_joystick_rows()

    def _on_activate_joystick_row(self, slot: int):
        """The marker moved: the marked row's device becomes the active one
        (devpath_joystick) at Save.  Rows stay put; only the mapping onto
        storage slots changes - and downstream, this is an ordinary device
        change, so the tap notices and the live switch follow from it."""
        card = self.device_cards.joystick_card
        if slot == card.active_slot:
            return
        card.set_active_slot(slot)
        self._slot_changed(card.active_row().selector, 'joystick')
        self._persist_joystick_rows()
        self.toggle_device_launch_widgets()

    def _on_remove_joystick_alt(self, slot: int):
        card = self.device_cards.joystick_card
        was_active = (slot == card.active_slot)
        card.remove_alt_row(slot)     # resets the marker to row one if needed
        if was_active:
            # the active device went away with its row: row one takes over
            self._slot_changed(card.active_row().selector, 'joystick')
            self.toggle_device_launch_widgets()
        self._persist_joystick_rows()

    def _persist_joystick_rows(self):
        """Stage the whole joystick card: the marked row's device under
        'joystick' (the active device - what startup reads), the remaining
        rows in visual order under the _2/_3 slots, empties cleared.  Every
        card mutation funnels through here so the mapping can never drift.
        """
        card = self.device_cards.joystick_card
        rows = card.rows_by_priority()
        roles = ['joystick', self._alt_role(2), self._alt_role(3)]
        for i, role in enumerate(roles):
            key = self._devicon_key(1) if role == 'joystick' \
                else self._devicon_key(int(role.rsplit('_', 1)[1]))
            if i < len(rows):
                self._persist_combobox_selection(rows[i].selector, role)
                self._pending_devpaths[key] = rows[i].device_icon()
            else:
                self._pending_devpaths[f'devpath_{role}'] = ''
                self._pending_devpaths[device_ident_key(role)] = ''
                self._pending_devpaths[device_ids_key(role)] = ''
                self._pending_devpaths[key] = ''

    def select_enabled_sim(self):
        for sim in ('DCS', 'MSFS', 'XPLANE', 'IL2', 'BMS'):
            cb = getattr(self, f'enable{sim}')
            if cb.isChecked() or (sim == 'IL2' and self.enableIL2K.isChecked()):
                # Find first enabled sim in the list and make that the default selected tab
                tab_index = getattr(self, f'{sim}_TAB')
                self.simTabWidget.setCurrentIndex(tab_index)
                return

    def make_icons(self, pixmap, style):
        icon_enabled = QIcon()
        icon_enabled.addPixmap(pixmap, QIcon.Mode.Normal, QIcon.State.On)

        icon_disabled = QIcon()
        disabled_pixmap = style.generatedIconPixmap(QIcon.Mode.Disabled, pixmap, QStyleOption())
        icon_disabled.addPixmap(disabled_pixmap, QIcon.Mode.Normal, QIcon.State.On)

        return icon_enabled, icon_disabled

    def closeEvent(self, event):
        # Closing is cancelling: whatever the tap panels wrote goes back.
        # A wrapper installed and then backed out of would otherwise stay
        # active in a game folder, with the opt-in never saved and nothing
        # in TelemFFB saying a tap was live.
        self._discard_tap_writes()
        self.hide()
        self.deleteLater()
        event.ignore()

    def reject(self):
        # Escape and the close button both have to mean Cancel.  QDialog's
        # own reject would just hide the window, skipping closeEvent.
        self.close()

    def accept(self):
        # each open builds a new dialog, so a closed one is never shown again
        self.hide()
        self.deleteLater()

    def _discard_tap_writes(self):
        failed = []
        for panel in self.tap_panels.values():
            failed += panel.undo_all()
        if failed:
            QMessageBox.warning(
                self, "DirectInput Tap Configuration",
                "Cancelled, but these could not be put back as they were - "
                "if a game is running, close it and check them:\n\n" +
                "\n".join(f"    {path}" for path in failed))

    def _build_settings_menu(self):
        """The File menu at the top of the dialog: import, export, reset.

        None of the three writes anything - each only populates (or, for
        export, reads) the form and store, and Save remains the single
        committing action.
        """
        self.settings_menu_bar = QtWidgets.QMenuBar(self)
        self.file_menu = self.settings_menu_bar.addMenu("&File")
        self.action_import = self.file_menu.addAction(
            "Import Settings...", self.import_settings)
        self.action_export = self.file_menu.addAction(
            "Export Settings...", self.export_settings)
        self.file_menu.addSeparator()
        self.action_reset = self.file_menu.addAction(
            "Reset to Defaults", self.reset_settings)
        self.layout().setMenuBar(self.settings_menu_bar)

    def export_settings(self):
        """Write every stored setting to a JSON file the user picks.

        The whole configuration - master and children alike - lives in
        this one store, so the file is a complete system-settings backup.
        Binary UI state (window geometry and the like) is not portable
        and is left out.
        """
        default_name = f"TelemFFB-settings-{time.strftime('%Y%m%d')}.json"
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Settings", default_name,
            "TelemFFB settings (*.json)")
        if not path:
            return
        settings = {}
        for key in G.system_settings.allKeys():
            value = G.system_settings.value(key)
            if isinstance(value, (str, int, float, bool)) or value is None:
                settings[key] = value
        try:
            version = utils.get_version()
        except Exception:
            version = ''
        payload = {
            "application": "TelemFFB",
            "version": version,
            "exported": time.strftime("%Y-%m-%d %H:%M:%S"),
            "settings": settings,
        }
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, sort_keys=True)
        except OSError as e:
            QMessageBox.warning(self, "Export Settings",
                                f"Could not write the file:\n{e}")
            return
        QMessageBox.information(
            self, "Export Settings",
            f"{len(settings)} settings exported to:\n{path}")

    def import_settings(self):
        """Load a settings export into the form, committing nothing.

        The imported state flows through every guard Save already has -
        validation, the live device switch, restart notices, the tap
        reconcile - because it lands in the widgets exactly as if the
        user had clicked it all in.  Cancel discards it.

        Device identity keys are staged as pending writes so hardware
        that is not currently plugged in survives the round trip: the
        stored-but-unplugged machinery (retry ticker, panel labels)
        already handles the rest.
        """
        path, _ = QFileDialog.getOpenFileName(
            self, "Import Settings", "", "TelemFFB settings (*.json)")
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            flat = data.get("settings", data) if isinstance(data, dict) \
                else None
            if not isinstance(flat, dict) or not flat:
                raise ValueError("no settings found in the file")
        except (OSError, ValueError) as e:
            QMessageBox.warning(self, "Import Settings",
                                f"Could not read the file:\n{e}")
            return

        source = _ImportedSettings(flat)
        # identity keys go through the pending-write path Save already
        # has; a devpath the file leaves out clears that slot rather than
        # keeping the old selection behind the imported ones
        for key, value in flat.items():
            if key.startswith(("devpath_", "devicon_", "devids_",
                               "devident_", "devname_", "pid")):
                self._pending_devpaths[key] = value
        for role in list(self.INSTANCE_ROLES) + ['joystick_2', 'joystick_3']:
            self._pending_devpaths[f"devpath_{role}"] = \
                flat.get(f"devpath_{role}", "") or ""

        self._import_source = source
        try:
            # selectors restart from nothing so an unplugged device in the
            # file shows as not connected rather than as the previous
            # selection
            selectors = list(self._device_combos) + [
                row.selector
                for row in self.device_cards.joystick_card.alt_rows]
            for cb in selectors:
                cb.blockSignals(True)
                cb.setCurrentIndex(0)
                cb._prev_index = 0
                cb.blockSignals(False)
            self.populateUSBSelectors()
            self.load_settings(source=source)
        finally:
            self._import_source = None

        QMessageBox.information(
            self, "Import Settings",
            f"Settings loaded from:\n{path}\n\n"
            "Nothing is applied yet - review the tabs and click Save, "
            "or Cancel to discard the import.")

    def reset_settings(self):
        # Load default settings and update widgets
        # default_settings = utils.get_default_sys_settings()
        self.load_settings(default=True)

    def toggle_headless(self, state):
        # force headless mode for children
        if state:
            self.cb_headless_j.setChecked(True)
            self.cb_headless_p.setChecked(True)
            self.cb_headless_c.setChecked(True)
            self.cb_headless_t.setChecked(True)
            self.cb_min_enable_j.setChecked(False)
            self.cb_min_enable_p.setChecked(False)
            self.cb_min_enable_c.setChecked(False)
            self.cb_min_enable_t.setChecked(False)

    def toggle_start_mode(self, state):
        """
        Toggle between 'start to tray' and 'start minimized
        """
        sender = self.sender()
        if not state: return  # only concerned with state changed to enable
        if sender == self.cb_startToTray:
            self.cb_masterStartMin.setChecked(False)
        elif sender == self.cb_masterStartMin:
            self.cb_startToTray.setChecked(False)


    def change_master_widgets(self, button):
        """The master instance launches itself, so its launch options hide
        (toggle_device_launch_widgets works that out from the state).

        The checkboxes deliberately keep their values: launch ignores the
        master role's flags anyway (check_launch_instance skips it), and
        clearing them meant an exploratory master change and back silently
        wiped a role's startup configuration.
        """
        self.toggle_device_launch_widgets()

    #: Device roles by the id their master-instance radio carries.
    MASTER_ROLE_IDS = {1: 'joystick', 2: 'pedals', 3: 'collective',
                       4: 'trimwheel'}

    #: Per device: the master radio, then auto-launch, start minimized
    #: and start headless.
    ROLE_LAUNCH_WIDGETS = {
        'joystick': ('rb_master_j', 'cb_al_enable_j', 'cb_min_enable_j', 'cb_headless_j'),
        'pedals': ('rb_master_p', 'cb_al_enable_p', 'cb_min_enable_p', 'cb_headless_p'),
        'collective': ('rb_master_c', 'cb_al_enable_c', 'cb_min_enable_c', 'cb_headless_c'),
        'trimwheel': ('rb_master_t', 'cb_al_enable_t', 'cb_min_enable_t', 'cb_headless_t'),
    }

    def toggle_device_launch_widgets(self):
        """Work out each card's launch state from the current facts.

        The master's card hides its launch controls (it launches itself);
        a card whose auto-launch switch is off collapses to its header
        with the configuration kept underneath; a role with no device can
        neither launch nor be the master.  All derived from state rather
        than events, so no signal ordering can leave it stale.

        The collapse only applies while auto-launch is globally enabled:
        with it off the switches are inert, and collapsing would strand a
        role's device configuration out of reach.
        """
        self._refresh_instance_tabs()
        self._update_vpconf_gates()
        al_enabled = self.cb_al_enable.isChecked()
        master_role = self.MASTER_ROLE_IDS.get(self.master_button_group.checkedId())
        for role, (radio, al_box, *_rest) in self.ROLE_LAUNCH_WIDGETS.items():
            card = self.device_cards.cards[role]
            assigned = self.selected_device(role) is not None
            is_master = role == master_role
            launches = getattr(self, al_box).isChecked()
            card.set_launch_controls_visible(not is_master)
            # the switch works with no device picked: it is the door into
            # configuring an empty role (the card expands when switched
            # on).  Saving with it on and no device is refused by
            # validate_settings, so nothing half-configured escapes.
            card.launch_toggle.setEnabled(al_enabled)
            card.window_mode.setEnabled(al_enabled and launches)
            # the auto-launch switch gates the master radio only while the
            # global switch is on; master selection itself is independent
            # of auto-launch
            getattr(self, radio).setEnabled(
                assigned and (is_master or not al_enabled or launches))
            card.set_collapsed(
                (not is_master) and al_enabled and not launches)
        # cards expanding (or rows appearing) can push the content past
        # the window; grow to fit rather than letting the layout crush
        # the tallest card
        if self.isVisible():
            self._grow_to_fit()

    def toggle_al_widgets(self):
        al_enabled = self.cb_al_enable.isChecked()
        self.lab_auto_launch.setEnabled(al_enabled)
        self.lab_start_min.setEnabled(al_enabled)
        self.lab_start_headless.setEnabled(al_enabled)
        self.toggle_device_launch_widgets()

    def toggle_msfs_widgets(self):
        msfs_enabled = self.enableMSFS.isChecked()
        icon = self.MSFS_ICON_ENABLED if msfs_enabled else self.MSFS_ICON_DISABLED
        self.simTabWidget.setTabIcon(self.MSFS_TAB, icon)
        self.enableMsfsApiServer.setEnabled(msfs_enabled)

    def refresh_msfs_panel_installs(self):
        """(Re)populate the MSFS tab's install-status rows: one per detected
        MSFS 2020/2024 install (Store or Steam), each with an editable path
        field and an Install/Update button. Called whenever the dialog loads
        settings (each time it's opened) - detection does registry/
        filesystem I/O, not something to run continuously. Also called after
        an install, so the status text and button label recompute against
        the current path.

        Rebuilding the rows would normally lose anything the user typed but
        never committed with Browse or Save, so any such edits are folded
        into _msfs_community_overrides first - see
        _sync_msfs_overrides_from_rows()."""
        self._sync_msfs_overrides_from_rows()
        layout = self.msfsInstallsLayout
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()
        self._msfs_install_rows = {}

        installs = msfs_panel_install.find_msfs_installs()
        bundled_version = msfs_panel_install.get_bundled_panel_version()

        if not installs:
            empty_label = QLabel("No MSFS 2020/2024 install detected (Microsoft Store or Steam).")
            empty_label.setWordWrap(True)
            layout.addWidget(empty_label)
            # find_msfs_installs()'s docstring says a caller with nothing
            # detected should fall back to a manual path - this row is
            # that fallback, so there is still a way forward.
            self._add_msfs_install_row(
                layout, "Path to MSFS Community folder:", "Manual Community Folder",
                "manual", None, None, bundled_version)
            return

        for install in installs:
            version, edition = install['version'], install['edition']
            # Almost nobody has both a Store and a Steam copy of the same
            # version, so the label stays plain; the edition still goes in
            # the tooltip and in the override key, which does need it.
            label_text = f"Path to MSFS {version} Community folder:"
            tooltip = f"MSFS {version} ({edition})"
            override_key = f"{version}|{edition}"
            self._add_msfs_install_row(
                layout, label_text, tooltip, override_key, install['community_path'],
                install['installed_panel_version'], bundled_version)

    def _add_msfs_install_row(self, layout, label_text, tooltip, override_key, detected_path,
                              detected_installed_version, bundled_version):
        """One MSFS install block: two stacked lines.

        The heading line carries the label on the left and, pushed to the
        right, what is installed there and the Install/Update/Reinstall
        button; the path line under it is the X-Plane-style field and
        "..." browse button. Splitting them gives the path the block's
        full width, which is what a deep Store package path needs, and
        keeps the button away from the field so a click near the end of a
        long path can't land on Install.

        Shared by detected installs, a detection failure (no
        community_path) and the manual fallback row used when nothing is
        detected at all - those last two only differ from a normal block
        in starting with an empty field, which typing or Browse then
        fills.
        """
        community_path = self._msfs_community_overrides.get(override_key, detected_path)

        row = QWidget(self.msfsInstallsContainer)
        row_layout = QVBoxLayout(row)
        row_layout.setContentsMargins(0, 4, 0, 4)
        row_layout.setSpacing(2)

        heading_layout = QHBoxLayout()
        heading_layout.setContentsMargins(0, 0, 0, 0)

        label = QLabel(label_text)
        label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        label.setToolTip(tooltip)
        heading_layout.addWidget(label)
        # The stretch is what right-justifies the status and the button
        # against the label, rather than letting them drift in behind it.
        heading_layout.addStretch(1)

        status_label = QLabel()
        heading_layout.addWidget(status_label)

        install_button = QPushButton()
        install_button.clicked.connect(
            lambda checked=False, key=override_key: self._install_msfs_panel(
                self._msfs_install_rows[key].path_edit.text().strip()))
        heading_layout.addWidget(install_button)
        row_layout.addLayout(heading_layout)

        path_layout = QHBoxLayout()
        path_layout.setContentsMargins(0, 0, 0, 0)

        path_edit = QLineEdit(community_path or "")
        path_edit.setToolTip(tooltip)
        if not community_path:
            path_edit.setPlaceholderText("Not found - browse or type the Community folder path")
        path_layout.addWidget(path_edit, 1)

        # A bare "..." here, where the block-level browse used to spell out
        # "Browse...": this one sits against the line edit it fills, the
        # way the IL-2 path's does.
        browse_button = QToolButton()
        browse_button.setText("...")
        browse_button.clicked.connect(
            lambda checked=False, key=override_key: self._browse_msfs_community(
                key, self._msfs_install_rows[key].path_edit.text().strip()))
        path_layout.addWidget(browse_button)
        row_layout.addLayout(path_layout)

        self._msfs_install_rows[override_key] = _MsfsInstallRow(
            path_edit=path_edit, status_label=status_label, install_button=install_button,
            detected_path=detected_path, detected_installed_version=detected_installed_version,
            bundled_version=bundled_version)
        self._update_msfs_row_status(override_key)

        # Cheap and per-keystroke: just toggles Install. editingFinished is
        # where the filesystem read (installed version at the new path)
        # lives, so it only runs once the user is done typing.
        path_edit.textChanged.connect(
            lambda text, btn=install_button: btn.setEnabled(bool(text.strip())))
        path_edit.editingFinished.connect(
            lambda key=override_key: self._update_msfs_row_status(key))

        layout.addWidget(row)

    def _update_msfs_row_status(self, override_key):
        """Recompute one row's status text and Install/Update/Reinstall
        label for the path currently in its line edit. Called when the row
        is built, on editingFinished (the user typed a new path and moved
        on) and after a Browse - never on textChanged, which fires on every
        keystroke and would turn typing into a filesystem read per
        character."""
        row = self._msfs_install_rows[override_key]
        community_path = row.path_edit.text().strip()
        if community_path == row.detected_path:
            installed_version = row.detected_installed_version
        else:
            installed_version = msfs_panel_install.installed_panel_version(community_path)

        if not community_path:
            row.status_label.setText("")
            row.install_button.setText("Install")
        elif installed_version is None:
            row.status_label.setText("Not installed")
            row.install_button.setText("Install")
        elif row.bundled_version and installed_version != row.bundled_version:
            row.status_label.setText(f"Installed: {installed_version}  ->  {row.bundled_version} available")
            row.install_button.setText("Update")
        else:
            row.status_label.setText(f"Installed: {installed_version} (up to date)")
            row.install_button.setText("Reinstall")
        row.install_button.setEnabled(bool(community_path))

    def _sync_msfs_overrides_from_rows(self):
        """Fold every row's current line-edit text back into
        _msfs_community_overrides, keyed by override_key, keeping only the
        entries that actually differ from what detection found. Called
        before a rebuild (refresh_msfs_panel_installs(), which would
        otherwise only remember the last Browse) and before Save (so a
        typed-but-never-browsed path is persisted too) - and dropping a
        stale entry here is what lets a later re-detection (MSFS moved or
        reinstalled) win instead of being masked by an old override that
        merely echoes what detection used to say."""
        for override_key, row in self._msfs_install_rows.items():
            typed = row.path_edit.text().strip()
            if typed and typed != (row.detected_path or ""):
                self._msfs_community_overrides[override_key] = typed
            else:
                self._msfs_community_overrides.pop(override_key, None)

    def _browse_msfs_community(self, override_key, current_path):
        """Browse for a Community folder to override detection with (or to
        supply manually, when nothing was detected at all). Unlike
        _pick_sim_path, a folder that doesn't look right is not refused -
        add-on linkers and custom package paths are legitimate Community
        folders that a signature test can't always see through - the user
        is asked instead, and their answer is honoured either way.

        The chosen path lands directly in the row's line edit, and that
        row's status recomputes in place - no full rebuild, so it doesn't
        disturb any typed-but-uncommitted text in the other rows."""
        directory = QFileDialog.getExistingDirectory(
            self, "Select MSFS Community Folder", current_path or "")
        if not directory:
            return
        directory = os.path.normpath(directory)
        if not self._looks_like_msfs_community(directory):
            ans = QMessageBox.question(
                self, "Not a Community folder?",
                f"{directory}\n\nThis doesn't look like an MSFS Community folder."
                f"\n\nUse it anyway?")
            if ans != QMessageBox.StandardButton.Yes:
                return
        self._msfs_community_overrides[override_key] = directory
        row = self._msfs_install_rows.get(override_key)
        if row is None:
            return
        row.path_edit.setText(directory)
        self._update_msfs_row_status(override_key)

    @staticmethod
    def _looks_like_msfs_community(directory) -> bool:
        """A soft signature: basename 'Community', an 'Official' folder
        beside it, or a subfolder holding a manifest.json (an installed
        add-on). Any one is enough - deliberately looser than
        _sim_path_accepted's game-folder check, since this only gates a
        confirmation prompt, never an outright refusal."""
        if os.path.basename(directory).lower() == "community":
            return True
        if os.path.isdir(os.path.join(os.path.dirname(directory), "Official")):
            return True
        try:
            entries = os.listdir(directory)
        except OSError:
            return False
        return any(
            os.path.isfile(os.path.join(directory, entry, "manifest.json"))
            for entry in entries
            if os.path.isdir(os.path.join(directory, entry))
        )

    def _install_msfs_panel(self, community_path):
        ans = QMessageBox.question(
            self, "Install MSFS Panel",
            f"Install/update the VPforce settings panel to:\n\n{community_path}\n\nContinue?")
        if ans != QMessageBox.StandardButton.Yes:
            return
        try:
            msfs_panel_install.install_panel(community_path)
        except OSError as e:
            logging.exception(f"Failed to install MSFS panel to {community_path}")
            QMessageBox.warning(self, "Install Failed", f"Couldn't install the panel:\n\n{e}")
            return
        QMessageBox.information(self, "Panel Installed",
                                 f"Installed to:\n{community_path}\n\nRestart MSFS to see the change.")
        self.refresh_msfs_panel_installs()

    def toggle_xplane_widgets(self):
        xplane_enabled = self.enableXPLANE.isChecked()
        self.validateXPLANE.setEnabled(xplane_enabled)
        self.enableXplaneApiServer.setEnabled(xplane_enabled)
        self.label_xplane_installs.setEnabled(xplane_enabled)
        self.xplaneInstallsContainer.setEnabled(xplane_enabled)
        self.addXplaneInstall.setEnabled(xplane_enabled)
        icon = self.XPLANE_ICON_ENABLED if xplane_enabled else self.XPLANE_ICON_DISABLED
        self.simTabWidget.setTabIcon(self.XPLANE_TAB, icon)

    #: Each sim's opt-in toggle and the placeholder its status panel fills.
    #: Both are laid out in the .ui, so Designer shows the tab as it ships;
    #: only the panel, which depends on what is installed, is built here.
    #: IL-2's two titles share a tab and have a pair each.
    TAP_WIDGETS = {
        'DCS': ('enableTap_DCS', 'tapStatusHost_DCS'),
        'IL2': ('enableTap_IL2', 'tapStatusHost_IL2'),
        'IL2_K': ('enableTap_IL2_K', 'tapStatusHost_IL2_K'),
        'BMS': ('enableTap_BMS', 'tapStatusHost_BMS'),
    }

    #: Sims whose install path is asked for inside the tap section, and the
    #: widgets that make up that row.  Only the sims the tap alone needs a
    #: path for: IL-2's fields serve telemetry as well and belong with the
    #: rest of its setup, where they stay visible whatever the tap is doing.
    TAP_PATH_WIDGETS = {
        'DCS': ('lab_pathDCS', 'pathDCS', 'browseDCS'),
        'BMS': ('lab_pathBMS', 'pathBMS', 'browseBMS'),
    }

    def _tap_path_row(self, sim_key):
        widgets = [getattr(self, name, None)
                   for name in self.TAP_PATH_WIDGETS.get(sim_key, ())]
        return [w for w in widgets if w is not None]

    def _build_tap_panels(self):
        """A status panel per sim, under its opt-in toggle.

        Each sits behind its own opt-in.  Most VPforce owners never need the
        tap - it is only required to render the *game's* effects, in the
        Game Managed (DirectInput Tap) spring mode - so presenting it as
        part of ordinary sim setup would suggest otherwise.  IL-2's two
        titles get one each, since they are separate installs with separate
        configs.
        """
        self.tap_panels = {}
        self.tap_enable_boxes = {}
        # kept so the tap code can read the sim switches as they stand in
        # the dialog rather than as they were last saved
        self._sim_enable_boxes = {}
        for name in ('enableDCS', 'enableIL2', 'enableIL2K', 'enableBMS'):
            try:
                widget = getattr(self, name)
            except (AttributeError, RuntimeError):
                continue
            self._sim_enable_boxes[name] = widget
            # turning a sim on is a moment to say what its tap still needs,
            # and turning one off a moment to offer to take it out.
            # stateChanged, not toggled: these are LabeledToggles, which
            # forward that one and not Qt's.
            widget.stateChanged.connect(
                lambda state, n=name: self._on_sim_enabled(state, n))
        for key, (toggle_name, host_name) in self.TAP_WIDGETS.items():
            box = getattr(self, toggle_name, None)
            host = getattr(self, host_name, None)
            if box is None or host is None:
                continue
            sim = SIMS_BY_KEY[key]
            # Read here rather than relying on load_settings: that runs
            # before this method, when tap_enable_boxes is still empty,
            # so its restore loop had nothing to restore and every box
            # came up unchecked however the setting was saved.
            box.setChecked(_as_bool(
                G.system_settings.get(sim.tap_enable_key, False)))
            self.tap_enable_boxes[key] = box

            layout = QVBoxLayout(host)
            layout.setContentsMargins(0, 0, 0, 0)
            panel = TapStatusPanel(
                self._tap_status(key), host, devices=self.tap_devices,
                fix_only=lambda k=key: self._tap_fix_only(k))
            # after an install or removal, re-scan rather than trust the
            # panel's idea of what it just did
            panel.changed.connect(self.refresh_tap_panels)
            # the panel shows and applies the mode; settings are the
            # dialog's, so persisting it happens here
            panel.fix_only_toggled.connect(
                lambda on, k=key: self._set_tap_fix_only(k, on))
            layout.addWidget(panel)
            self.tap_panels[key] = panel

            # stateChanged, not toggled: a LabeledToggle forwards that one,
            # and an int rather than a bool
            box.stateChanged.connect(
                lambda state, p=panel: p.setVisible(bool(state)))
            box.stateChanged.connect(
                lambda state, k=key: self._on_tap_opt_in(bool(state), k))
            # the path row is part of the tap section, so it comes and goes
            # with the panel it feeds
            box.stateChanged.connect(
                lambda state, k=key: [w.setVisible(bool(state))
                                      for w in self._tap_path_row(k)])
            panel.setVisible(box.isChecked())
            for widget in self._tap_path_row(key):
                widget.setVisible(box.isChecked())
        # The tap switches are restored here, after the IL-2 widgets were
        # last enabled, so their effect on IL-2's shared path fields is
        # applied once the restored state is known.
        self.refresh_il2_path_fields()
        self.refresh_tap_controls()

    #: Taps whose controls follow their title's enable switch.  IL-2's two
    #: titles share one tab, so each title's tap is greyed with its own
    #: switch; other sims' taps stay usable with the sim off (installing
    #: is about the game folder, not the switch).
    SWITCHED_TAP_KEYS = ('IL2', 'IL2_K')

    def refresh_tap_controls(self):
        """An IL-2 title's tap controls - opt-in switch, status panel - are
        usable only while that title is switched on."""
        switches = getattr(self, '_sim_enable_boxes', {})
        panels = getattr(self, 'tap_panels', {})
        for key, box in getattr(self, 'tap_enable_boxes', {}).items():
            if key not in self.SWITCHED_TAP_KEYS:
                continue
            switch = switches.get(SIMS_BY_KEY[key].enable_key)
            on = switch is None or switch.isChecked()
            box.setEnabled(on)
            if key in panels:
                panels[key].setEnabled(on)

    def tap_settings(self):
        """Settings with the dialog's unsaved sim switches over the top.

        Everything the tap decides - which sims to warn about, which to skip
        - keys off this rather than the registry, for the same reason the
        device list does: the user is changing these switches in the same
        visit, and answering from saved state would describe a machine they
        have already stopped configuring.
        """
        overrides = {}
        for key, box in self.tap_enable_boxes.items():
            overrides[SIMS_BY_KEY[key].tap_enable_key] = box.isChecked()
        for name, box in self._sim_enable_boxes.items():
            overrides[name] = box.isChecked()
        return _LiveSettings(G.system_settings, overrides)

    def _on_sim_enabled(self, state, setting_name):
        """A sim switch moved: refresh the tap panels and their controls,
        and offer to take the tap out of every title the switch covers."""
        self.refresh_tap_panels()
        self.refresh_tap_controls()
        if state:
            self._raise_tap_gaps()
            return
        for sim in SIMS_BY_KEY.values():
            if sim.enable_key == setting_name:
                self._offer_tap_cleanup(sim.key, sim_switched_off=True)

    def _on_tap_opt_in(self, checked, sim_key=None):
        """Opting in asks what is still missing; opting out asks what to
        take away.  Two different questions, and neither is worth asking in
        the other direction."""
        self.refresh_tap_panels()
        if checked:
            self._raise_tap_gaps()
        elif sim_key is not None:
            self._offer_tap_cleanup(sim_key)

    def tap_devices(self):
        """The devices configured right now, unsaved picks included.

        Everything about the tap keys off this rather than the registry.  A
        user does all of their changing in one visit - pick a device, then go
        set up the sim that uses it - so reading only what has been saved
        would offer them the device they just replaced, and make them save
        and reopen the dialog to get an answer that is already on screen.
        """
        from telemffb.tap.tap_install import configured_devices

        return configured_devices(self.tap_settings_view())

    def tap_settings_view(self):
        """The device settings as they stand, unsaved picks included."""
        from telemffb.utils import DEVICE_ROLES

        merged = {}
        for role in DEVICE_ROLES:
            for key in (f'devpath_{role}', device_ident_key(role),
                        device_ids_key(role)):
                merged[key] = G.system_settings.get(key, '') or ''
        merged.update(self._pending_devpaths)
        return self._with_known_identity(merged)

    def _connected_devices(self):
        """Everything enumerated in the selectors right now; a stored
        device listed as not connected is not hardware to learn from."""
        devices = []
        for combo in self._device_combos:
            model = combo.model()
            if model is None:
                continue
            for row in range(model.rowCount()):
                device = model.data(model.index(row, 0),
                                    Qt.ItemDataRole.UserRole)
                if device is not None and getattr(device, 'connected', True):
                    devices.append(device)
        return devices

    def _with_known_identity(self, view):
        """Fill in what a slot's settings predate storing.

        The same recovery startup performs, repeated here because this
        dialog can see devices startup could not: a DirectInput device is
        enumerated only when the selector asks for it.
        """
        view.update(recover_device_identity(view, self._connected_devices()))
        return view

    def _tap_status(self, sim_key):
        """One sim's status, using whatever this dialog currently shows.

        The dialog wins over the stored settings, for the path and for the
        devices alike: a user who has just corrected either should see the
        effect before saving it.
        """
        from telemffb.tap.tap_config import read, stale_tap_rules
        from telemffb.tap.tap_install import read_config

        sim = SIMS_BY_KEY[sim_key]
        configured = None
        if sim.settings_key:
            # Each path setting is also the name of the field that edits it,
            # so a sim that can be pointed at a folder by hand is read from
            # the dialog first and the saved settings second.
            field = getattr(self, sim.settings_key, None)
            if field is not None:
                configured = field.text().strip() or None
            if configured is None:
                configured = G.system_settings.get(sim.settings_key, '') or None

        status = sim_status(sim, configured)
        # sim_status knows nothing about what is configured, so the drift
        # line has to be filled in here or it never appears at all
        if any(t.has_config for t in status.targets):
            config = read_config(status)
            if config is not None:
                from telemffb.tap.tap_install import devices_a_sim_drives
                status.stale_rules = stale_tap_rules(
                    read(config),
                    devices_a_sim_drives(sim, self.tap_devices()))
        return status

    def tap_statuses(self):
        """Every sim's status as this dialog sees it.

        Handed to reconcile rather than letting it resolve the sims itself:
        it would go back to the registry and the saved settings, and miss a
        path the user has typed into a field but not saved - which is the
        same visit in which they are changing devices.
        """
        if not self.tap_panels:
            # nothing better to offer; let reconcile resolve the sims itself
            return None
        return [self._tap_status(key) for key in self.tap_panels]

    def _tap_fix_only(self, key) -> bool:
        """This sim's stored FFB-fix-only choice, unsaved picks included -
        the panel acts on it now, not at Save."""
        sim = SIMS_BY_KEY.get(key)
        if sim is None or not sim.fix_only_key:
            return False
        return bool(self._stored_or_pending(sim.fix_only_key, False))

    def _set_tap_fix_only(self, key, on: bool):
        """Record the mode.  Nothing is redrawn from here: the panel
        updates its own line.  Rebuilding the panels would destroy the
        toggle whose signal we are inside, and deferring the rebuild to
        the event loop only moves it - it would then land after the
        dialog is gone."""
        sim = SIMS_BY_KEY.get(key)
        if sim is None or not sim.fix_only_key:
            return
        self._pending_devpaths[sim.fix_only_key] = bool(on)
        G.system_settings.setValue(sim.fix_only_key, bool(on))

    def refresh_tap_panels(self):
        """Re-scan the game folders and redraw.

        Cheap - a handful of stat calls and, where a wrapper is present, one
        file read - so it runs whenever the dialog is shown rather than
        leaving stale state on screen after the user installs something.
        """
        for key, panel in getattr(self, 'tap_panels', {}).items():
            panel.set_status(self._tap_status(key))
            # Visibility normally follows the switch's toggled signal, but
            # anything that moves a switch with signals blocked - restoring
            # one after a cancelled question - would otherwise leave a
            # ticked box above an empty space.
            box = self.tap_enable_boxes.get(key)
            if box is not None:
                panel.setVisible(box.isChecked())

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_tap_panels()
        self._device_watch.start()
        QtCore.QTimer.singleShot(0, self._grow_to_fit)

    def _grow_to_fit(self):
        """Make the window at least as tall as its content needs."""
        need = self.minimumSizeHint()
        width, height = self.width(), self.height()
        grown_w = max(width, need.width())
        grown_h = max(height, need.height())
        screen = self.screen()
        if screen is not None:
            avail = screen.availableGeometry()
            grown_w = min(grown_w, avail.width())
            grown_h = min(grown_h, avail.height())
        if (grown_w, grown_h) != (width, height):
            self.resize(grown_w, grown_h)

    BRIDGE_EXPIRY_WARN_DAYS = 14

    EVALUATION_WARN_DAYS = 3

    @staticmethod
    def _expiry_phrase(when: str, days: int) -> str:
        """'expires 2026-09-09 (10 days left)', or what to say once it has.

        Shared by the build fuse and the evaluation because they read the
        same to a user - a date and how long is left - and only differ in
        what precedes them."""
        if days < 0:
            return f"expired {when}"
        if days == 0:
            return f"expires today ({when})"
        return f"expires {when} ({days} day{'' if days == 1 else 's'} left)"

    def refresh_dinput_status(self):
        """Say which bridge utility is installed, and whether it is
        healthy - the toggle alone cannot answer "is it there, which
        build, and how long is this beta good for?".

        Shown only while DirectInput support is switched ON: to everyone
        else the bridge is a utility they have never heard of, and a
        line about its absence would read as something being wrong.
        """
        from telemffb.hw.ffb_dinput import BRIDGE_DOWNLOAD_LOCATION, bridge_status
        if not self.cb_enable_dinput.isChecked():
            self.lab_dinput_status.setVisible(False)
            return
        self.lab_dinput_status.setVisible(True)
        try:
            status = bridge_status()
        except Exception:
            logging.exception('DirectLink status check failed')
            self.lab_dinput_status.setVisible(False)
            return
        attention = True
        if not status.installed:
            text = with_download_link(
                f"DirectLink not installed - download it from {BRIDGE_DOWNLOAD_LOCATION}")
        elif status.problem:
            name = f"DirectLink {status.version}" if status.version else "DirectLink"
            text = with_download_link(
                f"{name}: {status.problem} - download the current build from "
                f"{BRIDGE_DOWNLOAD_LOCATION}")
        else:
            head = f"DirectLink {status.version}: "
            if not status.location_ok:
                text = (head + "not in the folder it was installed to - "
                        "reinstall DirectLink; devices will be refused until then")
                attention = True
            elif status.days_left is not None:
                text = head + "beta build, " + self._expiry_phrase(
                    status.expires, status.days_left)
                attention = status.days_left <= self.BRIDGE_EXPIRY_WARN_DAYS
            elif status.license_days_left is not None:
                text = head + "evaluation, " + self._expiry_phrase(
                    status.license_expires, status.license_days_left)
                attention = (status.license_days_left
                             <= self.EVALUATION_WARN_DAYS)
            elif status.licensed:
                text = head + "licensed"
                attention = False
            elif status.license_present:
                text = (head + "license file is not valid - reinstall "
                        "DirectLink; devices will be refused until then")
                attention = True
            else:
                text = (head + "no license file - reinstall DirectLink; "
                        "devices will be refused until then")
                attention = True
            text += self._dinput_update_line(status.version)
        self.lab_dinput_status.setText(text)
        self.lab_dinput_status.setStyleSheet(
            f"color: {self._attention_color().name()};" if attention else "")

    def _dinput_update_line(self, installed):
        """A second line naming a newer DirectLink the startup check found,
        with its release notes and download; empty when there is none or
        the check has not answered yet.  Shown regardless of the startup
        dialog's dismissal: here the user is asking."""
        from telemffb.ui.updates import directlink_update_available
        try:
            latest = getattr(getattr(G.main_window, 'updates', None), 'directlink_latest', None)
            if not latest:
                return ""
            version = str(latest.get('version', ''))
            if not directlink_update_available(installed, version, ''):
                return ""
            shown = re.sub(r'\.0$', '', version)
            page = latest.get('page') or 'https://directlink.flyfrisby.com/'
            notes = latest.get('notes') or page
            return (f"<br>DirectLink {shown} is available: "
                    f"<a href='{notes}'>release notes</a> &middot; <a href='{page}'>download</a>")
        except Exception:
            # a status line, never worth an error
            return ""

    def _attention_color(self):
        """An amber that reads on either theme (the palette has no
        'warning' role, and a fixed one washes out on one of them)."""
        window = self.palette().color(QtGui.QPalette.ColorRole.Window)
        return (QtGui.QColor(ATTENTION_AMBER_DARK) if window.lightness() < 128
                else QtGui.QColor(ATTENTION_AMBER_LIGHT))

    def toggle_dinput_support(self):
        """Re-list devices so [DI] entries appear or disappear immediately.

        The checkbox state is passed through rather than written to settings:
        the dialog persists it on save, and writing here would make the
        change stick even if the user cancels.

        Switching it on without the bridge DLL would silently list nothing,
        which reads as "my device is missing" - so the reason is shown and
        the box goes back off rather than sitting on and doing nothing.
        """
        if self.cb_enable_dinput.isChecked():
            from telemffb.hw.ffb_dinput import bridge_availability
            available, reason = bridge_availability()
            if not available:
                # The static warning() is the seam the tests replace, and its
                # label auto-detects the markup, so the address is a live
                # link without building a box by hand.
                QMessageBox.warning(self, "DirectLink Unavailable", with_download_link(reason))
                # Toggle defers a set made from inside its own signal, so
                # this lands one event-loop pass from now and re-enters
                # here with the box off - which is what runs the repopulate
                # below, for the settled state.  Hence the return.
                self.cb_enable_dinput.setChecked(False)
                return
            if reason:
                QMessageBox.warning(self, "DirectLink Update Required", with_download_link(reason))

        self._relist_dinput_devices(self.cb_enable_dinput.isChecked())
        # the toggle is the moment a user who just installed the
        # bridge finds out whether it took
        self.refresh_dinput_status()
        self.toggle_device_launch_widgets()

    def toggle_dcs_widgets(self):
        # show/hide DCS related widgets based on checkbox state
        dcs_enabled = self.enableDCS.isChecked()
        self.validateDCS.setEnabled(dcs_enabled)
        icon = self.DCS_ICON_ENABLED if dcs_enabled else self.DCS_ICON_DISABLED
        self.simTabWidget.setTabIcon(self.DCS_TAB, icon)

    def toggle_il2_widgets(self):
        # each title's widgets follow its own switch; the tab is lit when
        # either title is on
        sturmovik = self.enableIL2.isChecked()
        korea = self.enableIL2K.isChecked()
        for name in ('validateIL2', 'focus_pauseIL2', 'lab_pathIL2', 'pathIL2', 'browseIL2',
                     'lab_portIL2', 'portIL2'):
            getattr(self, name).setEnabled(sturmovik)
        for name in ('validateIL2_K', 'lab_pathIL2_2', 'pathIL2_K', 'browseIL2_K',
                     'lab_portIL2_K', 'portIL2_K'):
            getattr(self, name).setEnabled(korea)
        icon = self.IL2_ICON_ENABLED if (sturmovik or korea) else self.IL2_ICON_DISABLED
        self.simTabWidget.setTabIcon(self.IL2_TAB, icon)

        self.refresh_il2_path_fields()

    #: IL-2's path fields, as (auto-setup toggle, tap toggle, label, field,
    #: browse).  One field per title serves both telemetry setup and the
    #: tap, which is why IL-2 gets no path row of its own in the tap
    #: section the way DCS and BMS do.
    IL2_PATH_FIELDS = (
        ('validateIL2', 'enableTap_IL2', 'lab_pathIL2', 'pathIL2', 'browseIL2'),
        ('validateIL2_K', 'enableTap_IL2_K', 'lab_pathIL2_2', 'pathIL2_K',
         'browseIL2_K'),
    )
    #: Each IL-2 title's path field -> that title's enable switch.
    IL2_PATH_SWITCHES = {'pathIL2': 'enableIL2', 'pathIL2_K': 'enableIL2K'}

    def refresh_il2_path_fields(self):
        """Let a path be edited when anything needs it.

        The field used to follow the auto telemetry setup toggle alone.
        The tap reads the same setting to find the game - IL-2 records
        nothing in the registry, so that path and a Steam scan are all it
        has - and a user who sets telemetry up by hand was left with the
        one control that could point the tap at the game greyed out.
        """
        for auto_name, tap_name, label_name, field_name, browse_name in self.IL2_PATH_FIELDS:
            sim_on = getattr(self, self.IL2_PATH_SWITCHES[field_name]).isChecked()
            auto = getattr(self, auto_name, None)
            tap = getattr(self, tap_name, None)
            wanted = ((auto is not None and auto.isChecked())
                      or (tap is not None and tap.isChecked()))
            for name in (label_name, field_name, browse_name):
                widget = getattr(self, name, None)
                if widget is not None:
                    widget.setEnabled(sim_on and wanted)

    def toggle_il2_path(self):
        self.refresh_il2_path_fields()

    def toggle_bms_widgets(self):
        bms_enabled = self.enableBMS.isChecked()
        icon = self.BMS_ICON_ENABLED if bms_enabled else self.BMS_ICON_DISABLED
        self.simTabWidget.setTabIcon(self.BMS_TAB, icon)

    def toggle_log_prune_widgets(self):
        prune = self.cb_logPrune.isChecked()
        self.lab_logPrune.setEnabled(prune)
        self.tb_logPrune.setEnabled(prune)
        self.combo_logPrune.setEnabled(prune)

    def refresh_xplane_installs(self):
        """(Re)build the X-Plane tab's rows: one per install, detected or
        added, each with both of TelemFFB's plugins and a button to install
        or update either. Reads the folders, so it runs when the dialog loads
        and after a change, never continuously."""
        layout = self.xplaneInstallsLayout
        while layout.count():
            item = layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        installs = xplane_install.listed_installs(
            xplane_install.detected_installs(), self._xplane_added, self._xplane_hidden)
        if not installs:
            empty = QLabel("No X-Plane install listed. Add its folder below.")
            empty.setWordWrap(True)
            layout.addWidget(empty)
            return
        for root in installs:
            layout.addWidget(self._xplane_install_row(root))

    def _xplane_install_row(self, root):
        """One install as a box of its own, titled with its version. A
        plugin gets a button only when there is something to do - a
        matching checksum means there is nothing to reinstall."""
        box = QGroupBox(xplane_install.sim_version(root) or "X-Plane", self.xplaneInstallsContainer)
        box_layout = QVBoxLayout(box)
        box_layout.setContentsMargins(8, 10, 8, 6)
        box_layout.setSpacing(2)

        heading = QHBoxLayout()
        folder = QLabel(root)
        folder.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        folder.setEnabled(False)            # the muted look of secondary text
        heading.addWidget(folder)
        heading.addStretch(1)
        remove = QToolButton()
        remove.setIcon(svg_icon("delete.svg", color="#d0d0d0" if G.useDarkMode else "#505050"))
        remove.setIconSize(QSize(18, 18))
        remove.setAutoRaise(True)
        remove.setCursor(Qt.CursorShape.PointingHandCursor)
        remove.setToolTip("Remove this install from the list and stop offering its plugin updates. "
                          "Nothing in the folder is changed, and adding the folder again brings it back.")
        remove.clicked.connect(lambda checked=False, r=root: self._remove_xplane_install(r))
        heading.addWidget(remove)
        box_layout.addLayout(heading)

        for plugin in xplane_install.PLUGINS:
            line = QHBoxLayout()
            line.setSpacing(8)
            name = xplane_install.PLUGIN_NAMES[plugin]
            state = xplane_install.plugin_state(root, plugin)
            bundled = xplane_install.bundled_plugin(plugin) is not None
            text, action = {
                xplane_install.ABSENT: ("not installed", "Install"),
                xplane_install.OUTDATED: ("update available", "Update"),
                xplane_install.CURRENT: ("up to date", None),
            }[state]
            line.addWidget(QLabel(name))
            line.addStretch(1)
            status = QLabel(text)
            if state == xplane_install.OUTDATED:
                status.setStyleSheet(f"color: {self._attention_color().name()};")
            elif state == xplane_install.CURRENT:
                status.setEnabled(False)
            line.addWidget(status)
            if action and bundled:
                button = QPushButton(action)
                button.clicked.connect(lambda checked=False, r=root, p=plugin: self._install_xplane_plugin(r, p))
                line.addWidget(button)
            box_layout.addLayout(line)
        return box

    def _install_xplane_plugin(self, root, plugin):
        name = xplane_install.PLUGIN_NAMES[plugin]
        answer = QMessageBox.question(
            self, "Install X-Plane Plugin",
            f"Install the {name.lower()} into:\n\n{root}\n\nX-Plane must be closed. Continue?")
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            xplane_install.install_plugin(root, plugin)
        except OSError as e:
            logging.exception(f"Failed to install the X-Plane {name} into {root}")
            QMessageBox.warning(self, "Install Failed",
                                f"Couldn't install the {name.lower()}:\n\n{e}\n\nIs X-Plane running?")
            return
        QMessageBox.information(self, "Plugin Installed",
                                f"Installed into:\n{root}\n\n")
        self.refresh_xplane_installs()

    def add_xplane_install(self):
        directory = QFileDialog.getExistingDirectory(self, "Select an X-Plane Folder", "")
        if not directory:
            return
        directory = os.path.normpath(directory)
        if not xplane_install.is_install(directory):
            answer = QMessageBox.question(
                self, "Not an X-Plane folder?",
                f"{directory}\n\nThis doesn't look like an X-Plane install (it has no "
                "Resources\\plugins folder).\n\nAdd it anyway?")
            if answer != QMessageBox.StandardButton.Yes:
                return
        self._xplane_hidden = [f for f in self._xplane_hidden if not xplane_install.contains([f], directory)]
        if not xplane_install.contains(self._xplane_added, directory):
            self._xplane_added.append(directory)
        self.refresh_xplane_installs()

    def _remove_xplane_install(self, root):
        self._xplane_added = [f for f in self._xplane_added if not xplane_install.contains([f], root)]
        if (xplane_install.contains(xplane_install.detected_installs(), root)
                and not xplane_install.contains(self._xplane_hidden, root)):
            self._xplane_hidden.append(root)
        self.refresh_xplane_installs()

    def select_il2_directory(self):
        """Browse for an IL-2 title's folder, keeping it only if it is one.

        The same startup.cfg test Save has always made, asked here instead
        of several steps later: the path serves telemetry setup and the
        tap alike, and neither can do anything with a folder that is not
        the game.
        """
        if self.sender() == self.browseIL2:
            field_name, title = 'pathIL2', "IL-2 Sturmovik Great Battles"
        else:
            field_name, title = 'pathIL2_K', "IL-2 Korea"
        field = getattr(self, field_name)
        directory = QFileDialog.getExistingDirectory(
            self, f"Select {title} Install Path", field.text())
        if not directory:
            return
        directory = os.path.normpath(directory)
        if not self._il2_path_holds_the_game(field_name, directory):
            QMessageBox.warning(
                self, "Not the game folder",
                f"{directory}\n\nUnable to locate {title} at this path."
                f"\n\nChoose the game's main folder where "
                f"{self.IL2_STARTUP_CFG[field_name][1]} exists.")
            return
        field.setText(directory)
        self.refresh_tap_panels()

    def select_dcs_directory(self):
        self._pick_sim_path('DCS', "Select DCS World Install Path")

    def select_bms_directory(self):
        self._pick_sim_path('BMS', "Select Falcon BMS Install Path")

    def _pick_sim_path(self, sim_key, caption):
        """Browse for a sim's install folder, keeping it only if it is one.

        A folder that does not hold the game is refused rather than
        stored: the path exists to override detection, so accepting one
        that cannot be used would look like it had taken effect.
        """
        field = getattr(self, SIMS_BY_KEY[sim_key].settings_key)
        directory = QFileDialog.getExistingDirectory(self, caption, field.text())
        if not directory:
            return
        directory = os.path.normpath(directory)
        if not self._sim_path_accepted(sim_key, directory):
            return
        field.setText(directory)
        self._accepted_paths[sim_key] = directory
        self.refresh_tap_panels()

    def _sim_path_accepted(self, sim_key, directory) -> bool:
        """Whether the folder is this sim, saying what to pick if not."""
        sim = SIMS_BY_KEY[sim_key]
        root = sim.normalize_root(directory) if sim.normalize_root else directory
        if matches_signature(sim, root):
            return True
        # One sim names two folders and the rest name one, so the verb
        # cannot be fixed in the sentence.
        holds = sim.root_contents
        QMessageBox.warning(
            self, "Not the game folder",
            f"{directory}\n\nUnable to locate {sim.name} at this path."
            f"\n\nChoose the game's main folder where "
            f"{' and '.join(holds)} {'exist' if len(holds) > 1 else 'exists'}.")
        return False

    def _on_sim_path_edited(self, sim_key):
        """A typed path, checked when the field is left.

        Only when it has actually changed: a stale path from an install
        that moved after it was set is already flagged on the panel, and
        re-asking every time focus passes through would be nagging.  An
        empty field is how detection is handed back the job.
        """
        if self._validating_path:
            return
        field = getattr(self, SIMS_BY_KEY[sim_key].settings_key)
        typed = field.text().strip()
        if typed == self._accepted_paths.get(sim_key, ''):
            return
        if typed and not self._sim_path_accepted(sim_key, typed):
            self._validating_path = True
            try:
                field.setText(self._accepted_paths.get(sim_key, ''))
            finally:
                self._validating_path = False
            return
        self._accepted_paths[sim_key] = os.path.normpath(typed) if typed else ''
        field.setText(self._accepted_paths[sim_key])
        self.refresh_tap_panels()

    def toggle_launchmode_cbs(self):
        """
        Toggles "start minimized" and "start headless" checkboxes
        Disables "start to tray" if minimize is selected
        """
        sender = self.sender()
        if not sender.isChecked():
            return
        object_name = sender.objectName()
        match object_name:
            case 'headless_j':
                self.cb_min_enable_j.setChecked(False)
            case 'minimize_j':
                self.cb_headless_j.setChecked(False)
                self.cb_startToTray.setChecked(False)
            case 'headless_p':
                self.cb_min_enable_p.setChecked(False)
            case 'minimize_p':
                self.cb_headless_p.setChecked(False)
                self.cb_startToTray.setChecked(False)
            case 'headless_c':
                self.cb_min_enable_c.setChecked(False)
            case 'minimize_c':
                self.cb_headless_c.setChecked(False)
                self.cb_startToTray.setChecked(False)
            case 'headless_t':
                self.cb_min_enable_t.setChecked(False)
            case 'minimize_t':
                self.cb_headless_t.setChecked(False)
                self.cb_startToTray.setChecked(False)
        logging.debug(f"{sender.objectName()} checked:{sender.isChecked()}")

    #: What proves a path is one of the IL-2 titles: where startup.cfg sits
    #: under it, and how to name that in a prompt.  Great Battles keeps it
    #: directly below the path.  Korea's standalone release nests the game
    #: under <root>\game\data while the Steam release (IL2Series) uses
    #: <root>\data, and il2_korea_game_root accepts either.
    IL2_STARTUP_CFG = {
        'pathIL2': (lambda path: os.path.join(path, "data", "startup.cfg"),
                    "'\\data\\startup.cfg'"),
        'pathIL2_K': (lambda path: os.path.join(
                          utils.il2_korea_game_root(path), "data", "startup.cfg"),
                      "startup.cfg under '\\game\\data' (standalone) "
                      "or '\\data' (Steam)"),
    }

    def _il2_path_holds_the_game(self, field_name, path) -> bool:
        """The test Save has always made, asked of any path.

        Named separately so that picking a folder and saving ask the same
        question: a path refused at Save is one the user chose several
        steps earlier, with nothing since to say it was wrong.
        """
        locate, _ = self.IL2_STARTUP_CFG[field_name]
        return bool(path) and os.path.exists(locate(path))

    def validate_il2_path(self):
        for field_name, toggle in (('pathIL2', self.validateIL2),
                                   ('pathIL2_K', self.validateIL2_K)):
            if not (toggle.isChecked()
                    and getattr(self, self.IL2_PATH_SWITCHES[field_name]).isChecked()):
                continue
            if not self._il2_path_holds_the_game(
                    field_name, getattr(self, field_name).text()):
                QMessageBox.warning(
                    self, "Config Error",
                    "IL2 Auto Telemetry is enabled but the path is invalid"
                    f"\n\n{self.IL2_STARTUP_CFG[field_name][1]} not found "
                    "at the configured path")
                return False
        return True

    def validate_il2_ports(self):
        """The two IL-2 titles must send to different ports: the port is the
        only thing that tells their telemetry apart."""
        def port(field):
            text = field.text().strip()
            return int(text) if text.isdigit() else text
        if port(self.portIL2) == port(self.portIL2_K):
            QMessageBox.warning(
                self, "Config Error",
                "IL-2 Sturmovik and IL-2 Korea need different telemetry ports.\n\n"
                "The port is how TelemFFB tells the two games apart.")
            return False
        return True

    def _add_il2_fwd_row(self, addr, port, telem, motion, ffb):
        ip_item = QStandardItem(str(addr))
        port_item = QStandardItem(str(port))
        telem_item = QStandardItem("Yes" if telem else "No")
        motion_item = QStandardItem("Yes" if motion else "No")
        ffb_item = QStandardItem("Yes" if ffb else "No")
        for item, value in ((telem_item, bool(telem)), (motion_item, bool(motion)), (ffb_item, bool(ffb))):
            item.setData(value, Qt.ItemDataRole.UserRole)
        for item in (ip_item, port_item, telem_item, motion_item, ffb_item):
            item.setEditable(False)
        self.il2_fwd_model.appendRow([ip_item, port_item, telem_item, motion_item, ffb_item])

    def add_il2_fwd_dest(self):
        addr = self.udp_ip.text().strip()
        port = self.udp_port.text().strip()
        telem = self.cb_telem.isChecked()
        motion = self.cb_motion.isChecked()
        ffb = self.cb_ffb.isChecked()

        self._add_il2_fwd_row(addr, port, telem, motion, ffb)

    def delete_il2_fwd_dest(self):
        selected_rows = sorted({idx.row() for idx in self.il2_fwd_table.selectionModel().selectedRows()}, reverse=True)
        for row in selected_rows:
            self.il2_fwd_model.removeRow(row)

    def _il2_fwd_ip_is_valid(self) -> bool:
        try:
            ipaddress.ip_address(self.udp_ip.text().strip())
            return True
        except ValueError:
            return False

    def _il2_fwd_port_is_valid(self) -> bool:
        port = self.udp_port.text().strip()
        return port.isdigit() and 1 <= int(port) <= 65535

    def update_il2_fwd_add_enabled(self):
        valid = (
            self.il2_fwd_enable.isChecked()
            and self._il2_fwd_ip_is_valid()
            and self._il2_fwd_port_is_valid()
            and (self.cb_telem.isChecked() or self.cb_motion.isChecked() or self.cb_ffb.isChecked())
        )
        self.pb_add_dest.setEnabled(valid)

    def update_il2_fwd_delete_enabled(self):
        has_selection = bool(self.il2_fwd_table.selectionModel().selectedRows())
        self.pb_delete_dest.setEnabled(self.il2_fwd_enable.isChecked() and has_selection)

    def toggle_il2_fwd_widgets(self):
        enabled = self.il2_fwd_enable.isChecked()
        for widget in (self.udp_ip, self.udp_port, self.cb_telem, self.cb_motion, self.cb_ffb, self.il2_fwd_table):
            widget.setEnabled(enabled)
        self.update_il2_fwd_add_enabled()
        self.update_il2_fwd_delete_enabled()

    def get_il2_fwd_destinations(self):
        destinations = []
        for row in range(self.il2_fwd_model.rowCount()):
            addr = self.il2_fwd_model.item(row, 0).text()
            port = self.il2_fwd_model.item(row, 1).text()
            telem = self.il2_fwd_model.item(row, 2).data(Qt.ItemDataRole.UserRole)
            motion = self.il2_fwd_model.item(row, 3).data(Qt.ItemDataRole.UserRole)
            ffb = self.il2_fwd_model.item(row, 4).data(Qt.ItemDataRole.UserRole)
            destinations.append({"addr": addr, "port": port, "telem": bool(telem), "motion": bool(motion), "ffb": bool(ffb)})
        return destinations

    def load_il2_fwd_destinations(self, destinations_json):
        self.il2_fwd_model.removeRows(0, self.il2_fwd_model.rowCount())
        try:
            destinations = json.loads(destinations_json) if destinations_json else []
        except (TypeError, ValueError):
            logging.exception("Failed to parse il2_fwd_destinations setting")
            destinations = []
        for dest in destinations:
            self._add_il2_fwd_row(dest.get('addr', ''), dest.get('port', ''), dest.get('telem', False),
                                   dest.get('motion', False), dest.get('ffb', False))

    #: Which auto-launch toggle belongs to which device.
    AUTOLAUNCH_TOGGLES = {'joystick': 'cb_al_enable_j', 'pedals': 'cb_al_enable_p',
                          'collective': 'cb_al_enable_c', 'trimwheel': 'cb_al_enable_t'}

    #: The Window Mode tri-state, stored as windowMode{Role}.  The legacy
    #: booleans (startMin/startHeadless) are still written in step - the
    #: launch code reads them - but the tri-state is what LOADS, so
    #: 'Normal' survives a reopen (as two False booleans it would be
    #: indistinguishable from the never-configured default).
    WINDOW_MODES = ('headless', 'minimized', 'normal')

    def _window_mode_value(self, suffix: str) -> str:
        if getattr(self, f'cb_headless_{suffix}').isChecked():
            return 'headless'
        if getattr(self, f'cb_min_enable_{suffix}').isChecked():
            return 'minimized'
        return 'normal'

    def _load_window_mode(self, suffix: str, role_cap: str, settings_dict):
        mode = settings_dict.get(f'windowMode{role_cap}', None)
        if mode not in self.WINDOW_MODES:
            # Legacy store: the old checkboxes were mutually exclusive, so
            # 'neither' technically meant a normal window - but it is also
            # indistinguishable from the untouched default, and almost
            # nobody ran children windowed on purpose.  It reads as
            # Headless; a deliberate Normal is a one-time re-pick, after
            # which the tri-state key preserves it.
            mode = 'minimized' if settings_dict.get(
                f'startMin{role_cap}', False) else 'headless'
        getattr(self, f'cb_headless_{suffix}').setChecked(mode == 'headless')
        getattr(self, f'cb_min_enable_{suffix}').setChecked(mode == 'minimized')

    def validate_settings(self):
        master_role = self.MASTER_ROLE_IDS.get(
            self.master_button_group.checkedId())
        if self.cb_al_enable.isChecked() and not (self.cb_al_enable_j.isChecked() or self.cb_al_enable_p.isChecked() or self.cb_al_enable_c.isChecked()  or self.cb_al_enable_t.isChecked()):
            QMessageBox.warning(self, "Config Error", "Auto Launching is enabled but no devices are configured for auto launch.  Please enable a device or disable auto launching")
            return False
        # An instance is launched against a device; without one picked there
        # is nothing for it to drive.
        if master_role and not self.instance_pid(master_role):
            QMessageBox.warning(
                self, "Config Error",
                "Please select a device for the Master Instance")
            return False
        for role, toggle in self.AUTOLAUNCH_TOGGLES.items():
            if role == master_role:
                continue          # the master launches itself; it has no row
            if getattr(self, toggle).isChecked() and not self.instance_pid(role):
                QMessageBox.warning(
                    self, "Config Error",
                    f"Please select a device for the "
                    f"{device_display_name(role)} or disable its auto-launch")
                return False
        if not self.validate_instance_settings():
            return False

        if self.enableIL2.isChecked() or self.enableIL2K.isChecked():
            if not self.validate_il2_path():
                return False
        if self.enableIL2.isChecked() and self.enableIL2K.isChecked():
            if not self.validate_il2_ports():
                return False

        if self.il2_fwd_enable.isChecked() and self.il2_fwd_model.rowCount() == 0:
            QMessageBox.warning(self, "Config Error",
                                 "IL2 Telemetry Forwarding is enabled but no destinations have been added.\n\n"
                                 "Please add at least one destination or disable forwarding.")
            return False
        return True

    def save_settings(self, close=True):
        """Write the form to the settings and apply what applies live.
        With ``close`` the dialog is dismissed afterwards; without, it
        stays up on the saved state.  Returns whether a restart was
        requested."""
        # Create a dictionary with the values of all components
        tp = G.device_type

        if G.is_exe:
            G.main_window.toggle_start_with_windows(self.cb_startWithWindows.isChecked())

        # Picks up anything typed into an MSFS row's line edit that was
        # never committed via Browse - see _sync_msfs_overrides_from_rows().
        self._sync_msfs_overrides_from_rows()

        global_settings_dict = {
            "enableDCS": self.enableDCS.isChecked(),
            "pathDCS": self.pathDCS.text().strip(),
            "validateDCS": self.validateDCS.isChecked(),
            "enableMSFS": self.enableMSFS.isChecked(),
            "enableMsfsApiServer": self.enableMsfsApiServer.isChecked(),
            "msfsCommunityOverrides": json.dumps(self._msfs_community_overrides),
            "enableXPLANE": self.enableXPLANE.isChecked(),
            "validateXPLANE": self.validateXPLANE.isChecked(),
            "enableXplaneApiServer": self.enableXplaneApiServer.isChecked(),
            "xplaneInstalls": json.dumps(self._xplane_added),
            "xplaneHiddenInstalls": json.dumps(self._xplane_hidden),
            "enableIL2": self.enableIL2.isChecked(),
            "enableIL2K": self.enableIL2K.isChecked(),
            "validateIL2": self.validateIL2.isChecked(),
            "validateIL2_K": self.validateIL2_K.isChecked(),
            "focus_pauseIL2": self.focus_pauseIL2.isChecked(),
            "pathIL2": self.pathIL2.text(),
            "portIL2": str(self.portIL2.text()),
            "portIL2_K": str(self.portIL2_K.text()),
            "pathIL2_K": self.pathIL2_K.text(),
            "il2_fwd_enable": self.il2_fwd_enable.isChecked(),
            "il2_fwd_destinations": json.dumps(self.get_il2_fwd_destinations()),
            'enableBMS': self.enableBMS.isChecked(),
            'pathBMS': self.pathBMS.text().strip(),
            # per-sim DirectInput Tap opt-in, built in code rather than the .ui
            **{SIMS_BY_KEY[k].tap_enable_key: b.isChecked()
               for k, b in self.tap_enable_boxes.items()},
            'enableDirectInput': self.cb_enable_dinput.isChecked(),
            'masterInstance': self.master_button_group.checkedId(),
            'autolaunchMaster': self.cb_al_enable.isChecked(),
            'autolaunchJoystick': self.cb_al_enable_j.isChecked(),
            'autolaunchPedals': self.cb_al_enable_p.isChecked(),
            'autolaunchCollective': self.cb_al_enable_c.isChecked(),
            'autolaunchTrimWheel': self.cb_al_enable_t.isChecked(),
            'startMinJoystick': self.cb_min_enable_j.isChecked(),
            'startMinPedals': self.cb_min_enable_p.isChecked(),
            'startMinCollective': self.cb_min_enable_c.isChecked(),
            'startMinTrimWheel': self.cb_min_enable_t.isChecked(),
            'startHeadlessJoystick': self.cb_headless_j.isChecked(),
            'startHeadlessPedals': self.cb_headless_p.isChecked(),
            'startHeadlessCollective': self.cb_headless_c.isChecked(),
            'startHeadlessTrimWheel': self.cb_headless_t.isChecked(),
            'windowModeJoystick': self._window_mode_value('j'),
            'windowModePedals': self._window_mode_value('p'),
            'windowModeCollective': self._window_mode_value('c'),
            'windowModeTrimWheel': self._window_mode_value('t'),
            'pidJoystick': self.instance_pid('joystick'),
            'pidPedals': self.instance_pid('pedals'),
            'pidCollective': self.instance_pid('collective'),
            'pidTrimWheel': self.instance_pid('trimwheel'),
            'pruneLogs': self.cb_logPrune.isChecked(),
            'pruneLogsNum': self.tb_logPrune.text(),
            'pruneLogsUnit': self.combo_logPrune.currentText(),
            'startToTray': self.cb_startToTray.isChecked(),
            'masterStartMin': self.cb_masterStartMin.isChecked(),
            'closeToTray': self.cb_closeToTray.isChecked(),
            'themeId': self.themeButtonGroup.checkedId(),
        }

        # Only the update check remains this-instance-only in name; it is
        # a global concern (the master is what checks), so it is written as
        # one.  Everything else per-instance now comes from the panels.
        global_settings_dict["ignoreUpdate"] = self.ignoreUpdate.isChecked()

        # What only takes effect at the next start, as it is about to be
        # saved.  Compared after the write, below: a save the validation
        # refuses must not leave the user restarting for changes never made.
        saved_al_dict = {key: global_settings_dict[key]
                         for _, keys in self.RESTART_GROUPS for key in keys}

        if not self.validate_settings():
            return

        # What each slot held on disk before this save - the reference for
        # deciding which devices actually changed and should switch live.
        # Compared on stored state rather than on the dialog's pending dict
        # so a change-then-change-back never triggers a needless switch.
        pre_devpaths = {role: G.system_settings.get(f'devpath_{role}', '') or ''
                        for role in self.INSTANCE_ROLES}
        # every joystick slot, alternates included: aircraft settings
        # reference these by devpath, and a replaced device strands those
        # references (offered for rewrite after the save, below)
        pre_joystick_slots = {
            suffix: str(G.system_settings.get(
                f'devpath_joystick{suffix}', '') or '')
            for suffix in ('', '_2', '_3')}
        # ...and their names, for the reconcile prompt: by the time it
        # asks, the stored idents already describe the newcomers
        pre_joystick_idents = {
            suffix: str(G.system_settings.get(
                f'devident_joystick{suffix}', '') or '')
            for suffix in ('', '_2', '_3')}
        # the before-snapshot for the device_config_changed signal: every
        # role plus the joystick alternates, by settings key
        pre_config = {f'devpath_{role}': path
                      for role, path in pre_devpaths.items()}
        pre_config.update({f'devpath_joystick{suffix}': path
                           for suffix, path in pre_joystick_slots.items()})

        for k,v in global_settings_dict.items():
            G.system_settings.setValue(f"{k}", v)

        # each device's own settings, from its panels
        for panel in self.instance_panels.values():
            panel.save(G.system_settings)

        # Persist any pending devpath selections that were changed while the dialog was open
        # What the slots held when the dialog opened, captured before the
        # first change was made.  None means no device was ever changed.
        baseline = self._tap_baseline
        # Identity we had to recover from the connected hardware is
        # written too, so a settings base that predates it being stored
        # heals itself after one save.  Only keys that are empty on disk:
        # this fills gaps, it does not overwrite the user's own selection.
        current = self.tap_settings_view()
        for key, value in current.items():
            if key.startswith(('devids_', 'devident_')) and value and \
                    not G.system_settings.get(key, ''):
                self._pending_devpaths.setdefault(key, value)

        # the FFB-axis choice rides the same flush; None means the
        # chooser is hidden (not a DirectInput device) and the stored
        # value, if any, is left alone for the device that set it
        try:
            self._stage_axis_choices()
        except Exception:
            logging.exception('Failed to record FFB axis choices')
        try:
            self._stage_force_frames()
        except Exception:
            logging.exception('Failed to record force frames')
        try:
            self._stage_axis_inversions()
        except Exception:
            logging.exception('Failed to record axis inversions')
        try:
            self._stage_effect_limits()
        except Exception:
            logging.exception('Failed to record effect limits')
        try:
            self._stage_display_names()
        except Exception:
            logging.exception('Failed to record display names')

        try:
            for k, v in self._pending_devpaths.items():
                G.system_settings.setValue(k, v)
        except Exception:
            logging.exception('Failed to write pending devpath settings')

        # a changed FFB axis map, force frame or effect limit applies
        # live: this instance re-resolves on its next poll tick, and
        # every child is told to do the same (each re-reads its OWN
        # settings, so an unchanged map is a no-op; the re-apply recreates
        # the device's effects, since DirectInput fixes an effect's axes
        # at creation)
        try:
            self._request_axis_map_reapply_everywhere()
        except Exception:
            logging.exception('Failed to request live axis-map re-apply')

        # A swapped device leaves any tap config pointing at hardware that is
        # no longer there, which fails silently in both directions.  Compared
        # against the baseline rather than against whatever keys happen to be
        # pending: the outgoing device's ids are only knowable from the state
        # the dialog opened in.
        try:
            if baseline is not None:
                self._offer_tap_reconcile(baseline, current)
            self._apply_tap_gaps()
            self._apply_tap_cleanup()
        except Exception:
            logging.exception('Failed to check DirectInput tap configs after a '
                              'device change')

        try:
            self._offer_aircraft_device_reconcile(pre_joystick_slots,
                                                  pre_joystick_idents)
        except Exception:
            logging.exception('Failed to check aircraft device references '
                              'after a device change')

        # remembered by name: the dialog reopens on the tab the user
        # last saved from
        try:
            G.system_settings.setValue(
                'sysDialogTab', self.tabWidget.currentWidget().objectName())
        except Exception:
            pass

        G.sim_listeners.restart_all()

        if G.master_instance and G.launched_instances:
            G.ipc_instance.send_broadcast_message("RESTART SIMS")

        # A changed device takes effect immediately: this instance
        # re-acquires its own, a running child is told to re-acquire via
        # IPC, and an instance that is not running simply reads the new
        # selection whenever it launches.
        try:
            self._apply_device_changes_live(pre_devpaths)
        except Exception:
            logging.exception('Live device switch after save failed')

        # Everything UI that follows a device-configuration change - the
        # status-icon labels, the aircraft settings form's Device section,
        # whatever subscribes next - hears about it through one signal
        # rather than a hand-wired call per consumer here.
        try:
            after_devpaths = {key: str(G.system_settings.get(key, '') or '')
                              for key in pre_config}
            app_events().device_config_changed.emit(dict(pre_config),
                                                    after_devpaths)
        except Exception:
            logging.exception('Device configuration change '
                              'notification failed')

        # the panels' own writes were meant after all
        for panel in self.tap_panels.values():
            panel.commit()

        # Said once the settings are on disk, naming what changed; and the
        # baseline moves to what was saved, so saving again in the same
        # dialog compares against this save rather than the one it opened with.
        changed = self._restart_worthy_changes(saved_al_dict)
        self.current_al_dict = saved_al_dict
        restart = False
        if changed:
            what = ", ".join(changed)
            what = f"{what[0].upper()}{what[1:]} changed."
            if G.master_instance:
                restart = ask_to_restart(self, what)
            else:
                QMessageBox.information(
                    self, "Restart Required",
                    f"{what} Restart TelemFFB for this to take effect.")

        self._apply_log_levels()

        if close:
            self.accept()
        if restart:
            utils.request_restart()
        return restart

    #: Which devices need the tap, and for what.  Stated wherever the tap
    #: comes up, because the distinction decides whether a missing rule is a
    #: preference or a broken setup.
    TAP_REQUIREMENT = (
        "Generic DirectInput devices require the tap for all TelemFFB "
        "effects. VPforce devices need it only for the "
        "'Game Managed (DirectInput Tap)' spring mode.")

    #: Device changes the user has been told about, as signatures - the set
    #: of slots that differ from the state the dialog opened in.  Cycling
    #: through devices to see what is there lands on the same signature and
    #: is not mentioned again; a different change is a new notice.  Rebound,
    #: never mutated: the class-level default is shared.
    _tap_reconcile_seen = frozenset()

    #: DirectInput devices the user has been told have no rule, by their
    #: ids.  Same idea: once per device, not once per toggle.
    _tap_gaps_seen = frozenset()

    #: The device settings as the dialog opened, captured lazily before the
    #: first change.  None means no device has been changed.
    _tap_baseline = None

    #: The device selectors, once they have been built.  A class-level
    #: default because several things ask what is connected, and they can
    #: run before the selectors exist.
    _device_combos = ()

    #: Per-sim DirectInput Tap opt-in boxes, and the sim switches, once built.
    #: Class-level for the same reason: loading settings and saving both
    #: read them, and either can run before the tap panels are built.
    tap_enable_boxes = {}
    _sim_enable_boxes = {}

    #: Sims the user has been asked about clearing, and those they agreed
    #: to clear.  Asked once each; acted on at save, and only for sims whose
    #: switch is still off by then.
    _tap_cleanup_asked = frozenset()
    _tap_cleanup_agreed = frozenset()

    def _raise_tap_reconcile(self, before, after):
        """Tell the user straight away that a tap config is now stranded, and
        that the update is staged.

        Raised here rather than only at save because this is the moment the
        change makes sense to them - by the time they close the dialog they
        may not connect a notice about DCS to a combo box they touched ten
        minutes ago.

        A notice, not a question.  Nothing is written yet - the update is
        applied when the settings are saved, and backing out of the dialog
        leaves the game folders exactly as they were - so Cancel is how to
        decline.  A "No" button here would have had exactly one effect:
        leaving a config that names hardware no longer in the slot.
        """
        from telemffb.tap.tap_reconcile import device_changes, pending_reconcile

        changes = device_changes(before, after)
        signature = self._change_signature(changes)
        if signature in self._tap_reconcile_seen:
            return          # already said; saying it again is nagging
        items = pending_reconcile(changes, self.tap_settings(),
                                  self.tap_statuses())
        if not items:
            # logged because the silence is deliberate and indistinguishable
            # from a fault: a device did change, and no sim was tapping it
            if changes:
                logging.info(
                    "DirectInput tap: %s changed but no enabled sim has a tap rule "
                    "for the outgoing device - nothing to reconcile",
                    ", ".join(c.role for c in changes))
            return

        QMessageBox.information(
            self, "DirectInput Tap Configuration",
            self._reconcile_summary(items) +
            "\n\nThe update is staged and will be written when you save. "
            "Cancel the dialog to keep the files as they are.")
        self._tap_reconcile_seen = self._tap_reconcile_seen | {signature}

    @staticmethod
    def _change_signature(changes):
        """What a reconcile question is about: which slots changed, from
        what, to what.  The key an answer is remembered under."""
        return frozenset((c.role, c.was, c.now.key if c.now else None)
                         for c in changes)

    @staticmethod
    def _reconcile_summary(items):
        """The question in three parts: what changed, which sims' configs
        still say the old thing, and what happens until they are updated.

        One change is the normal case - the joystick went from A to B - and
        every sim's config says the same about it, so that is said once and
        the sims are simply listed.  Distinct changes (two slots, or one
        cleared) each get their own paragraph.  Items are per file, but a
        sim's two files almost always agree, so sims are listed by name.
        """
        def old_label(item):
            key = ", ".join(sorted({r.key for r in item.obsolete}))
            return f"{item.was_ident} ({key})" if item.was_ident and key else \
                (item.was_ident or key)

        def new_label(item):
            return (SystemSettingsDialog._rule_owner(item.replacement)
                    if item.replacement else None)

        groups = {}      # (role, old, new) -> sim names, in order, once
        for item in items:
            sims = groups.setdefault((item.role, old_label(item), new_label(item)), [])
            if item.sim.name not in sims:
                sims.append(item.sim.name)

        paragraphs = []
        for (role, old, new), sims in groups.items():
            slot = device_display_name(role).lower() if role else "device"
            if new:
                what = f"The {slot} changed from {old} to {new}."
            else:
                what = f"The {slot} slot was cleared; it held {old}."
            where = ("The DirectInput Tap configuration for these sims still "
                     "names the old device:" if len(sims) > 1 else
                     "The DirectInput Tap configuration for this sim still "
                     "names the old device:")
            paragraphs.append(what + " " + where + "\n\n" +
                              "\n".join(f"    {name}" for name in sims))

        replaced = any(new for (_, _, new) in groups)
        until = ("Until it is updated, those games keep tapping the old device "
                 "and leave the new one alone - TelemFFB has nothing to render "
                 "for it." if replaced else
                 "Until it is updated, those games keep tapping a device that "
                 "is no longer configured.")
        restart = ("A sim reads this configuration as it starts, so restart "
                   "any of these sims that is running now for the change to "
                   "take effect.")
        return "\n\n".join(paragraphs) + "\n\n" + until + "\n\n" + restart

    @staticmethod
    def _rule_owner(line):
        """'SideWinder (045E:001B)' from a rule line, or the bare key.

        The ids are what the rule is keyed on; the name is what the user
        recognizes.  A line written by TelemFFB carries both."""
        key, _, rest = line.partition("=")
        comment = rest.partition(";")[2].strip()
        name = comment.split(" (")[0].strip() if comment else ""
        return f"{name} ({key.strip()})" if name and name != "unnamed" \
            else key.strip()

    def _offer_tap_cleanup(self, sim_key, sim_switched_off=False):
        """Opting a sim out - offer to take the tap back out of it.

        Asked rather than done: the wrapper and its config live in a game
        folder, and leaving them is a reasonable choice - the wrapper is
        inert while TelemFFB is not running, and the user may be turning the
        switch off only to stop TelemFFB managing it.

        Only ever removes what is ours.  A config we generated goes; a
        config that was somebody else's keeps everything but the rules we
        added; a dinput8.dll that is not ours is never touched.

        Recorded now and done on save, like every other write a settings
        change implies.  Nothing in a game folder should disappear because
        of a switch the user then backed out of.
        """
        from telemffb.tap.tap_reconcile import plan_tap_cleanup

        if sim_key in self._tap_cleanup_asked:
            return
        plan = plan_tap_cleanup(self._tap_status(sim_key))
        if plan.empty:
            return
        # rebound rather than mutated: the class-level default is shared,
        # and adding to it would leak between dialogs
        self._tap_cleanup_asked = self._tap_cleanup_asked | {sim_key}

        opening = (f"{plan.sim.name} is being turned off, but its tap is "
                   "still set up. Remove it?" if sim_switched_off else
                   f"The tap is still set up for {plan.sim.name}. "
                   "Remove it?")
        answer = self._ask_with_preview(
            self._cleanup_message(plan, opening), plan)

        if answer == CLEANUP_CANCELLED:
            # They dismissed the question, which is an answer about the
            # switch and not about the files: put it back where it was and
            # forget we asked, so flipping it again asks again.
            self._tap_cleanup_asked = self._tap_cleanup_asked - {sim_key}
            self._restore_switch(sim_key, sim_switched_off)
            return

        if answer == CLEANUP_REMOVE:
            self._tap_cleanup_agreed = self._tap_cleanup_agreed | {sim_key}
            # agreeing to take the tap out is opting the sim out of it, and
            # the removal at save is keyed on that switch being off
            box = self.tap_enable_boxes.get(sim_key)
            if box is not None:
                box.setChecked(False)

    @staticmethod
    def _leaving_it(plan):
        """What declining actually means, which is not always "nothing".

        RequireTelemFFB gates only the tap and sink rules; block and scale
        rules apply whatever TelemFFB is doing, and so does any reordering.
        Saying a leftover config is harmless when it is still shaping the
        game's force feedback would be a comfortable lie of exactly the kind
        this feature exists to avoid.
        """
        if not plan.still_acts:
            return ("\n\nLeaving it in place is harmless - the wrapper does "
                    "nothing while TelemFFB is not running.")
        return ("\n\nIf you leave it, note that " +
                "; and ".join(plan.still_acts) + ".")

    def _cleanup_message(self, plan, opening):
        """The removal question, as HTML.

        Rich text because of the link: a message box switches format the
        moment it sees an anchor, and plain newlines would then collapse.
        Worth the escaping - everything we say about a config is a summary,
        and someone deciding whether to delete it should be able to read the
        file itself without cancelling out of the question first.
        """
        from telemffb.tap.tap_install import (config_label, config_link,
                                          config_paths)

        doing = "".join(f"<li>{html.escape(line)}</li>"
                        for line in plan.describe())
        body = (f"{html.escape(opening)}<br><br>This would:<ul>{doing}</ul>"
                f"{html.escape(self._leaving_it(plan).strip())}"
                " The change is made when you save.")
        # Named by folder: a sim can hold two configs that differ, and two
        # links both reading "open dinput8.ini" say nothing about which is
        # which - the exact question someone about to delete one has.
        links = "<br>".join(
            config_link(p, config_label(p, plan.status.root))
            for p in config_paths(plan.status))
        return body + (f"<br><br>{links}" if links else "")

    def _ask_with_preview(self, message, plan):
        """The removal question, with a look at the files on offer.

        Returns one of CLEANUP_REMOVE, CLEANUP_LEAVE or CLEANUP_CANCELLED.

        A message box closes on whichever button is pressed, so previewing
        means asking again afterwards - which is nothing worse than the
        question reappearing where the user left it.
        """
        from telemffb.tap.tap_reconcile import cleanup_preview
        from telemffb.ui.dialogs.TapDiffDialog import TapDiffDialog

        while True:
            box = QMessageBox(self)
            box.setWindowTitle("DirectInput Tap Configuration")
            box.setText(message)
            # Three outcomes, not two.  Leaving the files and changing your
            # mind about the switch are different answers, and closing the
            # window has to mean the second - otherwise dismissing a
            # question silently keeps half of what it asked about.
            remove = box.addButton("Remove", QMessageBox.ButtonRole.YesRole)
            leave = box.addButton("Leave it", QMessageBox.ButtonRole.NoRole)
            cancel = box.addButton(QMessageBox.StandardButton.Cancel)
            look = box.addButton("Preview changes...",
                                 QMessageBox.ButtonRole.ActionRole)
            box.setDefaultButton(leave)
            box.setEscapeButton(cancel)
            box.exec()

            clicked = box.clickedButton()
            if clicked is look:
                TapDiffDialog("DirectInput Tap - proposed changes",
                              cleanup_preview(plan), self).exec()
                continue
            if clicked is remove:
                return CLEANUP_REMOVE
            if clicked is leave:
                return CLEANUP_LEAVE
            return CLEANUP_CANCELLED

    def _restore_switch(self, sim_key, sim_switched_off):
        """Put back the switch whose flick raised the question.

        Signals blocked: turning it back on would otherwise run the opt-in
        handler and ask a fresh question about a sim nobody has changed.
        """
        widgets = []
        if sim_switched_off:
            sim = SIMS_BY_KEY[sim_key]
            widget = self._sim_enable_boxes.get(sim.enable_key)
            if widget is not None:
                widgets.append(widget)
        else:
            box = self.tap_enable_boxes.get(sim_key)
            if box is not None:
                widgets.append(box)

        for widget in widgets:
            widget.blockSignals(True)
            widget.setChecked(True)
            widget.blockSignals(False)
        # blocked signals mean nothing downstream ran, so the panels are
        # re-synced from the switches rather than by the toggle handler
        self.refresh_tap_panels()

    def _apply_tap_cleanup(self):
        """Undo the tap for sims the user turned off and agreed to clear.

        The toggle is read again here rather than trusted from when they
        answered: turning it back off and on again before saving must not
        leave a deletion queued against a sim that is switched on.
        """
        from telemffb.tap.tap_reconcile import apply_tap_cleanup, plan_tap_cleanup

        wanted = [key for key in self._tap_cleanup_agreed
                  if key in self.tap_enable_boxes
                  and not self.tap_enable_boxes[key].isChecked()]
        if not wanted:
            return

        plans = [plan_tap_cleanup(self._tap_status(key)) for key in wanted]
        failures = [o for o in apply_tap_cleanup(plans) if not o.ok]
        if failures:
            QMessageBox.warning(
                self, "DirectInput Tap Configuration",
                "Some of it could not be removed:\n\n" +
                describe_failures(failures, name=str))

    def _raise_tap_gaps(self):
        """Tell the user a DirectInput device has no way to be driven at all,
        and that the missing rules are staged.

        Not the same problem as a stale rule.  Nothing is wrong with the
        config - there simply is no rule where one is mandatory, because
        TelemFFB reaches a generic DirectInput device only through the tap.
        Without it the game keeps the device and TelemFFB stays silent, and
        nothing anywhere reports a fault.

        Once per device, like the reconcile notice is once per change, and
        written at save for the same reason.  Where a reconcile the user has
        already been told about will write this device's rule into a sim,
        that sim is not a gap and is not mentioned - one change, one notice,
        not two dialogs saying the same thing in different words.  Where the
        tap is not installed at all, the notice says where to do that; a
        rule cannot be added to a wrapper that is not there.
        """
        from telemffb.tap.tap_reconcile import missing_tap_rules

        closed = self._gaps_a_reconcile_will_close()
        gaps = [g for g in missing_tap_rules(self.tap_devices(),
                                             self.tap_settings(),
                                             self.tap_statuses())
                if (g.sim.key, g.device.key) not in closed
                and g.device.key not in self._tap_gaps_seen]
        if not gaps:
            return

        lines = []
        for gap in gaps:
            why = ("no tap rule" if gap.fixable
                   else "the tap is not set up for this sim")
            lines.append(f"    {gap.sim.name}:  {why}")
        names = sorted({g.device.ident or g.device.key for g in gaps})

        body = (f"{', '.join(names)} is a generic DirectInput device, so "
                "TelemFFB cannot render anything for it in these sims until "
                "the tap is configured:\n\n" + "\n".join(lines) +
                "\n\n" + self.TAP_REQUIREMENT)

        if any(g.fixable for g in gaps):
            tail = ("\n\nThe missing rules are staged and will be written when "
                    "you save.")
            if not all(g.fixable for g in gaps):
                tail += (" Where the tap is not set up, use the DirectInput "
                         "Tap section on that sim's tab to set it up.")
        else:
            # nothing to stage: setting the tap up is a bigger step than
            # adding a rule, and belongs on the sim's own tab
            tail = ("\n\nUse the DirectInput Tap section on each sim's tab to "
                    "set it up.")
        QMessageBox.information(self, "DirectInput Tap Configuration",
                                body + tail)
        self._tap_gaps_seen = self._tap_gaps_seen | {g.device.key for g in gaps}

    def _gaps_a_reconcile_will_close(self):
        """(sim key, device ids) a reconcile the user has been told about
        will write a rule for at save - so a gap there is already being
        closed."""
        from telemffb.tap.tap_reconcile import device_changes, pending_reconcile

        if self._tap_baseline is None:
            return set()
        changes = device_changes(self._tap_baseline, self.tap_settings_view())
        if not changes or self._change_signature(changes) not in \
                self._tap_reconcile_seen:
            return set()
        return {(item.sim.key, item.replacement.split("=")[0].strip().upper())
                for item in pending_reconcile(changes, self.tap_settings(),
                                              self.tap_statuses())
                if item.replacement}

    def _apply_tap_gaps(self):
        """Add the missing rules, once the settings are saved.

        Runs after the reconcile has been applied, so a gap that reconcile
        closed is no longer reported and is not written twice.  A gap the
        user was never shown - one that opened after the last change, say by
        installing the wrapper - is shown now, before it is written."""
        from telemffb.tap.tap_reconcile import apply_tap_rules, missing_tap_rules

        gaps = [g for g in missing_tap_rules(self.tap_devices(),
                                             self.tap_settings(),
                                             self.tap_statuses())
                if g.fixable]
        if not gaps:
            return
        if any(g.device.key not in self._tap_gaps_seen for g in gaps):
            self._raise_tap_gaps()
        failures = [o for o in apply_tap_rules(gaps) if not o.ok]
        if failures:
            QMessageBox.warning(
                self, "DirectInput Tap Configuration",
                "Some configurations could not be updated:\n\n" +
                describe_failures(failures, name=str))

    def _offer_aircraft_device_reconcile(self, before, before_idents=None):
        """Keep per-aircraft device references in step with the devices.

        Aircraft settings name a configured device by its devpath (the
        'joystick_device' setting), and the ONLY place the configured
        set changes is this save - so a device that was REPLACED is
        swept here: every user-config reference to the departed path is
        offered a rewrite to its slot's newcomer, and references never
        silently rot.

        Replacement means the DEVICE left, not that its slot changed
        hands: activating a different primary permutes devices between
        slots while every one of them stays configured, and references
        follow devices, so a shuffle is net-neutral and prompts for
        nothing (field case: swapping which stick is primary asked to
        rewrite perfectly valid references, in both directions).  A slot
        that was merely CLEARED is also left alone: the per-aircraft
        resolver falls back to the primary and says so, and there is
        nothing sensible to rewrite to.
        """
        from telemffb import xmlutils
        from telemffb.xml import devices as xml_devices
        before_idents = before_idents or {}
        after = {suffix: str(G.system_settings.get(
                     f'devpath_joystick{suffix}', '') or '')
                 for suffix in before}
        before_paths = {path for path in before.values() if path}
        after_paths = {path for path in after.values() if path}
        for suffix, old in before.items():
            new = after.get(suffix, '')
            if not old or not new or old == new:
                continue
            if old in after_paths or new in before_paths:
                continue        # a shuffle between slots, not a departure
            try:
                refs = xml_devices.find_references(xmlutils._store(), old)
            except Exception:
                logging.exception('Aircraft device reference scan failed')
                continue
            if not refs:
                continue
            scopes = sorted({_describe_setting_scope(e) for e in refs})
            shown = '\n'.join(f'    {s}' for s in scopes[:12])
            if len(scopes) > 12:
                shown += f'\n    ... and {len(scopes) - 12} more'
            new_name = str(G.system_settings.get(
                f'devident_joystick{suffix}', '') or '') or 'the new device'
            old_name = str(before_idents.get(suffix, '')
                           or 'a device that is no longer configured')
            answer = QMessageBox.question(
                self, 'Aircraft Device Settings',
                f'{len(refs)} aircraft setting(s) reference {old_name}, '
                'which was just replaced in System Settings:\n\n'
                f'{shown}\n\n'
                f'Update them to use {new_name} instead?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes)
            if answer == QMessageBox.StandardButton.Yes:
                count = xml_devices.update_references(
                    xmlutils._store(), old, new)
                logging.info(f'Updated {count} aircraft device '
                             f'reference(s) to {new_name}')

    def _offer_tap_reconcile(self, before, after):
        """Repoint tap configs at the device now in the slot.

        Only where it would change something.  A sim is skipped unless it is
        enabled, has our wrapper installed with a config, and that config
        actually names the device that just left - so swapping a device no
        sim was tapping stays silent, which is what keeps this worth reading
        when it does appear.

        This is where the writing happens.  Deferring it to save means a user
        who backs out of the dialog leaves the game folders untouched, rather
        than having their configs repointed at a device selection they then
        abandoned.
        """
        from telemffb.tap.tap_reconcile import (apply_reconcile, device_changes,
                                          pending_reconcile)

        changes = device_changes(before, after)
        if not changes:
            return
        items = pending_reconcile(changes, self.tap_settings(),
                                  self.tap_statuses())
        if not items:
            return

        # said already, when the selection changed; a change that reached
        # save without being mentioned is mentioned now, before it is written
        signature = self._change_signature(changes)
        if signature not in self._tap_reconcile_seen:
            QMessageBox.information(
                self, "DirectInput Tap Configuration",
                self._reconcile_summary(items) + "\n\nThe update is written now.")
            self._tap_reconcile_seen = self._tap_reconcile_seen | {signature}

        failures = [o for o in apply_reconcile(items) if not o.ok]
        if failures:
            QMessageBox.warning(
                self, "DirectInput Tap Configuration",
                "Some configurations could not be updated:\n\n" +
                describe_failures(failures, name=str))

    def load_settings(self, default=False, source=None):
        """
        Load settings from the registry and update widget states.

        ``source`` substitutes a dict-like (an imported settings file) for
        the registry, populating the form without touching the store.
        """
        if source is not None:
            settings_dict = source
        elif default:
            settings_dict = G.system_settings.defaults
        else:
            # Read settings from the registry
            settings_dict = G.system_settings
        # Update widget states based on the loaded settings
        for panel in self.instance_panels.values():
            panel.load(source or G.system_settings, defaults_only=default)

        self.ignoreUpdate.setChecked(settings_dict.get('ignoreUpdate', False))

        themeID = settings_dict.get('themeId', 2)

        self.themeButtonGroup.button(themeID).setChecked(True)


        # self.useDarkmode.setChecked(settings_dict.get('useDarkmode', False))
        #
        # self.useWindowsTheme.setChecked(settings_dict.get('useWindowsTheme', False))

        self.cb_logPrune.setChecked(settings_dict.get('pruneLogs', False))

        self.tb_logPrune.setText(str(settings_dict.get("pruneLogsNum", 1)))

        self.combo_logPrune.setCurrentText(settings_dict.get("pruneLogsUnit", "Week(s)"))

        if G.is_exe:
            self.cb_startWithWindows.setChecked(G.main_window.toggle_start_with_windows())
        else:
            self.cb_startWithWindows.setChecked(False)
            self.cb_startWithWindows.setEnabled(False)
            self.cb_startWithWindows.setText('Start With Windows (EXE Version Only)')

        self.cb_startToTray.setChecked(settings_dict.get('startToTray', False))

        self.cb_masterStartMin.setChecked(settings_dict.get('masterStartMin', False))

        self.cb_closeToTray.setChecked(settings_dict.get('closeToTray', False))

        self.enableDCS.setChecked(settings_dict.get('enableDCS', False))
        self.pathDCS.setText(settings_dict.get('pathDCS', ''))
        self._accepted_paths['DCS'] = self.pathDCS.text().strip()
        self.toggle_dcs_widgets()

        self.validateDCS.setChecked(settings_dict.get('validateDCS', True))

        self.enableMSFS.setChecked(settings_dict.get('enableMSFS', False))
        self.enableMsfsApiServer.setChecked(settings_dict.get('enableMsfsApiServer', True))
        self.toggle_msfs_widgets()
        try:
            overrides = json.loads(
                settings_dict.get('msfsCommunityOverrides', '{}') or '{}')
        except (TypeError, ValueError):
            logging.exception("Failed to parse msfsCommunityOverrides setting")
            overrides = None
        # Valid JSON that isn't an object would parse and then fail on the
        # first .get() deep inside the row build, taking the whole dialog
        # load with it; the settings file is shared and hand-editable, so
        # the shape is checked here rather than trusted.
        self._msfs_community_overrides = overrides if isinstance(overrides, dict) else {}
        # The rows still on screen belong to the settings being replaced,
        # and refresh_msfs_panel_installs() opens by folding their text
        # back into the dict just loaded - which is right after an install
        # (it keeps a path typed but not yet saved) and wrong here, where
        # it would copy stale text over what was loaded. Dropping them
        # first is what lets Reset to Defaults clear a custom path and an
        # imported override reach the field.
        self._msfs_install_rows = {}
        self.refresh_msfs_panel_installs()

        self.enableXPLANE.setChecked(settings_dict.get('enableXPLANE', False))
        self.toggle_xplane_widgets()

        self.validateXPLANE.setChecked(settings_dict.get('validateXPLANE', False))
        self.enableXplaneApiServer.setChecked(settings_dict.get('enableXplaneApiServer', True))

        self._xplane_added = xplane_install.added_installs(settings_dict)
        self._xplane_hidden = xplane_install.hidden_installs(settings_dict)
        self.refresh_xplane_installs()

        self.enableIL2.setChecked(settings_dict.get('enableIL2', False))
        self.enableIL2K.setChecked(settings_dict.get('enableIL2K', False))
        self.toggle_il2_widgets()

        self.validateIL2.setChecked(settings_dict.get('validateIL2', False))
        self.validateIL2_K.setChecked(settings_dict.get('validateIL2_K', False))

        self.focus_pauseIL2.setChecked(settings_dict.get('focus_pauseIL2', False))

        self.pathIL2.setText(settings_dict.get('pathIL2', 'C:/Program Files/IL-2 Sturmovik Great Battles'))
        self.pathIL2_K.setText(settings_dict.get('pathIL2_K', ''))
        self.il2_fwd_enable.setChecked(settings_dict.get('il2_fwd_enable', False))
        self.load_il2_fwd_destinations(settings_dict.get('il2_fwd_destinations', '[]'))
        self.toggle_il2_fwd_widgets()

        self.portIL2.setText(str(settings_dict.get('portIL2', 34385)))
        self.portIL2_K.setText(str(settings_dict.get('portIL2_K', 34386)))

        self.enableBMS.setChecked(settings_dict.get('enableBMS', False))
        self.pathBMS.setText(settings_dict.get('pathBMS', ''))
        self._accepted_paths['BMS'] = self.pathBMS.text().strip()
        for key, box in self.tap_enable_boxes.items():
            box.setChecked(_as_bool(settings_dict.get(
                SIMS_BY_KEY[key].tap_enable_key, False)))
        self.toggle_bms_widgets()

        self.cb_enable_dinput.setChecked(settings_dict.get('enableDirectInput', False))


        self.cb_al_enable.setChecked(settings_dict.get('autolaunchMaster', False))

        self.cb_al_enable_j.setChecked(settings_dict.get('autolaunchJoystick', False))
        self.cb_al_enable_p.setChecked(settings_dict.get('autolaunchPedals', False))
        self.cb_al_enable_c.setChecked(settings_dict.get('autolaunchCollective', False))
        self.cb_al_enable_t.setChecked(settings_dict.get('autolaunchTrimWheel', False))

        for suffix, role_cap in (('j', 'Joystick'), ('p', 'Pedals'),
                                 ('c', 'Collective'), ('t', 'TrimWheel')):
            self._load_window_mode(suffix, role_cap, settings_dict)

        self.master_button_group.button(settings_dict.get('masterInstance', 1)).setChecked(True)
        self.master_button_group.button(settings_dict.get('masterInstance', 1)).click()


        self.toggle_al_widgets()

        # A reset or import only stages values in the form, so the
        # baseline the restart notice compares against must stay what the
        # app is actually running with - otherwise restoring a backup
        # with a different master would never say a restart is needed.
        if default or source is not None:
            return

        # build record of auto-launch settings to see if they changed on save:
        self.current_al_dict = {
            'autolaunchMaster': self.cb_al_enable.isChecked(),
            'autolaunchJoystick': self.cb_al_enable_j.isChecked(),
            'autolaunchPedals': self.cb_al_enable_p.isChecked(),
            'autolaunchCollective': self.cb_al_enable_c.isChecked(),
            'autolaunchTrimWheel': self.cb_al_enable_t.isChecked(),
            'startMinJoystick': self.cb_min_enable_j.isChecked(),
            'startMinPedals': self.cb_min_enable_p.isChecked(),
            'startMinCollective': self.cb_min_enable_c.isChecked(),
            'startMinTrimWheel': self.cb_min_enable_t.isChecked(),
            'startHeadlessJoystick': self.cb_headless_j.isChecked(),
            'startHeadlessPedals': self.cb_headless_p.isChecked(),
            'startHeadlessCollective': self.cb_headless_c.isChecked(),
            'startHeadlessTrimWheel': self.cb_headless_t.isChecked(),
            'windowModeJoystick': self._window_mode_value('j'),
            'windowModePedals': self._window_mode_value('p'),
            'windowModeCollective': self._window_mode_value('c'),
            'windowModeTrimWheel': self._window_mode_value('t'),
            'pidJoystick': self.instance_pid('joystick'),
            'pidPedals': self.instance_pid('pedals'),
            'pidCollective': self.instance_pid('collective'),
            'pidTrimWheel': self.instance_pid('trimwheel'),
            'masterInstance': self.master_button_group.checkedId(),
            'themeId': self.themeButtonGroup.checkedId(),
        }

    #: What only takes effect at the next start, grouped as the notice names
    #: them.  Devices and the master are process identity; the launch
    #: options are read when the master starts its children; the theme is
    #: applied once at startup.
    # Device selections are absent deliberately: a changed device is applied
    # live at save (_apply_device_changes_live) and needs no restart.
    RESTART_GROUPS = (
        ("the master device", ('masterInstance',)),
        ("the auto-launch options", ('autolaunchMaster', 'autolaunchJoystick',
                                     'autolaunchPedals', 'autolaunchCollective',
                                     'autolaunchTrimWheel', 'startMinJoystick',
                                     'startMinPedals', 'startMinCollective',
                                     'startMinTrimWheel', 'startHeadlessJoystick',
                                     'startHeadlessPedals', 'startHeadlessCollective',
                                     'startHeadlessTrimWheel')),
        ("the theme", ('themeId',)),
    )

    def _apply_log_levels(self):
        """Put every instance's saved log level into effect now.

        A child reads its own level once, at startup, so one changed here from
        the master's dialog would otherwise do nothing until the next launch.
        Only instances that are actually running are told.
        """
        for role in self.INSTANCE_ROLES:
            panel = self.instance_panels.get(('system', role))
            if panel is None:
                continue
            level = panel.widgets['logLevel'].currentText()
            if role == G.device_type:
                utils.apply_log_level(level)
            elif role in G.launched_instances and G.ipc_instance is not None:
                logging.info(f"Telling the '{role}' instance to log at {level}")
                G.ipc_instance.send_broadcast_message(f'LOGLEVEL:{role}:{level}')

    def _restart_worthy_changes(self, saved):
        """Which of the restart-only groups differ between what the dialog
        loaded and what it just saved, as the phrases the notice uses."""
        return [name for name, keys in self.RESTART_GROUPS
                if any(self.current_al_dict.get(k) != saved.get(k) for k in keys)]

    def _apply_device_changes_live(self, before):
        """Switch every changed device selection into effect, live.

        ``before`` maps role -> the devpath stored on disk when the save
        began; anything different now was really changed by this save.
        The master (this process) re-acquires its own device directly via
        the switch primitive; a RUNNING child instance is told to
        re-acquire over IPC and does the same on its side.  Instances that
        are not running need nothing - they read settings at launch.

        An UNCHANGED selection is retried anyway while the instance sits
        device-less: a failed open leaves no device object and therefore
        no replug watcher, so saving again is the recovery path - it must
        work even though the stored selection reads the same.
        """
        for role in self.INSTANCE_ROLES:
            after = G.system_settings.get(f'devpath_{role}', '') or ''
            changed = before.get(role, '') != after
            if role == G.device_type:
                if not changed and G.device_connection_status:
                    continue
                if not after:
                    # nothing to (re)acquire - said, because the next
                    # start opens by pid alone and a silent gap here is
                    # indistinguishable from an unchanged slot
                    logging.info(f"Device selection for '{role}' cleared")
                    continue
                switch = getattr(G, 'switch_to_device', None)
                if switch is None:
                    continue
                ok = switch()
                logging.info(
                    f"Device selection for '{role}' "
                    f"{'applied live' if changed else 'retried (was device-less)'}: "
                    f"{'connected' if ok else 'FAILED to connect'}")
            elif role in G.launched_instances:
                if not changed and G.ipc_instance.child_device_connected(
                        role) is not False:
                    continue
                if not after:
                    logging.info(f"Device selection for '{role}' cleared")
                    continue
                logging.info(
                    f"Device selection for '{role}' "
                    f"{'changed' if changed else 'unchanged but the child is device-less'}"
                    " - telling the running child to re-acquire")
                G.ipc_instance.send_broadcast_message(f'REACQUIRE:{role}')

    #: Device roles, in the order their tabs appear.
    INSTANCE_ROLES = ('joystick', 'pedals', 'collective', 'trimwheel')

    #: The device selector for each role.
    DEVICE_SELECTORS = {'joystick': 'cb_select_j', 'pedals': 'cb_select_p',
                        'collective': 'cb_select_c', 'trimwheel': 'cb_select_t'}

    def selected_device(self, role):
        """The device currently picked for a role, if any.

        For the joystick this is the ACTIVE row's device - the marker may
        sit on an alternate within a dialog session, and everything that
        asks "what will this role drive" (vpconf gating, tap views, launch
        options) must follow it.
        """
        combo = None
        if role == 'joystick' and getattr(self, 'device_cards', None):
            combo = self.device_cards.joystick_card.active_row().selector
        if combo is None:
            combo = getattr(self, self.DEVICE_SELECTORS.get(role, ''), None)
        if combo is None or combo.currentIndex() < 0:
            return None
        model = combo.model()
        if model is None:
            return None
        return model.data(model.index(combo.currentIndex(), 0),
                          Qt.ItemDataRole.UserRole)

    #: Shown on the Configurator settings a DirectInput device cannot use.
    VPCONF_BLOCKED_REASON = (
        'Not available: VPforce Configurator profiles do not apply to a generic DirectInput device')

    def device_is_dinput(self, role):
        """True when the device picked for a role is a generic DirectInput one.

        Keyed on the selection rather than on the connected device: the
        selection is what the settings being saved will apply to, and the
        device it names may not be plugged in yet.
        """
        device = self.selected_device(role)
        path = getattr(device, 'path', None) or b''
        return bytes(path).startswith(b'dinput:')

    def _update_vpconf_gates(self):
        """Grey out Configurator settings for any device that cannot use them.

        VPConf startup/exit/global-default profiles and the exit gain reset
        push VPforce Configurator gains, which a generic DirectInput device
        does not have.  The stored values are left alone so switching back
        to VPforce hardware restores them.
        """
        for (section, role), panel in self.instance_panels.items():
            if section != 'startup':
                continue
            blocked = self.device_is_dinput(role)
            panel.set_vpforce_features_enabled(
                not blocked, self.VPCONF_BLOCKED_REASON)

    def instance_pid(self, role):
        """A device's USB product ID, as the hex string it is stored as.

        Taken from the picked device, so a selection counts before it is
        saved.  Falling back to the stored value needs the str():
        SystemSettings.get() turns a numeric-looking value into an int, and
        validate_vpconf_profile() reads hex only from a str - so the pedals'
        '2052' would arrive as 2052 decimal and the profile be checked
        against PID 0804.  Returns '' when no device is configured for the
        role, which is not the same as this instance's own.
        """
        device = self.selected_device(role)
        devpath = str(self._stored_or_pending(f'devpath_{role}') or '')
        if device is not None and getattr(device, 'connected', True) \
                and _device_path(device) == devpath:
            return format(device.product_id, 'x')
        # The selector and the staged devpath disagree, or nothing is
        # selected.  The devpath is what startup reads, so the pid follows
        # it rather than the screen: a cleared slot has no pid, and an
        # unplugged device (stored, or staged by an import) keeps the pid
        # recorded with it.
        if not devpath:
            return ''
        return str(self._stored_or_pending(device_pid_key(role)) or '').strip()

    def _configured_roles(self):
        """Devices this installation is set up for, so each gets a tab.

        Based on the stored device assignment rather than on which instances
        happen to be running: a device that is configured but not currently
        launched still needs to be configurable, and its settings are read at
        its next start.  This instance's own role is always included, so
        there is always at least one tab.
        """
        roles = [r for r in self.INSTANCE_ROLES
                 if G.system_settings.get(f'devpath_{r}', '')]
        if G.device_type not in roles:
            roles.insert(0, G.device_type)
        return roles

    def _build_instance_panels(self):
        """One page per configured device on the Devices tab, each holding
        both of the device's settings panels (system + startup) - one tab
        strip instead of the two the old System/Startup split needed.

        The .ui carries the empty tab widget; pages are built here because
        which devices exist is only known at runtime.  The panels dict
        keeps its (section, role) keys so save/load/validation and the
        vpconf gates run unchanged.
        """
        self.instance_panels = {}      # (section, role) -> panel
        self._role_pages = {}          # role -> the page holding its panels
        # both names the rest of the code and the tests know point at the
        # single merged tab widget
        self.instance_tabs_system = self.instance_tabs_devices
        self.instance_tabs_startup = self.instance_tabs_devices
        for role in self._configured_roles():
            self.instance_tabs_devices.addTab(
                self._build_role_page(role), device_display_name(role))

    def _build_role_page(self, role):
        """One device's page: its system panel over its startup panel."""
        page = QtWidgets.QWidget()
        page.role = role
        layout = QVBoxLayout(page)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(6)
        for section, fields in (('system', SYSTEM_FIELDS),
                                ('startup', STARTUP_FIELDS)):
            panel = self.instance_panels.get((section, role))
            if panel is None:
                panel = InstanceSettingsPanel(
                    role, fields, browse_handler=self.browse_instance_vpconf)
                self.instance_panels[(section, role)] = panel
            layout.addWidget(panel)
        layout.addStretch(1)
        self._role_pages[role] = page
        return page

    def panels_for(self, role):
        """Both of a device's panels."""
        return [p for (_, r), p in self.instance_panels.items() if r == role]

    def _selected_roles(self):
        """Roles with a device picked RIGHT NOW - unsaved picks included -
        plus this instance's own.  The settings tabs follow the selection,
        not the store: enable a role, pick its device, and its settings
        are configurable in the same visit."""
        roles = {r for r in self.INSTANCE_ROLES
                 if self.selected_device(r) is not None
                 # stored-but-unplugged devices stay configurable: their
                 # selector shows (None) because the hardware is absent,
                 # not because the user cleared it (clearing empties the
                 # pending devpath, which this view sees)
                 or self._stored_or_pending(f'devpath_{r}')}
        roles.add(G.device_type)
        return [r for r in self.INSTANCE_ROLES if r in roles]

    def _refresh_instance_tabs(self):
        """Keep the per-instance settings tabs in step with the current
        selections.  Panels are hidden, never destroyed: staged edits
        survive a clear-and-repick within the session, and Save persists
        whatever they hold (settings for an unconfigured role are inert
        but preserved)."""
        desired = self._selected_roles()
        tabs = self.instance_tabs_devices
        for i in reversed(range(tabs.count())):
            if getattr(tabs.widget(i), 'role', None) not in desired:
                tabs.removeTab(i)
        for pos, role in enumerate(desired):
            page = self._role_pages.get(role)
            if page is None:
                page = self._build_role_page(role)
                for panel in self.panels_for(role):
                    panel.load(self._import_source or G.system_settings)
            if tabs.indexOf(page) < 0:
                tabs.insertTab(pos, page, device_display_name(role))

    def validate_instance_settings(self):
        """Check every device's Configurator profiles, not just this one's.

        A profile is validated against the device it will be pushed to, so a
        path that is right for the joystick is not accepted for the pedals.
        """
        selected = self._selected_roles()
        for (section, role), panel in self.instance_panels.items():
            if section != 'startup':
                continue
            if role not in selected:
                # cleared this session: its panel is out of sight (and its
                # settings inert) - failing the save on something the user
                # cannot see to fix would be a trap
                continue
            if panel.vpforce_blocked:
                # the settings are stored but inert; validating a profile the
                # device can never be sent would block saving for no reason
                continue
            pid = self.instance_pid(role)
            for field in panel.fields:
                if field.kind != 'path' or not panel.widgets[field.key].isChecked():
                    continue
                path = panel.widgets[field.path_key].path()
                label = field.label.strip(':')
                if not os.path.isfile(path):
                    QMessageBox.warning(
                        self, "Config Error",
                        f"{device_display_name(role)}: please select a valid "
                        f"'{label}' VPforce Configurator file")
                    return False
                if not pid:
                    # Nothing to check it against; the instance that owns the
                    # device knows its own product ID and validates on load.
                    logging.info(
                        f"No USB product ID configured for the "
                        f"{device_display_name(role)}; not validating {path}")
                elif not validate_vpconf_profile(path, pid, role):
                    return False
        return True

    def browse_instance_vpconf(self, role, field):
        """Pick a Configurator profile for one device's panel."""
        panel = self.instance_panels.get(('startup', role))
        if panel is None:
            return
        line_edit = panel.widgets[field.path_key]
        current = line_edit.path()
        starting_dir = os.path.dirname(current) \
            if os.path.exists(current) else os.getcwd()
        file_path, _ = QFileDialog.getOpenFileName(
            self, f"Choose a Configurator profile for the "
                  f"{device_display_name(role)}", starting_dir,
            "vpconf Files (*.vpconf)", options=QFileDialog.Option(0))
        if not file_path:
            return
        pid = self.instance_pid(role)
        if not pid or validate_vpconf_profile(file_path, pid, role):
            line_edit.setPath(file_path)

