"""DirectInput backend contract tests.

Runs DInputFFBDevice/DInputEffectHandle against FakeDIBridge, a pure-Python
stand-in for the bridge DLL, verifying: effect lifecycle, unit conversions at
the handle boundary, write coalescing, override-start downgrade, priority
slot budgeting (ranked eviction with invalidate-for-recreate), CP
emulation, and button/hat signal emission.
"""
import logging
import time

import pytest

from telemffb.hw.ffb_dinput import (
    DIB_ERR_ACQUISITION, DIB_ERR_DEVICE_FULL, DIB_ERR_DISCONNECTED,
    DIB_ERR_GENERAL, DIB_OK,
    DINPUT_CAPABILITIES,
    DibDeviceState, DibEffectParams,
    DIDeviceInfo, DInputEffectHandle, DInputFFBDevice,
)
from telemffb.hw.ffb_rhino import (
    EFFECT_CONSTANT, EFFECT_DAMPER, EFFECT_DETENT, EFFECT_FRICTION,
    EFFECT_INERTIA, EFFECT_SINE, EFFECT_SPRING, EFFECT_SPRING_ADJUSTER,
    EFFECT_SQUARE,
    FFBReport_SetCondition, FFBReport_SetEnvelope, HapticEffect,
)

pytestmark = [pytest.mark.unit]


class FakeDIBridge:
    """Pure-Python bridge double with a bounded effect pool."""

    def __init__(self, capacity=10):
        self.capacity = capacity
        self.create_error = None   # simulate e.g. DIB_ERR_ACQUISITION
        self.effects = {}          # id -> {"type": int, "params": DibEffectParams}
        self.started = set()
        self.update_calls = []     # (effect_id, params snapshot bytes)
        self.state = DibDeviceState()
        self.state.hats = 0xFFFF
        self.poll_error = None
        self.open_error = None
        # if set, EVERY native call raises this instead of doing anything -
        # models a native fault inside the DLL/driver (access violation)
        self.fault = None
        self._next_id = 1
        self.devices = [{
            "guid": "{FAKE-GUID}", "name": "Fake FFB Stick", "vid": 0x1234,
            "pid": 0x5678, "ff_axes": 2, "buttons": 12, "povs": 1,
            "sample_period_us": 1000,
            "effects": ["constant", "sine", "spring", "damper"],
        }]

    def _maybe_fault(self):
        if self.fault is not None:
            raise self.fault

    def enumerate(self):
        self._maybe_fault()
        return self.devices

    def open(self, guid):
        self._maybe_fault()
        if self.open_error:
            raise self.open_error
        return 1

    #: what dib_autocenter_state reports; default = OFF applied+verified,
    #: prior state known and ON
    autocenter = 0x1 | 0x2 | 0x4 | 0x8

    def autocenter_state(self, device):
        return self.autocenter

    #: what the fake device's force actuators report (identity-friendly)
    actuator_axes = ['X', 'Y']

    def ffb_axes(self, device):
        return list(self.actuator_axes)

    def set_axis_map(self, device, x_axis, y_axis, invert_x=0, invert_y=0):
        self.axis_map = (x_axis, y_axis, bool(invert_x), bool(invert_y))
        return 0

    def release(self, device):
        self._maybe_fault()
        self.effects.clear()
        self.started.clear()

    def device_reset(self, device):
        self._maybe_fault()
        self.reset_calls = getattr(self, 'reset_calls', 0) + 1
        self.effects.clear()
        self.started.clear()
        return DIB_OK

    def poll(self, device):
        self._maybe_fault()
        if self.poll_error:
            raise self.poll_error
        return self.state

    def _copy_params(self, params):
        return DibEffectParams.from_buffer_copy(bytes(params))

    def last_error(self):
        return "fake bridge error detail"

    def effect_create(self, device, effect_type, params):
        self._maybe_fault()
        if self.create_error is not None:
            return self.create_error
        if len(self.effects) >= self.capacity:
            return DIB_ERR_DEVICE_FULL
        effect_id = self._next_id
        self._next_id += 1
        self.effects[effect_id] = {"type": effect_type, "params": self._copy_params(params)}
        return effect_id

    def effect_update(self, effect, params):
        self._maybe_fault()
        if effect not in self.effects:
            return -2
        self.effects[effect]["params"] = self._copy_params(params)
        self.update_calls.append((effect, bytes(params)))
        return DIB_OK

    def effect_start(self, effect, iterations=1):
        self._maybe_fault()
        if effect not in self.effects:
            return -2
        self.started.add(effect)
        return DIB_OK

    def effect_stop(self, effect):
        self._maybe_fault()
        self.started.discard(effect)
        return DIB_OK

    def effect_destroy(self, effect):
        self._maybe_fault()
        self.started.discard(effect)
        self.effects.pop(effect, None)
        return DIB_OK


@pytest.fixture(autouse=True)
def _fresh_session_caps(monkeypatch):
    """Caps learned from a driver crash last the process: every test
    starts without any."""
    monkeypatch.setattr(DInputFFBDevice, '_session_effect_caps', {})
    monkeypatch.setattr(DInputFFBDevice, '_session_cap_reported', set())


@pytest.fixture
def bridge():
    return FakeDIBridge()

@pytest.fixture
def device(bridge):
    return DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)


def make_condition(axis=0, **kw):
    defaults = dict(parameterBlockOffset=axis, cpOffset=0,
                    positiveCoefficient=0, negativeCoefficient=0,
                    positiveSaturation=4096, negativeSaturation=4096)
    defaults.update(kw)
    return FFBReport_SetCondition(**defaults)


class TestDeviceBasics:
    def test_capabilities(self, device):
        caps = device.caps
        assert caps is DINPUT_CAPABILITIES
        assert caps.has_cp_telemetry           # emulated, same contract
        assert not caps.has_gains
        assert not caps.has_spring_adjuster
        assert not caps.has_axis_override
        assert not caps.has_force_telemetry
        assert device.supports_axis_override() is False

    def test_info_from_enumeration(self, device):
        assert device.info.product_string == "Fake FFB Stick"
        assert device.info.vidpid() == "1234:5678"

    def test_enumerate_maps_devices(self, bridge):
        devs = DInputFFBDevice.enumerate(bridge=bridge)
        assert len(devs) == 1
        assert isinstance(devs[0], DIDeviceInfo)
        assert devs[0].guid == "{FAKE-GUID}"
        assert devs[0].ff_axes == 2

    def test_vpforce_only_surface_is_safe(self, device):
        device.set_deadzone(100)
        device.set_gain(1, 50)
        device.send_axis_override(1, 100)
        device.clear_axis_override()
        assert device.get_gains() is None
        assert device.get_firmware_version() is None
        assert device.serial is None


class TestEffectLifecycle:
    def test_unsupported_types_return_none(self, device):
        assert device.create_effect(EFFECT_DETENT) is None
        assert device.create_effect(EFFECT_SPRING_ADJUSTER) is None

    def test_create_configure_start_stop_destroy(self, device, bridge):
        handle = device.create_effect(EFFECT_SPRING)
        assert isinstance(handle, DInputEffectHandle)
        assert bool(handle)
        assert bridge.effects[handle.effect_id]["type"] == EFFECT_SPRING

        handle.setCondition(make_condition(axis=0, positiveCoefficient=2048))
        params = bridge.effects[handle.effect_id]["params"]
        assert params.condition_x.positive_coefficient == 2048
        assert params.condition_x.active == 1

        handle.start()
        assert handle.started
        assert handle.effect_id in bridge.started

        handle.stop()
        assert not handle.started
        assert handle.effect_id not in bridge.started

        eid = handle.effect_id
        handle.destroy()
        assert not bool(handle)
        assert eid not in bridge.effects

    def test_condition_values_are_clamped(self, device, bridge):
        handle = device.create_effect(EFFECT_SPRING)
        handle.setCondition(make_condition(axis=1, positiveCoefficient=4096,
                                           cpOffset=-4096))
        params = bridge.effects[handle.effect_id]["params"]
        assert params.condition_y.positive_coefficient == 4096
        assert params.condition_y.cp_offset == -4096

    def test_zero_saturation_means_unlimited(self, device, bridge):
        """The app's condition objects default saturation to 0, which Rhino
        firmware reads as unlimited but DirectInput reads as a zero-force
        cap - the killer of all spring force in the first flight test."""
        handle = device.create_effect(EFFECT_SPRING)
        handle.setCondition(make_condition(axis=0, positiveCoefficient=4096,
                                           positiveSaturation=0,
                                           negativeSaturation=0))
        params = bridge.effects[handle.effect_id]["params"]
        assert params.condition_x.positive_saturation == 4096
        assert params.condition_x.negative_saturation == 4096

    def test_updates_are_coalesced(self, device, bridge):
        handle = device.create_effect(EFFECT_SPRING)
        cond = make_condition(axis=0, positiveCoefficient=1000)
        handle.setCondition(cond)
        n = len(bridge.update_calls)
        handle.setCondition(make_condition(axis=0, positiveCoefficient=1000))
        assert len(bridge.update_calls) == n  # identical params: no transport
        handle.setCondition(make_condition(axis=0, positiveCoefficient=2000))
        assert len(bridge.update_calls) == n + 1

    def test_constant_force_conversion(self, device, bridge):
        handle = device.create_effect(EFFECT_CONSTANT)
        handle.setConstantForce(0.5, 90)
        params = bridge.effects[handle.effect_id]["params"]
        assert params.constant_magnitude == 2048
        assert params.direction_deg == 90
        handle.setConstantForce(-1.0, 450)  # direction wraps
        params = bridge.effects[handle.effect_id]["params"]
        assert params.constant_magnitude == -4096
        assert params.direction_deg == 90

    def test_periodic_conversion(self, device, bridge):
        handle = device.create_effect(EFFECT_SINE)
        handle.setPeriodic(freq=20, magnitude=0.25, direction=180)
        params = bridge.effects[handle.effect_id]["params"]
        assert params.periodic_period_ms == 50   # 1000/20
        assert params.periodic_magnitude == 1024
        assert params.direction_deg == 180

    def test_envelope_mapping(self, device, bridge):
        handle = device.create_effect(EFFECT_SINE)
        env = FFBReport_SetEnvelope(attackFromForce=1024, decayToForce=512,
                                    attackTime=100, decayTime=200)
        handle.setEnvelope(env)
        params = bridge.effects[handle.effect_id]["params"]
        assert params.envelope_active == 1
        assert params.attack_level == 1024
        assert params.fade_level == 512
        assert params.attack_time_ms == 100
        assert params.fade_time_ms == 200

    def test_override_start_downgrades_to_normal_start(self, device, bridge):
        handle = device.create_effect(EFFECT_SPRING)
        handle.setCondition(make_condition(axis=0, positiveCoefficient=2048))
        handle.start(override=True)
        assert handle.started
        assert handle.effect_id in bridge.started

    def test_spring_offset_passes_through_natively(self, device, bridge):
        """Offsets render natively (portable coordinate formation is the
        bridge DLL's concern) - and CP telemetry reports the same."""
        handle = device.create_effect(EFFECT_SPRING)
        handle.setCondition(make_condition(axis=0, positiveCoefficient=4096,
                                           negativeCoefficient=4096,
                                           cpOffset=2048))
        handle.start()
        params = bridge.effects[handle.effect_id]["params"]
        assert params.condition_x.cp_offset == 2048
        device._poll_once()
        assert device.get_input().CP_XY()[0] == 0.5

    def test_zero_coefficient_condition_is_muted_device_side(self, device, bridge):
        """A playing zero-coefficient spring is not force-free on some
        hardware; zero force must render as no effect at all, resuming
        transparently when force returns."""
        handle = device.create_effect(EFFECT_SPRING)
        handle.setCondition(make_condition(axis=0, positiveCoefficient=0,
                                           negativeCoefficient=0))
        handle.start()
        assert handle.started                      # logically started
        assert handle.effect_id not in bridge.started  # muted on the device

        # force returns -> device effect resumes without an app-level start
        handle.setCondition(make_condition(axis=0, positiveCoefficient=2048))
        assert handle.effect_id in bridge.started

        # back to zero (force trim held) -> muted again
        handle.setCondition(make_condition(axis=0, positiveCoefficient=0))
        assert handle.effect_id not in bridge.started
        assert handle.started

        handle.stop()
        assert not handle.started

    def test_center_updates_flow_while_muted(self, device, bridge):
        """Force-trim flow: while the spring is muted at 0%, center updates
        must keep landing on the (stopped, not destroyed) device effect and
        on the CP telemetry, so restoring the coefficient re-engages the
        spring at the latest center."""
        handle = device.create_effect(EFFECT_SPRING)
        handle.setCondition(make_condition(axis=0, positiveCoefficient=0,
                                           cpOffset=0))
        handle.start()
        assert handle.effect_id not in bridge.started

        # center moves while muted (button held, stick moving)
        handle.setCondition(make_condition(axis=0, positiveCoefficient=0,
                                           cpOffset=1500))
        assert handle.effect_id in bridge.effects        # still downloaded
        assert bridge.effects[handle.effect_id]["params"].condition_x.cp_offset == 1500
        device._poll_once()
        assert device.get_input().CP_XY()[0] is None     # coef 0: no center reported

        # button released: coefficient restored -> plays at the muted-state center
        handle.setCondition(make_condition(axis=0, positiveCoefficient=2048,
                                           cpOffset=1500))
        assert handle.effect_id in bridge.started
        assert bridge.effects[handle.effect_id]["params"].condition_x.cp_offset == 1500
        device._poll_once()
        assert device.get_input().CP_XY()[0] == pytest.approx(1500 / 4096)

    def test_nonzero_condition_plays_normally(self, device, bridge):
        handle = device.create_effect(EFFECT_SPRING)
        handle.setCondition(make_condition(axis=0, positiveCoefficient=1000))
        handle.start()
        assert handle.effect_id in bridge.started

    def test_ffb_priority_loss_raises_error_and_recovers(self, device, bridge, caplog):
        """When a foreground app (the sim's own FFB) holds priority, effect
        creation fails continuously via the per-frame lazy re-create: the
        condition is logged at ERROR level (captured and de-duplicated by
        the exception tracker) with actionable advice and a stable message,
        effects return None cleanly, and recovery is announced when creation
        succeeds again."""
        import logging as _logging
        from telemffb.hw.ffb_dinput import DIB_ERR_ACQUISITION

        bridge.create_error = DIB_ERR_ACQUISITION
        with caplog.at_level(_logging.ERROR):
            for _ in range(5):   # five telemetry frames of retries
                assert device.create_effect(EFFECT_SPRING) is None
        blocked = [r for r in caplog.records if "FFB effects blocked" in r.message]
        assert blocked and all(r.levelno == _logging.ERROR for r in blocked)
        # both remedies must be named: turning the sim's own force feedback
        # off, and - for a tap user, where nothing will release the device
        # mid-session - starting TelemFFB first and restarting the sim
        assert "force feedback" in blocked[0].message
        assert "start TelemFFB before the sim" in blocked[0].message
        # stable message text so the exception tracker's dedup groups them
        assert len({r.message for r in blocked}) == 1

        # priority released: creation succeeds and recovery is announced
        bridge.create_error = None
        with caplog.at_level(_logging.INFO):
            handle = device.create_effect(EFFECT_SPRING)
        assert handle is not None
        assert any("FFB priority restored" in r.message for r in caplog.records)

    def test_reset_effects_invalidates_handles(self, device, bridge):
        h1 = device.create_effect(EFFECT_SPRING)
        h2 = device.create_effect(EFFECT_SINE)
        device.reset_effects()
        assert not bool(h1) and not bool(h2)
        assert not bridge.effects


