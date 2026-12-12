"""The per-aircraft base mode of a MOZA flight base with Force Sensing, and
the vibrations it plays through MOZA's SDK in Force Sensing.

Runs against a fake SDK that models a base's parameters and records its
commands, so the rules are checked without MOZA's DLL or hardware.
"""
import ctypes
import logging
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest

import telemffb.globals as G
from telemffb import utils
from telemffb.hw import moza_base_mode, moza_effect_channel, moza_sdk
from telemffb.hw.ffb_dinput import DInputEffectHandle, DInputFFBDevice
from telemffb.hw.ffb_rhino import EFFECT_CONSTANT, EFFECT_SINE, EFFECT_SPRING, HapticEffect
from telemffb.hw.moza_base_mode import (DINPUT, FORCE_SENSING, MOZA_VENDOR_ID,
                                        PARAM_FFB_SOURCE, PARAM_FORCE_MODE, PARAM_VIBRATION,
                                        MozaBaseModeController)
from telemffb.hw.moza_effect_channel import COMMANDS, PARAM_TORQUE, MozaEffectChannel
from telemffb.hw.moza_sdk import VT_UINT
from telemffb.SettingsManager import SpringModeEnum
from tests.test_ffb_dinput import FakeDIBridge
from tests.test_tap_mode_visibility import make_mgr

AB9 = 0x1000
AB6 = 0x1002

NEW, PERIODIC, OPERATION, CONTROL = (COMMANDS[k][0] for k in ('new', 'periodic', 'operation', 'control'))
RESET, START_CALC = [2], [1]


class FakeSdk:
    """A DeviceService with flight bases; each base has the parameters given.
    Command ids are the command names."""

    def __init__(self, bases, commands=True):
        # bases: list of (product_id, {parameter name: value})
        self.bases = bases
        self.commands = dict(COMMANDS.values()) if commands else {}
        self.writes = []
        self.sent = []          # (command name, [argument values])
        self.fetches = 0
        self.ignore_writes = False
        self.refused = set()

    def flight_bases(self):
        return [(i, MOZA_VENDOR_ID, pid, f"base {i}") for i, (pid, _) in enumerate(self.bases)]

    def open(self, device_id):
        return device_id + 1

    def close(self, handle):
        pass

    def _params(self, handle):
        return self.bases[handle - 1][1]

    def parameter_id(self, handle, name):
        return name if name in self._params(handle) else None

    def read(self, handle, parameter_id):
        return VT_UINT, self._params(handle)[parameter_id]

    def write(self, handle, parameter_id, value_type, value):
        self.writes.append((parameter_id, value))
        if not self.ignore_writes and parameter_id not in self.refused:
            self._params(handle)[parameter_id] = value
        return 0

    def command_info(self, handle, name):
        return (name, self.commands[name]) if name in self.commands else None

    def send_sync(self, handle, command_id, args, timeout_ms=300):
        values = [v for _, v in args]
        self.sent.append((command_id, values))
        return 0, (values[1] if command_id == NEW else None)

    def send(self, handle, command_id, args):
        self.sent.append((command_id, [v for _, v in args]))
        return 0

    def fetch(self, handle, parameter_id):
        self.fetches += 1
        return 0

    def shutdown(self):
        pass

    def of(self, command):
        return [values for name, values in self.sent if name == command]


#: the base's own Force Sensing settings, as MOZA Cockpit left them
OWN_SETTINGS = {
    **{f'Main_SteerForceSensingForceLimit_{side}_{axis}': 50 for side in ('Pos', 'Neg') for axis in 'XY'},
    **{f'Main_SteerForceSensingForceDeadzone_{side}_{axis}': 5 for side in ('Pos', 'Neg') for axis in 'XY'},
    **{f'Main_SteerForceSensingTravelLimit_{side}_{axis}': 0 for side in ('Pos', 'Neg') for axis in 'XY'},
    PARAM_VIBRATION: 1,
}


def ab9(force_mode=0, ffb_source=1, settings=True):
    params = {PARAM_FORCE_MODE: force_mode, PARAM_FFB_SOURCE: ffb_source, PARAM_TORQUE: 0}
    if settings:
        params.update(OWN_SETTINGS)
    return (AB9, params)


def ab6(ffb_source=1):
    return (AB6, {PARAM_FFB_SOURCE: ffb_source, PARAM_TORQUE: 0})


class FakeDevice:
    def __init__(self, product_id, vendor_id=MOZA_VENDOR_ID):
        self.info = SimpleNamespace(vendor_id=vendor_id, product_id=product_id)
        self.recoveries = 0
        self.drops = 0

    def recover_effects(self, reason=""):
        self.recoveries += 1

    def drop_effects(self):
        self.drops += 1


@pytest.fixture
def current_device():
    saved = HapticEffect.device
    yield lambda device: setattr(HapticEffect, 'device', device)
    HapticEffect.device = saved


@pytest.fixture(autouse=True)
def no_settings_form(monkeypatch):
    monkeypatch.setattr(MozaBaseModeController, '_refresh_settings_form', staticmethod(lambda: None))


_controllers = []
_channels = []


@pytest.fixture(autouse=True)
def stop_workers():
    yield
    while _controllers:
        _controllers.pop().shutdown()
    while _channels:
        _channels.pop().close()


def make(sdk_or_factory, simulate=False):
    factory = sdk_or_factory if callable(sdk_or_factory) else (lambda: sdk_or_factory)
    controller = MozaBaseModeController(sdk_factory=factory, on_main_thread=lambda f: f(),
                                        simulate_force_sensing=simulate)
    _controllers.append(controller)
    return controller


