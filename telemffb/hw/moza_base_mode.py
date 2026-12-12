#
# This file is part of the TelemFFB distribution (https://github.com/walmis/TelemFFB).
# Copyright (c) 2026 Valmantas Palikša.
# Copyright (c) 2026 Micah Frisby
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

"""The per-aircraft base mode of a MOZA flight base with Force Sensing (AB9).

The joystick spring mode 'MOZA Force Sensing' puts the base in Force Sensing
for an aircraft; every other spring mode puts it in DirectInput mode.  The
mode is a parameter of the base (``Main_SteerForceMode``), reached through
MOZA's SDK; a base without that parameter has no Force Sensing mode and is
never offered the spring mode.

The base's FFB source (``Main_CtrlModeSet``) changes only with the mode.  In
Force Sensing the base ignores DirectInput effects, so the source becomes
DirectInput and SDK, and TelemFFB's periodic effects (its vibrations, the
game's tapped ones included) play through the SDK
(:class:`MozaEffectChannel`); every other effect is held, not created
(``DInputFFBDevice.holds_effect``), and their settings are hidden
(:func:`force_sensing_hidden_settings`).  A switch back to DirectInput sets
the source to DirectInput, as MOZA Cockpit's DirectInput mode does, and
re-creates TelemFFB's effects, the held ones included, since a switch drops
every effect on the base.  At exit a base in Force Sensing goes back to
DirectInput.

An aircraft in Force Sensing can override the base's own Force Sensing
settings (force limit, force dead zone and travel limit per axis, and the
out-of-range vibration; :func:`force_sensing_base_settings`).  The base's
value of each is read before TelemFFB first writes it, and written back when
an aircraft that does not override it loads, when the base leaves Force
Sensing, and at exit.

Debug: the registry value ``mozaSimulateForceSensing`` = 1 under
``HKCU/SOFTWARE/VPForce/TelemFFB`` offers the spring mode on a MOZA base
without Force Sensing and pretends its mode switches; the FFB source and the
effects follow as on a base that has it.  Read once, at the first use.

All SDK parameter work runs on one worker thread: every call waits on MOZA's
DeviceService.
"""

import logging
import threading
import weakref
from collections import defaultdict, deque
from typing import Callable, Optional

import telemffb.globals as G
from telemffb.hw import moza_sdk
from telemffb.hw.ffb_rhino import HapticEffect
from telemffb.hw.moza_effect_channel import MozaEffectChannel
from telemffb.utils.misc import schedule_on_main_thread
from telemffb.utils.settings import read_all_system_settings

MOZA_VENDOR_ID = 0x346E

DINPUT = 'DINPUT'
#: the base mode, and the name of the spring mode that asks for it
FORCE_SENSING = 'FORCE_SENSING'

PARAM_FORCE_MODE = 'Main_SteerForceMode'    # 0 Force Feedback, 1 Force Sensing
PARAM_FFB_SOURCE = 'Main_CtrlModeSet'       # 0 Telemetry, 1 DirectInput, 2 both
FORCE_MODE_VALUE = {DINPUT: 0, FORCE_SENSING: 1}
FFB_SOURCE_DINPUT = 1
FFB_SOURCE_BOTH = 2
#: the sources that play SDK effects: Telemetry and both
FFB_SOURCES_WITH_SDK = (0, FFB_SOURCE_BOTH)
FFB_SOURCE_NAMES = {FFB_SOURCE_DINPUT: 'DirectInput', FFB_SOURCE_BOTH: 'DirectInput and SDK'}

#: how often a written mode is read back before the switch counts as failed
CONFIRM_READS = 10
CONFIRM_INTERVAL_S = 0.2
#: how long exit waits for a base in Force Sensing to return to DirectInput
EXIT_RESTORE_TIMEOUT_S = 5.0
#: debug registry value: simulate Force Sensing on a base without it
SIMULATE_REGISTRY_VALUE = 'mozaSimulateForceSensing'
#: the ``<effecttype>`` of the settings whose effects a base in Force Sensing plays
FORCE_SENSING_EFFECT_TYPES = ('periodic',)