class TestMonitorReadouts:
    """The two readouts the effect facade reads off every handle for the
    monitor tab; a backend without them takes the window's refresh down."""

    def test_periodic_and_constant_report_their_magnitude(self, device):
        sine = device.create_effect(EFFECT_SINE)
        assert sine.intensity is None                  # nothing written yet
        sine.setPeriodic(10.0, 0.4, 0)
        assert sine.intensity == pytest.approx(0.4)
        assert sine.axis_gains is None
        const = device.create_effect(EFFECT_CONSTANT)
        const.setConstantForce(-0.7, 180)
        assert const.intensity == pytest.approx(0.7)   # unsigned; direction is separate

    def test_conditions_report_gains_per_axis_not_an_intensity(self, device):
        spring = device.create_effect(EFFECT_SPRING)
        assert spring.intensity is None
        assert spring.axis_gains is None
        spring.setCondition(make_condition(axis=0, positiveCoefficient=2048, negativeCoefficient=-1024))
        assert spring.intensity is None
        assert spring.axis_gains == (pytest.approx(0.5), None)
        spring.setCondition(make_condition(axis=1, positiveCoefficient=4096))
        assert spring.axis_gains == (pytest.approx(0.5), pytest.approx(1.0))

    def test_the_facade_reads_them_through(self, device, monkeypatch):
        monkeypatch.setattr(HapticEffect, 'device', device)
        effect = HapticEffect()
        effect.periodic(10.0, 0.25, 0).start()
        assert effect.intensity == pytest.approx(0.25)
        assert effect.axis_gains is None
        assert effect.type_id == EFFECT_SINE


class TestSlotBudgeting:
    def test_tier0_evicts_lru_periodic(self, bridge):
        bridge.capacity = 3
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)

        spring = device.create_effect(EFFECT_SPRING)
        sine = device.create_effect(EFFECT_SINE)
        square = device.create_effect(EFFECT_SQUARE)
        sine.start()
        square.start()  # sine is now least-recently-started

        constant = device.create_effect(EFFECT_CONSTANT)  # pool full: evict
        assert constant is not None and bool(constant)
        assert not bool(sine)          # LRU periodic evicted + invalidated
        assert bool(square)            # newer cue survives
        assert bool(spring)            # force model never evicted

    def test_nothing_ranked_below_fails_cleanly(self, bridge):
        bridge.capacity = 2
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        spring = device.create_effect(EFFECT_SPRING)
        constant = device.create_effect(EFFECT_CONSTANT)
        assert spring is not None and constant is not None
        assert device.create_effect(EFFECT_CONSTANT) is None
        assert bool(spring) and bool(constant)

    def test_a_refused_force_model_effect_is_an_error(self, bridge, caplog):
        """A refused force-model effect changes what the stick does, and
        the ERROR record is what reaches the UI.  A refused cue is routine
        on a small pool and stays below that."""
        bridge.capacity = 1
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        spring = device.create_effect(EFFECT_SPRING)    # held: fills the pool
        assert spring is not None

        def levels():
            return [r.levelno for r in caplog.records]

        with caplog.at_level(logging.WARNING):
            assert device.create_effect(EFFECT_SINE) is None
            assert logging.ERROR not in levels()
            assert device.create_effect(EFFECT_CONSTANT) is None
            assert logging.ERROR in levels()

    def test_a_failed_create_is_an_error(self, bridge, caplog):
        bridge.create_error = DIB_ERR_GENERAL
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        with caplog.at_level(logging.WARNING):
            assert device.create_effect(EFFECT_SPRING) is None
        assert logging.ERROR in [r.levelno for r in caplog.records]

    def test_evicted_handle_recreates_via_haptic_effect(self, bridge):
        """The owning HapticEffect lazily re-creates an evicted cue."""
        bridge.capacity = 2
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        saved = HapticEffect.device
        HapticEffect.device = device
        try:
            cue = HapticEffect().periodic(frequency=10, magnitude=0.1, direction=0)
            cue.start()
            assert cue.started

            spring = device.create_effect(EFFECT_SPRING)   # fills the pool
            constant = device.create_effect(EFFECT_CONSTANT)  # evicts the cue
            assert constant is not None
            assert not cue.started

            cue.start()  # lazy re-create needs a free slot again
            # pool is full with tier-0 effects; periodic cannot evict tier 0
            assert not cue.started

            spring.destroy()
            cue.start()
            assert cue.started
        finally:
            HapticEffect.device = saved


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
class TestIL2KoreaForces:
    """IL-2 Korea Const/Damper record rendering (il2_ffb_forces).

    Rendered ONLY on generic DirectInput devices: on VPforce hardware the
    game renders these itself through its native DirectInput channel, and
    re-rendering would double the forces."""

    ORDINAL = 2

    def _make_instance(self, records):
        import json as _json
        import telemffb.globals as G
        from tests.framework.base import BaseTelemetryEffectTestCase
        from tests.framework.utils import TelemetryDataBuilder
        from telemffb.sim.aircrafts_il2 import Aircraft as IL2Aircraft

        case = BaseTelemetryEffectTestCase()
        case.setup_method()
        inst = case.create_aircraft_instance(IL2Aircraft, name="TestIL2")
        inst._telem_data = (TelemetryDataBuilder()
                            .with_field("FFBRecords", _json.dumps(records))
                            .build())
        G.il2_ffb_device_ordinal = self.ORDINAL
        return case, inst

    def _run(self, records, di_guid):
        import telemffb.globals as G
        saved = (G.device_di_guid, G.il2_ffb_device_ordinal)
        case, inst = self._make_instance(records)
        G.device_di_guid = di_guid
        try:
            inst.il2_ffb_forces()
            return case.mock_effects
        finally:
            G.device_di_guid, G.il2_ffb_device_ordinal = saved

    def test_const_and_damper_rendered_on_di_device(self):
        effects = self._run([
            {"axis": 0, "dev": self.ORDINAL, "type": 1, "pos": 0, "force": 0.5, "amp": 0, "freq": 0},
            {"axis": 0, "dev": self.ORDINAL, "type": 2, "pos": 0, "force": 0.25, "amp": 0, "freq": 0},
            {"axis": 1, "dev": self.ORDINAL, "type": 2, "pos": 0, "force": 0.5, "amp": 0, "freq": 0},
            {"axis": 0, "dev": 9, "type": 1, "pos": 0, "force": 1.0, "amp": 0, "freq": 0},  # other device: ignored
        ], di_guid='{GUID}')

        const = effects.dict['il2_ffb_const']
        assert const.started
        assert const._magnitude == pytest.approx(0.5)
        assert const._direction == pytest.approx(270)   # +X push (measured convention)

        damper = effects.dict['il2_ffb_damper']
        assert damper.started
        assert damper._x_coefficient == 1024            # 0.25 * 4096
        assert damper._y_coefficient == 2048            # 0.50 * 4096

    def test_not_rendered_on_vpforce_device(self):
        effects = self._run([
            {"axis": 0, "dev": self.ORDINAL, "type": 1, "pos": 0, "force": 0.5, "amp": 0, "freq": 0},
        ], di_guid=None)
        assert 'il2_ffb_const' not in effects.dict
        assert 'il2_ffb_damper' not in effects.dict

    def test_transient_zero_stops_effects(self):
        """No caching: absent/zero records mean the game stopped commanding
        the force - the effects must stop rather than repeat stale kicks."""
        effects = self._run([], di_guid='{GUID}')
        assert not effects.dict['il2_ffb_const'].started
        assert not effects.dict['il2_ffb_damper'].started


