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
SimConnectManager Module

This module provides a SimConnect interface for Microsoft Flight Simulator (MSFS) telemetry
and force feedback systems. It manages communication with MSFS via SimConnect to retrieve
aircraft telemetry data and send control inputs for force feedback devices.

The module includes:
- SimVar: Individual simulation variable representation
- SimVarArray: Array of simulation variables for multi-dimensional data
- SimConnectManager: Main class for managing SimConnect connection and data flow

Author: Valmantas Palikša, Micah Frisby
License: GPL-3.0
"""

from simconnect import *
from ctypes import byref, cast, sizeof, c_double, c_void_p, create_string_buffer
import itertools
from telemffb.utils import dbprint
from telemffb.utils.TransformExpr import TransformExpr
import time
import threading
import logging
import os
import telemffb.globals as G
from telemffb.utils.AxisJitter import record_axis_command
from enum import IntEnum

surface_types = {
    0: "Concrete",
    1: "Grass",
    2: "Water",
    3: "Grass_bumpy",
    4: "Asphalt",
    5: "Short_grass",
    6: "Long_grass",
    7: "Hard_turf",
    8: "Snow",
    9: "Ice",
    10: "Urban",
    11: "Forest",
    12: "Dirt",
    13: "Coral",
    14: "Gravel",
    15: "Oil_treated",
    16: "Steel_mats",
    17: "Bituminus",
    18: "Brick",
    19: "Macadam",
    20: "Planks",
    21: "Sand",
    22: "Shale",
    23: "Tarmac",
    24: "Wright flyer track",
}

class SimConnectException(IntEnum):
    NONE = 0
    ERROR = 1
    SIZE_MISMATCH = 2
    UNRECOGNIZED_ID = 3
    UNOPENED = 4
    VERSION_MISMATCH = 5
    TOO_MANY_GROUPS = 6
    NAME_UNRECOGNIZED = 7
    TOO_MANY_EVENT_NAMES = 8
    EVENT_ID_DUPLICATE = 9
    TOO_MANY_MAPS = 10
    TOO_MANY_OBJECTS = 11
    TOO_MANY_REQUESTS = 12
    WEATHER_INVALID_PORT = 13
    WEATHER_INVALID_METAR = 14
    WEATHER_UNABLE_TO_GET_OBSERVATION = 15
    WEATHER_UNABLE_TO_CREATE_STATION = 16
    WEATHER_UNABLE_TO_REMOVE_STATION = 17
    INVALID_DATA_TYPE = 18
    INVALID_DATA_SIZE = 19
    DATA_ERROR = 20
    INVALID_ARRAY = 21
    CREATE_OBJECT_FAILED = 22
    LOAD_FLIGHTPLAN_FAILED = 23
    OPERATION_INVALID_FOR_OBJECT_TYPE = 24
    ILLEGAL_OPERATION = 25
    ALREADY_SUBSCRIBED = 26
    INVALID_ENUM = 27
    DEFINITION_ERROR = 28
    DUPLICATE_ID = 29
    DATUM_ID = 30
    OUT_OF_BOUNDS = 31
    ALREADY_CREATED = 32
    OBJECT_OUTSIDE_REALITY_BUBBLE = 33
    OBJECT_CONTAINER = 34
    OBJECT_AI = 35
    OBJECT_ATC = 36
    OBJECT_SCHEDULE = 37
    JETWAY_DATA = 38
    ACTION_NOT_FOUND = 39
    NOT_AN_ACTION = 40
    INCORRECT_ACTION_PARAMS = 41
    GET_INPUT_EVENT_FAILED = 42
    SET_INPUT_EVENT_FAILED = 43

class SimVar:
    """
    Represents a single simulation variable from Microsoft Flight Simulator.
    
    A SimVar encapsulates a single telemetry data point from MSFS, including
    its name, SimConnect variable reference, units, data type, and optional
    scaling or transformation functions.
    
    Attributes:
        name (str): The friendly name for this simulation variable
        var (str): The SimConnect variable name (e.g., "AIRSPEED TRUE")
        sc_unit (str): The SimConnect unit specification
        unit (str): The preferred output unit (optional)
        datatype: The SimConnect data type (DATATYPE_FLOAT64, etc.)
        scale (float): Optional scaling factor applied to the raw value
        mutator (callable): Optional function to transform the raw value
        parent (SimVarArray): Parent array if this SimVar is part of an array
        index (int): Index within parent array if applicable
    """
    
    def __init__(self, name, var, sc_unit, unit=None, datatype=DATATYPE_FLOAT64, scale=None, mutator=None):
        """
        Initialize a SimVar instance.
        
        Args:
            name (str): Friendly name for the variable
            var (str): SimConnect variable name
            sc_unit (str): SimConnect unit specification
            unit (str, optional): Preferred output unit
            datatype: SimConnect data type constant
            scale (float, optional): Scaling factor for the value
            mutator (callable, optional): Function to transform the value
        """
        self.name = name
        self.var = var
        self.scale = None if TransformExpr.is_blank(scale) else scale
        self.mutator = mutator
        self.sc_unit = sc_unit
        self.unit = unit
        self.datatype = datatype
        self.parent = None
        self.index = None # index for multivariable simvars
        if self.sc_unit.lower() in ["bool", "enum"]:
            self.datatype = DATATYPE_INT32
        self._scale_transform = None

    def _build_scale_transform(self):
        """
        Convert the public 'scale' value into a Transform instance, or None
        for a null scale.
        """
        if isinstance(self.scale, TransformExpr):
            return self.scale

        if isinstance(self.scale, (int, float, str)):
            return TransformExpr.from_setting(self.scale)

        raise TypeError(
            f"Invalid scale type for SimVar '{self.name}': {type(self.scale)}"
        )

    def _calculate(self, input):
        """
        Apply scaling and mutation transformations to a raw input value.
        
        Args:
            input: The raw value from SimConnect
            
        Returns:
            The transformed value after applying mutator and scaling
        """
        if self.mutator:
            input = self.mutator(input)

        if self.scale is not None:
            if self._scale_transform is None:
                self._scale_transform = self._build_scale_transform()
                if self._scale_transform is None:
                    self.scale = None
                    return input
            input = self._scale_transform.apply(input)

        return input

    def __repr__(self) -> str:
        """
        Return a string representation of the SimVar.
        
        Returns:
            str: String representation showing name and variable reference
        """
        return f"SimVar({self.name} '{self.var}')"

    @property
    def c_type(self):
        """
        Get the corresponding ctypes type for this SimVar's datatype.
        
        Returns:
            ctypes type: The appropriate ctypes type for SimConnect data handling
        """
        types = {
            DATATYPE_FLOAT64: c_double,
            DATATYPE_FLOAT32: c_float,
            DATATYPE_INT32: c_long,
            DATATYPE_STRING32: c_char*32,
            DATATYPE_STRING128: c_char*128
        }
        return types[self.datatype]

class SimVarArray:
    """
    Represents an array of related simulation variables from Microsoft Flight Simulator.
    
    A SimVarArray groups multiple related SimVars together, such as engine parameters
    for multi-engine aircraft or X/Y/Z components of vectors. It can handle both
    indexed variables (e.g., "ENGINE 1 RPM", "ENGINE 2 RPM") and keyword-based
    variables (e.g., "VELOCITY BODY X", "VELOCITY BODY Y").
    
    Attributes:
        name (str): The base name for this variable array
        var (str): The SimConnect variable template with placeholders
        unit (str): The unit specification for all variables in the array
        type: The SimConnect data type for all variables
        scale (float): Optional scaling factor applied to all values
        vars (list): List of individual SimVar instances in this array
        values (list): Current values for each variable in the array
        min (int): Minimum index for indexed variables
        max (int): Maximum index for indexed variables
        keywords (tuple): Keywords for keyword-based variables
    """
    
    def __init__(self, name, var, unit, type=DATATYPE_FLOAT64, scale=None, min=0, max=1, keywords=None):
        """
        Initialize a SimVarArray instance.
        
        Args:
            name (str): Base name for the variable array
            var (str): SimConnect variable template (use <> for keyword substitution)
            unit (str): Unit specification for all variables
            type: SimConnect data type constant
            scale (float, optional): Scaling factor for all values
            min (int): Minimum index for indexed variables (default: 0)
            max (int): Maximum index for indexed variables (default: 1)
            keywords (tuple, optional): Keywords for keyword-based variables
        """
        self.name = name
        self.var = var
        self.unit = unit
        self.type = type
        self.scale = scale
        self.vars = []
        self.values = []
        self.min = min
        self.max = max
        self.keywords = keywords
        if keywords is not None:
            for key in keywords:
                index = keywords.index(key)
                simvar = var.replace("<>", key)
                v = SimVar(name, simvar, unit, None, type, scale)
                v.index = index
                v.parent = self
                self.vars.append(v)
                self.values.append(0)
        else:
            for index in range(min, max+1):
                if index < min:
                    self.values.append(0)
                else:
                    v = SimVar(name, f"{var}:{index}", unit, None, type, scale)
                    v.index = index
                    v.parent = self
                    self.vars.append(v)
                    self.values.append(0)
    def clone(self):
        """
        Return new SimVarArray object with copied values from called instance.
        
        This method creates a separate copy of existing SimVarArrays for editing 
        during dynamic subscriptions without modifying the original array.
        
        Returns:
            SimVarArray: A new instance with the same configuration as this one
        """
        cloned_sv_array = SimVarArray(self.name, self.var, self.unit, type=self.type, scale=self.scale, min=self.min, max=self.max, keywords=self.keywords)
        return cloned_sv_array



def is_input_event(var) -> bool:
    """Whether a variable reference names one of the aircraft's input
    events (a "B:" variable), which SimConnect addresses by hash rather
    than through a data definition."""
    return isinstance(var, str) and var[:2].upper() == "B:"


def is_simvar_name(var) -> bool:
    """Whether a write target names a SimVar rather than a key event: an
    "A:" prefix, or a space in the name, since event names never carry one."""
    return isinstance(var, str) and (var[:2].upper() == "A:" or " " in var.strip())


def simvar_write_units(var: str) -> str:
    """The units a SimVar written through the axis path is set in: the
    control-position variables take "position" (-1..1), anything else "number"."""
    return "position" if var.strip().upper().endswith("POSITION") else "number"


EV_PAUSED = 65499 # id for paused event
EV_STARTED = 65498 # id for started event
EV_STOPPED = 65497  # id for stopped event
EV_SIMSTATE = 65496


#: Owners of variables added at runtime, in the order they are applied: a later
#: source wins a name both define.  An override row beats a variable an aircraft
#: class subscribes on its own, and a variable the user names on the settings page
#: beats both: what the settings page says is final.
RUNTIME_SOURCE_MODULE = "module"
RUNTIME_SOURCE_OVERRIDE = "override"
RUNTIME_SOURCE_SETTING = "setting"
RUNTIME_SOURCE_ORDER = (RUNTIME_SOURCE_MODULE, RUNTIME_SOURCE_OVERRIDE, RUNTIME_SOURCE_SETTING)


class SimConnectManager(threading.Thread):
    """
    Manages SimConnect communication with Microsoft Flight Simulator.
    
    This class provides a threaded interface to Microsoft Flight Simulator's SimConnect
    system, handling telemetry data retrieval, event transmission, and connection management.
    It supports both MSFS 2020 and MSFS 2024.
    
    The manager maintains a comprehensive set of predefined simulation variables covering
    aircraft state, control surfaces, engines, environmental conditions, and system states.
    It also supports dynamic addition of custom variables and arrays.
    
    Key Features:
    - Automatic connection and reconnection handling
    - Comprehensive telemetry data collection
    - Event and datum transmission to MSFS
    - Support for both static and dynamic variable subscriptions
    - Pause/stop state detection and handling
    - Version detection (MSFS 2020/2024)
    
    Attributes:
        sim_vars (list): Predefined simulation variables
        sc: SimConnect instance (when connected)
        connected_version (str): Detected MSFS version
    """

    sim_vars = [
        SimVar("T", "ABSOLUTE TIME","Seconds" ),
        SimVar("N", "TITLE", "", datatype=DATATYPE_STRING128),
        SimVar("G", "G FORCE", "Number"),
        SimVarArray("AccBody", "ACCELERATION BODY <>", "feet per second squared", scale=0.031081, keywords=("X", "Y", "Z")), #scale fps/s to g
        SimVar("TAS", "AIRSPEED TRUE", "meter/second"),
        SimVar("IAS", "AIRSPEED INDICATED", "meter/second"),
        SimVar('CameraState', "CAMERA STATE", "Enum"),
        SimVar('IsInVr', "IS IN VR", "Bool"),
        SimVar("GroundSpeed", "GROUND VELOCITY", "meter/second"),
        SimVar("AirDensity", "AMBIENT DENSITY", "kilograms per cubic meter"),
        SimVar("AoA", "INCIDENCE ALPHA", "degrees"),
        SimVar("StallAoA", "STALL ALPHA", "degrees"),
        SimVar("SideSlip", "INCIDENCE BETA", "degrees"),
        SimVar("ElevDefl", "ELEVATOR DEFLECTION", "degrees"),
        SimVar("ElevDeflPct", "ELEVATOR DEFLECTION PCT", "Percent Over 100"),
        SimVar("ElevPos", "ELEVATOR POSITION", "Percent Over 100"),
        SimVar("ElevTrim", "ELEVATOR TRIM POSITION", "degrees"),
        SimVar("ElevTrimPct", "ELEVATOR TRIM PCT", "Percent Over 100"),
        SimVar("ElevTrimPct_ex1", "ELEVATOR TRIM PCT EX1", "Percent Over 100", scale="(2 * x) - 1"),
        SimVar("ElevTrimDnLmt", "ELEVATOR TRIM DOWN LIMIT", "degrees"),
        SimVar("ElevTrimUpLmt", "ELEVATOR TRIM UP LIMIT", "degrees"),
        SimVar("ElevTrimNeutral", "ELEVATOR TRIM NEUTRAL", "degrees"),
        SimVar("ElevTrimMax", "ELEVATOR TRIM MAX", "degrees"),  #2024 only (up)
        SimVar("ElevTrimMin", "ELEVATOR TRIM MIN", "degrees"),  #2024 only (down)
        SimVar("AileronDefl", "AILERON AVERAGE DEFLECTION", "degrees"),
        SimVarArray("AileronDeflPctLR", "AILERON <> DEFLECTION PCT", keywords=("LEFT", "RIGHT"), unit="Percent Over 100"),
        SimVar("AileronPos", "AILERON POSITION", "Percent Over 100"),
        SimVar("AileronTrim", "AILERON TRIM", "degrees"),
        SimVar("AileronTrimPct", "AILERON TRIM PCT", "Percent Over 100"),
        SimVarArray("PropThrust", "PROP THRUST", "kilograms", min=1, max=4, scale=10),#scaled to newtons
        SimVarArray("PropRPM", "PROP RPM", "RPM", min=1, max=4),
        SimVar("RotorRPM", "ROTOR RPM:1", "RPM"),
        SimVar("DynPressure", "DYNAMIC PRESSURE", "pascal"),
        SimVar("APMaster", "AUTOPILOT MASTER", "Bool"),
        SimVar("RudderDefl", "RUDDER DEFLECTION", "degrees"),
        SimVar("RudderDeflPct", "RUDDER DEFLECTION PCT", "Percent Over 100"),
        SimVar("RudderPos", "RUDDER POSITION", "Percent Over 100"),
        SimVar("CollectivePos", "COLLECTIVE POSITION", "Percent Over 100"),
        SimVar("TailRotorPos", "TAIL ROTOR PEDAL POSITION", "Percent Over 100"),
        # Named for the variables they are, not the control they happen
        # to be read for: a rotorcraft reports its CYCLIC on these, since
        # AILERON/ELEVATOR POSITION sit flat at zero on several of them.
        # The LINEAR variant is a different variable from the plain one -
        # the plain carries the simulator's non-linear response curve,
        # which would stand as a permanent residual against a command.
        SimVar("YokeXLinearPos", "YOKE X POSITION LINEAR", "Percent Over 100"),
        SimVar("YokeYPos", "YOKE Y POSITION", "Percent Over 100"),
        SimVar("RudderTrimPct", "RUDDER TRIM PCT", "Percent Over 100"),
        SimVar("Pitch", "PLANE PITCH DEGREES", "degrees"),
        SimVar("Roll", "PLANE BANK DEGREES", "degrees"),
        SimVar("CyclicTrimX", "ROTOR LATERAL TRIM PCT", "Percent Over 100"),
        SimVar("CyclicTrimY", "ROTOR LONGITUDINAL TRIM PCT", "Percent Over 100"),
        SimVar("Heading", "PLANE HEADING DEGREES TRUE", "degrees"),
        SimVarArray("VelRotBody", "ROTATION VELOCITY BODY <>", "degrees per second", keywords=("X", "Y", "Z")),
        SimVarArray("AccRotBody", "ROTATION ACCELERATION BODY <>", "degrees per second squared", keywords=("X", "Y", "Z")),
        SimVarArray("DesignSpeed", "DESIGN SPEED <>", "meter/second", keywords=("VC", "VS0", "VS1")),
        SimVar("RefMaxIAS", "REFERENCE SPEED MAX IAS", "meter/second"),
        SimVar("RefMaxIAS_kt", "REFERENCE SPEED MAX IAS", "knots"),
        SimVar("VerticalSpeed", "VERTICAL SPEED", "meter/second"),
        SimVarArray("Brakes", "BRAKE <> POSITION", "Position", keywords=("LEFT", "RIGHT")),
        #SimVar("LinearCLAlpha", "LINEAR CL ALPHA", "Per Radian"),
        #SimVar("SigmaSqrt", "SIGMA SQRT", "Per Radian"),
        SimVar("SimDisabled", "SIM DISABLED", "Bool"),
        SimVar("SimOnGround", "SIM ON GROUND", "Bool"),
        SimVar("InHangar", "PLANE IN PARKING STATE", "Bool"),
        SimVar("Slew", "IS SLEW ACTIVE", "Bool"),
        SimVar("SurfaceType", "SURFACE TYPE", "Enum", mutator=lambda x: surface_types.get(x, "unknown")),
        SimVar("SimconnectCategory", "CATEGORY", "", datatype=DATATYPE_STRING128),
        SimVar("EngineType", "ENGINE TYPE", "Enum"),
        SimVarArray("EngRPM", "GENERAL ENG PCT MAX RPM", "percent", min=1, max=4),
        SimVarArray("ThrottlePct", "GENERAL ENG THROTTLE LEVER POSITION", "percent", min=1, max=4),
        SimVar("NumEngines", "NUMBER OF ENGINES", "Number", datatype=DATATYPE_INT32),
        SimVarArray("AmbWind", "AMBIENT WIND <>", "meter/second", keywords= ("X", "Y", "Z")),
        SimVarArray("RelWind", "RELATIVE WIND VELOCITY BODY <>", "meter/second", keywords= ("X", "Y", "Z")),
        SimVarArray("VelWorld", "VELOCITY WORLD <>", "meter/second", keywords= ("X", "Y", "Z")),
        SimVarArray("WeightOnWheels", "CONTACT POINT COMPRESSION", "Number", min=0, max=2),
        SimVarArray("WheelsByName", "CONTACT POINT COMPRESSION:'Wheel_<>'_n", "Number",
                    keywords=("Central", "Left", "Right")),
        SimVarArray("Flaps", "TRAILING EDGE FLAPS <> PERCENT", "Percent Over 100", keywords=("LEFT", "RIGHT")),
        SimVarArray("Gear", "GEAR <> POSITION", "Percent Over 100", keywords=("LEFT", "RIGHT")),
        SimVarArray("RetractableGear", "IS GEAR RETRACTABLE", "bool"),
        SimVarArray("Spoilers", "SPOILERS <> POSITION", "Percent Over 100", keywords=("LEFT", "RIGHT")),
        SimVarArray("Afterburner", "TURB ENG AFTERBURNER", "Number", min=1, max=2),
        SimVar("AfterburnerPct", "TURB ENG AFTERBURNER PCT ACTIVE", "Percent Over 100"),
        SimVar("ACisFBW", "FLY BY WIRE FAC SWITCH", "bool"),
        SimVar("StallWarning", "STALL WARNING", "bool"),
        SimVar("CollectivePos", "COLLECTIVE POSITION", "percent over 100"),
        SimVar("TailRotorPedalPos", "TAIL ROTOR BLADE PITCH PCT", "percent over 100"),
        SimVarArray("HydPress", "HYDRAULIC PRESSURE", "psi", min=1, max=2),
        SimVarArray("HydResPct", "HYDRAULIC RESERVOIR PERCENT", "Percent Over 100", min=1, max=2),
        SimVar("HydSwitch", "HYDRAULIC SWITCH", "bool"),
        SimVar("HydSys", "HYDRAULIC SYSTEM INTEGRITY", "Percent Over 100"),
        SimVar("_IS IN RTC", "IS IN RTC", "bool"),
        SimVar("_IS AVATAR", "IS AVATAR", "bool"),
        SimVar("_IS AIRCRAFT", "IS AIRCRAFT", "bool"),
        SimVar("_MOTION SIMULATION", "MOTION SIMULATION", "bool"),
        SimVar("CenterSteerAnglePct", "CONTACT POINT STEER ANGLE PCT", "percent over 100"),
        SimVar("WaterRudderExt", "WATER LEFT RUDDER EXTENDED", "percent over 100"),
        SimVar("ForceTrimSW", "L:TelemFFBHeliFT", "bool"),
    ]

    def __init__(self):
        """
        Initialize the SimConnectManager.
        
        Sets up the thread infrastructure and initializes all internal state variables
        for managing SimConnect communication, variable subscriptions, and data tracking.
        """
        threading.Thread.__init__(self, daemon=True)
        self.sc = None
        self._quit = False
        self.initial_subscribe_done = False
        self._sim_paused = False
        self._sim_started = 0
        self._sim_state = 0
        self._stop_state = 0
        self._stop_reasons = ()
        self._final_frame_sent = 0
        self._events_to_send = []
        self._simdatums_to_send = []
        self.subscribed_vars = []
        # source -> {name: SimVar}.  A "name:index" key addresses one element of a
        # SimVarArray.  Filled from the telemetry thread, read by this one.
        self._runtime_sim_vars = {}
        self._runtime_lock = threading.Lock()
        self.resubscribe = False
        self.current_simvars = []
        self.current_var_tracker = []
        self.new_var_tracker = []
        self.req_id = os.getpid()
        self.def_id = os.getpid()
        self.sv_dict = {}
        self.sv_units = {}               # name -> (sc_unit, scale), for the monitor's Unit column
        self.connected_version = None
        self._connect_attempts = 0
        # Input events ("B:" variables).  The sim addresses them by a
        # per-aircraft hash, so the wanted SimVars are held apart from the
        # data definition and resolved against an enumeration that is
        # redone for every aircraft.
        self._input_events = {}          # name without "B:" -> InputEvent, current aircraft
        self._b_vars = []                # SimVars whose var is a B: name
        self._b_hash_to_vars = {}        # subscribed hash -> [SimVar]: several names may read one event
        self._b_values = {}              # SimVar.name -> latest value, merged into every frame
        self._b_pending_writes = {}      # name without "B:" -> value, waiting for a hash
        self._b_unresolved_logged = set()
        self._b_enum_req = None          # request id of the enumeration in flight
        self._b_enum_found = {}          # descriptors gathered from a chunked enumeration
        self._b_enum_retry_at = None     # time to ask again after an empty answer
        self._b_enum_sent_at = 0.0
        self._b_enum_retries = 0
        self._b_enum_packet = None       # packet id of that request, to recognize its rejection
        self._b_get_reqs = {}            # request id -> SimVar, initial value reads
        self._b_req_iter = itertools.count(self.req_id + 0x10000)
        self._last_title = None
        self._sent_datums = {}           # packet id -> SimVar, the last subscription's definition calls



    def add_simvar(self, name, var, sc_unit, unit=None, datatype=DATATYPE_FLOAT64, scale=None, mutator=None,
                   source=RUNTIME_SOURCE_MODULE):
        """
        Add or override a simulation variable for the loaded aircraft.

        The variable joins every subscription built from now on, until it is removed,
        replaced by a later add of the same name from the same source, or cleared with
        the aircraft.  It must outlive the rebuild that first consumes it: subscriptions
        are rebuilt whenever any caller asks, and a caller only ever re-adds its own
        variables.  Call _resubscribe() to have it take effect.

        Args:
            name (str): Variable name. Use "name:index" format to override specific
                       array elements, zero-based (e.g., "PropRPM:1" for the second engine)
            var (str): SimConnect variable reference
            sc_unit (str): SimConnect unit specification
            unit (str, optional): Preferred output unit
            datatype: SimConnect data type constant
            scale (float, optional): Scaling factor for the value
            mutator (callable, optional): Function to transform the value
            source (str): Who owns the variable, so one owner can replace its set
                       without touching another's.  Where two sources name the same
                       variable, the later entry in RUNTIME_SOURCE_ORDER wins.
        """
        sv = SimVar(name.split(":")[0], var, sc_unit, unit=unit, datatype=datatype, scale=scale, mutator=mutator)
        if ":" in name:
            sv.index = int(name.split(":")[1])
        with self._runtime_lock:
            self._runtime_sim_vars.setdefault(source, {})[name] = sv

    def remove_simvar(self, name, source=RUNTIME_SOURCE_MODULE):
        """Drop one variable added with add_simvar(); the predefined variable of that
        name, if there is one, applies again.  Call _resubscribe() afterwards."""
        with self._runtime_lock:
            self._runtime_sim_vars.get(source, {}).pop(name, None)

    def has_override(self, name):
        """True when an sc_overrides entry names ``name``."""
        with self._runtime_lock:
            return name in self._runtime_sim_vars.get(RUNTIME_SOURCE_OVERRIDE, {})

    def clear_runtime_simvars(self, source=None):
        """Drop every variable added with add_simvar(), or only one source's."""
        with self._runtime_lock:
            if source is None:
                self._runtime_sim_vars.clear()
            else:
                self._runtime_sim_vars.pop(source, None)

    def substitute_simvars(self):
        """
        Build the final list of simulation variables by merging predefined and custom variables.
        
        This method combines the predefined sim_vars list with the variables added at runtime
        through add_simvar(), handling both individual variable overrides and SimVarArray element
        overrides. It creates cloned copies of SimVarArrays when individual elements need to
        be modified to avoid affecting the original definitions.
        
        Returns:
            list: The final list of SimVar and SimVarArray objects to subscribe to
        """
        # build a combined list of the pre-defined simvars from __init__ and any new/updated simvars that have been set by a model
        master_list = list(self.sim_vars)
        with self._runtime_lock:
            sources = list(RUNTIME_SOURCE_ORDER) + [k for k in self._runtime_sim_vars if k not in RUNTIME_SOURCE_ORDER]
            runtime = {}
            for source in sources:
                runtime.update(self._runtime_sim_vars.get(source, {}))
        override_list = [sv for key, sv in runtime.items() if ":" not in key]
        array_elements = [sv for key, sv in runtime.items() if ":" in key]

        master_dict = {simvar.name: simvar for simvar in master_list}
        override_dict = {simvar.name: simvar for simvar in override_list}

        for sv_array_override in array_elements:
            """clone each SimVarArray that we need to override so that we can modify its elements while leaving the 
            original in-tact.  Then add those simvars to the override dictionary for later processing
            """
            sv_array = master_dict.get(sv_array_override.name, None)  # Get Array element from master dictionary
            if sv_array is None:
                logging.error(f"Error resubscribing to SimVarArray element for '{sv_array_override.name}':  SimVarArray does not exist")
                continue
            if sv_array_override.name in override_dict:
                """if  the key already exists we have likely already cloned the original simvar array and this is 
                just another simvar to replace in the same array"""
                continue
            override_dict[sv_array_override.name] = sv_array.clone()  # create the cloned copy, add to override dictionary

        for sv in array_elements:
            """Now iterate through any overrides for SimVarArrays.  For each overridden simvar, we find the matching
            array and replace the simvar index given in the config file"""
            sv_array = override_dict.get(sv.name, None)  # Get cloned Array from override dictionary
            if sv_array is None:  # Check if  'name:idx' given in the config file is invalid and does not match an existing SimVarArray
                logging.error(f"Error resubscribing to SimVarArray element for '{sv.name}':  SimVarArray does not exist")
                continue

            if not 0 <= int(sv.index) < len(sv_array.vars):  # Check whether the given index to override exists in the SimVarArray
                logging.error(f"Error resubscribing to SimVarArray element for '{sv.name}':  The index '{sv.index}' doex not exist in SimVarArray '{sv.name}'")
                continue

            sv_array.vars[int(sv.index)] = sv  # Replace the defined index with the new simvar
            sv_array.vars[int(sv.index)].parent = sv_array  # set parent of newly replaced simvar array element

            override_dict[sv_array.name] = sv_array

        # Update the master dict with the override dict
        # This replaces any existing entries with the override ones and adds new ones
        master_dict.update(override_dict)

        resulting_list = list(master_dict.values())  # Convert the final dictionary back into a list

        self.new_var_tracker.clear()
        self.sv_dict.clear()
        self.sv_units.clear()

        for sv in resulting_list:
            # build list of just the simvar / l:var for use in comparing to currently subscribed list (self.current_var_tracker)
            if isinstance(sv, SimVarArray):
                for sv in sv.vars:
                    self.new_var_tracker.append(sv.var)
                    self.sv_dict[sv.name] = sv.var
                    self.sv_units[sv.name] = (sv.sc_unit, sv.scale)
            else:
                self.new_var_tracker.append(sv.var)
                self.sv_dict[sv.name] = sv.var
                self.sv_units[sv.name] = (sv.sc_unit, sv.scale)

        return resulting_list

    def _subscribe(self):
        """
        Subscribe to simulation variables with SimConnect.
        
        This method handles the SimConnect subscription process by:
        1. Building the final variable list via substitute_simvars()
        2. Checking if resubscription is needed (variable list changed)
        3. Clearing old subscriptions if necessary
        4. Adding all variables to a new data definition
        5. Requesting periodic data updates from MSFS
        
        The subscription only occurs if the variable list has changed since the
        last subscription to avoid unnecessary SimConnect overhead.
        """

        sim_vars = self.substitute_simvars()

        if self.current_var_tracker == self.new_var_tracker:
            # the current subscription matches the needed vars.. no need to resubscribe
            return
        else:
            logging.info("Simvar list has changed, creating new SC subscription")
            if self.initial_subscribe_done:
                self.sc.ClearDataDefinition(self.def_id)
                self.def_id += 1
                # self.REQ_ID += 1
            self.initial_subscribe_done = True

        self.subscribed_vars.clear()
        self.current_var_tracker.clear()
        self.sv_dict.clear()
        self.sv_units.clear()
        self._sent_datums.clear()

        flat = []
        for sv in sim_vars:
            flat.extend(sv.vars if isinstance(sv, SimVarArray) else [sv])

        # The datum id i must stay the index into subscribed_vars: the
        # frame parser looks tagged values up by it.
        i = 0
        input_event_vars = []
        for sv in flat:
            self.current_var_tracker.append(sv.var)
            self.sv_dict[sv.name] = sv.var
            self.sv_units[sv.name] = (sv.sc_unit, sv.scale)
            if is_input_event(sv.var):
                input_event_vars.append(sv)
                continue
            res = self.sc.AddToDataDefinition(self.def_id, sv.var, sv.sc_unit, sv.datatype, 0, i)
            logging.debug(f"Result: {res} Subscribe SimVar {i} {sv}")
            self._note_sent_datum(sv)

            self.subscribed_vars.append(sv)
            i += 1

        self._sync_input_events(input_event_vars)

        self.sc.RequestDataOnSimObject(
            self.req_id,  # request identifier for response packets
            self.def_id,  # the data definition group
            OBJECT_ID_USER,
            PERIOD_SIM_FRAME,
            DATA_REQUEST_FLAG_TAGGED,# DATA_REQUEST_FLAG_CHANGED | DATA_REQUEST_FLAG_TAGGED,
            0,  # number of periods before starting events
            1,  # number of periods between events, e.g. with PERIOD_SIM_FRAME
            0,  # number of repeats, 0 is forever
        )

    # blocks and reads telemetry
    def _resubscribe(self):
        """
        Request a resubscription on the next telemetry read cycle.
        
        Sets a flag that will cause _read_telem() to call _subscribe()
        on the next iteration, allowing dynamic variable list updates.
        """
        self.resubscribe = True

    def set_simdatum_to_msfs(self, simvar, value, units=None):
        """
        Queue a simulation datum to be sent to MSFS.
        
        Args:
            simvar (str): The SimConnect variable name
            value: The value to set
            units (str, optional): Unit specification for the value
        """
        self._simdatums_to_send.append((simvar, value, units))

    def send_event_to_msfs(self, event, data: int = 0):
        """
        Queue an event to be sent to MSFS.
        
        Args:
            event (str): A key event name, an L:var, a B: input event, or a
                settable SimVar ("A:" prefix or a name with spaces), which is
                written as a datum
            data (int): The event data/value (default: 0)
        """
        if event == "DO_NOT_SEND": return
        # every axis TelemFFB drives passes through here, whatever effect
        # path raised it, so the contention probe is fed from this one place
        record_axis_command(event, data)
        self._events_to_send.append((event, data))

    def tx_simdatums_to_msfs(self):
        """
        Transmit all queued simulation datums to MSFS.
        
        Processes the queue of pending datum updates and sends them
        to MSFS via SimConnect. Handles and logs any transmission errors.
        """
        while self._simdatums_to_send:
            simvar, value, units = self._simdatums_to_send.pop(0)
            if is_input_event(simvar):
                self._set_input_event(simvar, value)
                continue
            try:
                self.sc.set_simdatum(simvar, value, units=units)
            except Exception as e:
                logging.error(f"Error sending {simvar} value {value} to MSFS: {e}")
                # self.telem_data['error'] = 1


    def tx_events_to_msfs(self):
        """
        Transmit all queued events to MSFS.
        
        Processes the queue of pending events and sends them to MSFS.
        Handles both standard SimConnect events and L:var (local variable)
        updates. L:vars are sent as simulation datums, while standard events
        use the SimConnect event system.
        """
        while self._events_to_send:
            event, data = self._events_to_send.pop(0)
            logging.debug(f"event {event}   data {data}")
            if is_input_event(event):
                self._set_input_event(event, data)
            elif event.startswith('L:'):
                self.set_simdatum_to_msfs(event, data, units="number")
            elif is_simvar_name(event):
                name = event[2:] if event[:2].upper() == "A:" else event
                self.set_simdatum_to_msfs(name, data, units=simvar_write_units(name))
            else:
                try:
                    self.sc.send_event(event, data)
                    # self.telem_data[event] = data
                except Exception as e:
                    logging.error(f"Error setting event:{event} value:{data} to MSFS: {e}")
                    # self.telem_data['error'] = 1

    def _note_sent_datum(self, sv):
        """Remember which datum the last packet carried, so a rejected
        name can be reported by name rather than by packet id."""
        try:
            pid = DWORD()
            self.sc.GetLastSentPacketID(byref(pid))
            self._sent_datums[pid.value] = sv
        except Exception:
            pass

    def _exception_detail(self, recv) -> str:
        sv = self._sent_datums.get(recv.dwSendID)
        return f" (datum {sv})" if sv is not None else ""

    @staticmethod
    def _exception_name(code) -> str:
        try:
            return SimConnectException(code).name
        except ValueError:
            return str(code)

    # --- input events ("B:" variables) -------------------------------------
    # Names are only meaningful through the current aircraft's enumeration,
    # so every subscription and write goes through the hash table that
    # enumeration fills, and the table is thrown away when the aircraft
    # changes or the connection reopens.

    def _reset_input_events(self):
        """Forget every hash: after (re)connecting nothing is subscribed
        and the table may belong to another session."""
        self._input_events = {}
        self._b_hash_to_vars = {}
        self._b_values = {}
        self._b_get_reqs = {}
        self._b_enum_req = None
        self._b_enum_found = {}
        self._b_enum_retry_at = None
        self._b_enum_retries = 0
        self._b_unresolved_logged = set()
        self._last_title = None
        if self._b_vars or self._b_pending_writes:
            self._request_input_event_enumeration()

    def _note_aircraft_title(self, title):
        """A new aircraft carries new hashes: drop the old table, its
        subscriptions and pending writes, and enumerate again when anything
        is wanted.  A write-only aircraft enumerates on its first write."""
        if title == self._last_title:
            return
        first = self._last_title is None
        self._last_title = title
        self._b_enum_retries = 0
        if first:
            # Frames only flow with an aircraft loaded, so a table already
            # in hand belongs to this one; an empty table means the
            # enumeration ran from the menu and must be asked again.
            if (self._b_vars or self._b_pending_writes) and not self._input_events:
                self._request_input_event_enumeration()
            return
        self._drop_input_event_subscriptions()
        self._input_events = {}
        self._b_pending_writes = {}
        self._b_unresolved_logged = set()
        # an answer still in flight lists the previous aircraft's events
        self._b_enum_req = None
        self._b_enum_found = {}
        self._b_enum_retry_at = None
        if self._b_vars:
            self._request_input_event_enumeration()

    def _drop_input_event_subscriptions(self):
        for h in list(self._b_hash_to_vars):
            try:
                self.sc.UnsubscribeInputEvent(h)
            except Exception as e:
                logging.debug(f"UnsubscribeInputEvent({h}) failed: {e}")
        self._b_hash_to_vars = {}
        self._b_get_reqs = {}

    def _sync_input_events(self, wanted):
        """Make the subscribed set match the wanted SimVars."""
        self._b_vars = list(wanted)
        for name in [n for n, v in self._b_values.items()
                     if n not in {sv.name for sv in self._b_vars}]:
            self._b_values.pop(name, None)
        wanted_keys = {(sv.name, sv.var) for sv in self._b_vars}
        for h, bound in list(self._b_hash_to_vars.items()):
            kept = [sv for sv in bound if (sv.name, sv.var) in wanted_keys]
            if kept:
                self._b_hash_to_vars[h] = kept
                continue
            try:
                self.sc.UnsubscribeInputEvent(h)
            except Exception as e:
                logging.debug(f"UnsubscribeInputEvent({h}) failed: {e}")
            self._b_hash_to_vars.pop(h)
        if not self._b_vars:
            return
        if self._input_events:
            self._resolve_input_events()
        else:
            self._request_input_event_enumeration()

    def _request_input_event_enumeration(self):
        if self.sc is None or self._b_enum_req is not None:
            return
        self._b_enum_req = next(self._b_req_iter)
        self._b_enum_found = {}
        self._b_enum_retry_at = None
        self._b_enum_sent_at = time.time()
        logging.info("SimConnect: asking the aircraft for its input events "
                     "(attempt %d)", self._b_enum_retries + 1)
        try:
            self.sc.EnumerateInputEvents(self._b_enum_req)
        except Exception as e:
            logging.warning(f"EnumerateInputEvents failed: {e}")
            self._b_enum_req = None
            return
        try:
            pid = DWORD()
            self.sc.GetLastSentPacketID(byref(pid))
            self._b_enum_packet = pid.value
        except Exception:
            self._b_enum_packet = None

    def _on_input_event_enumeration_refused(self):
        """The simulator answered the enumeration with an exception: it will
        not list this aircraft's input events, so asking again is pointless
        until the aircraft changes."""
        logging.warning("SimConnect: the simulator refused to list this "
                        "aircraft's input events; B: variables are unavailable "
                        "on it")
        self._b_enum_req = None
        self._b_enum_packet = None
        self._b_enum_found = {}
        self._b_enum_retry_at = None
        self._b_enum_retries = 3

    #: An enumeration a sim without the API never answers; past this it
    #: is given up so an aircraft change can ask again.
    _B_ENUM_TIMEOUT_S = 5.0

    def _tick_input_events(self):
        now = time.time()
        if self._b_enum_req is not None and now - self._b_enum_sent_at > self._B_ENUM_TIMEOUT_S:
            self._b_enum_req = None
            self._b_enum_found = {}
            if self._b_enum_retries < 3:
                self._b_enum_retries += 1
                self._b_enum_retry_at = now + 2.0
            else:
                logging.warning("SimConnect: input event enumeration unanswered; "
                                "B: variables need MSFS 2020 SU12 or later")
        if self._b_enum_retry_at is not None and now >= self._b_enum_retry_at:
            self._b_enum_retry_at = None
            self._request_input_event_enumeration()

    def _on_input_events_enumerated(self, recv):
        if recv.dwRequestID != self._b_enum_req:
            return
        for d in recv.descriptors():
            name = d.Name.decode("utf-8", errors="replace")
            self._b_enum_found[name] = InputEvent(name, d.Hash, d.eType)
        if recv.dwEntryNumber + 1 < recv.dwOutOf:
            return
        self._b_enum_req = None
        self._input_events = self._b_enum_found
        self._b_enum_found = {}
        if not self._input_events and self._b_enum_retries < 3:
            # An aircraft still loading answers with an empty list; ask
            # again a little later rather than declare every name missing.
            self._b_enum_retries += 1
            self._b_enum_retry_at = time.time() + 2.0
            logging.info("SimConnect: the aircraft listed no input events; "
                         "asking again shortly")
            return
        logging.info(f"SimConnect: {len(self._input_events)} input events on this aircraft")
        self._log_flight_control_input_events()
        self._resolve_input_events()
        self._flush_input_event_writes()

    #: What to call out of an aircraft's input events, for an axis whose
    #: reported position cannot be found among the simulator's own
    #: variables.
    #:
    #: The helicopter cyclic was that case and no longer is - it reports
    #: on YOKE X POSITION LINEAR and YOKE Y POSITION, while AILERON and
    #: ELEVATOR POSITION sit flat at zero on several rotorcraft.  What
    #: remains uncovered is an aircraft whose external flight model
    #: populates nothing at all; the FlyInside B206 registers no usable
    #: variable of its own either, so this is a hunting aid rather than
    #: a solution.
    _FLIGHT_CONTROL_EVENT_HINTS = ('CYCLIC', 'COLLECTIVE', 'PEDAL', 'ROTOR',
                                   'STICK', 'YOKE')

    def _log_flight_control_input_events(self):
        """Name the input events that might report a control's position.

        The full list runs to hundreds of names and belongs at debug; the
        few that look like flight controls are worth a normal line, because
        finding one is the only route to covering an axis the simulator
        reports nowhere else.
        """
        try:
            names = sorted(self._input_events)
            if not names:
                return
            logging.debug("SimConnect: input events: %s", ", ".join(names))
            hits = [n for n in names
                    if any(h in n.upper()
                           for h in self._FLIGHT_CONTROL_EVENT_HINTS)]
            if hits:
                logging.info("SimConnect: flight-control input events: %s",
                             ", ".join(hits))
        except Exception:
            logging.debug("Could not list input events", exc_info=True)

    def _resolve_input_events(self):
        for sv in self._b_vars:
            name = sv.var[2:]
            ev = self._input_events.get(name)
            if ev is None:
                self._warn_unresolved(name)
                continue
            bound = self._b_hash_to_vars.get(ev.hash)
            if bound is None:
                try:
                    self.sc.SubscribeInputEvent(ev.hash)
                except Exception as e:
                    logging.warning(f"SubscribeInputEvent({sv.var}) failed: {e}")
                    continue
                bound = self._b_hash_to_vars[ev.hash] = []
            if any(other is sv for other in bound):
                continue
            # The sim reports an event once per hash, so every name reading it
            # shares the one subscription.  A rebuilt SimVar of the same name
            # takes the old one's place, since it may carry a new transform.
            bound[:] = [other for other in bound if other.name != sv.name] + [sv]
            # subscriptions report changes only; fetch where it stands now
            req = next(self._b_req_iter)
            self._b_get_reqs[req] = sv
            try:
                self.sc.GetInputEvent(req, ev.hash)
            except Exception as e:
                logging.debug(f"GetInputEvent({sv.var}) failed: {e}")
                self._b_get_reqs.pop(req, None)

    def _warn_unresolved(self, name):
        if name in self._b_unresolved_logged:
            return
        self._b_unresolved_logged.add(name)
        logging.warning(f"SimConnect: input event B:{name} is not defined on this aircraft")

    def _store_input_event_value(self, sv, value):
        if isinstance(value, float):
            try:
                value = sv._calculate(value)
            except Exception as e:
                # A bad transform must not take the reader thread down;
                # the raw value is still worth more than none.
                if not getattr(sv, "_transform_warned", False):
                    sv._transform_warned = True
                    logging.warning(f"{sv}: transform {sv.scale!r} failed ({e}); using the raw value")
        self._b_values[sv.name] = value

    def _set_input_event(self, var, value):
        """Write a B: variable; a value for a name the table does not hold
        yet waits for the enumeration and is sent when it lands."""
        name = var[2:]
        ev = self._input_events.get(name)
        if ev is None:
            self._b_pending_writes[name] = value
            if self._input_events:
                self._warn_unresolved(name)
            else:
                self._request_input_event_enumeration()
            return
        try:
            if ev.type == INPUT_EVENT_TYPE_STRING or isinstance(value, str):
                buf = create_string_buffer(str(value).encode("utf-8"))
                self.sc.SetInputEvent(ev.hash, sizeof(buf), cast(buf, c_void_p))
            else:
                d = c_double(float(value))
                self.sc.SetInputEvent(ev.hash, sizeof(d), cast(byref(d), c_void_p))
        except Exception as e:
            logging.error(f"Error setting input event {var} value {value}: {e}")

    def _flush_input_event_writes(self):
        pending, self._b_pending_writes = self._b_pending_writes, {}
        for name, value in pending.items():
            if name in self._input_events:
                self._set_input_event("B:" + name, value)
            else:
                self._warn_unresolved(name)

    def _stop_reasons_for(self, data) -> tuple:
        """The reasons telemetry is stopped for this frame; empty while it flows.

        Both FS2020 and FS2024 stop on pause, slew, the walkaround avatar and RTC.

        MSFS 2024 also stops while MOTION SIMULATION which is an indication that
        telemetry may be flowing in the background but the user is in a menu or
        other non flying condition

        MSFS 2020 stops on AIRCRAFT IN PARKING STATE (InHangar) which is an
        indication that the user is in the menu system
        """
        reasons = []
        if self._sim_paused:
            reasons.append("paused")
        if data.get("Slew", 0):
            reasons.append("slew")
        if data.get("_IS AVATAR", False):
            reasons.append("avatar")
        if data.get("_IS IN RTC", False):
            reasons.append("rtc")
        if self.connected_version == "MSFS2024" and "_MOTION SIMULATION" in data:
            if not data.get("_MOTION SIMULATION"):
                reasons.append("no_motion")
        else:
            if data.get("InHangar", 0):
                reasons.append("hangar")
        return tuple(reasons)

    def _handle_recv(self, recv) -> bool:
        """Act on one dispatched message; False once the sim said Quit."""
        #print(f"got {recv.__class__.__name__}")
        if isinstance(recv, RECV_EXCEPTION):
            if (self._b_enum_req is not None
                    and self._b_enum_packet is not None
                    and recv.dwSendID == self._b_enum_packet):
                self._on_input_event_enumeration_refused()
                return True
            logging.warning(f"SimConnect exception [magenta]{self._exception_name(recv.dwException)}[/magenta], sendID {recv.dwSendID}, index {recv.dwIndex}{self._exception_detail(recv)}")
        elif isinstance(recv, RECV_QUIT):
            logging.info("Quit received")
            self.emit_event("Quit")
            return False
        elif isinstance(recv, RECV_OPEN):
            msfs_vers = recv.szApplicationName.decode('utf-8')
            if msfs_vers == 'SunRise':
                self.connected_version = "MSFS2024"
            elif msfs_vers == "KittyHawk":
                self.connected_version = "MSFS2020"
            else:
                self.connected_version = msfs_vers
            self.emit_event("Open")
            self._reset_input_events()

        elif isinstance(recv, RECV_EVENT):
            if recv.uEventID == EV_PAUSED:
                logging.debug(f"EVENT PAUSED,  EVENT: {recv.uEventID}, DATA: {recv.dwData}")
                self._sim_paused = recv.dwData
                self.emit_event("Paused", recv.dwData)
            elif recv.uEventID == EV_STARTED:
                logging.debug(f"EVENT STARTED,  EVENT: {recv.uEventID}, DATA: {recv.dwData}")
                self._sim_started = 1
                self.emit_event("SimStart")
                self._stop_state = False # clear stop state, this will cause a reload of current aircraft in telemFFB
            elif recv.uEventID == EV_STOPPED:
                logging.debug(f"EVENT STOPPED, EVENT: {recv.uEventID}, DATA: {recv.dwData}")
                self._sim_started = 0
                self.emit_event("SimStop")
            elif recv.uEventID == EV_SIMSTATE:
                logging.debug(f"EVENT SIMSTATE, EVENT: {recv.uEventID}, DATA: {recv.dwData}")
                self._sim_state = recv.dwData
                self.emit_event("SimState", recv.dwData)

        elif isinstance(recv, RECV_SIMOBJECT_DATA):
            logging.debug(f"Received SIMOBJECT_DATA with {recv.dwDefineCount} data elements, flags {recv.dwFlags}")
            #print(f"Received SIMOBJECT_DATA with {recv.dwDefineCount} data elements, flags {recv.dwFlags}")
            if recv.dwRequestID == self.req_id and recv.dwDefineID == self.def_id:
                #print(f"Matched request 0x{req_id:X}")
                data = {}
                data["SimPaused"] = self._sim_paused
                # data["FlightStarted"] = self._sim_state
                offset = RECV_SIMOBJECT_DATA.dwData.offset
                for _ in range(recv.dwDefineCount):
                    idx = cast(byref(recv, offset), POINTER(DWORD))[0]
                    offset += sizeof(DWORD)
                    # DATATYPE_FLOAT64 => c_double
                    try:
                        var : SimVar = self.subscribed_vars[idx]
                        c_type = var.c_type
                        if var.datatype == DATATYPE_STRING128: #fixme: other string types
                            val = str(cast(byref(recv, offset), POINTER(c_type))[0].value, "utf-8")
                        else:
                            val = cast(byref(recv, offset), POINTER(c_type))[0]
                        offset += sizeof(c_type)
                        val = var._calculate(val)

                        if var.parent: # var is part of array
                            var.parent.values[var.index-var.parent.min] = val
                            data[var.parent.name] = var.parent.values
                        else:
                            data[var.name] = val
                    except:
                        # dbprint("red", "**DEBUG*** Exception parsing SC FRAME")
                        continue

                self._note_aircraft_title(data.get("N"))
                data.update(self._b_values)

                reasons = self._stop_reasons_for(data)
                if reasons:
                    data["STOP"] = 1
                    data['_num_simvars'] = len(data)
                    data['msfs_vers'] = self.connected_version
                    # Packets are dropped while stopped, so the log names the
                    # conditions holding the stop, and names them again when
                    # they change.  The camera state is printed but not
                    # compared: it changes constantly in the menus.
                    if not self._stop_state or reasons != self._stop_reasons:
                        shown = ", ".join(
                            f"{r} (camera state {data.get('CameraState')})"
                            if r == "no_motion" else r
                            for r in reasons)
                        if not self._stop_state:
                            logging.info(f"MSFS telemetry stopped ({shown}): "
                                         "packets are suppressed until all of these clear")
                        else:
                            logging.info(f"MSFS telemetry still stopped, now ({shown})")
                        self._stop_reasons = reasons
                    if not self._stop_state:
                        self.emit_event("STOP")
                        self.emit_packet(data) # emit last packet
                        self._stop_state = True
                else:
                # print(f"!#$!#$!#$!#$ EMITTING PACKET LEN: {len(data)}")
                    if self._stop_state:
                        logging.info("MSFS telemetry resumed: stop condition cleared")
                    self._stop_state = False
                    self._stop_reasons = ()
                    if self.connected_version != "MSFS2024":
                        # refused by 2020: the slots hold their initial zeros
                        data.pop("WheelsByName", None)
                    self.emit_packet(data)
            else:
                # dbprint("green", f"**DEBUG*** got dispatch for OLD request: {recv.dwRequestID} defID: {recv.dwDefineID} | currrent defID: {self.def_id}")
                pass
        elif isinstance(recv, RECV_ENUMERATE_INPUT_EVENTS):
            self._on_input_events_enumerated(recv)
        elif isinstance(recv, RECV_SUBSCRIBE_INPUT_EVENT):
            for sv in self._b_hash_to_vars.get(recv.Hash, ()):
                self._store_input_event_value(sv, recv.value)
        elif isinstance(recv, RECV_GET_INPUT_EVENT):
            sv = self._b_get_reqs.pop(recv.dwRequestID, None)
            if sv is not None:
                self._store_input_event_value(sv, recv.value)
        else:
            logging.warning(f"Received unknown simconnect message: {recv}")
        return True

    def _read_telem(self) -> bool:
        """
        Main telemetry reading loop for processing SimConnect messages.
        
        This method continuously polls SimConnect for new messages and processes them:
        - Telemetry data packets are parsed and emitted via emit_packet()
        - System events (pause, start, stop) are handled and emitted via emit_event()
        - Connection state changes are detected and handled
        - Queued events and datums are transmitted to MSFS
        - Resubscription requests are processed
        
        The method handles various SimConnect message types including:
        - RECV_SIMOBJECT_DATA: Aircraft telemetry data
        - RECV_EVENT: System state changes (pause/unpause, sim start/stop)
        - RECV_OPEN: Connection established
        - RECV_QUIT: Connection closed
        - RECV_EXCEPTION: SimConnect errors
        
        Returns:
            bool: Always returns None in current implementation
        """
        pRecv = RECV_P()
        nSize = DWORD()

        while not self._quit:
            self.tx_events_to_msfs()  # tx any pending sim events that are queued
            self.tx_simdatums_to_msfs()  # tx any pending simdatum sets that are queued
            self._tick_input_events()

            # Before fetching: a resubscribe checked after GetNextDispatch
            # discarded whatever message that call had just returned.
            if self.resubscribe:
                # Cleared before the rebuild: a variable added on the
                # telemetry thread while _subscribe() runs raises the flag
                # again and gets the next rebuild instead of being lost.
                self.resubscribe = False
                self._subscribe()

            try:
                #print('Trying')
                self.sc.GetNextDispatch(byref(pRecv), byref(nSize))
            except OSError as e:
                #print(e)
                time.sleep(0.001)
                continue

            recv = ReceiverInstance.cast_recv(pRecv)
            if self._handle_recv(recv) is False:
                break

    def emit_packet(self, data):
        """
        Emit a telemetry data packet.
        
        This method is intended to be overridden by subclasses to handle
        incoming telemetry data packets from MSFS.
        
        Args:
            data (dict): Dictionary containing telemetry variables and their values
        """
        pass

    def emit_event(self, event, *args):
        """
        Emit a system event notification.
        
        This method is intended to be overridden by subclasses to handle
        system events such as sim start/stop, pause/unpause, etc.
        
        Args:
            event (str): The event name
            *args: Additional event arguments
        """
        pass

    def quit(self):
        """
        Request the manager thread to quit.
        
        Sets the quit flag that will cause the main run() loop to exit
        gracefully on the next iteration.
        """
        self._quit = True

    def run(self):
        """
        Main thread execution method.
        
        This method implements the main connection and data processing loop:
        1. Attempts to establish SimConnect connection
        2. Subscribes to system events (pause, start, stop, sim state)
        3. Subscribes to telemetry variables
        4. Enters the telemetry reading loop
        5. Handles connection errors with automatic retry (10-second delay)
        
        The method will continue running until quit() is called or the thread
        is terminated. It automatically handles connection loss and reconnection.
        """
        while not self._quit:
            try:
                if self._connect_attempts % 6 == 0:
                    # only log every 6th attempt (60 seconds)
                    logging.info(f"Trying SimConnect...")


                with SimConnect(f"TelemFFB-{G.device_type}") as self.sc:
                    self.sc.SubscribeToSystemEvent(EV_PAUSED, "Pause")
                    self.sc.SubscribeToSystemEvent(EV_STARTED, "SimStart")
                    self.sc.SubscribeToSystemEvent(EV_STOPPED, "SimStop")
                    self.sc.SubscribeToSystemEvent(EV_SIMSTATE, "Sim")

                    self._subscribe()
                    self._read_telem()

            except OSError:
                if self._connect_attempts % 6 == 0:
                    # only log every 6th attempt (60 seconds)
                    logging.info(f"Failed to connect to SimConnect - is MSFS running?")
                self._connect_attempts += 1
                time.sleep(10)
                pass

    def get_var_unit(self, k):
        """
        Get the unit a variable key is subscribed in, and its scale transform.

        Args:
            k (str): The variable name key to look up

        Returns:
            tuple or None: ``(sc_unit, scale)`` from the current subscription
            (``scale`` is None when the value is passed through untransformed),
            or None if not found
        """
        return self.sv_units.get(k, None)

    def get_var_name(self,k):
        """
        Get the SimConnect variable name for a given variable key.
        
        This method looks up the SimConnect variable reference (e.g., "AIRSPEED TRUE")
        for a given variable name key (e.g., "TAS") from the current subscription.
        
        Args:
            k (str): The variable name key to look up
            
        Returns:
            str or None: The SimConnect variable name, or None if not found
        """
        return self.sv_dict.get(k, None)
        # for sv in (self.sim_vars):
        #     if isinstance(sv, SimVarArray):
        #         for sv in sv.vars:
        #             if sv.name == k:
        #                 return sv.var
        #     else:
        #         if sv.name == k:
        #             return sv.var

# run test
if __name__ == "__main__":
    class SimConnectTest(SimConnectManager):
        def emit_packet(self, data):
            print(data)

    s = SimConnectTest()
    s.start()
    start_time = time.time()
    tst_executed = False
    while True:
        time.sleep(1)
        if not tst_executed and time.time() > 5:
            s.add_simvar("APMaster", "L:ApMode", "Enum")
            s.add_simvar("PropThrust", "L:Eng1_RPM", "number")
            s._subscribe()
            tst_executed = True