#: the base's Force Sensing settings an aircraft can override per axis:
#: (override toggle, base parameter, pitch setting, roll setting,
#: setting-to-base conversion, base range).  Pitch is the base's Y axis and
#: roll its X axis; both directions of an axis get the same value.
FORCE_SENSING_AXIS_SETTINGS = (
    ('moza_fs_set_force_limit', 'Main_SteerForceSensingForceLimit',
     'moza_fs_pitch_force_limit', 'moza_fs_roll_force_limit', lambda v: round(float(v) * 100), (1, 100)),
    ('moza_fs_set_force_deadzone', 'Main_SteerForceSensingForceDeadzone',
     'moza_fs_pitch_force_deadzone', 'moza_fs_roll_force_deadzone', lambda v: round(float(v) * 100), (0, 100)),
    # MOZA Cockpit shows 0 to 20 for the base's -10 to 10
    ('moza_fs_set_travel_limit', 'Main_SteerForceSensingTravelLimit',
     'moza_fs_pitch_travel_limit', 'moza_fs_roll_travel_limit', lambda v: round(float(v)) - 10, (-10, 10)),
)
VIBRATION_TOGGLE = 'moza_fs_set_vibration'
VIBRATION_SETTING = 'moza_fs_out_of_range_vibration'
PARAM_VIBRATION = 'Main_SteerForceSensingVibrationEnable'
#: the aircraft settings that decide what the base is set to
BASE_MODE_SETTINGS = frozenset(
    ['spring_mode', VIBRATION_TOGGLE, VIBRATION_SETTING]
    + [name for toggle, _, pitch, roll, _, _ in FORCE_SENSING_AXIS_SETTINGS for name in (toggle, pitch, roll)])


