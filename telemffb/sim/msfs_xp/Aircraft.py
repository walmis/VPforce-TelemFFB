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
from typing import override

from telemffb.sim.msfs_xp.MsfsXpNosewheelShimmyMixIn import MsfsXpNosewheelShimmyMixIn
from telemffb.sim.msfs_xp.MsfsXpTrimwheelMixIn import MsfsXpTrimwheelMixIn
from telemffb.sim.msfs_xp.MsfsXpFlightControlsMixIn import MsfsXpFlightControlsMixIn

import telemffb.globals as G
import telemffb.utils as utils
from telemffb.SettingsManager import SpringModeEnum
from telemffb.hw.ffb_rhino import FFBReport_SetCondition, HapticEffect, EFFECT_SQUARE
from telemffb.sim.aircraft_base import AircraftBase
from telemffb.utils.AxisJitter import (AXIS_EVENT_RANGE, AxisJitterMonitor,
                                      take_axis_command)
from telemffb.utils.Vector import Vector
from telemffb.utils.conversions import rad
from telemffb.sim.msfs_xp.TurbulenceMixIn import TurbulenceMixIn
# removed local 'overrides' helper in favor of typing.override


from telemffb.sim.base.DynamicSpringMixin import DynamicSpringMixin
from telemffb.sim.base.AdvancedSpringMixIn import AdvancedSpringMixIn
from telemffb.sim.base.AoAEffectsMixIn import AoAEffectsMixIn

import logging
from telemffb.sim.BaseTelemetryData import BaseTelemetryData


