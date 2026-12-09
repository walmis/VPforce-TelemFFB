"""IL-2 landing gear positions: only the main gears count.

IL-2 reports a position for every gear, a fixed tail wheel included, in no
fixed order, and a fixed tail wheel reads 1 after a ground start.  The
layouts below are the gear setup events IL-2 sent for real aircraft.
"""
import struct

import pytest

import telemffb.globals as G
from telemffb.telem.IL2Manager import IL2TelemParser

pytestmark = [pytest.mark.unit]

# (index, [fore/aft, vertical, lateral]) per gear, as IL-2 sends them
YAK_1 = [(0, [0.4, -1.125, -1.623]), (1, [0.4, -1.125, 1.623]), (2, [-4.698, -0.191, 0.0])]
IL_2_MOD_1941 = [(0, [-7.581, -0.112, 0.0]), (1, [0.677, -1.587, -1.747]), (2, [0.677, -1.587, 1.747])]
P_39 = [(0, [-0.498, -1.544, -1.726]), (1, [-0.498, -1.544, 1.726]), (2, [2.557, -1.911, 0.0])]


def _packet(gear_positions, wheels=(), name=None):
    """One telemetry packet: the gear positions, then the events."""
    packet = struct.pack('<IHI', 0x54000101, 0, 1)
    packet += bytes([1])                                         # one state entry
    packet += struct.pack('<HB', 4, len(gear_positions))         # LandingGearPosition
    packet += struct.pack(f'<{len(gear_positions)}f', *gear_positions)
    packet += bytes([0])                                         # trailing byte before the events
    if name is not None:
        encoded = name.encode('ascii')
        packet += struct.pack('<HBB', 0, 1 + len(encoded), len(encoded)) + encoded
    for index, offset in wheels:
        packet += struct.pack('<HBHH3f', 3, 16, index, index, *offset)
    return packet


@pytest.fixture
def parser(monkeypatch):
    monkeypatch.setattr(G, 'il2_ffb_device_ordinal', None, raising=False)
    return IL2TelemParser()


def _gear(parser, gear_positions, wheels=(), name=None):
    parser.process_packet(_packet(gear_positions, wheels, name))
    return parser.telem_data['GearPos']


@pytest.mark.parametrize('wheels, centerline', [
    (YAK_1, 2), (IL_2_MOD_1941, 0), (P_39, 2),
], ids=['tail wheel last', 'tail wheel first', 'nose wheel'])
class TestMainGearsOnly:
    def test_retracted_mains_read_as_gear_up(self, parser, wheels, centerline):
        positions = [0.0, 0.0, 0.0]
        positions[centerline] = 1.0
        assert max(_gear(parser, positions, wheels)) == 0.0

    def test_extended_mains_read_as_gear_down(self, parser, wheels, centerline):
        positions = [1.0, 1.0, 1.0]
        positions[centerline] = 0.0
        assert _gear(parser, positions, wheels) == [1.0, 1.0]

    def test_mains_in_transit(self, parser, wheels, centerline):
        positions = [0.5, 0.5, 0.5]
        positions[centerline] = 1.0
        assert max(_gear(parser, positions, wheels)) == 0.5


def test_every_gear_counts_before_the_gear_setup_arrives(parser):
    assert _gear(parser, [0.0, 0.0, 1.0]) == [0.0, 0.0, 1.0]


def test_the_layout_is_remembered_between_packets(parser):
    _gear(parser, [0.0, 0.0, 1.0], YAK_1)
    assert max(_gear(parser, [0.0, 0.0, 1.0])) == 0.0


def test_a_new_aircraft_drops_the_previous_layout(parser):
    _gear(parser, [0.0, 0.0, 1.0], YAK_1, name='Yak-1 ser.69')
    _gear(parser, [1.0, 0.0, 0.0], name='Il-2 mod.1941')
    assert _gear(parser, [1.0, 0.0, 0.0]) == [1.0, 0.0, 0.0]