# the simconnect package (pulled in via TelemManager) leaks a file handle at
# import time; keep its ResourceWarning from failing these tests
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
class TestCapabilityGating:
    """App-side gates read HapticEffect.device.caps: VPforce-only features
    must switch off cleanly when a DirectInput device is attached."""

    def _swap_device(self, device):
        saved = HapticEffect.device
        HapticEffect.device = device
        return saved

    def test_vpconf_and_gains_gate(self, device):
        from telemffb.telem.TelemManager import TelemManager
        saved = self._swap_device(device)
        try:
            assert TelemManager._device_has_gains() is False
        finally:
            HapticEffect.device = saved

    def test_vpforce_mock_keeps_gains(self):
        from telemffb.telem.TelemManager import TelemManager
        from tests.framework.base import MockFFBDevice
        saved = self._swap_device(MockFFBDevice())
        try:
            assert TelemManager._device_has_gains() is True
        finally:
            HapticEffect.device = saved

    def test_gforce_offset_mode_flags_error_on_di_device(self):
        """The Advanced G-Force gate is per OUTPUT MODE: 'offset' (spring
        adjuster) flags an error on a DI device, 'constant' passes - the
        Advanced curve itself is device-neutral.  (Advanced SPRING mode needs
        no gate on MSFS/XP: its implementation there is plain-spring gain
        shaping; the adjuster-based ac_modify_game_spring is DCS/IL-2 only.)"""
        from tests.framework.base import BaseTelemetryEffectTestCase
        from tests.framework.utils import TelemetryDataBuilder
        from telemffb.sim.msfs_xp.Aircraft import Aircraft
        from telemffb.SettingsManager import GEffectModeEnum

        case = BaseTelemetryEffectTestCase()
        case.setup_method()
        try:
            inst = case.create_aircraft_instance(
                Aircraft, name="TestPlane", _test_sim_is_msfs=True,
                _test_device_type="joystick")
            inst.gforce_effect_mode = GEffectModeEnum.ADVANCED
            inst._telem_data = (TelemetryDataBuilder().on_ground(False)
                                .with_airspeed(50.0)
                                .with_field("FFBType", "joystick").build())

            class _DIDevice:
                from telemffb.hw.ffb_dinput import DINPUT_CAPABILITIES as caps

            saved = HapticEffect.device
            HapticEffect.device = _DIDevice()
            try:
                inst.gforce_effect_adv_curve = {"mode": "offset", "scale": 1}
                assert inst._GForceEffectMixIn__check_firmware_support() is False
                assert "offset" in inst.telem_data.error

                # end-to-end through the MRO: AdvancedSpringMixIn swallows
                # the ADVANCED+offset call expecting the (DCS-only) adjuster
                # path to run it; the MsfsXp mixin must bypass that so the
                # effect - and this gate - actually execute on MSFS/X-Plane
                inst._telem_data.error = None
                inst.ac_update_gforce_effect(inst.telem_data)
                assert inst.telem_data.error and "offset" in inst.telem_data.error

                inst._telem_data.error = None
                inst.gforce_effect_adv_curve = {"mode": "constant", "scale": 1}
                assert inst._GForceEffectMixIn__check_firmware_support() is True
                assert not inst.telem_data.error
            finally:
                HapticEffect.device = saved
        finally:
            teardown = getattr(case, 'teardown_method', None)
            if teardown:
                teardown()

    def test_native_ffb_sims_gated_on_di_device(self):
        """DCS/IL-2/BMS render native DirectInput FFB and cannot coexist
        with the bridge's exclusive acquisition: their listeners must report
        disabled while a DI device is selected, WITHOUT touching the stored
        enable settings (soft gate - reselecting VPforce restores them)."""
        from types import SimpleNamespace
        import telemffb.globals as G
        from telemffb.telem.SimTelemListener import SimTelemListener

        saved = (getattr(G, 'system_settings', None), getattr(G, 'args', None),
                 G.device_di_guid)
        G.system_settings = {'enableDCS': True, 'enableIL2': True,
                             'enableBMS': True, 'enableMSFS': True}
        G.args = SimpleNamespace(sim=None)
        try:
            listeners = {name: SimTelemListener(name)
                         for name in ('DCS', 'IL2', 'BMS', 'MSFS')}

            G.device_di_guid = None                # VPforce device
            assert all(sim.is_enabled for sim in listeners.values())

            # No sim is gated for DirectInput devices: native-FFB sims
            # (DCS/IL-2/BMS) work on a DI device with the tap/sink dinput8
            # wrapper in the game folder; without it, FFB priority loss
            # surfaces as an actionable exception-tracker error
            G.device_di_guid = '{SOME-GUID}'       # DirectInput device
            assert all(sim.is_enabled for sim in listeners.values())
        finally:
            G.system_settings, G.args, G.device_di_guid = saved

    def test_di_device_lacks_vpforce_features(self, device):
        caps = device.caps
        assert not caps.has_spring_adjuster   # Advanced Spring Override gate
        assert not caps.has_detents           # controls-lock detent gate
        assert not caps.has_firmware_version  # status bar label gate
        assert not caps.has_gains             # vpconf/configurator gate

    def test_configurator_dialog_constructs_without_gains(self, device):
        """Startup regression: MainWindow builds a ConfiguratorDialog
        unconditionally; get_gains() returning None must not crash it."""
        from PyQt6 import QtWidgets
        try:
            app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        except Exception as e:
            pytest.skip(f"cannot create QApplication: {e}")

        from telemffb.ui.dialogs.ConfiguratorDialog import ConfiguratorDialog
        saved = self._swap_device(device)
        try:
            dialog = ConfiguratorDialog(None)
            assert dialog.at_show_state is None
            dialog.cb_MasterGain.setChecked(True)   # cb_toggle path
            assert dialog.sl_MasterGain.value() == 0
            dialog.set_gains_from_object(None)      # exit reset-gains path
        finally:
            HapticEffect.device = saved

    def test_get_device_forces_none_safe(self, device, bridge):
        """Telemetry-frame regression: forceXY() is None on this backend and
        must degrade to (0, 0) instead of failing the unpack in
        aircraft_base.on_telemetry (which killed all effects in flight)."""
        from telemffb.sim.base.AircraftEffectUtilsBase import AircraftEffectUtilsBase
        device._poll_once()
        saved = self._swap_device(device)
        try:
            assert AircraftEffectUtilsBase._get_device_forces() == (0.0, 0.0)
        finally:
            HapticEffect.device = saved

    def test_vpconf_upload_gated_by_capabilities(self, device):
        """upload_vpconf_profile must no-op (no Configurator spawn) when the
        connected device has no gains."""
        import telemffb.globals as G
        from telemffb.utils import upload_vpconf_profile
        saved_caps = G.device_capabilities
        G.device_capabilities = device.caps
        try:
            # would raise/spawn on the normal path; the gate returns first
            assert upload_vpconf_profile("nonexistent.vpconf", None) is None
        finally:
            G.device_capabilities = saved_caps


class TestInputAndCPEmulation:
    def test_no_input_before_first_poll(self, device):
        assert device.get_input() is None

    def test_axis_scaling(self, device, bridge):
        bridge.state.x = 2048
        bridge.state.y = -4096
        device._poll_once()
        snapshot = device.get_input()
        assert snapshot.axisXY() == (0.5, -1.0)
        assert snapshot.rawAxisXY() == snapshot.axisXY()
        assert snapshot.axisOverrideActive() is False
        assert snapshot.forceXY() is None

    def test_cp_follows_last_spring_condition(self, device, bridge):
        handle = device.create_effect(EFFECT_SPRING)
        handle.setCondition(make_condition(axis=0, cpOffset=1024,
                                           positiveCoefficient=4096,
                                           negativeCoefficient=4096))
        device._poll_once()
        cp_x, cp_y = device.get_input().CP_XY()
        assert cp_x == 0.25
        assert cp_y is None  # no spring written on Y yet

    def test_cp_none_when_coefficient_zero(self, device, bridge):
        handle = device.create_effect(EFFECT_SPRING)
        handle.setCondition(make_condition(axis=0, cpOffset=1024,
                                           positiveCoefficient=0))
        device._poll_once()
        assert device.get_input().CP_XY()[0] is None

    def test_cp_scaled_axis(self, device, bridge):
        handle = device.create_effect(EFFECT_SPRING)
        handle.setCondition(make_condition(axis=0, cpOffset=2048,
                                           positiveCoefficient=4096,
                                           negativeCoefficient=4096))
        bridge.state.x = 4096  # full deflection, center at +0.5
        device._poll_once()
        scaled_x, _ = device.get_input().CP_scaled_axisXY()
        assert scaled_x == pytest.approx(1.0)

    def test_button_signals(self, device, bridge):
        pressed, released = [], []
        device.buttonPressed.connect(pressed.append)
        device.buttonReleased.connect(released.append)

        bridge.state.buttons = 0b101
        device._poll_once()
        bridge.state.buttons = 0b001
        device._poll_once()

        assert 0 in pressed and 2 in pressed
        assert released == [2]

    def test_hat_signals_use_rhino_encoding(self, device, bridge):
        pressed, released = [], []
        device.buttonPressed.connect(pressed.append)
        device.buttonReleased.connect(released.append)

        bridge.state.hats = 0xFFF2  # hat 0 -> position 2
        device._poll_once()
        assert pressed == [0x80 | 2]

        bridge.state.hats = 0xFFFF  # centered
        device._poll_once()
        assert released == [0x80 | 2]

    def test_snapshot_button_reads(self, device, bridge):
        bridge.state.buttons = 0b10
        bridge.state.hats = 0xFFF3
        device._poll_once()
        snapshot = device.get_input()
        assert snapshot.isButtonPressed(2)
        assert not snapshot.isButtonPressed(1)
        assert snapshot.isButtonPressed(0x80 | 3)
        assert set(snapshot.getPressedButtons()) == {2, 0x80 | 3}


class TestLoss:
    """A device loss invalidates every handle at once: nothing reaches
    the bridge through a stale id while the device is away, and no
    recovery is attempted on a handle that no longer exists."""

    def test_handles_are_invalidated_when_the_device_is_lost(self, device, bridge, monkeypatch):
        class NoTimer:
            @staticmethod
            def singleShot(*args, **kwargs):
                pass
        monkeypatch.setattr('telemffb.hw.ffb_dinput.QTimer', NoTimer)
        h = device.create_effect(EFFECT_CONSTANT)
        h.setConstantForce(0.5, 90)
        h.start()
        sent = len(bridge.update_calls)
        device._begin_reconnect()
        assert not device.connected and not h.effect_id
        for _ in range(4):                      # per-frame updates during the gap
            h.setConstantForce(0.25, 90)
        assert len(bridge.update_calls) == sent
        assert getattr(bridge, 'reset_calls', 0) == 0

    def test_a_reopened_device_gets_its_axis_map_again(self, monkeypatch):
        """DirectLink's record of a reopened device runs identity axes;
        the stored inversion is sent again on the reconnect."""
        import telemffb.globals as G
        from telemffb.hw.ffb_dinput import axis_inversion_setting_key

        class NoTimer:
            @staticmethod
            def singleShot(*args, **kwargs):
                pass
        monkeypatch.setattr('telemffb.hw.ffb_dinput.QTimer', NoTimer)
        monkeypatch.setattr(G, 'device_type', 'joystick', raising=False)
        monkeypatch.setattr(G, 'system_settings',
                            {axis_inversion_setting_key('joystick', 0x1234, 0x5678): 'y'},
                            raising=False)
        bridge = FakeDIBridge()
        bridge.actuator_axes = ['X', 'Y']
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        assert bridge.axis_map == (0, 1, False, True)
        device._begin_reconnect()
        del bridge.axis_map                     # what the reopen's fresh record holds
        device._try_reconnect()
        assert device.connected
        assert bridge.axis_map == (0, 1, False, True)


class TestShutdown:
    """Deliberate release for the live device switch: the poll and
    reconnect machinery must stop, and a queued reconnect retry must not
    re-acquire the hardware behind a new device."""

    def test_shutdown_releases_the_bridge_handle(self, bridge):
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        device.shutdown()
        assert device._handle is None

    def test_reconnect_retry_after_shutdown_is_inert(self, bridge):
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        device.shutdown()
        device._try_reconnect()          # a queued retry firing late
        assert device._handle is None    # did not re-open

    def test_poll_after_shutdown_is_inert(self, bridge):
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        device.shutdown()
        bridge.poll_error = OSError("polled a released handle")
        device.timerEvent(None)          # a queued tick firing late: no poll,
                                         # no exception, no reconnect kickoff
        assert not device._reconnecting

    def test_shutdown_is_idempotent(self, bridge):
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        device.shutdown()
        device.shutdown()
        assert device._handle is None