def settle(controller):
    assert controller.wait_idle(5.0)


def opened(controller, device, current_device):
    current_device(device)
    controller.note_device_opened(device)
    settle(controller)


def in_mode(sdk, mode, current_device):
    controller = make(sdk)
    device = FakeDevice(AB9)
    opened(controller, device, current_device)
    controller.request_mode(mode)
    settle(controller)
    return controller, device


def wait_for(condition, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


# ---- base mode ----------------------------------------------------------


def test_an_ab9_is_offered_the_setting(current_device):
    controller = make(FakeSdk([ab9()]))
    opened(controller, FakeDevice(AB9), current_device)
    assert controller.offered()


def test_a_base_without_force_sensing_is_not(current_device):
    controller = make(FakeSdk([ab6()]))
    opened(controller, FakeDevice(AB6), current_device)
    assert not controller.offered()


def test_another_maker_is_never_probed(current_device):
    sdk = FakeSdk([ab9()])
    controller = make(sdk)
    opened(controller, FakeDevice(AB9, vendor_id=0x3416), current_device)
    assert not controller.offered()
    assert sdk.writes == []


def test_the_setting_leaves_with_the_device(current_device):
    controller = make(FakeSdk([ab9()]))
    opened(controller, FakeDevice(AB9), current_device)
    current_device(object())
    assert not controller.offered()


def test_switching_to_force_sensing_lets_the_base_take_sdk_effects(current_device):
    sdk = FakeSdk([ab9(force_mode=0, ffb_source=1)])
    _, device = in_mode(sdk, FORCE_SENSING, current_device)
    assert sdk.writes == [(PARAM_FORCE_MODE, 1), (PARAM_FFB_SOURCE, 2)]
    assert device.recoveries == 0


def test_a_source_that_takes_sdk_effects_is_kept(current_device):
    sdk = FakeSdk([ab9(force_mode=0, ffb_source=0)])
    in_mode(sdk, FORCE_SENSING, current_device)
    assert sdk.writes == [(PARAM_FORCE_MODE, 1)]


def test_switching_back_restores_directinput_and_the_effects(current_device):
    sdk = FakeSdk([ab9(force_mode=1, ffb_source=2)])
    _, device = in_mode(sdk, DINPUT, current_device)
    assert sdk.writes == [(PARAM_FORCE_MODE, 0), (PARAM_FFB_SOURCE, 1)]
    assert device.recoveries == 1


def test_a_base_already_in_directinput_is_left_alone(current_device):
    sdk = FakeSdk([ab9(force_mode=0, ffb_source=0)])
    _, device = in_mode(sdk, DINPUT, current_device)
    assert sdk.writes == []
    assert sdk.sent == []
    assert device.recoveries == 0


def test_a_mode_requested_before_the_probe_answers_is_applied(current_device):
    sdk = FakeSdk([ab9(force_mode=0)])
    controller = make(sdk)
    controller.request_mode('FORCE_SENSING')
    opened(controller, FakeDevice(AB9), current_device)
    assert sdk.bases[0][1][PARAM_FORCE_MODE] == 1


def test_a_reopened_base_gets_its_mode_again(current_device):
    sdk = FakeSdk([ab9(force_mode=0)])
    controller, device = in_mode(sdk, FORCE_SENSING, current_device)
    sdk.bases[0][1][PARAM_FORCE_MODE] = 0          # power-cycled into its own mode
    opened(controller, device, current_device)
    assert sdk.bases[0][1][PARAM_FORCE_MODE] == 1
    assert controller.effect_channel(device) is not None


def test_an_unconfirmed_switch_is_tried_again(current_device, monkeypatch):
    monkeypatch.setattr(moza_base_mode, 'CONFIRM_INTERVAL_S', 0.0)
    sdk = FakeSdk([ab9(force_mode=0)])
    controller = make(sdk)
    opened(controller, FakeDevice(AB9), current_device)
    sdk.ignore_writes = True
    controller.request_mode(FORCE_SENSING)
    settle(controller)
    sdk.ignore_writes = False
    controller.request_mode(FORCE_SENSING)
    settle(controller)
    assert sdk.bases[0][1][PARAM_FORCE_MODE] == 1


def test_two_bases_of_one_model_are_not_touched(current_device):
    sdk = FakeSdk([ab9(), ab9()])
    controller = make(sdk)
    opened(controller, FakeDevice(AB9), current_device)
    controller.request_mode(FORCE_SENSING)
    settle(controller)
    assert not controller.offered()
    assert sdk.writes == []


def test_a_base_the_sdk_cannot_see_is_a_warning(current_device, caplog):
    controller = make(FakeSdk([]))
    with caplog.at_level(logging.INFO):
        opened(controller, FakeDevice(AB9), current_device)
    assert not controller.offered()
    assert logging.WARNING in [r.levelno for r in caplog.records]


def test_no_sdk_means_no_setting(current_device):
    def missing():
        raise FileNotFoundError("MOZA_SDK.dll not found")
    controller = make(missing)
    opened(controller, FakeDevice(AB9), current_device)
    assert not controller.offered()


def test_exit_returns_a_force_sensing_base_to_directinput(current_device):
    sdk = FakeSdk([ab9(force_mode=0, ffb_source=1)])
    controller, device = in_mode(sdk, FORCE_SENSING, current_device)
    controller.shutdown()
    assert sdk.bases[0][1][PARAM_FORCE_MODE] == 0
    assert sdk.bases[0][1][PARAM_FFB_SOURCE] == 1
    assert device.recoveries == 0


def test_exit_leaves_a_directinput_base_alone(current_device):
    sdk = FakeSdk([ab9(force_mode=0, ffb_source=1)])
    controller, _ = in_mode(sdk, DINPUT, current_device)
    controller.shutdown()
    assert sdk.writes == []


# ---- vibrations in Force Sensing ----------------------------------------


def test_force_sensing_moves_the_vibrations_to_the_sdk(current_device):
    sdk = FakeSdk([ab9()])
    controller, device = in_mode(sdk, FORCE_SENSING, current_device)
    assert controller.effect_channel(device) is not None
    assert sdk.of(CONTROL) == [RESET, START_CALC]
    assert device.drops == 1


def test_directinput_mode_keeps_the_vibrations_on_directinput(current_device):
    sdk = FakeSdk([ab9()])
    controller, device = in_mode(sdk, DINPUT, current_device)
    assert controller.effect_channel(device) is None


def test_another_device_gets_no_channel(current_device):
    controller, _ = in_mode(FakeSdk([ab9()]), FORCE_SENSING, current_device)
    assert controller.effect_channel(FakeDevice(AB9)) is None


def test_back_to_directinput_returns_the_vibrations(current_device):
    sdk = FakeSdk([ab9()])
    controller, device = in_mode(sdk, FORCE_SENSING, current_device)
    vibration = controller.effect_channel(device).create_effect(EFFECT_SINE)
    controller.request_mode(DINPUT)
    settle(controller)
    assert controller.effect_channel(device) is None
    assert not vibration
    assert sdk.of(CONTROL)[-1] == RESET
    assert device.recoveries == 1


def test_a_base_without_the_effect_commands_still_switches(current_device):
    sdk = FakeSdk([ab9()], commands=False)
    controller, device = in_mode(sdk, FORCE_SENSING, current_device)
    assert sdk.bases[0][1][PARAM_FORCE_MODE] == 1
    assert controller.effect_channel(device) is None
    assert device.drops == 0


def test_the_torque_is_read_only_in_force_sensing(current_device, monkeypatch):
    monkeypatch.setattr(moza_effect_channel, 'TORQUE_READ_INTERVAL_S', 0.005)
    sdk = FakeSdk([ab9()])
    controller, _ = in_mode(sdk, FORCE_SENSING, current_device)
    assert wait_for(lambda: sdk.fetches >= 3)
    controller.request_mode(DINPUT)
    settle(controller)
    reads = sdk.fetches
    time.sleep(0.05)
    assert sdk.fetches == reads


# ---- simulated Force Sensing (debug) ------------------------------------


def simulated_ab6(current_device):
    sdk = FakeSdk([ab6(ffb_source=1)])
    controller = make(sdk, simulate=True)
    device = FakeDevice(AB6)
    opened(controller, device, current_device)
    return sdk, controller, device


def test_a_simulated_base_is_offered_the_setting(current_device):
    _, controller, _ = simulated_ab6(current_device)
    assert controller.offered()


def test_simulated_force_sensing_follows_the_aircraft(current_device):
    sdk, controller, device = simulated_ab6(current_device)
    controller.request_mode(FORCE_SENSING)
    settle(controller)
    assert controller.effect_channel(device) is not None
    assert sdk.writes == [(PARAM_FFB_SOURCE, 2)]
    controller.request_mode(DINPUT)
    settle(controller)
    assert controller.effect_channel(device) is None
    assert sdk.writes == [(PARAM_FFB_SOURCE, 2), (PARAM_FFB_SOURCE, 1)]
    assert device.recoveries == 1


def test_simulated_force_sensing_ends_at_exit(current_device):
    sdk, controller, _ = simulated_ab6(current_device)
    controller.request_mode(FORCE_SENSING)
    settle(controller)
    controller.shutdown()
    assert sdk.bases[0][1][PARAM_FFB_SOURCE] == 1


@pytest.mark.parametrize('stored, requested', [(1, True), ('1', True), ('true', True),
                                               (0, False), ('0', False), (None, False)])
def test_the_registry_value_asks_for_simulation(monkeypatch, stored, requested):
    values = {} if stored is None else {moza_base_mode.SIMULATE_REGISTRY_VALUE: stored}
    monkeypatch.setattr(moza_base_mode, 'read_all_system_settings', lambda: values)
    assert moza_base_mode.simulate_force_sensing_requested() is requested


def test_without_the_debug_option_nothing_is_simulated(current_device):
    sdk = FakeSdk([ab6()])
    controller = make(sdk)
    opened(controller, FakeDevice(AB6), current_device)
    controller.request_mode(FORCE_SENSING)
    settle(controller)
    assert sdk.writes == []
    assert sdk.sent == []


# ---- the SDK channel ----------------------------------------------------


def open_channel(sdk=None):
    sdk = sdk or FakeSdk([ab9()])
    channel = MozaEffectChannel()
    _channels.append(channel)
    assert channel.open(sdk, 1)
    return channel, sdk


def test_a_vibration_is_sent_in_sdk_units():
    channel, sdk = open_channel()
    effect = channel.create_effect(EFFECT_SINE)
    effect.setPeriodic(20, 0.5, 90)
    index = effect.effect_id
    assert sdk.of(PERIODIC) == [[index, 16384, 0, 0, 50, 0xFFFF, 4, 27000, 0]]


def test_a_timed_vibration_keeps_its_duration():
    channel, sdk = open_channel()
    effect = channel.create_effect(EFFECT_SINE)
    effect.setPeriodic(10, 1.0, 0, duration=40)
    assert sdk.of(PERIODIC)[-1][1:6] == [32767, 0, 0, 100, 40]


def test_an_unchanged_vibration_is_not_sent_again():
    channel, sdk = open_channel()
    effect = channel.create_effect(EFFECT_SINE)
    effect.setPeriodic(20, 0.5, 0)
    effect.setPeriodic(20, 0.5, 0)
    effect.setPeriodic(20, 0.25, 0)
    assert len(sdk.of(PERIODIC)) == 2


def test_a_vibration_starts_and_stops():
    channel, sdk = open_channel()
    effect = channel.create_effect(EFFECT_SINE)
    effect.start()
    assert effect.started
    effect.stop()
    assert not effect.started
    assert sdk.of(OPERATION) == [[effect.effect_id, 1], [effect.effect_id, 0]]


def test_a_freed_index_is_reused():
    channel, _ = open_channel()
    first = channel.create_effect(EFFECT_SINE)
    second = channel.create_effect(EFFECT_SINE)
    index = first.effect_id
    first.destroy()
    third = channel.create_effect(EFFECT_SINE)
    assert third.effect_id == index
    assert second.effect_id != index


def test_a_closed_channel_sends_nothing():
    channel, sdk = open_channel()
    effect = channel.create_effect(EFFECT_SINE)
    channel.close()
    sent = len(sdk.sent)
    effect.setPeriodic(20, 0.5, 0)
    effect.start()
    assert len(sdk.sent) == sent
    assert channel.create_effect(EFFECT_SINE) is None


# ---- DirectInput device -------------------------------------------------


@pytest.fixture
def dinput_device():
    return DInputFFBDevice("{FAKE-GUID}", bridge=FakeDIBridge(), poll_interval_ms=0)


def test_periodic_effects_go_to_an_open_channel(dinput_device, monkeypatch):
    vibration = object()
    channel = SimpleNamespace(create_effect=lambda effect_type: vibration)
    monkeypatch.setattr(MozaBaseModeController, 'effect_channel',
                        lambda self, device: channel if device is dinput_device else None)
    assert dinput_device.create_effect(EFFECT_SINE) is vibration
    assert isinstance(dinput_device.create_effect(EFFECT_CONSTANT), DInputEffectHandle)
    assert isinstance(dinput_device.create_effect(EFFECT_SPRING), DInputEffectHandle)


def test_dropping_the_effects_destroys_them_all(dinput_device):
    vibration = dinput_device.create_effect(EFFECT_SINE)
    spring = dinput_device.create_effect(EFFECT_SPRING)
    dinput_device.drop_effects()
    assert not vibration
    assert not spring
    assert not dinput_device.bridge.effects


@pytest.fixture
def force_sensing(dinput_device, monkeypatch):
    """``dinput_device`` with its base in Force Sensing; set False to leave it."""
    state = {'on': True}
    channel = SimpleNamespace(create_effect=lambda effect_type: None)
    monkeypatch.setattr(MozaBaseModeController, 'effect_channel',
                        lambda self, device: channel if state['on'] and device is dinput_device else None)
    return state


@pytest.mark.parametrize('effect_type, held', [
    (EFFECT_SPRING, True), (EFFECT_CONSTANT, True), (EFFECT_SINE, False),
])
def test_force_sensing_holds_all_but_periodic_effects(dinput_device, force_sensing, effect_type, held):
    assert dinput_device.holds_effect(effect_type) is held


def test_directinput_mode_holds_nothing(dinput_device, force_sensing):
    force_sensing['on'] = False
    assert not dinput_device.holds_effect(EFFECT_SPRING)


def test_a_held_effect_waits_uncreated_until_directinput(dinput_device, force_sensing, current_device):
    current_device(dinput_device)
    spring = HapticEffect().spring(0.5, 0.5)
    spring.start()
    assert not spring.started
    assert not dinput_device.bridge.effects
    force_sensing['on'] = False
    spring.start()
    assert spring.started
    assert len(dinput_device.bridge.effects) == 1


# ---- SDK log ------------------------------------------------------------


def sdk_log(text, level=2):
    data = ctypes.create_string_buffer(text.encode('utf-8'))
    ctx = moza_sdk._LogContext(level=level, message=ctypes.cast(data, ctypes.c_void_p),
                               messageSize=len(data.value))
    moza_sdk._forward_log(ctypes.pointer(ctx), None)


def sdk_levels(caplog):
    return [r.levelno for r in caplog.records if r.getMessage().startswith('MOZA SDK: ')]


ROUTINE_SDK_LINES = [
    "未处理消息 MsgType: 36864",
    r"无法读取设备服务版本，仍尝试启动，来源: 当前exe 路径: C:\Python312\MOZADeviceService.exe",
    r"设备服务启动失败，来源: 当前exe 路径: C:\Python312\MOZADeviceService.exe 错误码: 2",
    r"设备服务启动失败，来源: 当前exe/bin 路径: C:\Python312\bin\MOZADeviceService.exe 错误码: 3",
    r"设备服务版本与SDK版本不同，仍尝试启动，来源: 注册表 SDK版本: 1.0.0.13 设备服务版本: 1.1.0.29 "
    r"路径: C:\Program Files (x86)\MOZA Cockpit\bin\MOZADeviceService.exe",
]


@pytest.mark.parametrize('line', ROUTINE_SDK_LINES)
def test_routine_sdk_warnings_are_debug_only(caplog, line):
    with caplog.at_level(logging.DEBUG):
        sdk_log(line)
    assert sdk_levels(caplog) == [logging.DEBUG]


def test_a_failure_to_start_cockpits_device_service_stays_a_warning(caplog):
    with caplog.at_level(logging.DEBUG):
        sdk_log(r"设备服务启动失败，来源: 注册表 路径: C:\Program Files (x86)\MOZA Cockpit\bin\MOZADeviceService.exe")
    assert sdk_levels(caplog) == [logging.WARNING]


# ---- Trim Following in Force Sensing ------------------------------------


@pytest.mark.parametrize('mode, trim_following', [
    ('FORCE_SENSING', False), ('DINPUT_TAP', True), (None, True),
])
def test_force_sensing_turns_trim_following_off(mode, trim_following):
    params = {'trim_following': True}
    if mode is not None:
        params['spring_mode'] = mode
    assert moza_base_mode.force_sensing_overrides(params)['trim_following'] is trim_following


def test_an_aircraft_resolved_for_force_sensing_has_no_trim_following(monkeypatch):
    from telemffb import xmlutils
    from telemffb.telem import TelemManager
    settings = [{'name': 'spring_mode', 'value': 'FORCE_SENSING', 'unit': ''},
                {'name': 'trim_following', 'value': 'true', 'unit': ''}]
    monkeypatch.setattr(xmlutils, 'read_single_model', lambda *args: ('JetAircraft', 'F-16', settings))
    monkeypatch.setattr(xmlutils, 'get_active_profile_for_model', lambda *args: None)
    params, *_ = TelemManager.resolve_aircraft_config('MSFS', 'F-16', device_type='joystick')
    assert params['trim_following'] is False


# ---- the aircraft's spring mode sets the base mode ----------------------


class RecordingController:
    def __init__(self, offered=True):
        self.requested = []
        self.editor_requested = []
        self.releases = 0
        self._offered = offered

    def request_mode(self, mode, base_settings=None):
        self.requested.append(mode)
        self.base_settings = base_settings

    def request_editor_mode(self, mode, base_settings=None):
        self.editor_requested.append(mode)
        self.base_settings = base_settings

    def release_editor_mode(self):
        self.releases += 1

    def offered(self):
        return self._offered


@pytest.fixture
def base_controller(monkeypatch):
    def install(offered=True):
        controller = RecordingController(offered)
        monkeypatch.setattr(MozaBaseModeController, 'instance', classmethod(lambda cls: controller))
        return controller
    return install


@pytest.mark.parametrize('spring_mode, mode', [
    ('FORCE_SENSING', FORCE_SENSING), ('DINPUT_TAP', DINPUT), ('ADVANCED', DINPUT),
])
def test_the_spring_mode_picks_the_base_mode(base_controller, spring_mode, mode):
    from telemffb.telem.TelemManager import TelemManager
    controller = base_controller()
    TelemManager._handle_base_mode({'spring_mode': spring_mode})
    assert controller.requested == [mode]


def test_settings_without_a_spring_mode_leave_the_base_alone(base_controller):
    from telemffb.telem.TelemManager import TelemManager
    controller = base_controller()
    TelemManager._handle_base_mode({'trim_following': True})
    assert controller.requested == []


@pytest.mark.parametrize('offered, warned', [(True, False), (False, True)])
def test_force_sensing_without_a_base_for_it_is_a_warning(base_controller, caplog, offered, warned):
    from telemffb.telem.TelemManager import TelemManager
    base_controller(offered)
    with caplog.at_level(logging.WARNING):
        TelemManager._handle_base_mode({'spring_mode': 'FORCE_SENSING'})
    assert any(r.levelno == logging.WARNING for r in caplog.records) is warned


# ---- the offline settings editor sets the base mode -----------------------


def test_the_editors_mode_holds_until_the_editor_closes(current_device):
    sdk = FakeSdk([ab9(force_mode=0)])
    controller, _ = in_mode(sdk, DINPUT, current_device)
    controller.request_editor_mode(FORCE_SENSING, OVERRIDES)
    settle(controller)
    assert sdk.bases[0][1][PARAM_FORCE_MODE] == 1
    assert base_values(sdk, OVERRIDES) == OVERRIDES
    controller.release_editor_mode()
    settle(controller)
    assert sdk.bases[0][1][PARAM_FORCE_MODE] == 0
    assert base_values(sdk, OWN_SETTINGS) == OWN_SETTINGS


def test_an_aircraft_that_loads_ends_the_editors_mode(current_device):
    sdk = FakeSdk([ab9(force_mode=0)])
    controller = make(sdk)
    opened(controller, FakeDevice(AB9), current_device)
    controller.request_editor_mode(FORCE_SENSING, OVERRIDES)
    settle(controller)
    controller.request_mode(DINPUT)
    settle(controller)
    assert sdk.bases[0][1][PARAM_FORCE_MODE] == 0
    assert base_values(sdk, OWN_SETTINGS) == OWN_SETTINGS
    controller.release_editor_mode()
    settle(controller)
    assert sdk.bases[0][1][PARAM_FORCE_MODE] == 0


def test_the_editor_switches_the_base_both_ways(current_device):
    sdk = FakeSdk([ab9(force_mode=0)])
    controller = make(sdk)
    device = FakeDevice(AB9)
    opened(controller, device, current_device)
    for mode, value in ((FORCE_SENSING, 1), (DINPUT, 0), (FORCE_SENSING, 1)):
        controller.request_editor_mode(mode)
        settle(controller)
        assert sdk.bases[0][1][PARAM_FORCE_MODE] == value
    assert device.recoveries == 1


def test_closing_the_editor_with_no_aircraft_loaded_leaves_the_base(current_device):
    sdk = FakeSdk([ab9(force_mode=0)])
    controller = make(sdk)
    opened(controller, FakeDevice(AB9), current_device)
    controller.request_editor_mode(FORCE_SENSING)
    settle(controller)
    controller.release_editor_mode()
    settle(controller)
    assert sdk.bases[0][1][PARAM_FORCE_MODE] == 1


@pytest.fixture
def edited_aircraft(monkeypatch):
    from telemffb.telem import TelemManager
    resolved = []

    def resolve(sim, model, cls='', device_type=None, active_profile=None):
        resolved.append((sim, model, cls, active_profile))
        return aircraft(moza_fs_set_vibration=True, moza_fs_out_of_range_vibration=False), 'JetAircraft', model, None
    monkeypatch.setattr(TelemManager, 'resolve_aircraft_config', resolve)
    return resolved


@pytest.mark.parametrize('offered, requested', [(True, [FORCE_SENSING]), (False, [])])
def test_the_edited_aircraft_sets_the_base_mode(base_controller, edited_aircraft, offered, requested):
    from telemffb.telem import TelemManager
    controller = base_controller(offered)
    TelemManager.follow_editor_base_mode('DCS', 'F-16C_50', 'JetAircraft', active_profile='Auto User')
    assert controller.editor_requested == requested
    assert controller.requested == []
    if offered:
        assert edited_aircraft == [('DCS', 'F-16C_50', 'JetAircraft', 'Auto User')]
        assert controller.base_settings == {PARAM_VIBRATION: 0}


@pytest.fixture
def settings_form(monkeypatch, base_controller, edited_aircraft):
    from telemffb.SettingsManager import SettingsManager
    controller = base_controller()
    mgr = SettingsManager()
    mgr.update_state_vars(current_sim='DCS', current_class='JetAircraft',
                          current_aircraft_name='F-16C_50', active_profile='Auto User')
    monkeypatch.setattr(G, 'settings_mgr', mgr, raising=False)
    monkeypatch.setattr(G, 'telem_manager', SimpleNamespace(set_paused=lambda paused: None), raising=False)
    monkeypatch.setattr(G, 'device_type', 'joystick', raising=False)
    monkeypatch.setattr(G, 'current_device_config_scope', 'joystick', raising=False)
    return mgr, controller


def test_an_offline_form_sets_the_base_mode(settings_form):
    from telemffb.ui.widgets.SettingsLayout import SettingsLayout
    mgr, controller = settings_form
    mgr.go_offline()
    mgr.offline_scope = 'MODEL'
    SettingsLayout.follow_editor_base_mode()
    assert controller.editor_requested == [FORCE_SENSING]
    mgr.go_online()
    assert controller.releases == 1


@pytest.mark.parametrize('offline, scope, form_device', [
    (False, None, 'joystick'),          # online: the loaded aircraft decides
    (True, None, 'joystick'),           # offline, nothing picked yet
    (True, 'MODEL', 'pedals'),          # the form shows another instance's device
])
def test_other_forms_leave_the_base_alone(settings_form, monkeypatch, offline, scope, form_device):
    from telemffb.ui.widgets.SettingsLayout import SettingsLayout
    mgr, controller = settings_form
    if offline:
        mgr.go_offline()
    mgr.offline_scope = scope
    monkeypatch.setattr(G, 'current_device_config_scope', form_device, raising=False)
    SettingsLayout.follow_editor_base_mode()
    assert controller.editor_requested == []


def test_a_requested_mode_without_a_moza_base_loads_no_sdk():
    loads = []
    controller = make(lambda: loads.append(1) or FakeSdk([ab9()]))
    controller.request_mode(FORCE_SENSING)
    settle(controller)
    assert loads == []


# ---- the spring mode list -----------------------------------------------


@pytest.fixture
def spring_modes(monkeypatch, base_controller):
    def resolve(sim, enum_list, offered=True, current_value=None, **tap_flags):
        base_controller(offered)
        mgr = make_mgr(sim, monkeypatch, **tap_flags)
        return mgr.resolve_enum_list(enum_list, current_value=current_value)
    return resolve


def test_force_sensing_is_offered_for_a_base_that_has_it(spring_modes):
    assert SpringModeEnum.FORCE_SENSING in spring_modes('MSFS', 'MSFS_XP_JOYSTICK_SPRING_MODE')


def test_force_sensing_is_not_offered_for_another_device(spring_modes):
    assert SpringModeEnum.FORCE_SENSING not in spring_modes(
        'MSFS', 'MSFS_XP_JOYSTICK_SPRING_MODE', offered=False)


@pytest.mark.parametrize('tap_flags, offered', [({'enableTapDCS': True}, True), ({}, False)])
def test_force_sensing_needs_the_tap_where_the_game_plays_its_own_effects(spring_modes, tap_flags, offered):
    modes = spring_modes('DCS', 'DCS_IL2_JOYSTICK_SPRING_MODE', **tap_flags)
    assert (SpringModeEnum.FORCE_SENSING in modes) is offered


def test_a_stored_force_sensing_stays_in_the_list(spring_modes):
    assert SpringModeEnum.FORCE_SENSING in spring_modes(
        'DCS', 'DCS_IL2_JOYSTICK_SPRING_MODE', offered=False, current_value='FORCE_SENSING')


# ---- settings form in Force Sensing -------------------------------------


def row(name, effecttype='', prereq='', datatype='bool'):
    return {'name': name, 'effecttype': effecttype, 'prereq': prereq, 'datatype': datatype, 'value': 'true'}


def form(spring_mode=FORCE_SENSING):
    return [
        {**row('spring_mode', 'spring', datatype='enumlist'), 'value': spring_mode},
        row('handson_force_mode', prereq='spring_mode.FORCETRIM'),
        row('tap_effects_group', 'spring', prereq='spring_mode.DINPUT_TAP.ADVANCED.FORCE_SENSING',
            datatype='group'),
        row('tap_effect_constant', 'spring', prereq='tap_effects_group'),
        row('tap_effect_constant_gain', 'spring', prereq='tap_effect_constant'),
        row('tap_effect_periodic', 'periodic', prereq='tap_effects_group'),
        row('tap_effect_periodic_gain', 'periodic', prereq='tap_effect_periodic'),
        row('mechanical_group', datatype='group'),
        row('engine_jet_rumble_enabled', 'periodic', prereq='mechanical_group'),
        row('inertial_group', datatype='group'),
        row('deceleration_effect_enable', 'constant', prereq='inertial_group'),
        row('decel_scale_factor', 'constant', prereq='deceleration_effect_enable'),
        row('system_group', datatype='group'),
        row('keep_forces_on_pause', prereq='system_group'),
    ]


def test_force_sensing_hides_what_the_base_does_not_play():
    assert moza_base_mode.force_sensing_hidden_settings(form()) == {
        'tap_effect_constant', 'tap_effect_constant_gain',
        'inertial_group', 'deceleration_effect_enable', 'decel_scale_factor'}


@pytest.mark.parametrize('spring_mode', ['DINPUT_TAP', 'ADVANCED'])
def test_another_spring_mode_hides_nothing(spring_mode):
    assert moza_base_mode.force_sensing_hidden_settings(form(spring_mode)) == set()


def test_a_form_without_a_spring_mode_hides_nothing():
    assert moza_base_mode.force_sensing_hidden_settings(form()[1:]) == set()


# ---- the base's Force Sensing settings ------------------------------------


def aircraft(spring_mode='FORCE_SENSING', **settings):
    return {'spring_mode': spring_mode, **settings}


def both_sides(parameter, axis, value):
    return {f'{parameter}_{side}_{axis}': value for side in ('Pos', 'Neg')}


FORCE_LIMIT = 'Main_SteerForceSensingForceLimit'
OVERRIDES = {**both_sides(FORCE_LIMIT, 'Y', 60), **both_sides(FORCE_LIMIT, 'X', 80), PARAM_VIBRATION: 0}


def test_a_setting_without_its_override_sets_nothing():
    assert moza_base_mode.force_sensing_base_settings(aircraft(moza_fs_pitch_force_limit=0.6)) == {}


def test_an_override_sets_both_directions_of_each_axis():
    settings = moza_base_mode.force_sensing_base_settings(aircraft(
        moza_fs_set_force_limit=True, moza_fs_pitch_force_limit=0.6, moza_fs_roll_force_limit=0.8))
    assert settings == {**both_sides(FORCE_LIMIT, 'Y', 60), **both_sides(FORCE_LIMIT, 'X', 80)}


@pytest.mark.parametrize('kind, value, base', [
    ('force_deadzone', 0.12, 12),
    ('travel_limit', 15, 5),
    ('travel_limit', 0, -10),
    ('force_limit', 0.0, 1),
])
def test_a_setting_becomes_the_base_value(kind, value, base):
    parameter = {'force_deadzone': 'Main_SteerForceSensingForceDeadzone',
                 'travel_limit': 'Main_SteerForceSensingTravelLimit', 'force_limit': FORCE_LIMIT}[kind]
    settings = moza_base_mode.force_sensing_base_settings(aircraft(
        **{f'moza_fs_set_{kind}': True, f'moza_fs_pitch_{kind}': value, f'moza_fs_roll_{kind}': value}))
    assert settings == {**both_sides(parameter, 'Y', base), **both_sides(parameter, 'X', base)}


@pytest.mark.parametrize('vibration, base', [(True, 1), (False, 0)])
def test_the_vibration_override(vibration, base):
    settings = moza_base_mode.force_sensing_base_settings(aircraft(
        moza_fs_set_vibration=True, moza_fs_out_of_range_vibration=vibration))
    assert settings == {PARAM_VIBRATION: base}


def test_another_spring_mode_overrides_nothing():
    assert moza_base_mode.force_sensing_base_settings(aircraft(
        'DINPUT_TAP', moza_fs_set_force_limit=True, moza_fs_pitch_force_limit=0.6,
        moza_fs_roll_force_limit=0.6)) == {}


@pytest.mark.parametrize('changed, applies', [
    ({'moza_fs_roll_force_limit': 0.5}, True),
    ({'spring_mode': 'ADVANCED'}, True),
    ({'trim_following': True}, False),
])
def test_which_setting_changes_reach_the_base(changed, applies):
    assert moza_base_mode.base_mode_settings_changed(changed) is applies


def base_values(sdk, names):
    return {name: sdk.bases[0][1][name] for name in names}


def overridden(current_device, sdk=None, overrides=OVERRIDES):
    sdk = sdk or FakeSdk([ab9()])
    controller = make(sdk)
    device = FakeDevice(AB9)
    opened(controller, device, current_device)
    controller.request_mode(FORCE_SENSING, overrides)
    settle(controller)
    return sdk, controller, device


def test_force_sensing_writes_the_aircrafts_overrides(current_device):
    sdk, _, _ = overridden(current_device)
    assert base_values(sdk, OVERRIDES) == OVERRIDES


@pytest.mark.parametrize('mode', [FORCE_SENSING, DINPUT])
def test_an_aircraft_without_overrides_gives_the_base_its_own_values_back(current_device, mode):
    sdk, controller, _ = overridden(current_device)
    controller.request_mode(mode, {})
    settle(controller)
    assert base_values(sdk, OWN_SETTINGS) == OWN_SETTINGS


def test_the_own_value_is_the_one_before_the_first_override(current_device):
    sdk, controller, _ = overridden(current_device)
    controller.request_mode(FORCE_SENSING, {**OVERRIDES, **both_sides(FORCE_LIMIT, 'Y', 70)})
    settle(controller)
    controller.request_mode(DINPUT)
    settle(controller)
    assert base_values(sdk, OWN_SETTINGS) == OWN_SETTINGS


def test_exit_gives_the_base_its_own_values_back(current_device):
    sdk, controller, _ = overridden(current_device)
    controller.shutdown()
    assert base_values(sdk, OWN_SETTINGS) == OWN_SETTINGS
    assert sdk.bases[0][1][PARAM_FORCE_MODE] == 0


def test_an_unchanged_override_is_not_written_again(current_device):
    sdk, controller, _ = overridden(current_device)
    writes = len(sdk.writes)
    controller.request_mode(FORCE_SENSING, OVERRIDES)
    settle(controller)
    assert len(sdk.writes) == writes


def test_a_base_without_the_settings_only_switches_mode(current_device):
    sdk, _, _ = overridden(current_device, FakeSdk([ab9(settings=False)]))
    assert sdk.bases[0][1][PARAM_FORCE_MODE] == 1
    assert not [name for name, _ in sdk.writes if name.startswith('Main_SteerForceSensing')]


def test_a_refused_override_does_not_stop_the_switch(current_device, monkeypatch):
    monkeypatch.setattr(moza_base_mode, 'CONFIRM_INTERVAL_S', 0.0)
    sdk = FakeSdk([ab9()])
    sdk.refused = set(both_sides(FORCE_LIMIT, 'Y', 0))
    overridden(current_device, sdk)
    assert sdk.bases[0][1][PARAM_FORCE_MODE] == 1
    accepted = {**both_sides(FORCE_LIMIT, 'X', 80), PARAM_VIBRATION: 0}
    assert base_values(sdk, accepted) == accepted


def test_a_reopened_base_gets_its_overrides_again(current_device):
    sdk, controller, device = overridden(current_device)
    sdk.bases[0][1].update(OWN_SETTINGS)           # power-cycled with its own values
    opened(controller, device, current_device)
    assert base_values(sdk, OVERRIDES) == OVERRIDES
    controller.request_mode(DINPUT)
    settle(controller)
    assert base_values(sdk, OWN_SETTINGS) == OWN_SETTINGS


def test_the_spring_mode_passes_the_overrides(base_controller):
    from telemffb.telem.TelemManager import TelemManager
    controller = base_controller()
    TelemManager._handle_base_mode(aircraft(moza_fs_set_vibration=True, moza_fs_out_of_range_vibration=False))
    assert controller.base_settings == {PARAM_VIBRATION: 0}


@pytest.mark.parametrize('sim', ['DCS', 'BMS', 'IL2', 'IL2K', 'MSFS', 'XPLANE'])
def test_force_sensing_shows_the_base_settings(sim):
    root = ET.parse(Path(__file__).resolve().parents[1] / 'defaults.xml').getroot()
    rows = [{'name': d.findtext('name'), 'effecttype': d.findtext('effecttype') or '',
             'prereq': d.findtext('prereq') or '', 'datatype': d.findtext('datatype'),
             'value': d.findtext('value') or ''}
            for d in root.findall(f'defaults[{sim}="true"][joystick="true"]')]
    for r in rows:
        if r['name'] == 'spring_mode':
            r['value'] = FORCE_SENSING
    base_settings = {r['name'] for r in rows if r['name'].startswith('moza_fs_')}
    assert len(base_settings) == 12
    assert base_settings.isdisjoint(moza_base_mode.force_sensing_hidden_settings(rows))


@pytest.mark.parametrize('sim, model', [('DCS', 'F-16C_50'), ('BMS', 'F-16.*')])
def test_the_f16_carries_force_sensing_values_for_its_spring_mode(sim, model):
    root = ET.parse(Path(__file__).resolve().parents[1] / 'defaults.xml').getroot()
    params = utils.sanitize_dict({
        m.findtext('name'): m.findtext('value') for m in root.iter('models')
        if m.findtext('model') == model and m.findtext('sim') == sim
        and m.findtext('device') in ('joystick', 'any')})
    assert 'spring_mode' not in params
    params['spring_mode'] = FORCE_SENSING
    expected = {PARAM_VIBRATION: 0}
    for parameter, pitch, roll in ((FORCE_LIMIT, 60, 48),
                                   ('Main_SteerForceSensingForceDeadzone', 0, 0),
                                   ('Main_SteerForceSensingTravelLimit', 0, 0)):
        expected.update({**both_sides(parameter, 'Y', pitch), **both_sides(parameter, 'X', roll)})
    assert moza_base_mode.force_sensing_base_settings(params) == expected
