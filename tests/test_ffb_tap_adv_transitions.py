"""Advanced Dynamic on a tapped DirectInput joystick across tap-state
transitions (pause, capture loss, a game spring returning on one axis),
end to end through the real tap reader, HapticEffect and DInputFFBDevice.
"""
import sys
from unittest.mock import patch

import pytest

import telemffb.globals as G
from telemffb.hw import ffb_tap
from telemffb.hw.ffb_dinput import DINPUT_CAPABILITIES, DInputFFBDevice
from telemffb.hw.ffb_rhino import HapticEffect
from telemffb.utils import Dispenser
from tests.test_ffb_dinput import FakeDIBridge
from tests.test_ffb_tap import TestTapAdvancedSpring as Helpers
from tests.test_ffb_tap import add_effect, make_shm, tap_mapping  # noqa: F401 (fixture)

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(sys.platform != "win32",
                       reason="FFB tap shared memory is Windows-only"),
]

# the real module entry points, restored over any patch a sibling test left
ENTRY_POINTS = {name: getattr(ffb_tap, name) for name in
                ("read_game_spring", "read_game_spring_status", "read_game_tap",
                 "read_game_effects", "device_is_tapped")
                if hasattr(ffb_tap, name)}


@pytest.fixture
def scenario(monkeypatch, tap_mapping):
    reader = ffb_tap.FfbTapReader()
    monkeypatch.setattr(ffb_tap, "_reader", reader)
    monkeypatch.setattr(reader, "_target_ids", lambda: (0xFFFF, 0x2054))
    for name, function in ENTRY_POINTS.items():
        monkeypatch.setattr(ffb_tap, name, function)
    case, aircraft = Helpers()._make_instance(DINPUT_CAPABILITIES)
    bridge = FakeDIBridge()
    device = DInputFFBDevice("{FAKE-GUID}", bridge=bridge, poll_interval_ms=0)
    effects = Dispenser(HapticEffect)
    monkeypatch.setattr(HapticEffect, "device", device)
    monkeypatch.setattr(G, "effects", effects)
    try:
        yield reader, tap_mapping, effects.dict, aircraft, bridge
    finally:
        effects.clear()
        reader.close()


def test_pause_stops_advanced_spring(scenario):
    _, write, effects, aircraft, bridge = scenario
    write(make_shm())
    aircraft.ac_modify_game_spring()
    spring = effects["adv_spr"]
    assert spring._h_effect.effect_id in bridge.started
    write(make_shm(paused=1))
    assert ffb_tap.read_game_spring() is None
    assert ffb_tap.read_game_effects() is None
    assert ffb_tap.device_is_tapped()
    aircraft.ac_modify_game_spring()
    assert spring._h_effect.effect_id not in bridge.started


def test_pause_without_game_spring_gives_no_fallback(scenario):
    _, write, effects, aircraft, bridge = scenario
    write(make_shm(playing=0, paused=1))
    aircraft.ac_modify_game_spring()
    spring = effects.get("adv_spr")
    assert spring is None or spring._h_effect is None \
        or spring._h_effect.effect_id not in bridge.started


def test_single_axis_spring_clears_previous_fallback_axis(scenario):
    _, write, effects, aircraft, bridge = scenario
    write(make_shm(playing=0))
    aircraft.ac_modify_game_spring()
    spring_id = effects["adv_spr"]._h_effect.effect_id
    assert bridge.effects[spring_id]["params"].condition_y.positive_coefficient == 2048
    write(make_shm(spring_kwargs={"count": 1}))
    assert ffb_tap.read_game_spring().y is None
    aircraft.ac_modify_game_spring()
    assert bridge.effects[spring_id]["params"].condition_y.positive_coefficient == 0
    assert bridge.effects[spring_id]["params"].condition_y.negative_coefficient == 0


def test_lost_capture_stops_spring_on_first_frame(scenario):
    _, write, effects, aircraft, bridge = scenario
    write(make_shm(playing=0))
    aircraft.ac_modify_game_spring()
    spring_id = effects["adv_spr"]._h_effect.effect_id
    assert spring_id in bridge.started
    assert ffb_tap.device_is_tapped()       # primes the 2 s presence cache
    write(make_shm(playing=0, writer_pid=0))
    assert ffb_tap.read_game_spring() is None
    assert ffb_tap.device_is_tapped()       # the cache still says yes
    aircraft.ac_modify_game_spring()
    assert spring_id not in bridge.started