class TestUpdateFailureSelfHeal:
    """Some drivers silently kill downloaded effects out from under their
    handles: every update then fails forever with a generic error.  The
    handle must presume the device-side effect dead after a few consecutive
    failures and invalidate itself, so the owning HapticEffect lazily
    re-creates the effect on the next frame."""

    def _failing_handle(self, bridge):
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        handle = device.create_effect(EFFECT_CONSTANT)
        bridge.effect_update = lambda effect, params: DIB_ERR_GENERAL
        return handle

    def _fail_push(self, handle, magnitude):
        handle.params.constant_magnitude = magnitude   # defeat the hash skip
        handle._push()

    def test_persistent_update_failure_triggers_device_recovery(self, bridge):
        handle = self._failing_handle(bridge)
        for magnitude in (1, 2):
            self._fail_push(handle, magnitude)
            assert handle.effect_id                    # not yet
        self._fail_push(handle, 3)
        assert handle.effect_id == 0                   # presumed dead
        assert not handle._started
        assert getattr(bridge, 'reset_calls', 0) == 1  # device-level reset

    def test_success_resets_the_failure_count(self, bridge):
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        handle = device.create_effect(EFFECT_CONSTANT)
        good_update = bridge.effect_update
        bridge.effect_update = lambda effect, params: DIB_ERR_GENERAL
        self._fail_push(handle, 1)
        self._fail_push(handle, 2)
        bridge.effect_update = good_update
        self._fail_push(handle, 3)                     # succeeds: counter resets
        bridge.effect_update = lambda effect, params: DIB_ERR_GENERAL
        self._fail_push(handle, 4)
        self._fail_push(handle, 5)
        assert handle.effect_id                        # 2 + 2, never 3 in a row

    def test_acquisition_loss_rebuilds_at_once(self, bridge):
        """DIB_ERR_ACQUISITION is a definite report, not a suspicion to be
        counted: the first one resets the device and drops every handle."""
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        handle = device.create_effect(EFFECT_CONSTANT)
        other = device.create_effect(EFFECT_SINE)
        bridge.effect_update = lambda effect, params: DIB_ERR_ACQUISITION
        self._fail_push(handle, 1)
        assert bridge.reset_calls == 1
        assert handle.effect_id == 0 and other.effect_id == 0

    def test_a_refused_start_rebuilds_too(self, bridge):
        """The first call to meet it may be a start - an effect held
        stopped through a pause is not updated, only started."""
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        handle = device.create_effect(EFFECT_CONSTANT)
        bridge.effect_start = lambda effect, iterations=1: DIB_ERR_ACQUISITION
        handle.start()
        assert bridge.reset_calls == 1
        assert handle.effect_id == 0

    def test_a_device_that_stays_blocked_is_not_reset_every_frame(self, bridge):
        """While the device stays blocked the lazy re-create fails every
        frame, and a device reset per frame would hammer the hardware."""
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        bridge.create_error = DIB_ERR_ACQUISITION
        for _ in range(200):
            assert device.create_effect(EFFECT_CONSTANT) is None
        assert bridge.reset_calls == 1

    def test_recovery_clears_the_pacing(self, bridge):
        """Each report is answered at once; only an unbroken run of failures
        is paced, so a second one a moment later is not left waiting."""
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        bridge.create_error = DIB_ERR_ACQUISITION
        assert device.create_effect(EFFECT_CONSTANT) is None
        bridge.create_error = None
        handle = device.create_effect(EFFECT_CONSTANT)     # unblocked
        bridge.effect_update = lambda effect, params: DIB_ERR_ACQUISITION
        self._fail_push(handle, 1)                         # blocked again
        assert bridge.reset_calls == 2

    def test_a_paced_out_loss_still_drops_the_handles(self, bridge):
        """The report means every bridge id held for the device may already
        be invalid, whether or not this one is answered with a reset."""
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        failing = device.create_effect(EFFECT_CONSTANT)
        bystander = device.create_effect(EFFECT_SINE)
        device._priority_lost = True
        device._next_priority_recovery = time.monotonic() + 100
        bridge.effect_update = lambda effect, params: DIB_ERR_ACQUISITION
        self._fail_push(failing, 1)
        assert getattr(bridge, 'reset_calls', 0) == 0
        assert failing.effect_id == 0
        assert bystander.effect_id == 0

    def test_start_failures_also_heal(self, bridge):
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        handle = device.create_effect(EFFECT_CONSTANT)
        bridge.effect_start = lambda effect, iterations=1: DIB_ERR_GENERAL
        for _ in range(3):
            handle.start()
        assert handle.effect_id == 0

    def test_recovery_is_device_wide(self, bridge):
        """Dead effects come in batches and per-effect cleanup cannot be
        trusted on the drivers that cause this.  Recovery must be one
        device-level reset that invalidates EVERY handle for lazy
        re-creation, not per-effect churn."""
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        failing = device.create_effect(EFFECT_CONSTANT)
        bystander = device.create_effect(EFFECT_SINE)
        bridge.effect_update = lambda effect, params: DIB_ERR_GENERAL
        for magnitude in (1, 2, 3):
            self._fail_push(failing, magnitude)
        assert failing.effect_id == 0
        assert bystander.effect_id == 0            # everyone re-creates
        assert not bridge.effects                  # device memory wiped
        assert bridge.reset_calls == 1

    def test_recovery_bursts_are_debounced(self, bridge):
        """A burst of dead handles discovered in one frame must trigger
        exactly one reset."""
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        device.recover_effects(reason="test")
        device.recover_effects(reason="test")
        assert bridge.reset_calls == 1


class TestPumpInput:
    """pump_input is the backend-contract way for a device switch to get
    the first input snapshot while it holds the main thread.  Input
    intake ONLY: unlike the poll timer's _poll_once, no button/hat
    events - a swap must not fire button side effects mid-teardown."""

    def test_pump_populates_the_input_snapshot(self, device, bridge):
        device._last_state = None
        assert device.get_input() is None
        device.pump_input()
        assert device.get_input() is not None

    def test_pump_does_not_dispatch_button_events(self, device, bridge):
        bridge.state.buttons = 0b1             # a button held in the state
        device._last_state = None
        device._button_state = 0
        device.pump_input()
        assert device._button_state == 0       # intake only: no processing
        assert device.get_input().buttons == 0b1


class TestAutocenterHandover:
    """The device's own centering spring is switched off while TelemFFB
    holds the device (it would fight every rendered force) and restored
    at release - a device left with autocenter off is limp for other
    applications until its USB is replugged.  The switch-off is not
    guaranteed: a driver that refuses leaves its spring fighting ours,
    which looks exactly like TelemFFB rendering nothing, so it is
    reported rather than assumed."""

    def test_a_refusing_driver_is_reported(self, bridge, caplog):
        import logging as _logging
        bridge.autocenter = 0                       # OFF not applied
        with caplog.at_level(_logging.WARNING):
            DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        assert any('refused to switch its own centering spring off'
                   in r.message for r in caplog.records)

    def test_a_cooperating_driver_is_quiet(self, bridge, caplog):
        import logging as _logging
        with caplog.at_level(_logging.WARNING):
            DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        assert not [r for r in caplog.records
                    if r.levelno >= _logging.WARNING]

    def test_a_verified_switch_off_says_so(self, bridge, caplog):
        """The device confirming the property reads OFF is the only
        ground truth: the property call reported success even when a
        later force-feedback reset had quietly undone it."""
        import logging as _logging
        with caplog.at_level(_logging.INFO):
            DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        assert any('device-confirmed' in r.message for r in caplog.records)

    def test_an_unverifiable_switch_off_is_flagged_as_such(
            self, bridge, caplog):
        import logging as _logging
        bridge.autocenter = 0x1                     # applied, not verified
        with caplog.at_level(_logging.INFO):
            DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        assert any('not reported back by this driver' in r.message
                   for r in caplog.records)

    def test_an_old_bridge_reports_nothing(self, bridge, caplog):
        """Pre-0.9.2 DLLs have no such export; absence is not a fault."""
        import logging as _logging
        from telemffb.hw.ffb_dinput import DIB_ERR_UNSUPPORTED
        bridge.autocenter = DIB_ERR_UNSUPPORTED
        with caplog.at_level(_logging.INFO):
            DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        assert not any('centering spring' in r.message
                       for r in caplog.records)


class TestAxisMapResolution:
    """resolve_axis_map: TelemFFB's logical conventions are fixed (pedals
    X, collective Y, trim wheel Y, joystick untouchable) and the map
    points them at whatever axis the hardware renders force on.

    The map governs the position read as much as the force: the bridge
    reports an unmapped logical axis as zero, so a role whose input lives
    on the unmapped side sees a device that never moves."""

    def _resolve(self, *a):
        from telemffb.hw.ffb_dinput import resolve_axis_map
        return resolve_axis_map(*a)

    def test_the_joystick_never_remaps(self):
        assert self._resolve('joystick', 'RZ', ['X', 'Y', 'RZ']) is None

    def test_auto_keeps_the_roles_axis_when_the_device_has_it(self):
        assert self._resolve('pedals', 'auto', ['X', 'Y']) == ('X', 'Y')
        assert self._resolve('collective', 'auto', ['X', 'Y']) == ('X', 'Y')

    def test_auto_takes_the_sole_actuator_otherwise(self):
        """Rz-only pedals: nothing to configure, it just works."""
        assert self._resolve('pedals', 'auto', ['RZ']) == ('RZ', None)

    def test_an_explicit_choice_is_applied_as_given(self):
        """The role's other axis takes the device's leftover force axis."""
        assert self._resolve('pedals', 'Y', ['X', 'Y']) == ('Y', 'X')
        assert self._resolve('collective', 'X', ['X', 'Y']) == ('Y', 'X')

    def test_the_other_axis_takes_the_first_leftover(self):
        assert self._resolve('pedals', 'auto', ['RZ', 'SL0']) == ('RZ', 'SL0')

    def test_collective_on_a_single_axis_device(self):
        """Logical Y carries the force; logical X goes unmapped."""
        assert self._resolve('collective', 'auto', ['X']) == (None, 'X')

    def test_trim_wheel_on_an_x_only_wheel(self):
        """A racing wheel renders force on X alone.  The trim wheel role
        reads and drives logical Y, so Y is what must land on the wheel's
        axis - mapping X instead leaves the role reading a zero."""
        assert self._resolve('trimwheel', 'auto', ['X']) == (None, 'X')

    def test_trim_wheel_keeps_y_when_the_device_has_it(self):
        assert self._resolve('trimwheel', 'auto', ['X', 'Y']) == ('X', 'Y')

    def test_trim_wheel_explicit_choice_lands_on_y(self):
        assert self._resolve('trimwheel', 'RZ', ['X', 'Y', 'RZ']) == ('X', 'RZ')

    def test_no_actuator_info_means_identity(self):
        """An old DirectLink reports nothing; behave exactly as before."""
        assert self._resolve('pedals', 'auto', []) == ('X', 'Y')