class Aircraft(
    AircraftBase,
    TurbulenceMixIn,
    MsfsXpTrimwheelMixIn,
    MsfsXpNosewheelShimmyMixIn,
    MsfsXpFlightControlsMixIn
):
    """Base class for Aircraft based FFB"""

    speedbrake_motion_intensity: float = 0.12  # peak vibration intensity when speed brake is moving, 0 to disable
    speedbrake_buffet_intensity: float = 0.15  # peak buffeting intensity when speed brake deployed,  0 to disable

    spoiler_motion_intensity: float = 0.0  # peak vibration intensity when spoilers is moving, 0 to disable
    spoiler_buffet_intensity: float = 0.15  # peak buffeting intensity when spoilers deployed,  0 to disable

    flaps_motion_intensity: float = 0.12  # peak vibration intensity when flaps are moving, 0 to disable
    flaps_buffet_intensity: float = 0.0  # peak buffeting intensity when flaps are deployed,  0 to disable

    canopy_motion_intensity: float = 0.12  # peak vibration intensity when canopy is moving, 0 to disable
    canopy_buffet_intensity: float = 0.0  # peak buffeting intensity when canopy is open during flight,  0 to disable

    afterburner_effect_intensity = 0.2  # peak intensity for afterburner rumble effect
    jet_engine_rumble_intensity = 0.12  # peak intensity for jet engine rumble effect
    jet_engine_rumble_freq = 45  # base frequency for jet engine rumble effect (Hz)

    rotor_blade_count = 2
    heli_engine_rumble_intensity=0.15

    aircraft_is_spring_centered = 0   #deprecated
    spring_centered_elev_gain = 0.5
    spring_centered_ailer_gain = 0.5

    force_trim_enabled = 0
    include_dynamic_stick_forces = True

    elevator_force_trim = 0
    aileron_force_trim = 0

    smoother = utils.Smoother()
    dampener = utils.Derivative()
    center_spring_on_pause = False
    pause_spring_gain = 1.0

    use_legacy_bindings = False

    custom_ap_var_enabled = False
    custom_ap_var = "AUTOPILOT MASTER"

    def __init__(self, name, **kwargs) -> None:
        super().__init__(name)

        # clear any existing effects
        self.effects.clear()
        # self.spring = HapticEffect().spring()

        self.cyclic_trim_release_active = 0
        self.cyclic_center = [0.0, 0.0]  # x, y
        self.collective_spring_init = 0
        self.force_disable_collective_gain = True
        self.trim_release_spring_gain = 0

        self.force_trim_release_active = 0
        self.force_trim_spring_init = 0
        self.stick_center = [0, 0]  # x, y

        self.force_trim_x_offset = 0
        self.force_trim_y_offset = 0

        self.enable_stick_shaker = 0
        self.stick_shaker_intensity = 0

        self.spring_mode = SpringModeEnum.BASIC.name

        self.last_pedal_x = 0

    def msfs_update_stick_shaker(self, telem_data: BaseTelemetryData):
        if not self.is_joystick():
            return
        if not self._sim_is_msfs():
            return

        if not self.enable_stick_shaker:
            self.effects["stick_shaker"].destroy()
            return

        stall = telem_data.StallWarning or 0
        if stall:
            self.effects["stick_shaker"].periodic(14, self.stick_shaker_intensity, 0, effect_type=EFFECT_SQUARE).start()
        else:
            self.effects["stick_shaker"].destroy()

    def msfs_override_collective_spring(self):
        """
        Method specifically intended to start a spring with force=0 for use in fixed wing aircraft so it may be stowed
        and kept out of the way
        .
        Option to leave spring active also exists
        """
        if not self.is_collective(): return
        if self.is_helicopter(): return # if helicopter, do nothing, we are only doing this for fixed wing aircraft with collective

        self.spring = self.effects["collective_ap_spring"].spring()

        if not self.force_disable_collective_gain:
            self.spring_y.set_coefficient(0.0)
            self.spring_y.set_offset(0.0)
            self.spring.setCondition(self.spring_y)
            self.spring.start(override=True)
        else:
            self.spring_y.set_coefficient(0.0)
            self.spring.setCondition(self.spring_y)
            self.spring.start(override=True)

    def find_xp_gear_orientation(self, x, y, z):
        pass

    @override
    def on_event(self, event, *args):
        super().on_event(event, *args)
        logging.info(f"on_event {event} {args}")

        if event == "STOP":
            self.on_timeout()

    #: Axis-contention probe, built on the first telemetry frame.  It runs
    #: on every installation; only its raw capture is behind a setting.
    _axis_jitter = None

    #: The axis a reading belongs to, the telemetry field it arrives in, and
    #: which of this role's two custom-axis settings governs it.  Commands
    #: are collected from the send itself rather than from the effect path
    #: that raised them, so this holds for every aircraft class and control
    #: layout without each having to take part.
    #:
    #: A role drives one pair, so 'x' is the aileron on a joystick and the
    #: rudder on pedals; only the role's own axes ever carry a command.
    _PROBE_AXES = (('elevator', 'ElevPos', 'y'),
                   ('aileron', 'AileronPos', 'x'),
                   ('rudder', 'RudderPos', 'x'),
                   ('collective', 'CollectivePos', 'y'),
                   ('tail_rotor', 'TailRotorPos', 'x'),
                   # The axis key names the control; the field names the
                   # variable it is read from, which is not cyclic-specific.
                   ('cyclic_lat', 'YokeXLinearPos', 'x'),
                   ('cyclic_lon', 'YokeYPos', 'y'),
                   ('elev_trim', 'ElevTrimPct', None))

    def _probe_command_scale(self, side):
        """What a recorded command must be multiplied by to be comparable
        with the reported position.

        The recording is made where the axis is sent, which sees only the
        already-scaled value and assumes the usual range.  An aircraft
        configured with a custom axis may be sending at 1, 100, 256 or 4096
        instead, and reading that at the usual range would put the residual
        out by the ratio - a false finding rather than a missing one.  The
        ratio is applied here, where the configuration is known; sign is
        left to the probe, which fits it either way.
        """
        if side is None:
            return 1.0
        try:
            if not getattr(self, 'enable_custom_%s_axis' % side, False):
                return 1.0
            used = float(getattr(self, 'raw_%s_axis_scale' % side, 0) or 0)
            if used <= 0:
                return None            # unknown range: better uncovered
            return AXIS_EVENT_RANGE / used
        except (TypeError, ValueError):
            return None

    def _sync_xplane_ap_state(self, telem_data: BaseTelemetryData):
        """X-Plane counterpart of the custom autopilot variable (MSFS
        subscribes it as APMaster).  The dataref is subscribed under this
        device's own tag, because the plugin's subscription table is shared by
        every instance and each device sets its own variable, and its value
        replaces APServos in this frame before anything reads it.

        Telemetry:
            Read: APServos_<device> - the dataref the setting names
            Written: APServos       - while the setting is enabled
        """
        if not self._sim_is_xplane():
            return
        var = (self.custom_ap_var or "").strip() if self.custom_ap_var_enabled else ""
        if var and "/" not in var:
            self.flag_error(f"Custom Autopilot Variable '{var}' is not a dataref path")
            var = ""
        tag = f"APServos_{G.device_type or 'joystick'}"
        # the stock autopilot flags (servos_on and the like) are int datarefs
        self._sync_xplane_dataref(tag, var or None, dtype="int")
        if var:
            telem_data["APServos"] = telem_data.get(tag) or 0

    def _probe_axis_jitter(self, telem_data: BaseTelemetryData):
        """Feed the simulator's control-input positions to the probe.

        Commands are taken, not read, so an axis nothing was sent on this
        frame offers none and is recorded with nothing to difference it
        against rather than against a stale value.  Each reported value is
        brought into the command's range and sense here, so the probe
        compares like with like.  An axis the simulator does not report
        arrives as None and is skipped.
        """
        probe = self._axis_jitter
        if probe is None:
            probe = self._axis_jitter = AxisJitterMonitor.if_enabled()
        for axis, field, side in self._PROBE_AXES:
            command, verified = take_axis_command(axis)
            if command is not None:
                scale = self._probe_command_scale(side)
                command = None if scale is None else command * scale
                probe.set_provisional(axis, not verified)
            reported = getattr(telem_data, field, None)
            if axis == 'collective' and reported is not None:
                # reported 0..1 in the opposite sense to the command, which
                # is in the -1..1 the other axes share
                reported = 1.0 - reported * 2.0
            probe.sample(axis, reported, command)
        probe.poll()

    @staticmethod
    def _wheels_by_name(telem_data: BaseTelemetryData) -> None:
        """On MSFS 2024, take WeightOnWheels from the wheels' names when they
        read their own wheels.  A modular aircraft keeps its wheels wherever
        the merge put them (the C172SP's are contact points 7, 8, 9), so
        points 0-2 read nothing.  A name the aircraft lacks resolves to
        point 0, so when Wheel_Left and Wheel_Right both echo point 0 in the
        same frame the names mean nothing and 0-2 stand, as on every
        2020-format aircraft.  Stateless and per frame: in the air every
        value is zero and the choice does not matter."""
        named = telem_data.get('WheelsByName')
        wow = telem_data.get('WeightOnWheels')
        if not (isinstance(named, (list, tuple)) and len(named) == 3
                and isinstance(wow, (list, tuple)) and wow):
            return
        point0 = wow[0]
        if named[1] == point0 and named[2] == point0:
            return
        telem_data['WeightOnWheels'] = list(named)

    @override
    def on_telemetry(self, telem_data: BaseTelemetryData):
        self.effects["pause_spring"].destroy()

        if telem_data.InHangar:
            return

        self._wheels_by_name(telem_data)

        self._probe_axis_jitter(telem_data)
        self._sync_runtime_simvar(
            "HydSys", self.hydraulic_source_var if self._hydraulic_source_active() else None,
            sc_unit="number")
        self._sync_runtime_simvar(
            "APMaster", self.custom_ap_var if self.custom_ap_var_enabled else None, sc_unit="number")
        self._sync_xplane_ap_state(telem_data)
        self._sync_ap_follow_sources()

        if self._sim_is_xplane():
            self.toggle_xp_control()

        if self._sim_is_xplane():
            incidence_vec = Vector(telem_data.VelAcf)
        else:
            incidence_vec = Vector(telem_data.VelWorld)
            wind_vec = Vector(telem_data.AmbWind)
            incidence_vec = incidence_vec - wind_vec
            incidence_vec = incidence_vec.rotY(-(telem_data.Heading * rad))
            incidence_vec = incidence_vec.rotX(-telem_data.Pitch * rad)
            incidence_vec = incidence_vec.rotZ(-telem_data.Roll * rad)

        telem_data.Incidence = list(incidence_vec)

        #
        ### Generic Aircraft Class Telemetry Handler
        if not "AircraftClass" in telem_data:
            telem_data.AircraftClass = "GenericAircraft"  # inject aircraft class into telemetry

        if self.is_trimwheel():
            # A trimwheel is a single-purpose device: run ONLY the trimwheel
            # routine. Skipping super() stops the entire cooperative effects
            # chain (engine rumble, buffeting, g-force, ...) — those effects
            # played through the wheel after the mixin refactor lost the old
            # early-return guards. Subclass on_telemetry overrides with code
            # AFTER their super() call must carry their own is_trimwheel()
            # guard (cf. Helicopter/GliderAircraft/FlyInsideHelicopter).
            self.msfs_update_trimwheel(telem_data)
            return

        super().on_telemetry(telem_data)

        self.msfs_update_stick_shaker(telem_data)

    @override
    def on_timeout(self):
        if not self.effects["pause_spring"].started:
            super().on_timeout()

        self.cyclic_spring_init = 0

        if self.center_spring_on_pause:
            self.spring_x.set_coefficient(float(self.pause_spring_gain))
            self.spring_y.set_coefficient(float(self.pause_spring_gain))
            self.spring_x.set_offset(0.0)
            self.spring_y.set_offset(0.0)

            pause_spring = self.effects["pause_spring"].spring()
            pause_spring.setCondition(self.spring_x)
            pause_spring.setCondition(self.spring_y)
            pause_spring.start()