def test_lost_capture_cleans_up_mirrored_force(scenario):
    reader, write, effects, aircraft, bridge = scenario
    shm = make_shm(playing=0)
    add_effect(shm, 1, ffb_tap.ET_CONSTANT)
    write(shm)
    aircraft.ac_modify_game_spring()
    force_id = effects["tap_game_1_1"]._h_effect.effect_id
    assert force_id in bridge.started
    write(make_shm(playing=0, writer_pid=0))
    reader._presence_cache = (0.0, False)
    assert not ffb_tap.device_is_tapped()
    aircraft.ac_modify_game_spring()
    assert effects["adv_spr"]._h_effect.effect_id not in bridge.started
    assert force_id not in bridge.started


def test_foreign_lone_block_is_not_our_capture(scenario):
    """Another, known-different device alone in the mirror without a
    spring: no fallback spring and none of its forces on this joystick."""
    reader, write, effects, aircraft, bridge = scenario
    reader._target_ids = lambda: (0x1234, 0x5678)
    shm = make_shm(playing=0)
    add_effect(shm, 1, ffb_tap.ET_CONSTANT)
    write(shm)
    assert not ffb_tap.device_is_tapped()
    assert ffb_tap.read_game_spring_status() == (ffb_tap.TAP_NOT_CAPTURED, None)
    aircraft.ac_modify_game_spring()
    assert not bridge.started


def test_matching_block_without_spring_gets_fallback_and_forces(scenario):
    reader, write, effects, aircraft, bridge = scenario
    reader._target_ids = lambda: (0xFFFF, 0x2054)
    shm = make_shm(playing=0)
    add_effect(shm, 1, ffb_tap.ET_CONSTANT)
    write(shm)
    assert ffb_tap.read_game_spring_status() == (ffb_tap.TAP_NO_SPRING, None)
    aircraft.ac_modify_game_spring()
    assert effects["adv_spr"]._h_effect.effect_id in bridge.started
    assert effects["tap_game_1_1"]._h_effect.effect_id in bridge.started


def test_lone_block_without_stored_ids_still_counts(scenario):
    """Old configs with no stored ids keep the lone-device fallback."""
    reader, write, effects, aircraft, bridge = scenario
    reader._target_ids = lambda: None
    write(make_shm(playing=0))
    assert ffb_tap.read_game_spring_status() == (ffb_tap.TAP_NO_SPRING, None)


def test_default_fixtures_isolate_advanced_from_the_tap(monkeypatch, tap_mapping):
    """conftest's no_real_hardware stubs the status read too, so a live
    mirror never reaches an aircraft frame in an unrelated test."""
    reader = ffb_tap.FfbTapReader()
    monkeypatch.setattr(ffb_tap, "_reader", reader)
    monkeypatch.setattr(reader, "_target_ids", lambda: (0xFFFF, 0x2054))
    try:
        tap_mapping(make_shm(playing=0))
        assert ffb_tap.read_game_spring_status() == (ffb_tap.TAP_NOT_CAPTURED, None)
        case, aircraft = Helpers()._make_instance(DINPUT_CAPABILITIES)
        aircraft.ac_modify_game_spring()
        assert not case.mock_effects.dict["adv_spr"].started
    finally:
        reader.close()

def test_foreign_unpause_between_reads_never_starts_its_force(monkeypatch, scenario):
    """The frame decides on its first read: a paused block that resumes
    before the effects reconcile reads the mirror again gets nothing
    started (here it is not even this device's)."""
    reader, write, _, aircraft, bridge = scenario
    reader._target_ids = lambda: (0x1234, 0x5678)
    shm = make_shm(playing=0, paused=1)
    add_effect(shm, 1, ffb_tap.ET_CONSTANT)
    write(shm)
    snapshot = reader.snapshot

    def snapshot_with_resume():
        captured = snapshot()
        if captured.devices[0].pausedState:
            shm.devices[0].pausedState = 0
            write(shm)
        return captured

    monkeypatch.setattr(reader, "snapshot", snapshot_with_resume)
    aircraft.ac_modify_game_spring()
    assert ffb_tap.read_game_spring_status() == (ffb_tap.TAP_NOT_CAPTURED, None)
    assert not bridge.started