class TestAxisMapApplication:
    """The resolved map is handed to DirectLink once, at open, before
    any effect exists - and identity is a no-op so old DLLs stay
    quiet."""

    def _open(self, monkeypatch, role, actuators, choice='auto',
              inverted=False):
        import telemffb.globals as G
        monkeypatch.setattr(G, 'device_type', role, raising=False)

        class S(dict):
            def get(self, name, default=None, instance=None):
                return dict.get(self, name, default)
        from telemffb.hw.ffb_dinput import (axis_setting_key,
                                            invert_setting_key)
        monkeypatch.setattr(G, 'system_settings',
                            S({axis_setting_key(role): choice,
                               invert_setting_key(role): inverted}),
                            raising=False)
        bridge = FakeDIBridge()
        bridge.actuator_axes = actuators
        DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        return bridge

    def test_rz_only_pedals_get_the_map(self, monkeypatch):
        bridge = self._open(monkeypatch, 'pedals', ['RZ'])
        assert bridge.axis_map == (5, -1, False, False)   # X->RZ, Y unmapped

    def test_identity_is_never_sent(self, monkeypatch):
        bridge = self._open(monkeypatch, 'pedals', ['X', 'Y'])
        assert not hasattr(bridge, 'axis_map')

    def test_an_explicit_choice_reaches_the_bridge(self, monkeypatch):
        bridge = self._open(monkeypatch, 'pedals', ['X', 'Y'], choice='Y')
        assert bridge.axis_map == (1, 0, False, False)   # X->Y, Y->X

    def test_a_joystick_never_sends_one(self, monkeypatch):
        bridge = self._open(monkeypatch, 'joystick', ['RZ'])
        assert not hasattr(bridge, 'axis_map')

    def test_an_x_only_wheel_as_trim_wheel_lands_on_logical_y(
            self, monkeypatch):
        """Logical Y -> device X, logical X unmapped: the wheel's position
        arrives on the axis the trim wheel role reads."""
        bridge = self._open(monkeypatch, 'trimwheel', ['X'])
        assert bridge.axis_map == (-1, 0, False, False)

    def test_trim_wheel_inversion_is_on_y(self, monkeypatch):
        bridge = self._open(monkeypatch, 'trimwheel', ['X'], inverted=True)
        assert bridge.axis_map == (-1, 0, False, True)

    def test_inversion_rides_the_map(self, monkeypatch):
        bridge = self._open(monkeypatch, 'pedals', ['RZ'], inverted=True)
        assert bridge.axis_map == (5, -1, True, False)

    def test_inversion_alone_is_reason_to_send(self, monkeypatch):
        """Identity axes but reversed direction: the map must go out."""
        bridge = self._open(monkeypatch, 'pedals', ['X', 'Y'],
                            inverted=True)
        assert bridge.axis_map == (0, 1, True, False)

    def test_collective_inverts_its_own_logical_axis(self, monkeypatch):
        bridge = self._open(monkeypatch, 'collective', ['X', 'Y'],
                            inverted=True)
        assert bridge.axis_map == (0, 1, False, True)

    def _open_with_device_inversion(self, monkeypatch, role, stored):
        import telemffb.globals as G
        from telemffb.hw.ffb_dinput import axis_inversion_setting_key
        monkeypatch.setattr(G, 'device_type', role, raising=False)

        class S(dict):
            def get(self, name, default=None, instance=None):
                return dict.get(self, name, default)
        monkeypatch.setattr(G, 'system_settings',
                            S({axis_inversion_setting_key(role, 0x1234, 0x5678): stored}),
                            raising=False)
        bridge = FakeDIBridge()
        bridge.actuator_axes = ['X', 'Y']
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        return bridge, device

    def test_the_joystick_gets_its_devices_axis_inversion(self, monkeypatch):
        bridge, device = self._open_with_device_inversion(monkeypatch, 'joystick', 'y')
        assert bridge.axis_map == (0, 1, False, True)
        device.set_axis_inversion_override((False, False))
        assert bridge.axis_map == (0, 1, False, False)
        device.set_axis_inversion_override(None)
        assert bridge.axis_map == (0, 1, False, True)

    def test_a_device_opened_for_a_role_of_its_own_ignores_the_instances(self, monkeypatch):
        """A pedals instance opening a device for a calibration gets the
        joystick's identity axes, not the pedals map."""
        import telemffb.globals as G
        monkeypatch.setattr(G, 'device_type', 'pedals', raising=False)
        monkeypatch.setattr(G, 'system_settings', {}, raising=False)
        bridge = FakeDIBridge()
        bridge.actuator_axes = ['RZ', 'X', 'Y']
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0,
                                 role='joystick')
        assert not hasattr(bridge, 'axis_map')     # identity, never sent
        assert device.force_axes() == ['RZ', 'X', 'Y']

    def test_the_calibration_override_inverts_the_logical_axis(self, monkeypatch):
        """Pedals on Rz: the override names logical X, which the bridge
        inverts on the mapped native axis."""
        import telemffb.globals as G
        monkeypatch.setattr(G, 'device_type', 'pedals', raising=False)
        monkeypatch.setattr(G, 'system_settings', {}, raising=False)
        bridge = FakeDIBridge()
        bridge.actuator_axes = ['RZ']
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        assert bridge.axis_map == (5, -1, False, False)
        device.set_axis_inversion_override((True, False))
        assert bridge.axis_map == (5, -1, True, False)
        device.set_axis_inversion_override(None)
        assert bridge.axis_map == (5, -1, False, False)

    def test_the_axis_choice_override_maps_the_roles_axis(self, monkeypatch):
        """Pedals on a two-axis device: an unsaved choice of Y puts
        logical X on native Y for the run, still two-axis, then the
        stored auto returns."""
        import telemffb.globals as G
        monkeypatch.setattr(G, 'device_type', 'pedals', raising=False)
        monkeypatch.setattr(G, 'system_settings', {}, raising=False)
        bridge = FakeDIBridge()
        bridge.actuator_axes = ['X', 'Y']
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        device.set_axis_choice_override('Y')
        assert bridge.axis_map == (1, 0, False, False)
        assert device.single_mapped_axis() is None
        device.set_axis_choice_override(None)
        assert bridge.axis_map == (0, 1, False, False)
        assert device.single_mapped_axis() is None

    def test_a_stored_value_inverts_the_logical_axes_it_names(self, monkeypatch):
        bridge, _ = self._open_with_device_inversion(monkeypatch, 'collective', 'x,y')
        assert bridge.axis_map == (0, 1, True, True)

    def _open_pedals_on_y(self, monkeypatch, settings):
        import telemffb.globals as G
        from telemffb.hw.ffb_dinput import axis_setting_key
        monkeypatch.setattr(G, 'device_type', 'pedals', raising=False)

        class S(dict):
            def get(self, name, default=None, instance=None):
                return dict.get(self, name, default)
        monkeypatch.setattr(G, 'system_settings',
                            S({axis_setting_key('pedals'): 'Y', **settings}),
                            raising=False)
        bridge = FakeDIBridge()
        bridge.actuator_axes = ['X', 'Y']
        DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        return bridge

    def test_the_joysticks_inversion_stays_with_the_joystick(self, monkeypatch):
        """The same base as pedals on its Y axis: an inversion stored for
        it as a joystick does not reach the pedals."""
        from telemffb.hw.ffb_dinput import axis_inversion_setting_key
        bridge = self._open_pedals_on_y(
            monkeypatch, {axis_inversion_setting_key('joystick', 0x1234, 0x5678): 'y'})
        assert bridge.axis_map == (1, 0, False, False)

    def test_the_devices_value_wins_over_the_role_wide_flag(self, monkeypatch):
        from telemffb.hw.ffb_dinput import axis_inversion_setting_key, invert_setting_key
        bridge = self._open_pedals_on_y(
            monkeypatch, {invert_setting_key('pedals'): True,
                          axis_inversion_setting_key('pedals', 0x1234, 0x5678): ''})
        assert bridge.axis_map == (1, 0, False, False)

    def test_a_known_native_inversion_follows_the_mapping(self, monkeypatch):
        """A known reversed native Y lands on logical X when the pedals
        are mapped onto Y."""
        from telemffb.hw import ffb_dinput
        monkeypatch.setitem(ffb_dinput.KNOWN_AXIS_INVERSIONS, (0x1234, 0x5678), 'y')
        bridge = self._open_pedals_on_y(monkeypatch, {})
        assert bridge.axis_map == (1, 0, True, False)


class TestLiveAxisMapReapply:
    """Axis/invert changes apply without a restart: the save flags every
    instance (the master directly, children over IPC), the flag lands on
    the device's own poll tick, and the device's effects are recreated -
    DirectInput fixes an effect's axes at creation, so the downloaded
    ones would otherwise keep the old map forever."""

    def _open(self, monkeypatch, role='pedals', actuators=('X', 'Y'),
              choice='auto', inverted=False):
        import telemffb.globals as G
        from telemffb.hw.ffb_dinput import (axis_setting_key,
                                            invert_setting_key)
        monkeypatch.setattr(G, 'device_type', role, raising=False)

        class S(dict):
            def get(self, name, default=None, instance=None):
                return dict.get(self, name, default)
        settings = S({axis_setting_key(role): choice,
                      invert_setting_key(role): inverted})
        monkeypatch.setattr(G, 'system_settings', settings, raising=False)
        bridge = FakeDIBridge()
        bridge.actuator_axes = list(actuators)
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge,
                                 poll_interval_ms=0)
        return bridge, device, settings

    def test_a_changed_choice_applies_on_the_next_tick(self, monkeypatch):
        from telemffb.hw.ffb_dinput import axis_setting_key
        bridge, device, settings = self._open(monkeypatch)
        assert not hasattr(bridge, 'axis_map')     # identity at open
        settings[axis_setting_key('pedals')] = 'Y'
        device.request_axis_map_reapply()
        device.timerEvent(None)
        assert bridge.axis_map == (1, 0, False, False)
        assert getattr(bridge, 'reset_calls', 0) == 1   # effects recreated

    def test_an_unchanged_map_is_a_noop(self, monkeypatch):
        bridge, device, _ = self._open(monkeypatch)
        device.request_axis_map_reapply()
        device.timerEvent(None)
        assert not hasattr(bridge, 'axis_map')
        assert getattr(bridge, 'reset_calls', 0) == 0

    def test_reverting_to_identity_is_sent(self, monkeypatch):
        from telemffb.hw.ffb_dinput import axis_setting_key
        bridge, device, settings = self._open(monkeypatch, choice='Y')
        assert bridge.axis_map == (1, 0, False, False)
        settings[axis_setting_key('pedals')] = 'auto'
        device.request_axis_map_reapply()
        device.timerEvent(None)
        assert bridge.axis_map == (0, 1, False, False)

    def test_a_live_invert_flip_applies(self, monkeypatch):
        from telemffb.hw.ffb_dinput import invert_setting_key
        bridge, device, settings = self._open(monkeypatch)
        settings[invert_setting_key('pedals')] = True
        device.request_axis_map_reapply()
        device.timerEvent(None)
        assert bridge.axis_map == (0, 1, True, False)

    def test_the_ipc_message_flags_the_device(self, monkeypatch):
        """The child side of the broadcast: flag only - the device work
        stays off the IPC thread."""
        from telemffb.hw.ffb_rhino import HapticEffect
        from telemffb.IPCNetworkThread import IPCNetworkThread

        class Spy:
            flagged = False
            def request_axis_map_reapply(self):
                self.flagged = True
        spy = Spy()
        monkeypatch.setattr(HapticEffect, 'device', spy, raising=False)
        IPCNetworkThread._handle_message(
            IPCNetworkThread.__new__(IPCNetworkThread),
            "REAPPLY_AXIS_MAP", ("127.0.0.1", 0))
        assert spy.flagged

    def test_the_save_reaches_master_and_children(self, monkeypatch):
        import telemffb.globals as G
        from telemffb.hw.ffb_rhino import HapticEffect
        from telemffb.ui.dialogs.SystemSettingsDialog import SystemSettingsDialog

        class Spy:
            flagged = False
            def request_axis_map_reapply(self):
                self.flagged = True

        class Ipc:
            sent = []
            def send_broadcast_message(self, msg):
                self.sent.append(msg)
        spy, ipc = Spy(), Ipc()
        monkeypatch.setattr(HapticEffect, 'device', spy, raising=False)
        monkeypatch.setattr(G, 'ipc_instance', ipc, raising=False)
        monkeypatch.setattr(G, 'master_instance', True, raising=False)
        monkeypatch.setattr(G, 'launched_instances', ['pedals'],
                            raising=False)
        SystemSettingsDialog._request_axis_map_reapply_everywhere()
        assert spy.flagged
        assert ipc.sent == ['REAPPLY_AXIS_MAP']


class TestForgetPlayback:
    """forget_playback (shared handle contract): while the device is
    mid-reconnect the handle's play state must be forgettable without
    touching the bridge, so HapticEffect.start()'s offline branch works
    for both backends."""

    def test_forget_playback_clears_flags_and_keeps_the_id(self, device, bridge):
        handle = device.create_effect(EFFECT_SINE)
        assert handle is not None
        handle.start()
        assert handle._started and handle._device_playing
        eid = handle.effect_id

        handle.forget_playback()

        assert handle._started is False
        assert handle._device_playing is False
        assert handle.effect_id == eid          # the slot stays named
        assert handle.started is False

    def test_haptic_start_offline_forgets_dinput_playback(self, device, bridge):
        """The AttributeError that hit every telemetry frame while a DInput
        device was mid-reconnect: the offline branch of HapticEffect.start()
        must forget the DInput handle's playback without raising."""
        handle = device.create_effect(EFFECT_SINE)
        handle.start()
        assert handle._started and handle._device_playing

        device._handle = None  # mid-reconnect: bridge handle released
        orig = HapticEffect.device
        HapticEffect.device = device
        try:
            effect = HapticEffect()
            effect._h_effect = handle
            effect.start()  # must not raise
            assert handle._started is False
            assert handle._device_playing is False
            assert handle.effect_id is not None  # the id stays
        finally:
            HapticEffect.device = orig