def _is_true(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() == 'true'
    return bool(value)


def simulate_force_sensing_requested() -> bool:
    """Whether the debug registry value asks for simulated Force Sensing."""
    value = read_all_system_settings().get(SIMULATE_REGISTRY_VALUE)
    return str(value).strip().lower() in ('1', 'true')


def force_sensing_selected(settings: dict) -> bool:
    """Whether an aircraft's settings (name to value) select the spring mode
    'MOZA Force Sensing'."""
    mode = settings.get('spring_mode')
    return getattr(mode, 'name', mode) == FORCE_SENSING


def force_sensing_overrides(params: dict) -> dict:
    """An aircraft's resolved settings, with Trim Following off when they put
    the base in Force Sensing.

    Trim Following moves the stick with a DirectInput spring, which the base
    ignores in Force Sensing, and offsets the axis TelemFFB sends the sim by
    where the stick should have moved to.  With the stick held still, that
    offset works against the pilot's trim.
    """
    if not force_sensing_selected(params) or not params.get('trim_following'):
        return params
    logging.info("MOZA base in Force Sensing: Trim Following is off for this aircraft")
    return {**params, 'trim_following': False}


def force_sensing_base_settings(params: dict) -> dict:
    """The base parameters an aircraft's settings override in Force Sensing,
    name to base value; empty unless its spring mode is 'MOZA Force Sensing'.
    A value outside the base's range is clamped to it."""
    if not force_sensing_selected(params):
        return {}
    values = {}
    for toggle, parameter, pitch, roll, convert, (low, high) in FORCE_SENSING_AXIS_SETTINGS:
        if not _is_true(params.get(toggle)):
            continue
        for axis, setting in (('Y', pitch), ('X', roll)):
            try:
                value = min(max(convert(params[setting]), low), high)
            except (KeyError, TypeError, ValueError):
                logging.warning(f"MOZA base: {setting} = {params.get(setting)!r} is not a number; not set")
                continue
            for side in ('Pos', 'Neg'):
                values[f'{parameter}_{side}_{axis}'] = value
    if _is_true(params.get(VIBRATION_TOGGLE)) and VIBRATION_SETTING in params:
        values[PARAM_VIBRATION] = int(_is_true(params[VIBRATION_SETTING]))
    return values


def base_mode_settings_changed(changed: dict) -> bool:
    """Whether changed aircraft settings (name to value) change what the base
    is set to."""
    return not BASE_MODE_SETTINGS.isdisjoint(changed)


def force_sensing_hidden_settings(rows: list) -> set:
    """The settings the spring mode 'MOZA Force Sensing' hides from the
    settings form: those of the effects the base does not play (by their
    ``<effecttype>``; a group is judged by what it holds, and the spring mode
    itself stays), the settings that depend on them, and the groups left
    with nothing to show.  Their values are kept for the other spring modes.
    """
    if not force_sensing_selected({row['name']: row.get('value') for row in rows}):
        return set()
    groups = {row['name'] for row in rows if row.get('datatype') == 'group'}
    hidden = {row['name'] for row in rows
              if row.get('effecttype') and row['effecttype'] not in FORCE_SENSING_EFFECT_TYPES
              and row['name'] not in groups and row['name'] != 'spring_mode'}
    if not hidden:
        return hidden
    children = defaultdict(list)
    for row in rows:
        children[(row.get('prereq') or '').partition('.')[0]].append(row['name'])
    changed = True
    while changed:
        changed = False
        for parent in list(hidden):
            for child in children.get(parent, ()):
                if child not in hidden:
                    hidden.add(child)
                    changed = True
        for group in groups:
            if group not in hidden and children.get(group) and set(children[group]) <= hidden:
                hidden.add(group)
                changed = True
    return hidden


class MozaBaseModeController:
    """Probes the MOZA base TelemFFB drives and switches its mode on request.

    ``sdk_factory`` builds the SDK binding (a test injects a fake); by default
    it loads ``MOZA_SDK.dll``.  ``simulate_force_sensing`` treats a base
    without Force Sensing as if it had it, its mode switch simulated.
    """

    _instance: Optional["MozaBaseModeController"] = None
    _instance_lock = threading.Lock()

    @classmethod
    def instance(cls) -> "MozaBaseModeController":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls(simulate_force_sensing=simulate_force_sensing_requested())
            return cls._instance

    @classmethod
    def shutdown_instance(cls):
        """Close the SDK at exit, if this process ever started it."""
        with cls._instance_lock:
            instance = cls._instance
        if instance is not None:
            instance.shutdown()

    def __init__(self, sdk_factory: Optional[Callable[[], object]] = None,
                 on_main_thread: Callable = schedule_on_main_thread,
                 simulate_force_sensing: bool = False):
        self._sdk_factory = sdk_factory or self._load_sdk
        self._simulate = simulate_force_sensing
        # the simulated mode of a base without Force Sensing
        self._simulated_mode = DINPUT
        self._on_main_thread = on_main_thread
        self._lock = threading.Condition()
        self._jobs: deque = deque()
        self._worker: Optional[threading.Thread] = None
        self._busy = False
        self._stopping = False
        self._exiting = False
        # the DirectInput device the base belongs to, and its USB product id
        self._device_ref = None
        self._product_id: Optional[int] = None
        # None while the probe has not answered
        self._supported: Optional[bool] = None
        # (mode, base settings) the loaded aircraft asks for, and the one the
        # offline settings editor asks for; the editor's wins while it is open
        self._aircraft_request: Optional[tuple] = None
        self._editor_request: Optional[tuple] = None
        self._desired: Optional[str] = None
        # the base settings the loaded aircraft overrides in Force Sensing
        self._desired_settings: dict = {}
        # the mode the base last confirmed; None after a (re)open
        self._confirmed: Optional[str] = None
        # worker-thread state
        self._sdk = None
        self._sdk_failed = False
        self._handle = None
        self._param_ids: dict = {}
        self._channel = MozaEffectChannel()
        # base setting -> (value type, value) the base had before TelemFFB
        # first wrote it; kept until written back
        self._originals: dict = {}
        self._originals_product: Optional[int] = None
        # base setting -> the value TelemFFB last confirmed on it this open
        self._written: dict = {}
        self._missing_settings: set = set()

    # ---- called from the device and the settings ----------------------------

    def note_device_opened(self, device):
        """A DirectInput device opened or re-opened (main thread).  A MOZA
        base is probed for Force Sensing; the mode in effect is applied again,
        since a power-cycled base comes back in its own mode."""
        info = getattr(device, 'info', None)
        if getattr(info, 'vendor_id', None) != MOZA_VENDOR_ID:
            return
        with self._lock:
            if self._product_id != info.product_id:
                self._supported = None
            self._device_ref = weakref.ref(device)
            self._product_id = info.product_id
            self._confirmed = None
        self._submit(self._probe)

    def offered(self) -> bool:
        """Whether the spring mode 'MOZA Force Sensing' applies: TelemFFB
        drives a MOZA base that has Force Sensing, or one whose probe has not
        answered yet."""
        with self._lock:
            device = self._device_ref() if self._device_ref else None
            return (device is not None and device is HapticEffect.device
                    and self._supported is not False)

    def request_mode(self, mode: str, base_settings: Optional[dict] = None):
        """The base mode the loaded aircraft asks for (``DINPUT`` or
        ``FORCE_SENSING``), and in Force Sensing the base settings it
        overrides (see :func:`force_sensing_base_settings`), applied once a
        MOZA base is probed.  An aircraft loads only while telemetry
        streams, so it ends any request of the offline settings editor."""
        request = self._make_request(mode, base_settings)
        if request is None:
            return
        with self._lock:
            self._aircraft_request = request
            self._editor_request = None
        self._follow_requests()

    def request_editor_mode(self, mode: str, base_settings: Optional[dict] = None):
        """As :meth:`request_mode`, for the aircraft the offline settings
        editor shows: it wins over the loaded aircraft until
        :meth:`release_editor_mode` or until an aircraft loads, so the base
        can be felt in the mode being edited, and the effect preview plays
        in it."""
        request = self._make_request(mode, base_settings)
        if request is None:
            return
        with self._lock:
            self._editor_request = request
        self._follow_requests()

    def release_editor_mode(self):
        """The offline settings editor closed: the base goes back to the mode
        of the loaded aircraft, if one asked for a mode."""
        with self._lock:
            if self._editor_request is None:
                return
            self._editor_request = None
        self._follow_requests()

    @staticmethod
    def _make_request(mode, base_settings) -> Optional[tuple]:
        mode = getattr(mode, 'name', mode)
        if mode not in FORCE_MODE_VALUE:
            logging.warning(f"MOZA base mode {mode!r} is not a known mode; ignored")
            return None
        return mode, (dict(base_settings or {}) if mode == FORCE_SENSING else {})

    def _follow_requests(self):
        with self._lock:
            request = self._editor_request or self._aircraft_request
            if request is None:
                return
            self._desired, self._desired_settings = request[0], dict(request[1])
            moza_seen = self._device_ref is not None
        if moza_seen:
            self._submit(self._apply)

    def effect_channel(self, device) -> Optional[MozaEffectChannel]:
        """Where ``device``'s periodic effects play: the SDK channel while its
        base is in Force Sensing, else None (DirectInput)."""
        ref = self._device_ref
        if self._channel.is_open and ref is not None and ref() is device:
            return self._channel
        return None

    def wait_idle(self, timeout: float) -> bool:
        """Wait until every submitted job has run; False on timeout."""
        with self._lock:
            return self._lock.wait_for(lambda: not self._jobs and not self._busy, timeout)

    def shutdown(self):
        with self._lock:
            restore = (self._confirmed == FORCE_SENSING or bool(self._originals)) and not self._stopping
            self._exiting = True
            if restore:
                self._desired = DINPUT
                self._desired_settings = {}
        if restore:
            self._submit(self._apply)
            if not self.wait_idle(EXIT_RESTORE_TIMEOUT_S):
                logging.warning("MOZA base: return to DirectInput and its own settings at exit not confirmed")
        with self._lock:
            self._stopping = True
            self._lock.notify_all()
        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=3.0)
        if self._sdk is not None:
            try:
                self._channel.close()
                if self._handle is not None:
                    self._sdk.close(self._handle)
                self._sdk.shutdown()
            except Exception:
                logging.exception("MOZA SDK shutdown failed")
            self._sdk = None
            self._handle = None

    # ---- worker -----------------------------------------------------------

    def _submit(self, job):
        with self._lock:
            if self._stopping:
                return
            if job not in self._jobs:
                self._jobs.append(job)
            self._lock.notify()
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._run, name="MozaBaseMode", daemon=True)
                self._worker.start()

    def _run(self):
        while True:
            with self._lock:
                self._busy = False
                self._lock.notify_all()
                while not self._jobs and not self._stopping:
                    self._lock.wait()
                if self._stopping:
                    return
                job = self._jobs.popleft()
                self._busy = True
            try:
                job()
            except Exception:
                logging.exception("MOZA base mode: worker job failed")

    @staticmethod
    def _load_sdk():
        path = moza_sdk.dll_path()
        if path is None:
            raise FileNotFoundError(f"{moza_sdk.DLL_NAME} not found")
        return moza_sdk.MozaSdk(path)

    def _probe(self):
        """Open the SDK base matching the DirectInput device and look for the
        Force Sensing parameter."""
        with self._lock:
            product_id = self._product_id
        supported = simulated = False
        if self._open_base(product_id):
            supported = self._param_id(PARAM_FORCE_MODE) is not None
            simulated = not supported and self._simulate
        with self._lock:
            changed = (supported or simulated) != self._supported
            self._supported = supported or simulated
        if changed:
            state = (f'simulated ({SIMULATE_REGISTRY_VALUE}), base mode follows the aircraft' if simulated
                     else 'available, base mode follows the aircraft' if supported else 'not available')
            logging.info(f"MOZA base {product_id:04X}: Force Sensing {state}")
            self._on_main_thread(self._refresh_settings_form)
        if supported or simulated:
            self._apply()

    def _open_base(self, product_id) -> bool:
        if self._handle is not None:
            self._channel.close()
            self._sdk.close(self._handle)
            self._handle = None
            self._param_ids = {}
        # a re-opened base may have been power-cycled: its settings are read
        # again before the next write
        self._written = {}
        if product_id != self._originals_product:
            self._originals = {}
            self._originals_product = product_id
        if self._sdk is None:
            if self._sdk_failed:
                return False
            try:
                self._sdk = self._sdk_factory()
                logging.info(f"MOZA SDK {getattr(self._sdk, 'version', '')} loaded")
            except Exception as e:
                self._sdk_failed = True
                logging.warning(f"MOZA SDK unavailable, no base mode switching: {e}")
                return False
        bases = [b for b in self._sdk.flight_bases()
                 if b[1] == MOZA_VENDOR_ID and b[2] == product_id]
        if not bases:
            logging.warning(f"MOZA base {product_id:04X} not found through MOZA Cockpit's device service, "
                            "so TelemFFB cannot change the base's settings: an AB9 cannot be switched "
                            "to Force Sensing. DirectInput force feedback is not affected.")
            return False
        if len(bases) > 1:
            # two bases of one model: the USB ids cannot tell which physical
            # unit is the DirectInput device, so neither is touched
            logging.info(f"MOZA SDK: {len(bases)} flight bases with product id {product_id:04X}; "
                         "no base mode switching")
            return False
        self._handle = self._sdk.open(bases[0][0])
        return self._handle is not None

    def _param_id(self, name) -> Optional[int]:
        if name not in self._param_ids:
            self._param_ids[name] = self._sdk.parameter_id(self._handle, name)
        return self._param_ids[name]

    def _apply(self):
        with self._lock:
            mode = self._desired
            settings = dict(self._desired_settings)
            ready = self._supported and self._handle is not None
            if not ready or mode is None:
                return
            exiting = self._exiting
            switch = mode != self._confirmed
        self._apply_base_settings(settings)
        if switch:
            self._apply_mode(mode, exiting)

    def _apply_mode(self, mode, exiting):
        if mode == DINPUT:
            self._channel.close()
        switched = self._switch_mode(mode)
        if switched is None:
            return
        if mode == FORCE_SENSING:
            self._set_source(FFB_SOURCE_BOTH, keep=FFB_SOURCES_WITH_SDK)
            if self._channel.open(self._sdk, self._handle):
                self._on_main_thread(self._drop_directinput_effects)
        elif switched:
            self._set_source(FFB_SOURCE_DINPUT)
            if not exiting:
                # the switch dropped every effect on the base
                self._on_main_thread(self._recover_effects)
        with self._lock:
            self._confirmed = mode

    def _switch_mode(self, mode) -> Optional[bool]:
        """Put the base in ``mode``: whether it switched, None when it did not
        report its mode or confirm the switch."""
        name = 'Force Sensing' if mode == FORCE_SENSING else 'DirectInput'
        force_id = self._param_id(PARAM_FORCE_MODE)
        if force_id is None:
            switched = self._simulated_mode != mode
            self._simulated_mode = mode
            if switched:
                logging.info(f"MOZA base switched to {name} (simulated)")
            return switched
        current = self._sdk.read(self._handle, force_id)
        if current is None:
            logging.warning("MOZA base mode: the base did not report its mode; not switched")
            return None
        value_type, value = current
        target = FORCE_MODE_VALUE[mode]
        if value == target:
            return False
        rc = self._sdk.write(self._handle, force_id, value_type, target)
        if not self._confirm(force_id, target):
            logging.warning(f"MOZA base mode: switch to {mode} not confirmed (write result {rc})")
            return None
        logging.info(f"MOZA base switched to {name}")
        return True

    def _confirm(self, parameter_id, target) -> bool:
        for _ in range(CONFIRM_READS):
            current = self._sdk.read(self._handle, parameter_id)
            if current is not None and current[1] == target:
                return True
            with self._lock:
                if self._stopping:
                    return False
                self._lock.wait(CONFIRM_INTERVAL_S)
        return False

    def _apply_base_settings(self, settings: dict):
        """Write the base settings the aircraft overrides, and write back the
        base's own value of each one it no longer overrides."""
        for name in sorted(set(settings) | set(self._originals)):
            parameter_id = self._param_id(name)
            if parameter_id is None:
                if name not in self._missing_settings:
                    self._missing_settings.add(name)
                    logging.info(f"MOZA base has no setting {name}; not overridden")
                continue
            if name not in settings:
                value_type, original = self._originals[name]
                if self._set_param(name, parameter_id, value_type, original):
                    logging.info(f"MOZA base: {name} back to its own value {original}")
                    del self._originals[name]
                    self._written.pop(name, None)
                continue
            target = settings[name]
            if self._written.get(name) == target:
                continue
            if name not in self._originals:
                current = self._sdk.read(self._handle, parameter_id)
                if current is None:
                    logging.warning(f"MOZA base: {name} not reported; not overridden")
                    continue
                self._originals[name] = current
            if self._set_param(name, parameter_id, self._originals[name][0], target):
                logging.info(f"MOZA base: {name} set to {target}")
                self._written[name] = target

    def _set_param(self, name, parameter_id, value_type, target) -> bool:
        """Write ``target`` unless the base already has it; whether the base
        confirmed it."""
        current = self._sdk.read(self._handle, parameter_id)
        if current is not None and current[1] == target:
            return True
        rc = self._sdk.write(self._handle, parameter_id, value_type, target)
        if self._confirm(parameter_id, target):
            return True
        logging.warning(f"MOZA base: {name} = {target} not confirmed (write result {rc})")
        return False

    def _set_source(self, target, keep=()):
        """Set the FFB source to ``target`` unless it is one of ``keep``."""
        source_id = self._param_id(PARAM_FFB_SOURCE)
        if source_id is None:
            return
        current = self._sdk.read(self._handle, source_id)
        if current is None or current[1] == target or current[1] in keep:
            return
        self._sdk.write(self._handle, source_id, current[0], target)
        if self._confirm(source_id, target):
            logging.info(f"MOZA base FFB source set to {FFB_SOURCE_NAMES[target]}")
        else:
            logging.warning(f"MOZA base: FFB source {FFB_SOURCE_NAMES[target]} not confirmed")

    # ---- main thread ------------------------------------------------------

    def _current_device(self):
        device = self._device_ref() if self._device_ref else None
        return device if device is not None and device is HapticEffect.device else None

    def _recover_effects(self):
        device = self._current_device()
        if device is not None:
            device.recover_effects("MOZA base mode change")

    def _drop_directinput_effects(self):
        device = self._current_device()
        if device is not None:
            device.drop_effects()

    @staticmethod
    def _refresh_settings_form():
        window = getattr(G, 'main_window', None)
        if window is not None:
            window.update_settings()
