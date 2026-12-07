"""The per-aircraft base mode of a MOZA flight base with Force Sensing.

Runs against a fake SDK that models a base's parameters, so the rules are
checked without MOZA's DLL or hardware.
"""
import ctypes
import logging
from types import SimpleNamespace

import pytest

from telemffb.hw import moza_base_mode, moza_sdk
from telemffb.hw.ffb_rhino import HapticEffect
from telemffb.hw.moza_base_mode import (DINPUT, FORCE_SENSING, MOZA_VENDOR_ID,
                                        PARAM_FFB_SOURCE, PARAM_FORCE_MODE,
                                        MozaBaseModeController)
from telemffb.hw.moza_sdk import VT_UINT
from telemffb.SettingsManager import SpringModeEnum
from tests.test_tap_mode_visibility import make_mgr

AB9 = 0x1000
AB6 = 0x1002

class FakeSdk:
    """A DeviceService with flight bases; each base has the parameters given."""

    def __init__(self, bases):
        # bases: list of (product_id, {parameter name: value})
        self.bases = bases
        self.writes = []
        self.ignore_writes = False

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
        if not self.ignore_writes:
            self._params(handle)[parameter_id] = value
        return 0

    def shutdown(self):
        pass

def ab9(force_mode=0, ffb_source=1):
    return (AB9, {PARAM_FORCE_MODE: force_mode, PARAM_FFB_SOURCE: ffb_source})


def ab6(ffb_source=1):
    return (AB6, {PARAM_FFB_SOURCE: ffb_source})


class FakeDevice:
    def __init__(self, product_id, vendor_id=MOZA_VENDOR_ID):
        self.info = SimpleNamespace(vendor_id=vendor_id, product_id=product_id)
        self.recoveries = 0

    def recover_effects(self, reason=""):
        self.recoveries += 1


@pytest.fixture
def current_device():
    saved = HapticEffect.device
    yield lambda device: setattr(HapticEffect, 'device', device)
    HapticEffect.device = saved


@pytest.fixture(autouse=True)
def no_settings_form(monkeypatch):
    monkeypatch.setattr(MozaBaseModeController, '_refresh_settings_form', staticmethod(lambda: None))


_controllers = []


@pytest.fixture(autouse=True)
def stop_workers():
    yield
    while _controllers:
        _controllers.pop().shutdown()


def make(sdk_or_factory):
    factory = sdk_or_factory if callable(sdk_or_factory) else (lambda: sdk_or_factory)
    controller = MozaBaseModeController(sdk_factory=factory, on_main_thread=lambda f: f())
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


def test_switching_to_force_sensing(current_device):
    sdk = FakeSdk([ab9(force_mode=0, ffb_source=1)])
    _, device = in_mode(sdk, FORCE_SENSING, current_device)
    assert sdk.writes == [(PARAM_FORCE_MODE, 1)]
    assert device.recoveries == 0


def test_switching_back_restores_directinput_and_the_effects(current_device):
    sdk = FakeSdk([ab9(force_mode=1, ffb_source=2)])
    _, device = in_mode(sdk, DINPUT, current_device)
    assert sdk.writes == [(PARAM_FORCE_MODE, 0), (PARAM_FFB_SOURCE, 1)]
    assert device.recoveries == 1


def test_a_base_already_in_directinput_is_left_alone(current_device):
    sdk = FakeSdk([ab9(force_mode=0, ffb_source=0)])
    _, device = in_mode(sdk, DINPUT, current_device)
    assert sdk.writes == []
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


# ---- SDK log ------------------------------------------------------------


def sdk_log(text, level=2):
    data = ctypes.create_string_buffer(text.encode('utf-8'))
    ctx = moza_sdk._LogContext(level=level, message=ctypes.cast(data, ctypes.c_void_p),
                               messageSize=len(data.value))
    moza_sdk._forward_log(ctypes.pointer(ctx), None)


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
    assert [r.levelno for r in caplog.records] == [logging.DEBUG]


def test_a_failure_to_start_cockpits_device_service_stays_a_warning(caplog):
    with caplog.at_level(logging.DEBUG):
        sdk_log(r"设备服务启动失败，来源: 注册表 路径: C:\Program Files (x86)\MOZA Cockpit\bin\MOZADeviceService.exe")
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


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
        self._offered = offered

    def request_mode(self, mode):
        self.requested.append(mode)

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