class TestNativeFaultRecovery:
    """A native fault inside the bridge/driver arrives at Python as an
    OSError from ctypes (an access violation in the field: the MOZA driver
    hit by a poll on one thread while an effect call ran on another).
    The device must not keep hammering the suspect state at telemetry
    rate: it invalidates every handle, asks the main thread's poll timer
    to release and re-open the device, and reports the fault once."""

    @staticmethod
    def _fault():
        return OSError("exception: access violation reading 0x0000021F8D2B0010")

    def test_update_fault_invalidates_and_requests_reopen(
            self, device, bridge, caplog):
        handle = device.create_effect(EFFECT_SINE)
        handle.start()
        assert handle._device_playing and handle.effect_id

        # a telemetry frame changes the force -> effect_update inside the
        # DLL faults natively
        bridge.fault = self._fault()
        handle.params.periodic_magnitude = 100
        with caplog.at_level(logging.ERROR):
            handle.start()                     # must not raise
        assert device._native_fault is True
        assert device._reconnect_requested is True
        assert handle.effect_id == 0           # invalidated, id no longer usable

        # the next frame tries to re-create: it faults too, but latches -
        # no second ERROR, no per-frame storm, request stays armed
        with caplog.at_level(logging.ERROR):
            handle2 = device.create_effect(EFFECT_SINE)
        assert handle2 is None
        assert device._reconnect_requested is True

        errors = [r for r in caplog.records
                  if r.levelno == logging.ERROR and "native fault" in r.getMessage()]
        assert len(errors) == 1, [r.getMessage() for r in errors]

    def test_start_fault_reports(self, device, bridge, caplog):
        handle = device.create_effect(EFFECT_SINE)
        handle._pushed_hash = bytes(handle.params)   # isolate effect_start from _push
        bridge.fault = self._fault()
        with caplog.at_level(logging.ERROR):
            handle.start()                     # must not raise
        assert device._native_fault is True
        assert device._reconnect_requested is True
        assert handle._started is False
        assert handle.effect_id == 0

    def test_stop_and_destroy_faults_report(self, device, bridge, caplog):
        handle = device.create_effect(EFFECT_SINE)
        handle.start()
        assert handle._device_playing

        bridge.fault = self._fault()
        with caplog.at_level(logging.ERROR):
            handle.stop()                      # effect_stop
        assert device._native_fault is True
        assert device._reconnect_requested is True
        assert handle._device_playing is False

        with caplog.at_level(logging.ERROR):
            handle.destroy()                   # effect_destroy; also called from __del__
        assert not handle.effect_id            # dead either way: invalidated or cleared
        assert handle._started is False

    def test_device_reset_fault_reports_and_invalidates(self, device, bridge, caplog):
        handle = device.create_effect(EFFECT_SINE)
        handle.start()

        bridge.fault = self._fault()
        with caplog.at_level(logging.ERROR):
            device.recover_effects("test")     # -> device_reset
        assert device._reconnect_requested is True
        assert handle.effect_id == 0

    def test_timer_event_drains_the_reopen_request(self, device, bridge):
        from PyQt6 import QtWidgets
        try:
            app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        except Exception as e:
            pytest.skip(f"cannot create QApplication: {e}")

        device._reconnect_requested = True
        device._native_fault = True
        device.timerEvent(None)

        assert device._reconnect_requested is False
        assert device._reconnecting is True
        assert device._handle is None
        assert device.connected is False

        bridge.fault = None                           # the driver is fine again
        device._try_reconnect()
        assert device._reconnecting is False
        assert device._handle == 1
        assert device._native_fault is False          # latch cleared by the re-open
        assert device.connected is True


class TestDIBridgeThreadSafety:
    """The real DIBridge must serialize its native calls.  ctypes releases
    the GIL around DLL calls, and the DirectInput driver behind them is not
    thread-safe - the field failure was a poll on the main thread sitting
    inside the driver while an effect call from the telemetry thread was in
    it.  The fake DLL below counts overlapping native calls."""

    def _fake_dll(self):
        class FakeDll:
            def __init__(self):
                self.active = 0
                self.overlaps = 0

            def dib_abi_version(self):
                return 1

            def dib_build_info(self, buf, n):
                return 0

            def dib_last_error(self, buf, n):
                return 0

            def _call(self, fn):
                self.active += 1
                if self.active > 1:
                    self.overlaps += 1
                time.sleep(0.002)                    # force overlap if unsynchronized
                fn()
                self.active -= 1

            def dib_enumerate(self, buf, n):
                self._call(lambda: None)
                return 0

            def dib_open(self, guid):
                self._call(lambda: None)
                return 1

            def dib_release(self, device):
                self._call(lambda: None)
                return 0

            def dib_poll(self, device, state):
                self._call(lambda: None)
                return 0

            def dib_device_reset(self, device):
                self._call(lambda: None)
                return 0

            def dib_effect_create(self, device, effect_type, params):
                self._call(lambda: None)
                return 1

            def dib_effect_update(self, effect, params):
                self._call(lambda: None)
                return 0

            def dib_effect_start(self, effect, iterations, override_start):
                self._call(lambda: None)
                return 0

            def dib_effect_stop(self, effect):
                self._call(lambda: None)
                return 0

            def dib_effect_destroy(self, effect):
                self._call(lambda: None)
                return 0

        return FakeDll()

    def test_concurrent_native_calls_never_overlap(self, monkeypatch):
        from telemffb.hw.ffb_dinput import DIBridge
        dll = self._fake_dll()
        monkeypatch.setattr(DIBridge, "_load_library", staticmethod(lambda path: dll))
        bridge = DIBridge()

        import threading

        def hammer():
            params = DibEffectParams()
            for _ in range(10):
                bridge.poll(1)
                bridge.effect_create(1, 1, params)
                bridge.effect_update(1, params)
                bridge.effect_start(1)
                bridge.effect_stop(1)

        threads = [threading.Thread(target=hammer) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert dll.overlaps == 0, f"{dll.overlaps} overlapping native calls"


class TestForceFrame:
    """A per-device correction for a base that reads force directions in
    a different frame than DirectInput's (direction = where the force
    comes from, clockwise from north).  Mirrors reflect the frame on an
    axis without touching the input reading; the rotation turns the
    direction angle.  Stored per VID:PID, applied where the params leave
    for the bridge, so the logical params stay in TelemFFB's frame."""

    #: the fake bridge's device
    KEY = 'dinput_force_frame_1234_5678'

    def _open(self, monkeypatch, frame='', role='joystick', actuators=('X', 'Y'),
              axis_choice='auto'):
        import telemffb.globals as G
        from telemffb.hw.ffb_dinput import axis_setting_key
        monkeypatch.setattr(G, 'device_type', role, raising=False)

        class S(dict):
            def get(self, name, default=None, instance=None):
                return dict.get(self, name, default)
        settings = S({self.KEY: frame, axis_setting_key(role): axis_choice})
        monkeypatch.setattr(G, 'system_settings', settings, raising=False)
        bridge = FakeDIBridge()
        bridge.actuator_axes = list(actuators)
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge,
                                 poll_interval_ms=0)
        return bridge, device, settings

    def test_a_known_device_starts_with_its_default_until_a_setting_is_stored(self, monkeypatch):
        from telemffb.hw import ffb_dinput
        from telemffb.hw.ffb_dinput import ForceFrame, resolve_force_frame
        assert resolve_force_frame(None, 0x25BB, 0x00CA) == (ForceFrame(False, True, True, 90), True)
        assert resolve_force_frame('', 0x25BB, 0x00CA) == (ForceFrame(), False)
        assert resolve_force_frame('sx', 0x25BB, 0x00CA) == (ForceFrame(True), False)
        assert resolve_force_frame(None, 0x1234, 0x5678) == (ForceFrame(), False)
        # through a device: the fake bridge's ids made known for the test
        monkeypatch.setitem(ffb_dinput.KNOWN_FORCE_FRAMES, (0x1234, 0x5678), 'sy,dr,rot90')
        _, device, _ = self._open(monkeypatch, frame=None)
        assert device.force_frame == ForceFrame(False, True, True, 90)
        _, device, _ = self._open(monkeypatch, frame='')
        assert device.force_frame.is_identity

    def test_a_known_devices_axis_inversion_is_the_default_until_stored(self, monkeypatch):
        from telemffb.hw import ffb_dinput
        from telemffb.hw.ffb_dinput import ForceFrame, resolve_axis_inversion, resolve_force_frame
        # the Brunner CLS-E MK II yoke: inversion and frame measured together
        assert resolve_axis_inversion(None, 0x25BB, 0x00D4) == ((False, True), True)
        assert resolve_force_frame(None, 0x25BB, 0x00D4) == (ForceFrame(False, True, False, 0), True)
        assert resolve_axis_inversion('', 0x25BB, 0x00D4) == ((False, False), False)
        assert resolve_axis_inversion('x', 0x25BB, 0x00D4) == ((True, False), False)
        assert resolve_axis_inversion(None, 0x1234, 0x5678) == ((False, False), False)
        # through a device: the fake bridge's ids made known for the test
        monkeypatch.setitem(ffb_dinput.KNOWN_AXIS_INVERSIONS, (0x1234, 0x5678), 'y')
        bridge, _, _ = self._open(monkeypatch)
        assert bridge.axis_map == (0, 1, False, True)

    def test_setting_round_trip(self):
        from telemffb.hw.ffb_dinput import ForceFrame
        frame = ForceFrame.from_setting('sy,dr,rot90')
        assert frame == ForceFrame(False, True, True, 90)
        assert frame.to_setting() == 'sy,dr,rot90'
        assert ForceFrame.from_setting(frame.to_setting()) == frame
        assert ForceFrame.from_setting('sy') == ForceFrame(False, True)
        assert ForceFrame.from_setting('').is_identity
        assert ForceFrame.from_setting(None).is_identity
        assert ForceFrame.from_setting('nonsense,rot45').is_identity
        assert ForceFrame().to_setting() == ''

    def test_the_earlier_tokens_mirror_springs_and_directions_together(self):
        """``mx`` / ``my`` were written when one flag did both; a stored
        value keeps the direction map it had."""
        from telemffb.hw.ffb_dinput import ForceFrame
        my = ForceFrame.from_setting('my,rot90')
        assert my == ForceFrame(False, True, True, 90)
        mx = ForceFrame.from_setting('mx')
        assert mx == ForceFrame(True, False, True, 180)
        assert [mx.direction(d) for d in (0, 90, 180, 270)] == [0, 270, 180, 90]
        assert ForceFrame.from_setting('mx,my') == ForceFrame(True, True, False, 180)

    def test_the_brunner_frame_turns_every_direction(self):
        """Mirror Y then +90: the angle a base that pushes TOWARD the
        angle, counter-clockwise from +X, must be sent to push the way
        DirectInput's angle means."""
        from telemffb.hw.ffb_dinput import ForceFrame
        frame = ForceFrame(mirror_y=True, reflect=True, rotate_deg=90)
        assert [frame.direction(d) for d in (0, 90, 180, 270)] == [270, 180, 90, 0]

    def test_a_constant_force_reaches_the_bridge_through_the_frame(self, monkeypatch):
        bridge, device, _ = self._open(monkeypatch, frame='my,rot90')
        h = device.create_effect(EFFECT_CONSTANT)
        h.setConstantForce(0.5, 180)
        sent = bridge.effects[h.effect_id]['params']
        assert sent.direction_deg == 90
        assert sent.constant_magnitude == 2048
        assert h.params.direction_deg == 180       # logical frame kept

    def test_a_mirrored_spring_swaps_its_halves_and_negates_the_center(self, monkeypatch):
        bridge, device, _ = self._open(monkeypatch, frame='my')
        h = device.create_effect(EFFECT_SPRING)
        h.setCondition(make_condition(axis=1, cpOffset=1000,
                                      positiveCoefficient=2048,
                                      negativeCoefficient=1024,
                                      positiveSaturation=3000,
                                      negativeSaturation=4096))
        h.setCondition(make_condition(axis=0, cpOffset=500,
                                      positiveCoefficient=512,
                                      negativeCoefficient=256))
        sent = bridge.effects[h.effect_id]['params']
        y = sent.condition_y
        assert (y.cp_offset, y.positive_coefficient, y.negative_coefficient,
                y.positive_saturation, y.negative_saturation) == \
            (-1000, 1024, 2048, 4096, 3000)
        x = sent.condition_x
        assert (x.cp_offset, x.positive_coefficient, x.negative_coefficient) == \
            (500, 512, 256)                        # X untouched
        # the CP emulation keeps the logical center
        assert device._spring_cp[1] == (1000, 2048)

    def test_the_standard_frame_sends_the_params_unchanged(self, monkeypatch):
        bridge, device, _ = self._open(monkeypatch)
        h = device.create_effect(EFFECT_CONSTANT)
        h.setConstantForce(0.5, 180)
        assert bytes(bridge.effects[h.effect_id]['params']) == bytes(h.params)

    def test_a_live_frame_change_resends_without_a_reset(self, monkeypatch):
        bridge, device, settings = self._open(monkeypatch)
        h = device.create_effect(EFFECT_CONSTANT)
        h.setConstantForce(0.5, 180)
        assert bridge.effects[h.effect_id]['params'].direction_deg == 180
        settings[self.KEY] = 'my,rot90'
        device.request_axis_map_reapply()
        device.timerEvent(None)
        assert bridge.effects[h.effect_id]['params'].direction_deg == 90
        assert getattr(bridge, 'reset_calls', 0) == 0

    def test_an_unchanged_frame_is_not_resent(self, monkeypatch):
        bridge, device, _ = self._open(monkeypatch, frame='my')
        h = device.create_effect(EFFECT_CONSTANT)
        h.setConstantForce(0.5, 180)
        sent = len(bridge.update_calls)
        device.request_axis_map_reapply()
        device.timerEvent(None)
        assert len(bridge.update_calls) == sent

    def test_a_single_axis_mirror_lives_in_the_magnitude_sign(self, monkeypatch):
        """Pedals on Rz: logical X -> RZ, Y unmapped.  The bridge takes
        direction from the magnitude's sign there, so the mirror negates
        it and the angle is left alone."""
        bridge, device, _ = self._open(monkeypatch, frame='mx', role='pedals',
                                       actuators=('RZ',))
        h = device.create_effect(EFFECT_CONSTANT)
        h.setConstantForce(0.5, 90)
        sent = bridge.effects[h.effect_id]['params']
        assert sent.constant_magnitude == -2048
        assert sent.direction_deg == 90

    def test_an_override_frame_applies_live_and_clears(self, monkeypatch):
        """A calibration renders through a frame of its choosing without
        touching the stored one; clearing it restores the stored frame."""
        from telemffb.hw.ffb_dinput import ForceFrame
        bridge, device, settings = self._open(monkeypatch, frame='my,rot90')
        h = device.create_effect(EFFECT_CONSTANT)
        h.setConstantForce(0.5, 180)
        assert bridge.effects[h.effect_id]['params'].direction_deg == 90
        device.set_force_frame_override(ForceFrame())
        assert bridge.effects[h.effect_id]['params'].direction_deg == 180
        assert settings[self.KEY] == 'my,rot90'
        device.set_force_frame_override(None)
        assert bridge.effects[h.effect_id]['params'].direction_deg == 90
        assert getattr(bridge, 'reset_calls', 0) == 0