def test_pause_and_resume_brings_own_forces_back(scenario):
    _, write, effects, aircraft, bridge = scenario
    shm = make_shm()
    add_effect(shm, 1, ffb_tap.ET_CONSTANT)
    write(shm)
    aircraft.ac_modify_game_spring()
    assert effects["tap_game_1_1"]._h_effect.effect_id in bridge.started
    paused = make_shm(paused=1)
    add_effect(paused, 1, ffb_tap.ET_CONSTANT)
    write(paused)
    aircraft.ac_modify_game_spring()
    assert not bridge.started
    write(shm)
    aircraft.ac_modify_game_spring()
    assert effects["adv_spr"]._h_effect.effect_id in bridge.started
    assert effects["tap_game_1_1"]._h_effect.effect_id in bridge.started


def test_repeated_pause_disposes_once_and_recreates_mirrored_force(scenario):
    reader, write, effects, aircraft, bridge = scenario
    active = make_shm(playing=0)
    add_effect(active, 1, ffb_tap.ET_CONSTANT)
    write(active)
    aircraft.ac_modify_game_spring()
    spring_id = effects["adv_spr"]._h_effect.effect_id
    old_force_id = effects["tap_game_1_1"]._h_effect.effect_id
    assert {spring_id, old_force_id} <= bridge.started
    active.devices[0].pausedState = 1
    write(active)
    with patch.object(bridge, "effect_destroy", wraps=bridge.effect_destroy) as destroy:
        with patch.object(reader, "snapshot", wraps=reader.snapshot) as snapshot:
            for _ in range(3):
                aircraft.ac_modify_game_spring()
                assert not bridge.started
            assert snapshot.call_count == 3       # one read per frame
        destroy.assert_called_once_with(old_force_id)
        assert old_force_id not in bridge.effects
    active.devices[0].pausedState = 0
    write(active)
    aircraft.ac_modify_game_spring()
    new_force_id = effects["tap_game_1_1"]._h_effect.effect_id
    assert new_force_id != old_force_id
    assert {spring_id, new_force_id} <= bridge.started


def test_active_frame_reads_the_mirror_once(scenario):
    reader, write, effects, aircraft, bridge = scenario
    shm = make_shm(playing=0)
    add_effect(shm, 1, ffb_tap.ET_CONSTANT)
    write(shm)
    with patch.object(reader, "snapshot", wraps=reader.snapshot) as snapshot:
        aircraft.ac_modify_game_spring()
    assert snapshot.call_count == 1
    assert effects["tap_game_1_1"]._h_effect.effect_id in bridge.started


def test_capture_rebind_between_reads_does_not_forward_foreign_force(monkeypatch, scenario):
    """Own block present at the frame's read, replaced by another device's
    right after: the frame acts on what it read, nothing of the other
    device is started, and the next frame stops everything."""
    reader, write, effects, aircraft, bridge = scenario
    initial = make_shm(playing=0)
    foreign = make_shm(playing=0)
    foreign.devices[0].vid, foreign.devices[0].pid = (0x1234, 0x5678)
    add_effect(foreign, 1, ffb_tap.ET_CONSTANT)
    initial.devices[1] = foreign.devices[0]
    initial.deviceCount = 2
    write(initial)
    original_snapshot = reader.snapshot

    def snapshot_with_own_capture_removed():
        captured = original_snapshot()
        write(foreign)
        return captured

    with monkeypatch.context() as patch_snapshot:
        patch_snapshot.setattr(reader, "snapshot", snapshot_with_own_capture_removed)
        aircraft.ac_modify_game_spring()
        force = effects.get("tap_game_1_1")
        foreign_force_started = force is not None and force._h_effect.effect_id in bridge.started
    aircraft.ac_modify_game_spring()
    assert not bridge.started
    assert not foreign_force_started