class TestLiveCalibrationDevice:
    """The calibrator's device interface over a DInputFFBDevice: springs
    with per-axis centers, a constant force, the frame override, and a
    release that frees everything it played."""

    def _open(self, monkeypatch):
        import telemffb.globals as G
        monkeypatch.setattr(G, 'device_type', 'joystick', raising=False)
        monkeypatch.setattr(G, 'system_settings', {}, raising=False)
        bridge = FakeDIBridge()
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        monkeypatch.setattr(HapticEffect, 'device', device)
        from telemffb.calibration.force_frame_device import LiveCalibrationDevice
        return bridge, device, LiveCalibrationDevice(device)

    @staticmethod
    def _effects_of_type(bridge, effect_type):
        return [e for e in bridge.effects.values() if e['type'] == effect_type]

    def test_a_spring_block_carries_its_center_and_the_other_axis_is_slack(self, monkeypatch):
        from telemffb.calibration.force_frame import AxisSpring
        bridge, device, live = self._open(monkeypatch)
        live.spring(AxisSpring(0.4, 0.6, 0.3), None)
        springs = self._effects_of_type(bridge, EFFECT_SPRING)
        assert len(springs) == 1
        x, y = springs[0]['params'].condition_x, springs[0]['params'].condition_y
        assert (x.cp_offset, x.positive_coefficient, x.positive_saturation) == \
            (1638, 2458, 1229)
        assert y.positive_coefficient == 0
        live.spring(None, AxisSpring(-0.4, 1.0, 0.5))
        assert len(self._effects_of_type(bridge, EFFECT_SPRING)) == 1   # reused
        x, y = springs[0]['params'].condition_x, springs[0]['params'].condition_y
        assert x.positive_coefficient == 0
        assert (y.cp_offset, y.positive_coefficient, y.positive_saturation) == \
            (-1638, 4096, 2048)

    def test_a_constant_force_plays_and_zero_stops_it(self, monkeypatch):
        bridge, device, live = self._open(monkeypatch)
        live.constant(0.3, 90)
        constants = self._effects_of_type(bridge, EFFECT_CONSTANT)
        assert len(constants) == 1
        params = constants[0]['params']
        assert (params.direction_deg, params.constant_magnitude) == (90, 1229)
        effect_id = next(k for k, v in bridge.effects.items() if v['type'] == EFFECT_CONSTANT)
        assert effect_id in bridge.started
        live.constant(0.0, 0)
        assert effect_id not in bridge.started
        live.constant(0.45, 270)
        assert effect_id in bridge.started
        assert bridge.effects[effect_id]['params'].direction_deg == 270

    def test_the_frame_override_reaches_the_device(self, monkeypatch):
        from telemffb.hw.ffb_dinput import ForceFrame
        bridge, device, live = self._open(monkeypatch)
        live.set_frame(ForceFrame(False, True, True, 90))
        assert device.force_frame == ForceFrame(False, True, True, 90)
        live.set_frame(None)
        assert device.force_frame.is_identity
        live.set_axis_inversion((True, False))
        assert bridge.axis_map == (0, 1, True, False)
        live.set_axis_inversion(None)
        assert bridge.axis_map == (0, 1, False, False)

    def test_release_frees_every_effect_it_played(self, monkeypatch):
        from telemffb.calibration.force_frame import AxisSpring
        bridge, device, live = self._open(monkeypatch)
        live.spring(AxisSpring(0.0, 0.5, 0.4), AxisSpring(0.0, 0.5, 0.4))
        live.constant(0.3, 0)
        assert len(bridge.effects) == 2
        live.stop_all()
        assert not bridge.started
        live.release()
        assert bridge.effects == {}

    def test_read_axes_follows_the_bridge_state(self, monkeypatch):
        bridge, device, live = self._open(monkeypatch)
        assert live.read_axes() is None
        bridge.state.x, bridge.state.y = 2048, -4096
        device._poll_once()
        assert live.read_axes() == (0.5, -1.0)

    def test_a_spring_call_is_one_parameter_update_and_a_repeat_is_none(self, monkeypatch):
        from telemffb.calibration.force_frame import AxisSpring
        bridge, device, live = self._open(monkeypatch)
        live.spring(AxisSpring(0.0, 0.5, 0.4), AxisSpring(0.0, 0.5, 0.4))
        sent = len(bridge.update_calls)
        live.spring(AxisSpring(0.4, 0.6, 0.3), None)
        assert len(bridge.update_calls) == sent + 1
        live.spring(AxisSpring(0.4, 0.6, 0.3), None)
        assert len(bridge.update_calls) == sent + 1

    def test_an_effect_dropped_by_a_device_reset_is_re_created_on_the_next_call(self, monkeypatch):
        from telemffb.calibration.force_frame import AxisSpring
        bridge, device, live = self._open(monkeypatch)
        live.spring(AxisSpring(0.0, 0.5, 0.4), AxisSpring(0.0, 0.5, 0.4))
        live.constant(0.3, 90)
        device.recover_effects("test")
        assert bridge.effects == {}
        live.spring(AxisSpring(0.0, 0.5, 0.4), AxisSpring(0.0, 0.5, 0.4))
        live.constant(0.3, 90)
        assert len(self._effects_of_type(bridge, EFFECT_SPRING)) == 1
        assert len(self._effects_of_type(bridge, EFFECT_CONSTANT)) == 1
        assert bridge.started == set(bridge.effects)


class CountingBridge(FakeDIBridge):
    """Records every create the driver is asked for, and the most effects
    it ever held at once."""

    def __init__(self, capacity=64):
        super().__init__(capacity=capacity)
        self.create_calls = 0
        self.most_held = 0

    def effect_create(self, device, effect_type, params):
        self.create_calls += 1
        effect_id = super().effect_create(device, effect_type, params)
        self.most_held = max(self.most_held, len(self.effects))
        return effect_id


class CrashingBridge(CountingBridge):
    """A driver that crashes on a create past its pool instead of
    answering full (the Brunner CLS-E MK II yoke's, on the 11th effect of
    any type)."""

    def effect_create(self, device, effect_type, params):
        if len(self.effects) >= self.capacity:
            self.create_calls += 1
            raise OSError("exception: access violation writing 0x0000000000000008")
        return super().effect_create(device, effect_type, params)


class FaultReportingBridge(CountingBridge):
    """The same driver behind a bridge that catches the crash itself (as
    DirectLink does): the create answers DIB_ERR_DISCONNECTED with a
    driver-fault text, and every later create on the device is refused
    the same way until it is released."""

    FAULT = ("driver fault 0xC0000005 in pid.dll+0x35C6 during CreateEffect "
             "(data address 0x283BEE10F0) - the device must be released and "
             "re-opened")

    def __init__(self, capacity=64):
        super().__init__(capacity=capacity)
        self.faulted = False
        self.error = "fake bridge error detail"

    def last_error(self):
        return self.error

    def release(self, device):
        super().release(device)
        self.faulted = False

    def effect_create(self, device, effect_type, params):
        if self.faulted or len(self.effects) >= self.capacity:
            self.create_calls += 1
            self.faulted = True
            self.error = self.FAULT
            return DIB_ERR_DISCONNECTED
        return super().effect_create(device, effect_type, params)


def _live(effects):
    return [e for e in effects if bool(e)]


class TestRankedEviction:
    """A full pool frees a slot by rank: spring > damper > friction >
    constant > inertia > periodic.  An effect evicts only effects ranked
    strictly below it (a periodic also a stopped periodic); among those, a
    stopped one goes first, then the lowest rank, then the least recently
    started."""

    def _device(self, capacity):
        bridge = FakeDIBridge(capacity=capacity)
        return bridge, DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)

    def test_a_stopped_effect_goes_before_a_playing_one_whatever_its_rank(self):
        _, device = self._device(3)
        constant = device.create_effect(EFFECT_CONSTANT).start()
        sine = device.create_effect(EFFECT_SINE).start()
        damper = device.create_effect(EFFECT_DAMPER)      # never started
        spring = device.create_effect(EFFECT_SPRING)
        assert spring is not None
        assert not bool(damper)
        assert bool(constant) and bool(sine)

    def test_then_the_lowest_rank(self):
        _, device = self._device(3)
        damper = device.create_effect(EFFECT_DAMPER)
        damper.setCondition(make_condition(positiveCoefficient=1000))
        damper.start()
        constant = device.create_effect(EFFECT_CONSTANT).start()
        inertia = device.create_effect(EFFECT_INERTIA)
        inertia.setCondition(make_condition(positiveCoefficient=1000))
        inertia.start()
        assert device.create_effect(EFFECT_SPRING) is not None
        assert not bool(inertia)
        assert bool(damper) and bool(constant)

    def test_then_the_least_recently_started(self):
        _, device = self._device(3)
        older = device.create_effect(EFFECT_SINE)
        newer = device.create_effect(EFFECT_SQUARE)
        friction = device.create_effect(EFFECT_FRICTION)
        friction.setCondition(make_condition(positiveCoefficient=1000))
        friction.start()
        older.start()
        newer.start()
        assert device.create_effect(EFFECT_SPRING) is not None
        assert not bool(older)
        assert bool(newer) and bool(friction)

    def test_a_spring_never_evicts_a_spring(self, caplog):
        bridge, device = self._device(2)
        springs = [device.create_effect(EFFECT_SPRING) for _ in range(2)]
        with caplog.at_level(logging.WARNING):
            assert device.create_effect(EFFECT_SPRING) is None
        assert len(_live(springs)) == 2
        assert logging.ERROR in [r.levelno for r in caplog.records]

    def test_a_periodic_may_evict_a_stopped_periodic_but_nothing_above_it(self):
        _, device = self._device(3)
        older = device.create_effect(EFFECT_SINE).start()
        newer = device.create_effect(EFFECT_SQUARE).start()
        inertia = device.create_effect(EFFECT_INERTIA)    # stopped, but ranked above
        older.stop()
        assert device.create_effect(EFFECT_SINE) is not None
        assert not bool(older)
        assert bool(newer) and bool(inertia)

        _, device = self._device(2)
        constant = device.create_effect(EFFECT_CONSTANT)
        inertia = device.create_effect(EFFECT_INERTIA)
        assert device.create_effect(EFFECT_SINE) is None
        assert bool(constant) and bool(inertia)

    def test_a_periodic_never_evicts_a_playing_periodic(self):
        _, device = self._device(2)
        cues = [device.create_effect(EFFECT_SINE).start() for _ in range(2)]
        assert device.create_effect(EFFECT_SINE) is None
        assert len(_live(cues)) == 2

    def test_playing_periodics_do_not_evict_each_other_every_frame(self):
        """Each frame every cue re-creates if it was evicted and starts:
        the pool settles instead of cycling."""
        bridge = CountingBridge(capacity=2)
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        spring = device.create_effect(EFFECT_SPRING)
        cues = [None, None, None]
        first = None
        for _ in range(20):
            for i, cue in enumerate(cues):
                if not cue:
                    cue = cues[i] = device.create_effect(EFFECT_SINE)
                if cue:
                    cue.start()
            first = first or (cues[0], cues[0].effect_id)
        assert bool(spring)
        assert _live(cues) == [first[0]]
        assert first[0].effect_id == first[1]

    def test_a_refusal_is_reported_once_until_that_type_is_created(self, caplog):
        def reports():
            return len([r for r in caplog.records if r.levelno >= logging.WARNING])

        _, device = self._device(1)
        cue = device.create_effect(EFFECT_SINE).start()
        with caplog.at_level(logging.WARNING):
            for _ in range(5):
                assert device.create_effect(EFFECT_SQUARE) is None
            assert reports() == 1
            cue.stop()
            square = device.create_effect(EFFECT_SQUARE)
            assert square is not None
            square.start()
            assert device.create_effect(EFFECT_SQUARE) is None
            assert reports() == 2


class TestEffectLimit:
    """An opt-in per-device limit (System Settings, by VID:PID): the
    driver is never asked for an effect past it, and a create at the
    limit takes the full-pool path.  No limit stored: unchanged."""

    KEY = 'dinput_effect_limit_1234_5678'       # the fake bridge's device

    def _open(self, monkeypatch, limit, bridge=None):
        import telemffb.globals as G

        class S(dict):
            def get(self, name, default=None, instance=None):
                return dict.get(self, name, default)
        settings = S({self.KEY: limit} if limit is not None else {})
        monkeypatch.setattr(G, 'system_settings', settings, raising=False)
        bridge = bridge or CountingBridge()
        device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
        return bridge, device, settings

    def test_the_bridge_is_never_asked_past_the_limit(self, monkeypatch):
        bridge, device, _ = self._open(monkeypatch, '4')
        cues = [device.create_effect(EFFECT_SINE).start() for _ in range(4)]
        assert bridge.create_calls == 4
        spring = device.create_effect(EFFECT_SPRING)
        assert spring is not None
        assert not bool(cues[0])                 # the least recently started cue
        assert bridge.most_held == 4

        springs = [spring] + [device.create_effect(EFFECT_SPRING) for _ in range(3)]
        assert len(_live(springs)) == 4
        calls = bridge.create_calls
        assert device.create_effect(EFFECT_SPRING) is None
        assert bridge.create_calls == calls       # refused without asking
        assert bridge.most_held == 4

    def test_a_refusal_at_the_limit_is_no_error(self, monkeypatch, caplog):
        _, device, _ = self._open(monkeypatch, '4')
        springs = [device.create_effect(EFFECT_SPRING) for _ in range(4)]
        with caplog.at_level(logging.WARNING):
            assert device.create_effect(EFFECT_SPRING) is None
        levels = [r.levelno for r in caplog.records if r.levelno >= logging.WARNING]
        assert levels == [logging.WARNING]
        assert len(_live(springs)) == 4

    def test_a_known_device_is_limited_unless_its_setting_says_otherwise(self, monkeypatch):
        from telemffb.hw import ffb_dinput
        monkeypatch.setitem(ffb_dinput.KNOWN_EFFECT_LIMITS, (0x1234, 0x5678), 4)
        bridge, device, _ = self._open(monkeypatch, None)
        assert device.effect_limit == 4
        springs = [device.create_effect(EFFECT_SPRING) for _ in range(5)]
        assert len(_live(springs)) == 4
        assert bridge.most_held == 4
        for stored, expected in (('', None), ('6', 6)):
            _, device, _ = self._open(monkeypatch, stored)
            assert device.effect_limit == expected

    def test_no_limit_is_unchanged(self, monkeypatch):
        for stored in (None, '', '0'):
            bridge, device, _ = self._open(monkeypatch, stored)
            effects = [device.create_effect(EFFECT_SINE) for _ in range(12)]
            assert len(_live(effects)) == 12
            assert bridge.create_calls == 12
            assert device.effect_limit is None

    def test_a_saved_limit_applies_on_the_next_tick(self, monkeypatch):
        bridge, device, settings = self._open(monkeypatch, '')
        effects = [device.create_effect(EFFECT_SINE).start() for _ in range(6)]
        settings[self.KEY] = '4'
        device.request_axis_map_reapply()
        device.timerEvent(None)
        spring = device.create_effect(EFFECT_SPRING)
        assert spring is not None
        assert device._live_effect_count() == 4
        assert len(_live(effects)) == 3

    def test_a_create_crash_while_capped_never_happens(self, monkeypatch):
        """The Brunner yoke with the limit set to its pool: the 11th
        effect evicts instead of crashing the driver."""
        bridge, device, _ = self._open(monkeypatch, '10',
                                       bridge=CrashingBridge(capacity=10))
        cues = [device.create_effect(EFFECT_SINE).start() for _ in range(10)]
        assert device.create_effect(EFFECT_SPRING) is not None
        assert len(_live(cues)) == 9
        assert not device._native_fault


class TestCrashCap:
    """A driver that crashes on a create instead of answering full caps
    the device, for the rest of the session, at the effects it held:
    the ranked eviction then takes over from the crash."""

    def _open(self, bridge):
        return DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)

    @pytest.mark.parametrize("bridge_cls", [CrashingBridge, FaultReportingBridge])
    def test_the_crash_caps_the_device_and_the_next_effect_evicts(self, bridge_cls, caplog):
        bridge = bridge_cls(capacity=10)
        device = self._open(bridge)
        cues = [device.create_effect(EFFECT_SINE).start() for _ in range(10)]
        with caplog.at_level(logging.WARNING):
            assert device.create_effect(EFFECT_SPRING) is None
        assert device.effect_limit == 10
        assert device._reconnect_requested
        assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1

        # the re-open: the driver's effects are gone, the cap stays
        bridge.release(1)
        device._try_reconnect()
        assert device.effect_limit == 10
        cues = [device.create_effect(EFFECT_SINE).start() for _ in range(10)]
        calls = bridge.create_calls
        assert device.create_effect(EFFECT_SPRING) is not None
        assert bridge.create_calls == calls + 1   # one create, after an eviction
        assert len(_live(cues)) == 9
        assert not device._native_fault

    @pytest.mark.parametrize("bridge_cls", [CrashingBridge, FaultReportingBridge])
    def test_the_cap_outlives_the_device_object(self, bridge_cls):
        bridge = bridge_cls(capacity=10)
        device = self._open(bridge)
        cues = [device.create_effect(EFFECT_SINE) for _ in range(10)]
        assert device.create_effect(EFFECT_SPRING) is None
        assert len(cues) == 10
        bridge.release(1)
        assert self._open(bridge).effect_limit == 10

    @pytest.mark.parametrize("bridge_cls", [CrashingBridge, FaultReportingBridge])
    def test_one_error_per_device_per_session(self, bridge_cls, caplog):
        """A second crash lowers the cap without a second cap report: the
        native fault's own re-open report is its only ERROR."""
        def errors():
            return len([r for r in caplog.records if r.levelno >= logging.ERROR])

        bridge = bridge_cls(capacity=10)
        device = self._open(bridge)
        cues = [device.create_effect(EFFECT_SINE) for _ in range(10)]
        assert len(cues) == 10
        with caplog.at_level(logging.WARNING):
            device.create_effect(EFFECT_SPRING)
            assert errors() == 1
            bridge.release(1)
            device._try_reconnect()
            bridge.capacity = 8              # a lower pool crashes again
            held = [device.create_effect(EFFECT_SINE) for _ in range(9)]
            assert errors() == 2
        assert device.effect_limit == 8
        assert len(_live(held)) == 0           # the crash dropped them all

    @pytest.mark.parametrize("bridge_cls", [CrashingBridge, FaultReportingBridge])
    def test_a_crash_below_the_minimum_sets_no_cap(self, bridge_cls):
        """Too few effects for a pool size: the device's slots were taken
        from outside."""
        for capacity in (0, 3):
            bridge = bridge_cls(capacity=capacity)
            device = self._open(bridge)
            held = [device.create_effect(EFFECT_SINE) for _ in range(capacity)]
            assert device.create_effect(EFFECT_SPRING) is None
            assert len(held) == capacity
            assert device.effect_limit is None
            assert device._native_fault

    def test_a_disconnect_without_a_driver_fault_is_no_crash(self):
        bridge = CountingBridge(capacity=64)
        device = self._open(bridge)
        held = [device.create_effect(EFFECT_SINE) for _ in range(10)]
        bridge.create_error = DIB_ERR_DISCONNECTED
        assert device.create_effect(EFFECT_SPRING) is None
        assert device.effect_limit is None
        assert len(_live(held)) == 10
        assert not device._native_fault

    def test_a_device_that_answers_full_is_not_capped(self):
        bridge = CountingBridge(capacity=10)
        device = self._open(bridge)
        springs = [device.create_effect(EFFECT_SPRING) for _ in range(10)]
        assert len(_live(springs)) == 10
        assert device.create_effect(EFFECT_SPRING) is None
        assert device.effect_limit is None
        assert not device._native_fault


class TestEffectLimitSetting:
    def test_resolve(self, monkeypatch):
        from telemffb.hw import ffb_dinput
        monkeypatch.setitem(ffb_dinput.KNOWN_EFFECT_LIMITS, (0x1234, 0x5678), 10)
        resolve = ffb_dinput.resolve_effect_limit
        assert resolve(None, 0x1234, 0x5678) == (10, True)
        assert resolve('', 0x1234, 0x5678) == (None, False)
        assert resolve('12', 0x1234, 0x5678) == (12, False)
        assert resolve(None, 0x1111, 0x2222) == (None, False)

    def test_round_trip(self):
        from telemffb.hw.ffb_dinput import (effect_limit_setting_key,
                                            effect_limit_to_setting,
                                            parse_effect_limit)
        assert effect_limit_setting_key(0x25BB, 0x00D4) == 'dinput_effect_limit_25BB_00D4'
        for limit in (4, 10, 64):
            assert parse_effect_limit(effect_limit_to_setting(limit)) == limit
        assert effect_limit_to_setting(None) == ''
        assert effect_limit_to_setting(0) == ''
        for stored in (None, '', '0', 'nonsense', 0):
            assert parse_effect_limit(stored) is None
        assert parse_effect_limit('2') == 4
        assert parse_effect_limit('100') == 64
        assert parse_effect_limit(10) == 10
        assert parse_effect_limit('10.0') == 10
