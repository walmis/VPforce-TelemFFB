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

"""Generic DirectInput FFB backend via the TelemFFB-DInput-Bridge DLL.

Speaks to any DirectInput force-feedback device through ``directlink.dlk``
(separate repo: TelemFFB-DInput-Bridge).  All values cross the DLL boundary in
TelemFFB's native +-4096 units; the bridge converts to DirectInput's +-10000.

Differences from the native VPforce backend, hidden behind the
``ffb_backend`` contract:

- Spring center-point telemetry is EMULATED: the device tracks the last
  spring condition written per axis, so ``CP_XY()``/``CP_scaled_axisXY()``
  return the software-known spring center (trim following and helicopter
  force-trim depend on these).  Offsets themselves render natively; the
  coordinate formation that makes them portable across driver families is
  the bridge DLL's concern.
- ``forceXY()`` returns None (no force output telemetry on generic devices).
- ``start(override=True)`` downgrades to a normal start (no sticky-start
  concept in DirectInput); logged once per effect.
- Effect slots are budgeted by priority: conditions + constant force are the
  force model (tier 0), periodics are cues (tier 1).  When the device pool is
  full, the least-recently-started tier-1 effect is evicted and its
  HapticEffect lazily re-creates when it next starts.
- Zero-coefficient condition effects are MUTED device-side (stopped, not
  destroyed) - see ``DInputEffectHandle._sync_device_playing``.
- Condition saturation 0 is translated to full scale: the native backend's
  firmware treats 0 as "unlimited", DirectInput as a zero-force cap.

Debugging (registry values under HKCU\\Software\\VPforce\\TelemFFB):

- 'dinput_trace' = 1 (or the DIB_TRACE=1 env var in dev runs): log every
  bridge effect call (create/update/start/stop/destroy) with decoded
  parameters - the ground truth of what the device is actually told to
  render.
- 'vpforce_as_dinput' = 1: list VPforce hardware as selectable [DI] devices
  in System Settings, so a Rhino can exercise this backend end-to-end as a
  second DirectInput test implementation.
"""

import ctypes
import logging
import json
import os
import sys
import threading
import time
import weakref
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple, override

from PyQt6.QtCore import QTimer, QTimerEvent

import telemffb.globals as G
import telemffb.hw.ffb_backend as ffb_backend
from telemffb.hw.ffb_rhino import (
    EFFECT_CONSTANT, EFFECT_SQUARE, EFFECT_SINE, EFFECT_TRIANGLE,
    EFFECT_SAWTOOTHUP, EFFECT_SAWTOOTHDOWN, EFFECT_SPRING, EFFECT_DAMPER,
    EFFECT_INERTIA, EFFECT_FRICTION, PERIODIC_EFFECTS, effect_names,
    FFBReport_SetCondition, FFBReport_SetEnvelope,
)
from telemffb.hw.moza_base_mode import MozaBaseModeController
from telemffb.utils import clamp

DIB_ABI_VERSION = 1

DIB_OK = 0
DIB_ERR_GENERAL = -1
DIB_ERR_BAD_ARG = -2
DIB_ERR_ACQUISITION = -3
DIB_ERR_DEVICE_FULL = -4
DIB_ERR_UNSUPPORTED = -5
DIB_ERR_DISCONNECTED = -6

#: Effect types a generic DirectInput device can render.
SUPPORTED_EFFECTS = frozenset([
    EFFECT_CONSTANT, EFFECT_SQUARE, EFFECT_SINE, EFFECT_TRIANGLE,
    EFFECT_SAWTOOTHUP, EFFECT_SAWTOOTHDOWN, EFFECT_SPRING, EFFECT_DAMPER,
    EFFECT_INERTIA, EFFECT_FRICTION,
])

CONDITION_EFFECTS = frozenset([EFFECT_SPRING, EFFECT_DAMPER, EFFECT_INERTIA, EFFECT_FRICTION])

#: How firmly an effect holds its slot when the pool is full, highest
#: first: an effect may evict only effects ranked strictly below it, and
#: a periodic also a stopped periodic.  Periodic cues rank 0.
EFFECT_EVICTION_RANK = {
    EFFECT_SPRING: 5,
    EFFECT_DAMPER: 4,
    EFFECT_FRICTION: 3,
    EFFECT_CONSTANT: 2,
    EFFECT_INERTIA: 1,
}

#: CP emulation makes center-point reads meaningful, so the flag is on even
#: though the data is software-tracked rather than device-reported.
DINPUT_CAPABILITIES = ffb_backend.DeviceCapabilities(has_cp_telemetry=True)


# ---------------------------------------------------------------------------
# DLL structures (must match include/dinput_bridge.h, pack(1))
# ---------------------------------------------------------------------------

class DibDeviceState(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("x", ctypes.c_int16),
        ("y", ctypes.c_int16),
        ("z", ctypes.c_int16),
        ("rx", ctypes.c_int16),
        ("ry", ctypes.c_int16),
        ("rz", ctypes.c_int16),
        ("slider0", ctypes.c_int16),
        ("slider1", ctypes.c_int16),
        ("buttons", ctypes.c_uint64),
        ("hats", ctypes.c_uint16),
    ]


class DibCondition(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("active", ctypes.c_int32),
        ("cp_offset", ctypes.c_int32),
        ("positive_coefficient", ctypes.c_int32),
        ("negative_coefficient", ctypes.c_int32),
        ("positive_saturation", ctypes.c_int32),
        ("negative_saturation", ctypes.c_int32),
        ("dead_band", ctypes.c_int32),
    ]


class DibEffectParams(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("direction_deg", ctypes.c_int32),
        ("gain", ctypes.c_int32),
        ("duration_ms", ctypes.c_int32),
        ("envelope_active", ctypes.c_int32),
        ("attack_level", ctypes.c_int32),
        ("attack_time_ms", ctypes.c_int32),
        ("fade_level", ctypes.c_int32),
        ("fade_time_ms", ctypes.c_int32),
        ("condition_x", DibCondition),
        ("condition_y", DibCondition),
        ("periodic_magnitude", ctypes.c_int32),
        ("periodic_offset", ctypes.c_int32),
        ("periodic_phase_deg", ctypes.c_int32),
        ("periodic_period_ms", ctypes.c_int32),
        ("constant_magnitude", ctypes.c_int32),
    ]


class DIBridgeError(Exception):
    pass


class DIBridgeNotInstalled(DIBridgeError):
    """No DirectLink was found where it is looked for."""


def _trace_enabled() -> bool:
    """Bridge call tracing: DIB_TRACE=1 environment variable (dev runs), or
    registry value 'dinput_trace' = 1 under HKCU\\Software\\VPforce\\TelemFFB
    (compiled builds - same pattern as the 'debug' and 'vpforce_as_dinput'
    toggles).  Read directly via winreg: the hw layer stays independent of
    the app's settings machinery."""
    def truthy(value) -> bool:
        return str(value).strip().lower() in ("1", "true", "yes", "on")

    if truthy(os.environ.get("DIB_TRACE", "")):
        return True
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\VPforce\TelemFFB") as key:
            value, _ = winreg.QueryValueEx(key, "dinput_trace")
        return truthy(value)
    except (OSError, ImportError):
        # ImportError: no winreg off Windows - same as an absent value.
        return False


def _installed_dll_path() -> Optional[str]:
    """The module path the DirectLink installer recorded, or None.

    Read from HKCU\\Software\\DirectLink, value "Path" - the whole
    interface between TelemFFB and the installer, and the only thing the
    installer has to write.

    A full path to the file rather than a directory, because the installed
    name is the installer's to choose: it may carry a licensee, and it is
    deliberately not a .dll.  Nothing here appends a name or inspects the
    extension, so that stays true whatever the installer ships.  The value
    is named "Path" rather than after any extension for the same reason.

    Read directly via winreg, like _trace_enabled, so the hw layer stays
    independent of the app's settings machinery.  Its own key rather than
    Software\\VPforce: DirectLink is a separate product, and that root
    belongs to TelemFFB.

    Absent is the ordinary case, not a fault - during the beta the DLL is
    dropped into dll/ by hand and no installer has run.
    """
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\DirectLink") as key:
            value, _ = winreg.QueryValueEx(key, "Path")
    except (OSError, ImportError):
        # ImportError: no winreg off Windows - same as an absent key.
        return None
    # A key present but blank - a half-finished install, or one an
    # uninstaller emptied - would otherwise join into the working directory
    # and load whatever was sitting there.
    value = str(value).strip()
    return value or None


def _describe_params(effect_type: int, params: DibEffectParams) -> str:
    """One-line decode of DibEffectParams for the DIB_TRACE log."""
    if effect_type in CONDITION_EFFECTS:
        cx, cy = params.condition_x, params.condition_y
        return (f"coefX={cx.positive_coefficient}/{cx.negative_coefficient}"
                f" cpX={cx.cp_offset} satX={cx.positive_saturation}"
                f" | coefY={cy.positive_coefficient}/{cy.negative_coefficient}"
                f" cpY={cy.cp_offset} satY={cy.positive_saturation}")
    if effect_type == EFFECT_CONSTANT:
        return f"mag={params.constant_magnitude} dir={params.direction_deg}"
    if effect_type in PERIODIC_EFFECTS:
        return (f"mag={params.periodic_magnitude} period={params.periodic_period_ms}ms"
                f" dir={params.direction_deg} dur={params.duration_ms}ms"
                f" env={params.envelope_active}")
    return "?"


#: Where a user obtains DirectLink.  Every message that mentions it reads
#: from here, so the address lives in one place; the site's Download opens
#: the download step, so the root is the right target, not a file URL.
BRIDGE_DOWNLOAD_LOCATION = "https://directlink.flyfrisby.com/"


#: One DIBridge per process (see shared_bridge).  The DLL's state (the
#: DirectInput context, the device and effect tables) is process-global
#: regardless, so extra python-side instances only re-log the build banner
#: and waste an init - and every construction historically ran a fresh
#: availability probe.
_shared_bridge: Optional["DIBridge"] = None
_bridge_ctor_lock = threading.Lock()


def shared_bridge() -> "DIBridge":
    """The process's DIBridge, created on first use.

    The DLL's state is process-global, so exactly one binding may exist:
    two instances would each hold their own call lock while addressing the
    same tables - the first-use race (open from one thread, enumerate from
    another) is closed here."""
    global _shared_bridge
    if _shared_bridge is None:
        with _bridge_ctor_lock:
            if _shared_bridge is None:
                _shared_bridge = DIBridge()
    return _shared_bridge


def bridge_availability(dll_path: Optional[str] = None):
    """Whether the DInput bridge DLL can actually be used.

    Returns (available, reason).  `reason` is written for a message box, not
    a log line.  It is empty when the bridge is available and current; an
    available bridge older than the minimum still works, and its reason
    asks for the update.  The bridge is separately
    distributed, so "missing" is an ordinary state rather than an error -
    but one worth explaining rather than leaving the user with an
    unexplained empty device list.
    """
    try:
        # a fresh construction, deliberately: this is a probe of the
        # current truth (paths, expiry), not a user of the bridge - the
        # shared instance is for the device and enumeration paths
        bridge = DIBridge(dll_path)
    except DIBridgeNotInstalled:
        return False, (
            "DirectLink is not installed.\n\n"
            "You can download DirectLink from {}.".format(BRIDGE_DOWNLOAD_LOCATION))
    except Exception as e:                    # DIBridgeError, OSError, ...
        # An interface mismatch or a Windows load error says something
        # the user can act on ("wrong version", "missing dependency").
        logging.info("DirectLink not loaded: %s", e)
        return False, (
            "DirectLink could not be loaded.\n\n{}\n\n"
            "You can download the current build from {}.".format(
                e, BRIDGE_DOWNLOAD_LOCATION))

    expires = (bridge.build_info or {}).get("expires")
    if expires:
        try:
            from datetime import date
            days_left = (date.fromisoformat(expires) - date.today()).days
        except ValueError:
            days_left = None
        if days_left is not None and days_left < 0:
            return False, (
                "This DirectLink beta build expired on {}.  DirectInput "
                "devices will not connect until a current build is "
                "installed.\n\n"
                "You can download the current build from {}.".format(
                    expires, BRIDGE_DOWNLOAD_LOCATION))

    minimum = getattr(G, 'dinput_bridge_min_version', '') or ''
    if minimum:
        version = (bridge.build_info or {}).get("version", "")
        if not version_is_at_least(version, minimum):
            return True, (
                "This version of TelemFFB requires a newer version of DirectLink.\n\n"
                "Installed: {}\nRequired: {} or newer\n\n"
                "You can download the current build from {}.".format(
                    version or "unknown",
                    minimum, BRIDGE_DOWNLOAD_LOCATION))
    return True, ""


def _version_tuple(version: str):
    """'0.9.2' -> (0, 9, 2), for ordering.  Trailing non-numeric parts
    are dropped rather than guessed at, so '1.0.0-rc1' orders as 1.0.0."""
    parts = []
    for chunk in str(version).split('.'):
        digits = ''
        for ch in chunk:
            if not ch.isdigit():
                break
            digits += ch
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def version_is_at_least(version: str, minimum: str) -> bool:
    """Whether a bridge version meets the minimum this TelemFFB needs.

    An unreadable or absent version fails the check: it cannot be shown
    to be new enough.
    """
    if not minimum:
        return True
    have = _version_tuple(version)
    if not have:
        return False
    want = _version_tuple(minimum)
    # compare on equal length so 0.9 is not read as older than 0.9.0
    length = max(len(have), len(want))
    have += (0,) * (length - len(have))
    want += (0,) * (length - len(want))
    return have >= want


@dataclass
class BridgeStatus:
    """What the settings page says about the bridge utility.

    Presentation-free: the dialog decides the wording and whether the
    state deserves attention (``problem`` non-empty).
    """
    installed: bool = False
    version: str = ""
    built: str = ""
    expires: str = ""            # ISO date, or '' for a build with no fuse
    days_left: Optional[int] = None
    problem: str = ""            # '' when nothing is wrong

    #: License state.  Deliberately no licensee name or email: those are
    #: in the log, where support can ask for them, rather than on a
    #: settings page where they are of no use to the person reading it.
    #: Whether the DLL accepts where it is running from.  Release builds
    #: are bound to the location their installer recorded; a copy placed
    #: anywhere else loads and reports fine but refuses every device
    #: open, so the page must say so up front rather than letting the
    #: first connection attempt be the messenger.
    location_ok: bool = True

    license_present: bool = False   # a file was found, valid or not
    licensed: bool = False          # found, verified, and not lapsed
    license_expires: str = ""    # ISO date; '' when the license never expires
    license_days_left: Optional[int] = None


def bridge_status(dll_path: Optional[str] = None) -> BridgeStatus:
    """Identity and health of the installed bridge DLL, for display.

    Deliberately quiet: constructing the binding logs the build identity
    (that belongs to the app's own startup, not to a settings page
    repainting), so this reads the same facts without the narration.
    """
    bridge = DIBridge.__new__(DIBridge)
    try:
        bridge._dll = DIBridge._load_library(dll_path)
    except DIBridgeNotInstalled:
        return BridgeStatus(installed=False, problem="not installed")
    except Exception as e:
        # it is there, but this TelemFFB cannot use it
        logging.info("DirectLink not loaded: %s", e)
        return BridgeStatus(installed=True,
                            problem="not compatible with this version of TelemFFB")
    try:
        info = bridge._read_build_info()
    except Exception:
        # the library loaded, so it IS installed - only its identity is
        # unreadable
        info = {}
    minimum = getattr(G, 'dinput_bridge_min_version', '') or ''
    if not info:
        return BridgeStatus(installed=True, version="",
                            problem="build information unreadable")
    status = BridgeStatus(installed=True,
                          version=str(info.get("version", "")),
                          built=str(info.get("built", "")),
                          expires=str(info.get("expires", "") or ""))
    if not version_is_at_least(status.version, minimum):
        status.problem = f"update required ({minimum} or newer)"
        return status
    if status.expires:
        try:
            from datetime import date
            status.days_left = (date.fromisoformat(status.expires)
                                - date.today()).days
        except ValueError:
            status.problem = "beta build with an unreadable expiry date"
            return status
        if status.days_left < 0:
            status.problem = f"beta build expired {status.expires}"

    # License state, kept out of `problem`: that one is about the build
    # itself, and its wording points at downloading a current one, which
    # is not what an expired evaluation needs.
    status.location_ok = bool(info.get("location_ok", True))
    status.license_present = bool(info.get("license_present"))
    status.licensed = bool(info.get("licensed"))
    status.license_expires = str(info.get("license_expires", "") or "")
    if status.license_expires:
        try:
            from datetime import date
            status.license_days_left = (
                date.fromisoformat(status.license_expires) - date.today()).days
        except ValueError:
            status.license_expires = ""
    return status


#: Which logical axis each role's effects address - and read position
#: from: the trim wheel's spring, center offset and reported position
#: are all Y (MsfsXpTrimwheelMixIn), as on the VPforce wheel.  The
#: joystick is deliberately absent: it stays native X/Y, unmapped, always.
ROLE_LOGICAL_AXIS = {'pedals': 'X', 'collective': 'Y', 'trimwheel': 'Y'}

AXIS_SETTING_AUTO = 'auto'


def axis_setting_key(role: str) -> str:
    """Where the role's DirectInput axis choice is stored ('auto' or an
    AXIS_NAMES entry), alongside devpath_{role}."""
    return f'dinput_axis_{role}'


def invert_setting_key(role: str) -> str:
    """The role-wide inversion flag of released versions, one per role
    whatever device served it.  Read only as a fallback for a device with
    nothing stored for the role (see :func:`resolve_axis_inversion`); a
    save replaces it with the device's own value."""
    return f'dinput_invert_{role}'


def axis_inversion_setting_key(role: str, vendor_id: int, product_id: int) -> str:
    """Where a DirectInput device's axis inversion in ``role`` is stored:
    which logical axes read and render reversed (position and forces
    both).  Keyed by role and USB ids: the same base in another role maps
    other native axes onto the logical ones, and Detect measures it in
    the role it serves."""
    return f'dinput_invert_{role}_{vendor_id:04X}_{product_id:04X}'


def parse_axis_inversion(value) -> Tuple[bool, bool]:
    """(invert_x, invert_y) from the stored form (``x`` and ``y`` tokens,
    comma separated); anything unreadable reads as neither."""
    tokens = {t.strip() for t in str(value or '').lower().replace(';', ',').split(',')}
    return ('x' in tokens, 'y' in tokens)


def axis_inversion_to_setting(invert_x: bool, invert_y: bool) -> str:
    return ','.join(name for name, on in (('x', invert_x), ('y', invert_y)) if on)


def force_frame_setting_key(vendor_id: int, product_id: int) -> str:
    """Where a DirectInput device's force-frame correction is stored.
    Keyed by USB ids: the frame is a property of the base, whatever role
    or slot it serves in."""
    return f'dinput_force_frame_{vendor_id:04X}_{product_id:04X}'


#: the range of a stored simultaneous-effect limit
EFFECT_LIMIT_MIN = 4
EFFECT_LIMIT_MAX = 64


def effect_limit_setting_key(vendor_id: int, product_id: int) -> str:
    """Where a DirectInput device's simultaneous-effect limit is stored.
    Keyed by USB ids: the effect pool is a property of the base, whatever
    role or slot it serves in."""
    return f'dinput_effect_limit_{vendor_id:04X}_{product_id:04X}'


def parse_effect_limit(value) -> Optional[int]:
    """The limit from the stored form, clamped to EFFECT_LIMIT_MIN ..
    EFFECT_LIMIT_MAX; None (no limit) for '' or 0 or anything unreadable."""
    try:
        limit = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None
    if limit <= 0:
        return None
    return clamp(limit, EFFECT_LIMIT_MIN, EFFECT_LIMIT_MAX)


def effect_limit_to_setting(limit: Optional[int]) -> str:
    """The stored form: the clamped limit, or '' for an explicit no limit."""
    parsed = parse_effect_limit(limit)
    return '' if parsed is None else str(parsed)


#: Devices known to crash their driver past a number of simultaneous
#: effects, by USB ids.  Used when nothing is stored for the device; a
#: stored value (an explicit no limit included) wins.  An entry needs a
#: measured limit behind it.
KNOWN_EFFECT_LIMITS = {
    (0x25BB, 0x00D4): 10,               # Brunner CLS-E MK II yoke, PID probe of 2026-11-05
}


def resolve_effect_limit(stored, vendor_id: int, product_id: int) -> tuple:
    """(limit or None, is_known_default) for a device.  ``stored`` is the
    setting's value: None when nothing is stored, '' for an explicit no
    limit.  A stored value wins; with none, the device's entry in
    :data:`KNOWN_EFFECT_LIMITS`; else no limit."""
    if stored is not None:
        return parse_effect_limit(stored), False
    known = KNOWN_EFFECT_LIMITS.get((int(vendor_id or 0), int(product_id or 0)))
    if known is None:
        return None, False
    return parse_effect_limit(known), True


#: Bases known to read forces in a frame other than DirectInput's, by USB
#: ids, in the stored form.  Used when nothing is stored for the device;
#: a stored value, an explicit standard included, wins.  An entry needs a
#: Detect run's log behind it: a wrong default drives the axis the wrong
#: way.
KNOWN_FORCE_FRAMES = {
    (0x25BB, 0x00CA): 'sy,dr,rot90',    # Brunner FFB-G, Detect run of 2026-10-14
    (0x25BB, 0x00D4): 'sy',             # Brunner CLS-E MK II yoke, Detect run of 2026-11-01
}

#: Bases known to read an axis inverted (position and forces), by USB ids,
#: naming NATIVE axes in the stored form.  Same rule as
#: :data:`KNOWN_FORCE_FRAMES`: used when nothing is stored, a stored value
#: (an explicit none included) wins.  An entry pairs with the device's
#: known frame: the frame was measured with this inversion in force.
KNOWN_AXIS_INVERSIONS = {
    (0x25BB, 0x00D4): 'y',              # Brunner CLS-E MK II yoke, Detect run of 2026-11-01
}


@dataclass(frozen=True)
class ForceFrame:
    """How a device reads the forces TelemFFB sends, relative to the
    DirectInput convention (a direction is where the force comes from,
    clockwise from north; a condition is per axis, in input units).

    Springs and force directions are corrected independently - a device
    can get one right and the other wrong (the Brunner CLS-E yoke pulls
    its Y springs to the wrong side while its forces push the right way).
    ``mirror_x`` / ``mirror_y`` reverse the conditions on an axis: the
    center offset is negated and the positive and negative halves are
    swapped.  ``reflect`` swaps a direction angle fore and aft (0 and 180
    trade places, 90 and 270 stay), and ``rotate_deg`` then turns it;
    together they cover every way a device can turn or mirror the
    direction angle.  The input reading is untouched: this is for a base
    whose forces are reversed while its position reads right (the axis
    inversion flips both).
    """
    mirror_x: bool = False
    mirror_y: bool = False
    reflect: bool = False
    rotate_deg: int = 0

    ROTATIONS = (0, 90, 180, 270)

    @property
    def is_identity(self) -> bool:
        return not (self.mirror_x or self.mirror_y or self.reflect or self.rotate_deg)

    @classmethod
    def from_setting(cls, value) -> "ForceFrame":
        """Parse the stored form: ``sx`` / ``sy`` (springs mirrored),
        ``dr`` (directions reflected), ``rot<deg>`` tokens, comma
        separated.  The earlier ``mx`` / ``my`` tokens mirrored an axis's
        springs and reflected its directions together and still read
        that way.  Anything unreadable reads as identity."""
        mirror_x = mirror_y = reflect = False
        rotate = 0
        for token in str(value or '').lower().replace(';', ',').split(','):
            token = token.strip()
            if token == 'sx':
                mirror_x = True
            elif token == 'sy':
                mirror_y = True
            elif token == 'dr':
                reflect = not reflect
            elif token == 'mx':
                # springs on X, and directions negated: -d = (180 - d) + 180
                mirror_x = True
                reflect = not reflect
                rotate = (rotate + 180) % 360
            elif token == 'my':
                mirror_y = True
                reflect = not reflect
            elif token.startswith('rot'):
                try:
                    deg = int(token[3:]) % 360
                except ValueError:
                    continue
                if deg in cls.ROTATIONS:
                    rotate = (rotate + deg) % 360
        return cls(mirror_x, mirror_y, reflect, rotate)

    def to_setting(self) -> str:
        tokens = []
        if self.mirror_x:
            tokens.append('sx')
        if self.mirror_y:
            tokens.append('sy')
        if self.reflect:
            tokens.append('dr')
        if self.rotate_deg:
            tokens.append(f'rot{self.rotate_deg}')
        return ','.join(tokens)

    def describe(self) -> str:
        if self.is_identity:
            return 'standard'
        parts = []
        if self.mirror_x:
            parts.append('X springs mirrored')
        if self.mirror_y:
            parts.append('Y springs mirrored')
        if self.reflect:
            parts.append('directions reflected')
        if self.rotate_deg:
            parts.append(f'directions rotated {self.rotate_deg}\u00b0')
        return ', '.join(parts)

    def direction(self, deg: int) -> int:
        """A direction angle as the device must receive it."""
        if self.reflect:
            deg = 180 - deg
        return (deg + self.rotate_deg) % 360

    def apply(self, params: DibEffectParams, effect_type: int,
              single_axis: Optional[str] = None) -> DibEffectParams:
        """``params`` as the device should receive them.  ``single_axis``
        names the one logical axis ('X'/'Y') a device is mapped to, where
        the bridge takes direction from the magnitude's sign instead of
        the angle: a frame that turns that axis's standard angle onto its
        opposite negates the force.  Identity returns ``params`` itself."""
        if self.is_identity:
            return params
        out = DibEffectParams.from_buffer_copy(bytes(params))
        if effect_type in CONDITION_EFFECTS:
            for mirrored, block in ((self.mirror_x, out.condition_x),
                                    (self.mirror_y, out.condition_y)):
                if mirrored:
                    block.cp_offset = -block.cp_offset
                    block.positive_coefficient, block.negative_coefficient = (
                        block.negative_coefficient, block.positive_coefficient)
                    block.positive_saturation, block.negative_saturation = (
                        block.negative_saturation, block.positive_saturation)
            return out
        if single_axis is not None:
            standard = 270 if single_axis == 'X' else 0
            if self.direction(standard) == (standard + 180) % 360:
                if effect_type == EFFECT_CONSTANT:
                    out.constant_magnitude = -out.constant_magnitude
                else:
                    out.periodic_offset = -out.periodic_offset
                    out.periodic_phase_deg = (out.periodic_phase_deg + 180) % 360
            return out
        out.direction_deg = self.direction(out.direction_deg)
        return out


def resolve_force_frame(stored, vendor_id: int, product_id: int) -> tuple:
    """The frame a device renders through, and whether it is a known-device
    default.  ``stored`` is the setting's value: None when nothing is
    stored, '' for an explicit standard.  A stored value wins; with none,
    the device's entry in :data:`KNOWN_FORCE_FRAMES`; else standard."""
    if stored is not None:
        return ForceFrame.from_setting(stored), False
    known = KNOWN_FORCE_FRAMES.get((int(vendor_id or 0), int(product_id or 0)))
    if known is None:
        return ForceFrame(), False
    return ForceFrame.from_setting(known), True


def resolve_axis_inversion(stored, vendor_id: int, product_id: int,
                           role: str = 'joystick', mapping=None,
                           legacy: bool = False) -> tuple:
    """((invert_x, invert_y) of the logical axes, is_known_default) for a
    device in ``role``.  ``stored`` is the device's value for the role:
    None when nothing is stored, '' for an explicit none.

    A stored value wins.  With none, a set ``legacy`` (the role-wide flag
    of released versions) inverts a child role's own axis.  Then the
    device's :data:`KNOWN_AXIS_INVERSIONS` entry, which names native
    axes, inverts the logical axes ``mapping`` (the native names for
    logical X and Y; None for identity) puts on them.  Else neither."""
    if stored is not None:
        return parse_axis_inversion(stored), False
    primary = ROLE_LOGICAL_AXIS.get(role)
    if primary is not None and legacy:
        return (primary == 'X', primary == 'Y'), False
    known = KNOWN_AXIS_INVERSIONS.get((int(vendor_id or 0), int(product_id or 0)))
    if known is None:
        return (False, False), False
    native_x, native_y = parse_axis_inversion(known)
    x_name, y_name = mapping if mapping is not None else ('X', 'Y')

    def reversed_native(name):
        return (name == 'X' and native_x) or (name == 'Y' and native_y)

    return (reversed_native(x_name), reversed_native(y_name)), True


def resolve_axis_map(role, choice, actuators):
    """(native axis for logical X, native for logical Y) as AXIS_NAMES
    entries or None-for-unmapped - or None entirely for a role that
    never remaps (the joystick).

    'auto' keeps the role's own axis when the device actuates it (a
    modified stick as a collective: Y exists, identity, done), else
    takes the device's first actuator (Rz-only pedals: X -> RZ, nothing
    to configure).  An explicit choice is applied as given - the user
    can see the pulldown, and it only offers axes the device reported.
    The role's OTHER logical axis keeps its identity mapping when that
    axis exists and is not the one chosen, else takes the device's first
    other force axis: a device with a second force axis always gets
    two-axis effects.  A one-axis condition on a two-axis PID base (MOZA
    AB6, Y alone) renders as a spring that drives to a stop.
    """
    primary = ROLE_LOGICAL_AXIS.get(role)
    if primary is None:
        return None
    actuators = list(actuators or [])
    if not actuators:
        # nothing known - an old DirectLink with no axis query, or a
        # driver that reports no actuators.  Identity: exactly the
        # behavior every install had before the map existed.
        return ('X', 'Y')
    if choice and choice != AXIS_SETTING_AUTO and choice in DIBridge.AXIS_NAMES:
        native = choice
    elif primary in actuators:
        native = primary
    else:
        native = actuators[0]
    secondary_logical = 'Y' if primary == 'X' else 'X'
    leftovers = [a for a in actuators if a != native]
    if secondary_logical in leftovers:
        secondary = secondary_logical
    else:
        secondary = leftovers[0] if leftovers else None
    if primary == 'X':
        return (native, secondary)
    return (secondary, native)


class DIBridge:
    """ctypes binding to directlink.dlk.

    The device backend takes any object with this method surface, so tests
    substitute a pure-Python fake without touching ctypes.
    """

    @staticmethod
    def installed_location() -> Optional[str]:
        """Where the DirectLink installer said it put the DLL, or None.

        The seam the tests replace, so that a suite never depends on
        whether the machine running it happens to have DirectLink
        installed.  The reading itself is _installed_dll_path.
        """
        return _installed_dll_path()

    @classmethod
    def library_paths(cls):
        """Where DirectLink is looked for, in order.

        An installed copy comes first.  It is the supported arrangement
        once the installer exists, and a DLL left behind in dll/ by an
        earlier beta should not quietly outrank the one the user just
        installed - the version gate would then report a shortfall the
        user has already fixed.

        The rest are worked out when asked rather than at import: frozen
        and source installs keep it in different places, and
        os.path.dirname(__file__) in a PyInstaller build points inside the
        unpacked bundle - a temporary directory, not the installation the
        user drops the DLL into. Matches get_resource_path(prefer_root=True):
        beside the executable first, then whatever shipped in the bundle.
        """
        name = "directlink.dlk"
        installed = cls.installed_location()
        if getattr(sys, "frozen", False):
            beside_exe = os.path.dirname(sys.executable)
            bundled = getattr(sys, "_MEIPASS", beside_exe)
            candidates = [os.path.join(beside_exe, "dll", name),
                          os.path.join(beside_exe, name),
                          os.path.join(bundled, "dll", name)]
        else:
            here = os.path.dirname(os.path.abspath(__file__))
            root = os.path.abspath(os.path.join(here, "..", ".."))
            candidates = [os.path.join(root, "dll", name),
                          os.path.join(root, name)]
        # Deliberately no bare-name fallback: letting Windows search its own
        # DLL path makes "not found" depend on the working directory and on
        # whatever is already loaded in the process, and could pick up a
        # directlink.dlk from somewhere nobody intended.
        if installed:
            candidates.insert(0, installed)
        return tuple(candidates)

    @classmethod
    def _load_library(cls, dll_path: Optional[str] = None):
        """The loaded DLL, ABI checked - shared with bridge_status, which
        wants the same facts without constructing a working binding."""
        paths = (dll_path,) if dll_path else cls.library_paths()
        dll = None
        for p in paths:
            try:
                dll = ctypes.CDLL(p)
                break
            except OSError:
                pass
        if not dll:
            # the folders searched are for support; the user installs
            # DirectLink with its installer, not by dropping a file in one
            logging.info(f"DirectLink not found in: {', '.join(paths)}")
            raise DIBridgeNotInstalled("DirectLink is not installed")

        abi = dll.dib_abi_version()
        if abi != DIB_ABI_VERSION:
            raise DIBridgeError(
                "The installed DirectLink does not match this version of "
                f"TelemFFB (interface {abi}, expected {DIB_ABI_VERSION}).")
        return dll

    def __init__(self, dll_path: Optional[str] = None):
        self._dll = self._load_library(dll_path)

        # Every native call is serialized by this lock.  ctypes releases
        # the GIL around DLL calls, and DirectInput - and the device's
        # driver behind it - is not thread-safe: a dib_poll from the
        # main thread must never sit inside the driver while another
        # thread's dib_effect_create is in it (access violations and
        # multi-second stalls in the field).  The DLL's own mutex guards
        # only its effect table, and its poll/open paths do not take it,
        # so this side keeps the whole call atomic regardless of which
        # DLL version is installed.
        self._lock = threading.RLock()

        # trace logs every effect call with decoded parameters - the ground
        # truth of what the device is actually told to render
        self._trace = _trace_enabled()
        self._effect_types: Dict[int, int] = {}
        if self._trace:
            logging.info("DirectLink trace enabled: logging all bridge effect calls")

        self.build_info = self._read_build_info()
        self._log_build_identity()

    def _read_build_info(self) -> dict:
        """Version/built/expires and license state of the loaded DLL."""
        # 512, not 256: the fixed keys are ~150 bytes and the licensee
        # runs to 128 characters, so a long name overflows a 256-byte
        # buffer.  The DLL returns DIB_ERR_BAD_ARG rather than truncating,
        # which arrives here as no build info at all.
        buf = ctypes.create_string_buffer(512)
        if self._dll.dib_build_info(buf, len(buf)) <= 0:
            return {}
        try:
            return json.loads(buf.value.decode(errors="replace"))
        except ValueError:
            return {}

    def _log_build_identity(self):
        """Log the DLL's identity for support, and warn ahead of a beta
        build's expiry fuse instead of cliff-edge failing on launch day."""
        if not self.build_info:
            logging.info("DirectLink loaded (no build info)")
            return
        version = self.build_info.get("version", "?")
        built = self.build_info.get("built", "?")
        expires = self.build_info.get("expires")
        logging.info(f"DirectLink {version} (ABI {self.build_info.get('abi', '?')}, built {built})")

        # Who the license names, in the log only.  The settings page says
        # no more than "licensed": a licensee's own name tells them
        # nothing they did not already know, while support asking for a
        # log gets the identity it needs to match an order.
        licensee = self.build_info.get("licensee")
        if licensee:
            lic_expires = self.build_info.get("license_expires")
            logging.info("DirectLink licensed to %s%s", licensee,
                         f" (evaluation, expires {lic_expires})"
                         if lic_expires else "")
        elif self.build_info.get("license_present"):
            # a file is there and did not verify - worth an actual
            # warning, unlike an absent one: someone put it there
            logging.warning("DirectLink license file found but not valid")
        else:
            logging.info("DirectLink: no license file found beside the DLL")
        # Registry switches turn off a DirectLink behavior for support; a
        # log has to show which are in effect.  Older builds report none.
        switches = self.build_info.get("switches") or []
        if switches:
            logging.warning(f"DirectLink switches set: {', '.join(switches)}")
        if not expires:
            return
        try:
            from datetime import date
            days_left = (date.fromisoformat(expires) - date.today()).days
        except ValueError:
            logging.warning(f"DirectLink beta build with unparseable expiry '{expires}'")
            return
        if days_left < 0:
            logging.error(f"DirectLink beta build expired {expires} - "
                          "device connection will be refused; download the current build")
        elif days_left <= 14:
            logging.warning(f"DirectLink beta build expires in {days_left} day(s) "
                            f"({expires}) - download the current build soon")
        else:
            logging.info(f"DirectLink beta build, expires {expires}")

    def last_error(self) -> str:
        # Unlocked on purpose: the DLL keeps it thread_local, so this
        # always reads the calling thread's own last failure.
        buf = ctypes.create_string_buffer(512)
        self._dll.dib_last_error(buf, len(buf))
        return buf.value.decode(errors="replace")

    def enumerate(self) -> List[dict]:
        buf = ctypes.create_string_buffer(65536)
        with self._lock:
            n = self._dll.dib_enumerate(buf, len(buf))
        if n < 0:
            raise DIBridgeError(f"DirectLink could not list devices: {self.last_error()}")
        return json.loads(buf.value.decode(errors="replace"))

    def open(self, guid: str) -> int:
        with self._lock:
            h = self._dll.dib_open(guid.encode())
        if h < 0:
            logging.info(f"DirectLink could not open {guid}")
            raise DIBridgeError(f"DirectLink could not open the device: {self.last_error()}")
        return h

    def release(self, device: int):
        with self._lock:
            self._dll.dib_release(device)

    #: dib_autocenter_state bits (dinput_bridge.h)
    AC_OFF_APPLIED = 0x1
    AC_PRIOR_KNOWN = 0x2
    AC_PRIOR_ON = 0x4
    AC_OFF_VERIFIED = 0x8

    def autocenter_state(self, device: int) -> int:
        """How the autocenter handover went for an open device, as
        DIB_AC_* bits - or a negative DIB_ERR_*."""
        with self._lock:
            return self._dll.dib_autocenter_state(device)

    #: DIB_AXIS_* codes, in DIJOYSTATE2 order (dinput_bridge.h)
    AXIS_NAMES = ('X', 'Y', 'Z', 'RX', 'RY', 'RZ', 'SL0', 'SL1')
    AXIS_NONE = -1

    def ffb_axes(self, device: int):
        """The open device's force-actuator axes, as names from
        AXIS_NAMES.  Empty when the DLL errors."""
        with self._lock:
            mask = self._dll.dib_ffb_axes(device)
        return self._axis_names(mask)

    def query_ffb_axes(self, guid: str):
        """The same, for a device that is NOT open - the settings dialog
        asks before anything is held.  Safe while another process holds
        the device (object enumeration needs no acquisition), and a
        device held by THIS process answers from its open-time record."""
        with self._lock:
            mask = self._dll.dib_query_ffb_axes(guid.encode())
        return self._axis_names(mask)

    @classmethod
    def _axis_names(cls, mask: int):
        if mask <= 0:
            return []
        return [name for bit, name in enumerate(cls.AXIS_NAMES)
                if mask & (1 << bit)]

    def set_axis_map(self, device: int, x_axis: int, y_axis: int,
                     invert_x: bool = False, invert_y: bool = False) -> int:
        """Point logical X/Y at native axes (AXIS_NAMES indexes, or
        AXIS_NONE), optionally inverting a logical axis: effects
        mirrored and the input reading negated together."""
        with self._lock:
            return self._dll.dib_set_axis_map(device, x_axis, y_axis,
                                              int(invert_x), int(invert_y))

    def device_reset(self, device: int) -> int:
        """Device-level reset: destroy every effect the DEVICE holds -
        reachable through a handle or not - and free the bridge's effect
        entries for it."""
        if self._trace:
            logging.info(f"DIB device_reset dev#{device}")
        with self._lock:
            return self._dll.dib_device_reset(device)

    def poll(self, device: int) -> DibDeviceState:
        state = DibDeviceState()
        with self._lock:
            rc = self._dll.dib_poll(device, ctypes.byref(state))
        if rc != DIB_OK:
            raise DIBridgeError(f"DirectLink could not read the device ({rc}): {self.last_error()}")
        return state

    def effect_create(self, device: int, effect_type: int, params: DibEffectParams) -> int:
        """Returns a positive effect id, or a negative DIB_ERR_* code
        (DEVICE_FULL is expected and drives eviction, so no exception)."""
        with self._lock:
            effect_id = self._dll.dib_effect_create(device, effect_type, ctypes.byref(params))
        if self._trace:
            self._effect_types[effect_id] = effect_type
            logging.info(f"DIB create #{effect_id} {effect_names.get(effect_type, effect_type)}: "
                         f"{_describe_params(effect_type, params)}")
        return effect_id

    def effect_update(self, effect: int, params: DibEffectParams) -> int:
        with self._lock:
            rc = self._dll.dib_effect_update(effect, ctypes.byref(params))
        if self._trace:
            effect_type = self._effect_types.get(effect, 0)
            logging.info(f"DIB update #{effect} {effect_names.get(effect_type, effect_type)} rc={rc}: "
                         f"{_describe_params(effect_type, params)}")
        return rc

    def effect_start(self, effect: int, iterations: int = 1) -> int:
        with self._lock:
            rc = self._dll.dib_effect_start(effect, iterations, 0)
        if self._trace:
            logging.info(f"DIB start #{effect} rc={rc}")
        return rc

    def effect_stop(self, effect: int) -> int:
        if self._trace:
            logging.info(f"DIB stop #{effect}")
        with self._lock:
            return self._dll.dib_effect_stop(effect)

    def effect_destroy(self, effect: int) -> int:
        if self._trace:
            logging.info(f"DIB destroy #{effect}")
            self._effect_types.pop(effect, None)
        with self._lock:
            return self._dll.dib_effect_destroy(effect)


# ---------------------------------------------------------------------------
# Device info / input snapshot
# ---------------------------------------------------------------------------

@dataclass
class DIDeviceInfo:
    """Parallel of ffb_rhino.DeviceInfo for DirectInput devices."""
    guid: str
    product_string: str
    vendor_id: int
    product_id: int
    ff_axes: int = 0
    buttons: int = 0
    povs: int = 0
    effects: List[str] = field(default_factory=list)
    path: bytes = b""

    def vidpid(self) -> str:
        return f"{self.vendor_id:04X}:{self.product_id:04X}"

    @property
    def ident(self) -> str:
        return self.product_string.strip()


class DInputInputSnapshot:
    """Input snapshot with the FFBReport_Input read surface.

    Axis values arrive from the bridge already in +-4096 units.  The center
    point comes from the device's software CP tracking, not the hardware.
    """

    def __init__(self, x, y, buttons, hats, cp_x, cp_y):
        self.X = x
        self.Y = y
        self._buttons = buttons
        self.hats = hats
        self._cp_x = cp_x  # float [-1..1] or None (spring coefficient 0)
        self._cp_y = cp_y

    @property
    def buttons(self) -> int:
        return self._buttons

    def isButtonPressed(self, button_number) -> bool:
        assert (button_number > 0)
        if (self._buttons & (1 << (button_number - 1))) != 0:
            return True
        for i in range(4):
            hat_position = (self.hats >> (i * 4)) & 0xF
            if hat_position != 0xF:
                if button_number == 0x80 | (i << 4) | hat_position:
                    return True
        return False

    def getPressedButtons(self) -> List[int]:
        pressed = [i + 1 for i in range(64) if (self._buttons & (1 << i)) != 0]
        for i in range(4):
            hat_position = (self.hats >> (i * 4)) & 0xF
            if hat_position != 0xF:
                pressed.append(0x80 | (i << 4) | hat_position)
        return pressed

    def axisXY(self) -> tuple:
        return (self.X / 4096.0, self.Y / 4096.0)

    def rawAxisXY(self) -> tuple:
        # no firmware curves on a DirectInput device
        return self.axisXY()

    def axisOverrideActive(self) -> bool:
        return False

    def CP_XY(self) -> tuple:
        return (self._cp_x, self._cp_y)

    def forceXY(self):
        # no force output telemetry on generic devices (caps-gated)
        return None

    def CP_scaled_axisXY(self) -> tuple:
        # identical math to FFBReport_Input.CP_scaled_axisXY
        X, Y = self.axisXY()
        cpX, cpY = self.CP_XY()

        if cpX is None:
            scaled_x = 0
        elif X >= cpX:
            scaled_x = (X - cpX) / (1 - cpX) if cpX < 1 else (X - cpX)
        else:
            scaled_x = (X - cpX) / (cpX + 1) if cpX > -1 else (X - cpX)

        if cpY is None:
            scaled_y = 0
        elif Y >= cpY:
            scaled_y = (Y - cpY) / (1 - cpY) if cpY < 1 else (Y - cpY)
        else:
            scaled_y = (Y - cpY) / (cpY + 1) if cpY > -1 else (Y - cpY)

        return (scaled_x, scaled_y)


# ---------------------------------------------------------------------------
# Effect handle
# ---------------------------------------------------------------------------

class DInputEffectHandle(ffb_backend.BaseEffectHandle):
    def __init__(self, device: "DInputFFBDevice", effect_id: int, effect_type: int) -> None:
        super().__init__()
        self.device = device
        self.effect_id = effect_id
        self.type = effect_type
        self.params = _default_params(effect_type)
        self._started = False
        self._dirty = False
        self._pushed_hash = None
        self._override_warned = False
        self._consecutive_failures = 0
        # condition effects: True while the DirectInput effect is actually
        # playing.  A zero-coefficient condition is muted device-side -
        # zero force should feel like no effect at all (see
        # _sync_device_playing).
        self._device_playing = False

    def __bool__(self) -> bool:
        return bool(self.effect_id and self.type)

    def __del__(self):
        self.destroy()

    @property
    def name(self):
        return effect_names.get(self.type)

    def __repr__(self):
        return f"DInputEffectHandle({self.effect_id}, {self.name})"

    @property
    def started(self):
        return self._started

    #: consecutive generic update/start failures before the device-side
    #: effect is presumed dead and the handle re-creates itself
    FAILURES_BEFORE_RECREATE = 3

    def invalidate(self):
        """Forget the bridge effect (evicted, device reset, or reconnect) so
        the owning HapticEffect lazily re-creates on next start."""
        self.effect_id = 0
        self._started = False
        self._device_playing = False
        self._pushed_hash = None
        self._consecutive_failures = 0

    def forget_playback(self):
        """Forget playback after the device-side state was lost (a
        reconnect releases the handle, and its play state dies with it):
        the effect_id is kept, so a live start() re-pushes the effect and
        _ensure_effect_created re-creates the block if it is gone.
        _device_playing is cleared too - a stale play flag would make
        _sync_device_playing skip the effect_start re-push."""
        self._started = False
        self._device_playing = False

    def _note_call_failed(self, rc) -> None:
        """Self-heal from a device-side effect death.

        Some drivers silently kill downloaded effects out from under
        their handles - every update then fails forever with a generic
        error.  After a few consecutive failures the handle presumes the
        device-side effect dead and invalidates itself, so the owning
        HapticEffect lazily re-creates it on the next frame.
        DIB_ERR_ACQUISITION needs no count: it is a definite report, and
        the device answers it at once (see
        DInputFFBDevice.note_priority_loss).
        """
        if rc == DIB_ERR_ACQUISITION:
            self.device.note_priority_loss(self.device.bridge.last_error())
            return
        self._consecutive_failures += 1
        if self._consecutive_failures >= self.FAILURES_BEFORE_RECREATE:
            # dead effects come in batches, and per-effect cleanup cannot
            # be trusted on the drivers that cause this - recovery is
            # device-wide (see recover_effects)
            self.device.recover_effects(reason=repr(self))

    def _wire_params(self) -> DibEffectParams:
        """The params as the device receives them: the logical params
        through the device's force frame."""
        frame = getattr(self.device, 'force_frame', None)
        if frame is None or frame.is_identity:
            return self.params
        return frame.apply(self.params, self.type,
                           self.device._single_mapped_axis())

    def repush(self):
        """Send the params again although they did not change; the
        device's force frame did."""
        self._pushed_hash = None
        self._push()

    def _push(self):
        """Send params to the bridge if they changed since the last push."""
        if not self.effect_id:
            logging.warning(f"parameter update on an invalidated effect ({self.name})")
            return
        h = hash(bytes(self.params))
        if h == self._pushed_hash:
            return
        try:
            rc = self.device.bridge.effect_update(self.effect_id, self._wire_params())
        except OSError:
            self.device._note_native_fault("effect_update")
            return
        if rc == DIB_OK:
            self._pushed_hash = h
            self._consecutive_failures = 0
        else:
            # first failure of a run at WARNING; the repeats before the
            # recovery threshold are bookkeeping, and the device-wide
            # recovery line carries the real signal
            log = (logging.warning if self._consecutive_failures == 0
                   else logging.debug)
            # read here, before the next bridge call replaces it
            log(f"effect_update failed ({rc}) for {self!r}: "
                f"{self.device.bridge.last_error()}")
            self._note_call_failed(rc)

    def _is_zero_condition(self) -> bool:
        """All coefficients zero: the effect commands no force at any
        deflection, so the device effect can be muted entirely."""
        if self.type not in CONDITION_EFFECTS:
            return False
        cx, cy = self.params.condition_x, self.params.condition_y
        return not any((cx.positive_coefficient, cx.negative_coefficient,
                        cy.positive_coefficient, cy.negative_coefficient))

    def _sync_device_playing(self):
        """Keep the DirectInput effect's play state matched to the logical
        started state, muting zero-coefficient conditions device-side.

        A PLAYING condition with zero coefficients is not force-free on
        some hardware - felt most in the helicopter force-trim modes,
        whose "hold" state is exactly a zero-coefficient spring whose
        center follows the stick - so zero force renders as no effect at
        all.

        Muting means Stop, never destroy: the effect stays downloaded
        with its slot held and parameter updates keep landing on it, so
        per-frame center updates during a force-trim hold accumulate and
        render the instant a nonzero coefficient restarts the effect.
        ``_started`` (the logical state HapticEffect sees) is
        deliberately independent of ``_device_playing`` (what the device
        renders)."""
        if not self.effect_id:
            return
        should_play = self._started and not self._is_zero_condition()
        if should_play and not self._device_playing:
            try:
                rc = self.device.bridge.effect_start(self.effect_id, 1)
            except OSError:
                self.device._note_native_fault("effect_start")
                return
            if rc == DIB_OK:
                self._device_playing = True
            elif rc == DIB_ERR_ACQUISITION:
                self._note_call_failed(rc)
            else:
                logging.warning(f"effect_start failed ({rc}) for {self!r}: "
                                f"{self.device.bridge.last_error()}")
        elif not should_play and self._device_playing:
            self.device.bridge.effect_stop(self.effect_id)
            self._device_playing = False

    def start(self, loopCount=1, override=False):
        if override and not self._override_warned:
            logging.info(f"{self!r}: override start not supported on DirectInput devices, starting normally")
            self._override_warned = True
        if not self.effect_id:
            logging.warning(f"start on an invalidated effect ({self.name})")
            return self
        self._push()
        if self.type in CONDITION_EFFECTS:
            self._started = True
            self.device.note_effect_started(self)
            self._sync_device_playing()
            return self
        try:
            rc = self.device.bridge.effect_start(self.effect_id, loopCount)
        except OSError:
            self.device._note_native_fault("effect_start")
            return self
        if rc == DIB_OK:
            self._started = True
            self._device_playing = True
            self.device.note_effect_started(self)
            self._consecutive_failures = 0
        elif rc == DIB_ERR_ACQUISITION:
            self._note_call_failed(rc)
        else:
            log = (logging.warning if self._consecutive_failures == 0
                   else logging.debug)
            log(f"effect_start failed ({rc}) for {self!r}: "
                f"{self.device.bridge.last_error()}")
            self._note_call_failed(rc)
        return self

    def stop(self):
        if self.effect_id and self._device_playing:
            try:
                self.device.bridge.effect_stop(self.effect_id)
            except OSError:
                self.device._note_native_fault("effect_stop")
        self._started = False
        self._device_playing = False
        return self

    def destroy(self):
        if self.effect_id:
            logging.debug(f"Destroying effect {self.effect_id} ({self.name})")
            try:
                self.device.bridge.effect_destroy(self.effect_id)
            except OSError:
                # also called from __del__, where a raise would be
                # reported but the bridge recovery must still happen
                self.device._note_native_fault("effect_destroy")
            self.type = 0
            self.effect_id = None
            self._started = False
            self._device_playing = False

    def setEffect(self, **kwargs):
        # the Rhino handle uses this for the SET_EFFECT report; here only the
        # fields with a DirectInput equivalent apply
        if "duration" in kwargs:
            self.params.duration_ms = int(kwargs["duration"])
        if "gain" in kwargs:
            self.params.gain = clamp(int(kwargs["gain"]), 0, 4096)
        self._push()

    def _set_condition_block(self, cond: FFBReport_SetCondition) -> bool:
        """Copy one axis's condition into the parameters; nothing is sent."""
        axis = cond.parameterBlockOffset
        if axis not in (0, 1):
            logging.warning(f"setCondition: unsupported axis {axis}")
            return False
        block = self.params.condition_x if axis == 0 else self.params.condition_y
        block.active = 1
        block.cp_offset = clamp(cond.cpOffset, -4096, 4096)
        block.positive_coefficient = clamp(cond.positiveCoefficient, -4096, 4096)
        block.negative_coefficient = clamp(cond.negativeCoefficient, -4096, 4096)
        # Rhino firmware convention: saturation 0 = unlimited, and the app's
        # FFBReport_SetCondition objects default to 0 (most effect code
        # never sets saturation at all).  DirectInput reads 0 as a
        # zero-force CAP - passed through untranslated, every spring/damper
        # in the app renders zero force (the first DI flight test flew with
        # no spring at all because of this).  0 therefore maps to max.
        block.positive_saturation = clamp(cond.positiveSaturation, 0, 4096) or 4096
        block.negative_saturation = clamp(cond.negativeSaturation, 0, 4096) or 4096
        block.dead_band = clamp(cond.deadBand, 0, 4096)
        # as stiff as its stiffer half, the reading the Rhino handle gives
        self._gains[axis] = max(abs(block.positive_coefficient),
                                abs(block.negative_coefficient)) / 4096
        if self.type == EFFECT_SPRING:
            self.device.note_spring_condition(axis, block.cp_offset, block.positive_coefficient)
        return True

    def setCondition(self, cond: FFBReport_SetCondition):
        if not self._set_condition_block(cond):
            return
        self._push()
        self._sync_device_playing()

    def setConditions(self, cond_x: FFBReport_SetCondition,
                      cond_y: FFBReport_SetCondition):
        """Both axes in one parameter update."""
        self._set_condition_block(cond_x)
        self._set_condition_block(cond_y)
        self._push()
        self._sync_device_playing()

    def setConstantForce(self, magnitude, direction, **kwargs):
        if self.effect_id is None:
            logging.warning("setConstantForce on an invalidated effect")
            return self
        assert (self.type == EFFECT_CONSTANT)
        assert (magnitude >= -1.0 and magnitude <= 1.0)
        self.params.direction_deg = round(direction) % 360
        self.params.constant_magnitude = round(4096 * magnitude)
        self._magnitude = abs(magnitude)
        self._push()
        return self

    def setPeriodic(self, freq, magnitude, direction, duration=0, **kwargs):
        assert (self.type in PERIODIC_EFFECTS)
        assert (magnitude >= 0 and magnitude <= 1.0)
        self.params.direction_deg = round(direction) % 360
        self.params.duration_ms = int(duration)
        self.params.periodic_magnitude = round(4096 * magnitude)
        self._magnitude = abs(magnitude)
        self.params.periodic_period_ms = round(1000.0 / freq) if freq else 0
        if "offset" in kwargs:
            self.params.periodic_offset = clamp(int(kwargs["offset"]), -4096, 4096)
        if "phase" in kwargs:
            # Rhino phase is uint8 0-255 for a full cycle
            self.params.periodic_phase_deg = round(int(kwargs["phase"]) * 360 / 255) % 360
        self._push()
        return self

    def setEnvelope(self, envelope: FFBReport_SetEnvelope):
        self.params.envelope_active = 1
        self.params.attack_level = clamp(envelope.attackFromForce, 0, 4096)
        self.params.fade_level = clamp(envelope.decayToForce, 0, 4096)
        self.params.attack_time_ms = envelope.attackTime
        self.params.fade_time_ms = envelope.decayTime
        self._push()


def _default_params(effect_type: int) -> DibEffectParams:
    """Creation-time defaults: zero forces, infinite duration, full gain.
    Condition effects claim both axes up front because the bridge fixes the
    axis list when the DirectInput effect is created."""
    params = DibEffectParams()
    params.gain = 4096
    if effect_type in CONDITION_EFFECTS:
        params.condition_x.active = 1
        params.condition_y.active = 1
    elif effect_type in PERIODIC_EFFECTS:
        params.periodic_period_ms = 100
    return params


# ---------------------------------------------------------------------------
# Device
# ---------------------------------------------------------------------------

class DInputFFBDevice(ffb_backend.BaseFFBDevice):
    """A DirectInput FFB device, driven through the bridge DLL.

    Mirrors FFBRhino's observable behavior: 1ms Qt-timer polling, button and
    hat press/release signals, deviceConnected on loss/reacquire, effect
    creation returning None when the pool is exhausted (after ranked
    eviction fails).
    """

    #: effect caps learned this session from a driver that crashed on a
    #: create instead of answering full, by device GUID: in memory only,
    #: so they outlive a re-open or a device switch but not the process
    _session_effect_caps: Dict[str, int] = {}
    #: the GUIDs whose cap has been reported to the user this session
    _session_cap_reported: set = set()

    @property
    def caps(self) -> ffb_backend.DeviceCapabilities:
        return DINPUT_CAPABILITIES

    @property
    def connected(self) -> bool:
        """Live bridge handle = can accept writes (BaseFFBDevice contract;
        the DInput re-acquisition loop keeps it in sync with the bridge)."""
        return self._handle is not None

    def __init__(self, guid: str, bridge=None, poll_interval_ms: int = 1,
                 role: Optional[str] = None) -> None:
        self.guid = guid
        self.bridge = bridge if bridge is not None else shared_bridge()
        # the role whose axis settings the device runs under: None is
        # this instance's; a device opened for a calibration runs as a
        # joystick whatever the instance is
        self._role = role
        self.info = self._find_info(guid)
        self.firmware_version = None
        self._button_state: int = 0
        self._prev_hats = 0xFFFF
        self._last_state: Optional[DibDeviceState] = None
        # CP emulation: axis -> (cp_offset int, coefficient int)
        self._spring_cp: Dict[int, tuple] = {}
        self._effect_handles: List[weakref.ref] = []
        self._start_seq = 0
        self._last_started: Dict[int, int] = {}  # id(handle) -> sequence
        self._reconnecting = False
        # the last reason a re-open failed, logged once per distinct reason
        self._reconnect_error: Optional[str] = None
        # a native fault reported from a NON-main thread (the telemetry
        # thread mostly): the release/re-open it asks for must run on the
        # main thread, so the request is latched here and this instance's
        # poll timer drains it
        self._reconnect_requested = False
        # latched: one native-fault report per recovery cycle, not one per
        # frame of a wedged driver (the re-open clears it)
        self._native_fault = False
        # latch: log the FFB-priority-lost condition once instead of every
        # frame (the lazy effect re-create retries continuously)
        self._acquisition_warned = False
        # priority-loss recovery pacing, see note_priority_loss
        self._priority_lost = False
        self._priority_retry_gap = 0.0
        self._next_priority_recovery = 0.0

        self._shutdown = False
        self._last_recovery = 0.0
        # plain assignments only before super().__init__: a getattr for a
        # MISSING attribute on an uninitialized QObject raises RuntimeError
        self._axis_map_state = self._IDENTITY_MAP
        self._axis_map_reapply = False
        self._force_frame = ForceFrame()
        self._force_frame_is_default = False
        self._axis_inversion_is_default = False
        # a frame in force instead of the stored one (calibration), or None
        self._force_frame_override: Optional[ForceFrame] = None
        # an axis inversion in force instead of the stored one, or None
        self._axis_inversion_override: Optional[Tuple[bool, bool]] = None
        # an axis choice in force instead of the stored one, or None
        self._axis_choice_override: Optional[str] = None
        # the stored simultaneous-effect limit, or None for no limit
        self._stored_effect_limit: Optional[int] = None
        self._refused_types: set = set()

        self._handle = self.bridge.open(guid)
        self._apply_axis_map()
        self._apply_force_frame()
        self._apply_effect_limit()
        self._log_autocenter_state()

        super().__init__()
        self._timer_id = None
        if poll_interval_ms:
            self._timer_id = self.startTimer(poll_interval_ms)
        self._note_opened()

    def _note_opened(self):
        """A MOZA base's mode is per aircraft, and a power-cycled base comes
        back in its own: the controller probes and re-applies on every open."""
        try:
            MozaBaseModeController.instance().note_device_opened(self)
        except Exception:
            logging.exception("MOZA base mode: device open notice failed")

    #: what an untouched device runs: identity axes, uninverted
    _IDENTITY_MAP = (0, 1, False, False)

    def _axis_role(self) -> str:
        return self._role or getattr(G, 'device_type', 'joystick')

    def force_axes(self) -> List[str]:
        """The device's force-actuator axes, as DIBridge.AXIS_NAMES
        entries; empty when the bridge cannot say."""
        return list(self.bridge.ffb_axes(self._handle))

    def _desired_axis_map(self):
        """(x_code, y_code, invert_x, invert_y, description): what the
        stored settings resolve to right now.  Identity axes for roles
        that never remap (the joystick); identity on resolution failure."""
        identity = (*self._IDENTITY_MAP, "identity (device X/Y)")
        try:
            role = self._axis_role()
            choice = AXIS_SETTING_AUTO
            if getattr(G, 'system_settings', None):
                choice = str(G.system_settings.get(
                    axis_setting_key(role), AXIS_SETTING_AUTO)
                    or AXIS_SETTING_AUTO)
            if self._axis_choice_override is not None:
                choice = self._axis_choice_override
            mapping = resolve_axis_map(role, choice,
                                       self.bridge.ffb_axes(self._handle))
        except Exception:
            logging.exception("DirectInput axis map resolution failed; "
                              "staying on native X/Y")
            return identity
        x_name, y_name = mapping if mapping is not None else ('X', 'Y')
        invert_x, invert_y = self._desired_axis_inversion(role, (x_name, y_name))
        if self._axis_inversion_override is not None:
            # a calibration inverts the logical axes it drives, whatever
            # the stored role and device settings say
            invert_x, invert_y = self._axis_inversion_override
            self._axis_inversion_is_default = False

        def code(name):
            return (DIBridge.AXIS_NAMES.index(name) if name
                    else DIBridge.AXIS_NONE)

        described = ", ".join(
            f"logical {logical} -> "
            f"{'device ' + native if native else '(unmapped)'}"
            + (' (inverted)' if inv else '')
            for logical, native, inv in (('X', x_name, invert_x),
                                         ('Y', y_name, invert_y)))
        return (code(x_name), code(y_name), invert_x, invert_y, described)

    def _apply_axis_map(self, recover=False):
        """Point logical X/Y at the axes this role's hardware renders
        force on.

        TelemFFB's conventions are fixed - pedals effects address logical
        X, collective Y, trim wheel Y - but third-party hardware puts its
        force feedback wherever it likes (pedals on Rz, typically).  The
        resolved map is handed to DirectLink only when it DIFFERS from
        what the device is running - so an identity map is never sent.
        With ``recover`` (a live settings
        change), the device's effects are recreated afterwards:
        DirectInput fixes an effect's axes at creation, so the ones
        already downloaded would otherwise keep the old map forever.
        """
        role = self._axis_role()
        *desired, described = self._desired_axis_map()
        desired = tuple(desired)
        if desired == self._axis_map_state:
            return
        rc = self.bridge.set_axis_map(self._handle, *desired)
        if rc < 0:
            logging.warning(f"DirectInput axis map ({role}) refused: "
                            f"{self.bridge.last_error()}")
        else:
            self._axis_map_state = desired
            source = (" (known-device default; run Detect to verify)"
                      if self._axis_inversion_is_default else "")
            logging.info(f"DirectInput axis map ({role}): {described}{source}")
            if recover:
                self.recover_effects("the FFB axis map changed")

    def request_axis_map_reapply(self):
        """A settings save may have changed this role's axis or invert
        choice, or this device's force frame or effect limit: re-resolve
        and re-apply on the next poll tick.  Called from any thread (a
        settings save, the IPC listener) - the device work happens on this
        instance's own timer, and an unchanged map is a no-op there.
        """
        self._axis_map_reapply = True

    @property
    def force_frame(self) -> ForceFrame:
        return self._force_frame

    def single_mapped_axis(self) -> Optional[str]:
        """'X' or 'Y' when the role maps exactly one logical axis (the
        bridge then takes direction from a force's magnitude and drops
        the angle), None when both are mapped."""
        return self._single_mapped_axis()

    def _single_mapped_axis(self) -> Optional[str]:
        """The one logical axis the device is mapped to, or None when both
        are mapped (the bridge then takes direction from the angle)."""
        x_code, y_code = self._axis_map_state[0], self._axis_map_state[1]
        none = DIBridge.AXIS_NONE
        if x_code != none and y_code == none:
            return 'X'
        if y_code != none and x_code == none:
            return 'Y'
        return None

    def set_axis_inversion_override(self, value: Optional[Tuple[bool, bool]]):
        """Read and render through this inversion of the logical X and Y
        axes instead of the stored settings until this is called with None.
        The axis map is re-applied at once and the device's effects are
        re-created (DirectInput fixes an effect's axes at creation); the
        stored setting is untouched.  Main thread only."""
        self._axis_inversion_override = value
        self._apply_axis_map(recover=True)

    def set_axis_choice_override(self, choice: Optional[str]):
        """Map the role's logical axis through ``choice`` ('auto' or an
        AXIS_NAMES entry) instead of the stored setting until this is
        called with None.  Applied like set_axis_inversion_override; the
        stored setting is untouched.  Main thread only."""
        self._axis_choice_override = choice
        self._apply_axis_map(recover=True)

    def _desired_axis_inversion(self, role: str, mapping) -> Tuple[bool, bool]:
        """(invert_x, invert_y) of the logical axes: this device's stored
        value for ``role``, else the fallbacks of resolve_axis_inversion.
        A device without USB ids has no key of its own: only the role-wide
        flag applies."""
        self._axis_inversion_is_default = False
        settings = getattr(G, 'system_settings', None)
        if settings is None:
            return (False, False)
        try:
            legacy = bool(settings.get(invert_setting_key(role), False))
            stored = None
            if self.info.vendor_id:
                stored = settings.get(axis_inversion_setting_key(
                    role, self.info.vendor_id, self.info.product_id), None)
            inversion, self._axis_inversion_is_default = resolve_axis_inversion(
                stored, self.info.vendor_id, self.info.product_id,
                role, mapping, legacy)
            return inversion
        except Exception:
            logging.exception("DirectInput axis inversion resolution failed; "
                              "using none")
            return (False, False)

    def set_force_frame_override(self, frame: Optional[ForceFrame]):
        """Render through ``frame`` instead of the stored one until this
        is called with None.  Every downloaded effect is sent again
        through the frame now in force; the stored setting is untouched."""
        self._force_frame_override = frame
        self._apply_force_frame(live=True)

    def _desired_force_frame(self) -> ForceFrame:
        if self._force_frame_override is not None:
            return self._force_frame_override
        settings = getattr(G, 'system_settings', None)
        self._force_frame_is_default = False
        if settings is None or not self.info.vendor_id:
            return ForceFrame()
        try:
            stored = settings.get(force_frame_setting_key(self.info.vendor_id,
                                                          self.info.product_id), None)
            frame, self._force_frame_is_default = resolve_force_frame(
                stored, self.info.vendor_id, self.info.product_id)
            return frame
        except Exception:
            logging.exception("DirectInput force frame resolution failed; "
                              "using the standard frame")
            return ForceFrame()

    def _apply_force_frame(self, live=False):
        """Adopt the stored force frame.  With ``live`` (a settings
        change) every downloaded effect is sent again through the new
        frame; the device keeps its effects, so nothing drops out."""
        frame = self._desired_force_frame()
        if live and frame == self._force_frame:
            return
        self._force_frame = frame
        source = " (known-device default; run Detect to verify)" if self._force_frame_is_default else ""
        logging.info(f"DirectInput force frame ({self.info.vidpid()}): "
                     f"{frame.describe()}{source}")
        if not live:
            return
        for ref in list(self._effect_handles):
            handle = ref()
            if handle is not None and handle.effect_id:
                handle.repush()

    def _desired_effect_limit(self) -> tuple:
        """(limit or None, is_known_default) for this device."""
        settings = getattr(G, 'system_settings', None)
        if settings is None or not self.info.vendor_id:
            return None, False
        try:
            return resolve_effect_limit(
                settings.get(effect_limit_setting_key(
                    self.info.vendor_id, self.info.product_id), None),
                self.info.vendor_id, self.info.product_id)
        except Exception:
            logging.exception("DirectInput effect limit resolution failed; "
                              "using no limit")
            return None, False

    def _apply_effect_limit(self):
        """Adopt the stored (or known-device) simultaneous-effect limit.
        Effects already held stay; the limit applies from the next create,
        which evicts down to it."""
        limit, is_default = self._desired_effect_limit()
        if limit == self._stored_effect_limit:
            return
        self._stored_effect_limit = limit
        source = " (known-device default)" if is_default else ""
        logging.info(f"DirectInput effect limit ({self.info.vidpid()}): "
                     + (f"{limit} simultaneous effects{source}" if limit else "none"))

    @property
    def effect_limit(self) -> Optional[int]:
        """The most effects this device may hold at once: the lower of
        the stored limit and a cap learned this session; None for no
        limit."""
        limits = [n for n in (self._stored_effect_limit,
                              self._session_effect_caps.get(self.guid))
                  if n]
        return min(limits) if limits else None

    def _live_effect_count(self) -> int:
        """The effects this device holds on the bridge right now."""
        count = 0
        for ref in list(self._effect_handles):
            effect = ref()
            if effect is not None and effect.effect_id:
                count += 1
        return count

    def _log_autocenter_state(self):
        """Say whether the device's own centering spring was switched off.

        A driver that refuses leaves that spring fighting every rendered
        force - which looks exactly like TelemFFB rendering nothing, so
        it is worth a warning rather than silence.
        """
        try:
            state = self.bridge.autocenter_state(self._handle)
        except Exception:
            return
        if state < 0:
            return          # the bridge could not tell
        if state & DIBridge.AC_OFF_APPLIED:
            verified = ('device-confirmed'
                        if state & DIBridge.AC_OFF_VERIFIED
                        else 'not reported back by this driver')
            logging.info("DirectInput: the device's own centering spring "
                         f"was switched off for this session ({verified})")
        else:
            logging.warning(
                "DirectInput: this device refused to switch its own "
                "centering spring off; it will fight the forces TelemFFB "
                "renders.  Check the device's driver/profile software for "
                "a centering or spring setting.")

    def _find_info(self, guid: str) -> DIDeviceInfo:
        for dev in self.bridge.enumerate():
            if dev.get("guid") == guid:
                return DIDeviceInfo(
                    guid=guid,
                    product_string=dev.get("name", "DirectInput FFB device"),
                    vendor_id=dev.get("vid", 0),
                    product_id=dev.get("pid", 0),
                    ff_axes=dev.get("ff_axes", 0),
                    buttons=dev.get("buttons", 0),
                    povs=dev.get("povs", 0),
                    effects=dev.get("effects", []),
                    path=guid.encode(),
                )
        return DIDeviceInfo(guid=guid, product_string="DirectInput FFB device",
                            vendor_id=0, product_id=0, path=guid.encode())

    @staticmethod
    def enumerate(bridge=None) -> List[DIDeviceInfo]:
        bridge = bridge if bridge is not None else shared_bridge()
        return [DIDeviceInfo(
            guid=d.get("guid", ""),
            product_string=d.get("name", "?"),
            vendor_id=d.get("vid", 0),
            product_id=d.get("pid", 0),
            ff_axes=d.get("ff_axes", 0),
            buttons=d.get("buttons", 0),
            povs=d.get("povs", 0),
            effects=d.get("effects", []),
            path=d.get("guid", "").encode(),
        ) for d in bridge.enumerate()]

    @property
    def serial(self):
        return None

    @property
    def product(self):
        return self.info.product_string

    @property
    def manufacturer(self):
        return None

    # --- polling ----------------------------------------------------------

    @override
    def timerEvent(self, a0: QTimerEvent) -> None:
        if self._reconnecting or self._shutdown:
            return
        if self._reconnect_requested:
            # set by another thread after a native bridge fault: the
            # release and re-open must happen here - this thread owns the
            # timer that drives the retry
            self._reconnect_requested = False
            self._begin_reconnect()
            return
        if self._axis_map_reapply:
            self._axis_map_reapply = False
            try:
                self._apply_axis_map(recover=True)
                self._apply_force_frame(live=True)
                self._apply_effect_limit()
            except Exception:
                logging.exception("live axis-map re-apply failed")
        try:
            self._poll_once()
        except DIBridgeError as e:
            # the bridge's answer names the cause (an unplugged device,
            # mostly): an event, reported once, without a traceback
            logging.warning(f"DirectInput device lost, reconnecting: {e}")
            self._begin_reconnect()
        except Exception:
            logging.exception("DInput poll failed, device lost")
            self._begin_reconnect()

    def pump_input(self):
        """One bridge poll, input intake only (see
        BaseFFBDevice.pump_input).  Unlike _poll_once, buttons and hats
        are NOT processed: a device switch pumps this while it holds the
        main thread, and button events must not fire mid-teardown."""
        self._last_state = self.bridge.poll(self._handle)

    def _poll_once(self):
        state = self.bridge.poll(self._handle)
        self._last_state = state
        self._process_buttons(state.buttons)
        self._process_hats(state.hats)

    def _process_buttons(self, btns: int):
        prev = self._button_state
        self._button_state = btns
        diff = btns ^ prev
        i = 0
        while diff:
            if diff & 1:
                if (~prev & btns) & 1:
                    self.buttonPressed.emit(i)
                if (prev & ~btns) & 1:
                    self.buttonReleased.emit(i)
            i += 1
            diff = diff >> 1
            btns = btns >> 1
            prev = prev >> 1

    def _process_hats(self, hats):
        if hats != self._prev_hats:
            hats_changed = hats ^ self._prev_hats
            for i in range(4):
                mask = 0xF << (i * 4)
                if hats_changed & mask:
                    val = (hats >> (i * 4)) & 0xF
                    prev_val = (self._prev_hats >> (i * 4)) & 0xF

                    if val != 0xF:
                        b = 0x80 | (i << 4) | val
                        self.buttonPressed.emit(b)
                    else:
                        b = 0x80 | (i << 4) | prev_val
                        self.buttonReleased.emit(b)
            self._prev_hats = hats

    def shutdown(self):
        """Release the device deliberately (live device switch).

        Stops the poll timer and defuses the loss-reconnect loop - a queued
        retry must not re-acquire the old hardware behind the new device -
        then releases the bridge handle (which frees the exclusive
        DirectInput acquisition).
        """
        self._shutdown = True
        if self._timer_id is not None:
            try:
                self.killTimer(self._timer_id)
            except Exception:
                pass
            self._timer_id = None
        if self._handle is not None:
            try:
                self.bridge.release(self._handle)
            except Exception:
                pass
            self._handle = None
        logging.info(f"DirectInput device released: {self.info.product_string}")

    #: minimum spacing of device-wide effect recoveries; a burst of dead
    #: handles discovered in one frame must trigger exactly one reset
    RECOVERY_DEBOUNCE_S = 1.0

    def recover_effects(self, reason: str = ""):
        """Device-wide effect recovery: reset the device (destroying every
        effect it holds, reachable or not) and invalidate all handles so
        their owners lazily re-create - the effects are back within a frame
        or two.

        The escape hatch for drivers that kill downloaded effects in
        batches while the hardware may keep rendering them: such strays
        cannot be cleaned up individually, and without the device-level
        reset a re-created effect can double forces over its stranded
        predecessor.
        """
        now = time.monotonic()
        if now - getattr(self, '_last_recovery', 0.0) < self.RECOVERY_DEBOUNCE_S:
            return
        self._reset_and_invalidate(reason)

    def _reset_and_invalidate(self, reason: str = ""):
        self._last_recovery = time.monotonic()
        logging.warning(
            f"DirectInput device effect recovery ({reason or 'requested'}): "
            "resetting the device and re-creating all effects")
        try:
            rc = self.bridge.device_reset(self._handle)
            if rc != DIB_OK:
                logging.warning(f"device_reset failed ({rc}: "
                                f"{self.bridge.last_error()}); "
                                "continuing with handle invalidation")
        except OSError:
            self._note_native_fault("device_reset")
        except Exception:
            logging.exception("device_reset failed")
        self._invalidate_effects()

    def _invalidate_effects(self):
        for ref in self._effect_handles:
            effect = ref()
            if effect:
                effect.invalidate()

    def holds_effect(self, effect_type) -> bool:
        """A MOZA base in Force Sensing plays periodic effects only, through
        MOZA's SDK; every other effect is held until it is back in
        DirectInput."""
        return (effect_type not in PERIODIC_EFFECTS
                and MozaBaseModeController.instance().effect_channel(self) is not None)

    def drop_effects(self):
        """Destroy every effect on DirectInput, which a MOZA base in Force
        Sensing ignores.  Their owners re-create them on their next start:
        periodics through the base's SDK channel, the rest once
        holds_effect lets them."""
        for ref in list(self._effect_handles):
            effect = ref()
            if effect and effect.effect_id:
                try:
                    self.bridge.effect_destroy(effect.effect_id)
                except OSError:
                    self._note_native_fault("effect_destroy")
                    return
                effect.invalidate()

    #: longest wait between rebuild attempts while the device stays blocked
    PRIORITY_RETRY_MAX_S = 30.0

    def note_priority_loss(self, detail: str = ""):
        """The bridge reported DIB_ERR_ACQUISITION: another application has
        the device.  Whatever it was playing is gone, so every effect is
        rebuilt.

        Not debounced like recover_effects: a skipped rebuild would leave
        handles that update cleanly while nothing plays.  The device reset
        is paced instead, by a gap that doubles while the device stays
        blocked and clears when an effect is created again.  The handles
        are dropped every time regardless: this report means their bridge
        ids may already be invalid, and a stale id can alias a new effect.
        """
        if not self._priority_lost:
            self._priority_lost = True
            logging.warning("FFB priority lost"
                            + (f" ({detail})" if detail else "")
                            + " - rebuilding effects")
        now = time.monotonic()
        if now < self._next_priority_recovery:
            self._invalidate_effects()
            return
        self._priority_retry_gap = min(
            max(self._priority_retry_gap * 2, self.RECOVERY_DEBOUNCE_S),
            self.PRIORITY_RETRY_MAX_S)
        self._next_priority_recovery = now + self._priority_retry_gap
        self._reset_and_invalidate("FFB priority lost")

    def _note_native_fault(self, where: str, reported: bool = False,
                           detail: Optional[str] = None) -> None:
        """A bridge call faulted inside the DLL or the driver (an access
        violation arrives at Python as an OSError from ctypes).  The
        DirectInput state on this device is now untrustworthy: its effect
        table may alias, and the driver may stall or refuse further calls
        until the device is released and re-opened.

        Every handle is invalidated so nothing keeps addressing the
        suspect table, and a re-open is requested.  The caller may be any
        thread - the request is drained by this instance's poll timer on
        the main thread, which is where the release/re-open and its
        single-shot retry must run.  Called from within an ``except``
        block, or with ``detail``: the bridge's text for a fault it caught
        itself and answered with DIB_ERR_DISCONNECTED.  The report latches
        until the re-open succeeds, so a wedged driver cannot re-fault and
        re-log at telemetry rate.  ``reported``: the caller already raised
        an ERROR for this fault, and the trace is logged as a WARNING.
        """
        if not self._native_fault:
            self._native_fault = True
            message = f"DirectLink native fault in {where} - reopening the device"
            logging.log(logging.WARNING if reported else logging.ERROR,
                        f"{message}: {detail}" if detail else message,
                        exc_info=detail is None)
        else:
            logging.debug(f"DirectLink native fault in {where} (re-open pending)")
        self._invalidate_effects()
        if not self._reconnecting:
            self._reconnect_requested = True

    def _begin_reconnect(self):
        self._reconnecting = True
        try:
            self.bridge.release(self._handle)
        except Exception:
            pass
        self._handle = None
        # the release freed the bridge's effect entries: every handle is
        # invalidated now, so nothing addresses a stale id while the
        # device is away; the owners re-create on the first live frame
        self._invalidate_effects()
        self._reconnect_error = None
        self.deviceConnected.emit(False)
        logging.warning("Reconnecting DirectInput device in 1s")
        QTimer.singleShot(1000, self._try_reconnect)

    def _try_reconnect(self):
        if self._shutdown:
            return   # deliberately released mid-retry
        try:
            self._handle = self.bridge.open(self.guid)
            # the bridge's record of a reopened device runs identity axes:
            # the map is resolved and sent again from that state
            self._axis_map_state = self._IDENTITY_MAP
            self._apply_axis_map()
            # bridge-side effects died with the old handle
            for ref in self._effect_handles:
                effect = ref()
                if effect:
                    effect.invalidate()
            self._reconnecting = False
            self._native_fault = False
            logging.info("DirectInput device reconnected")
            self.deviceConnected.emit(True)
            self._note_opened()
        except Exception as e:
            # The bridge's reason - a driver fault, a rest after one, an
            # unplugged device - is the diagnosis; it repeats every retry,
            # so only a new reason is a warning.
            reason = str(e)
            if reason != self._reconnect_error:
                self._reconnect_error = reason
                logging.warning(f"DirectInput device did not reopen, retrying every 1s: {reason}")
            else:
                logging.debug(f"DirectInput device did not reopen: {reason}")
            QTimer.singleShot(1000, self._try_reconnect)

    # --- input ------------------------------------------------------------

    def note_spring_condition(self, axis: int, cp_offset: int, coefficient: int):
        """CP emulation: remember the last spring condition per axis."""
        self._spring_cp[axis] = (cp_offset, coefficient)

    def _cp_for_axis(self, axis: int):
        cp = self._spring_cp.get(axis)
        if not cp or cp[1] == 0:
            return None  # spring coefficient 0 -> no meaningful center
        return cp[0] / 4096.0

    def get_input(self) -> Optional[DInputInputSnapshot]:
        if self._last_state is None:
            return None
        s = self._last_state
        return DInputInputSnapshot(
            x=s.x, y=s.y, buttons=s.buttons, hats=s.hats,
            cp_x=self._cp_for_axis(0), cp_y=self._cp_for_axis(1),
        )

    # --- effects ----------------------------------------------------------

    def note_effect_started(self, handle: DInputEffectHandle):
        self._start_seq += 1
        self._last_started[id(handle)] = self._start_seq

    @staticmethod
    def _eviction_rank(effect_type: int) -> int:
        return EFFECT_EVICTION_RANK.get(effect_type, 0)

    def _may_evict(self, effect_type: int, victim: DInputEffectHandle) -> bool:
        """Whether a new ``effect_type`` may take ``victim``'s slot: only
        from a lower rank, except that a periodic may also replace a
        stopped periodic.  Never a playing one: an evicted effect
        re-creates on its next start, so two playing periodics would
        evict each other every frame."""
        if effect_type in PERIODIC_EFFECTS and victim.type in PERIODIC_EFFECTS:
            return not victim._device_playing
        return self._eviction_rank(victim.type) < self._eviction_rank(effect_type)

    def _evict_for(self, effect_type: int) -> bool:
        """Free a slot for a new ``effect_type`` effect.  Among the
        effects it may evict, a stopped one goes before a playing one
        whatever its rank, then the lowest rank, then the least recently
        started.  Returns True when something was evicted."""
        candidates = []
        for ref in list(self._effect_handles):
            effect = ref()
            if (effect is not None and effect.effect_id
                    and self._may_evict(effect_type, effect)):
                candidates.append(effect)
        if not candidates:
            return False
        victim = min(candidates, key=lambda e: (
            e._device_playing, self._eviction_rank(e.type),
            self._last_started.get(id(e), 0)))
        state = "playing" if victim._device_playing else "stopped"
        logging.info(f"Effect pool full: evicting {state} {victim!r} to make "
                     f"room for {effect_names.get(effect_type, effect_type)}")
        try:
            self.bridge.effect_destroy(victim.effect_id)
        except OSError:
            self._note_native_fault("effect_destroy (eviction)")
            return False
        victim.invalidate()
        return True

    def _make_room(self, effect_type: int, detail: str, at_limit: bool = False) -> bool:
        """The pool is full (the device answered so, or ``at_limit``: the
        configured limit or the session cap is reached): evict for
        ``effect_type``, or report the refusal.  Returns True when a slot
        was freed and the create may retry."""
        if self._evict_for(effect_type):
            return True
        if self._native_fault:
            return False
        # a refused effect retries on every frame: report it once until
        # that type is created again.  A refused cue is only missing; a
        # refused force-model effect changes what the stick does, and for
        # a constant force nothing else reports it, unless the limit
        # refused it: the user set it, or the cap's own error reported it
        if effect_type in self._refused_types:
            level = logging.DEBUG
        else:
            self._refused_types.add(effect_type)
            level = (logging.WARNING if at_limit or effect_type in PERIODIC_EFFECTS
                     else logging.ERROR)
        logging.log(
            level,
            "Effects pool full, cannot create "
            f"{effect_names.get(effect_type, effect_type)} effect [{detail}]")
        return False

    def _note_create_crash(self, held: int) -> bool:
        """A create crashed natively while the device held ``held``
        effects: a driver that crashes instead of answering full (the
        Brunner CLS-E MK II yoke's, on the 11th effect of any type).  The
        device is capped at ``held`` for the rest of the session, so the
        ranked eviction takes over from the crash.  Returns True when the
        user was told so (once per device per session)."""
        # fewer than the setting's minimum is no pool size: a device whose
        # slots were taken from outside (another process reset it, and the
        # device kept the old effects) crashes there too
        if held < EFFECT_LIMIT_MIN:
            return False
        cap = self.effect_limit
        if cap is not None and cap <= held:
            return False
        self._session_effect_caps[self.guid] = held
        if self.guid in self._session_cap_reported:
            logging.warning(f"DirectInput effect cap for {self.info.product_string} "
                            f"lowered to {held} after another driver crash")
            return False
        self._session_cap_reported.add(self.guid)
        name = self.info.product_string
        logging.error(
            f"Could not create effect {held + 1} on {name}: its driver "
            "crashed, which usually means the device's effect pool is full. "
            "The sim may stop responding until TelemFFB is closed. "
            f"TelemFFB will limit this device to {held} simultaneous effects "
            "for the rest of this session. To prevent this, enable Limit "
            f"Simultaneous Effects and set it to {held} for this device in "
            "System Settings.")
        return True

    def create_effect(self, type) -> Optional[DInputEffectHandle]:
        if type not in SUPPORTED_EFFECTS:
            logging.debug(f"create_effect: {effect_names.get(type, type)} not available on DirectInput devices")
            return None
        if self._handle is None:
            logging.warning("create_effect: device not connected")
            return None
        if type in PERIODIC_EFFECTS:
            moza_channel = MozaBaseModeController.instance().effect_channel(self)
            if moza_channel is not None:
                return moza_channel.create_effect(type)

        params = _default_params(type)
        while True:
            # the driver is never asked for an effect past the limit
            limit = self.effect_limit
            held = self._live_effect_count()
            if limit is not None and held >= limit:
                if self._make_room(type, f"limit: {limit} simultaneous effects",
                                   at_limit=True):
                    continue
                return None
            try:
                effect_id = self.bridge.effect_create(self._handle, type, params)
            except OSError:
                # the bridge or driver faulted natively mid-create (an
                # access violation): the effect table and the driver state
                # on this device are suspect - recover by re-opening, do
                # not re-hammer this call at telemetry rate
                reported = self._note_create_crash(held)
                self._note_native_fault(f"effect_create ({effect_names.get(type, type)})",
                                        reported=reported)
                return None
            if effect_id > 0:
                break
            if effect_id == DIB_ERR_DISCONNECTED:
                detail = self.bridge.last_error()
                if "driver fault" in detail:
                    # the bridge caught the driver's crash itself
                    reported = self._note_create_crash(held)
                    self._note_native_fault(
                        f"effect_create ({effect_names.get(type, type)})",
                        reported=reported, detail=detail)
                    return None
            if effect_id == DIB_ERR_DEVICE_FULL:
                # read before an eviction makes other bridge calls; the
                # bridge's text says whether the device or a cap it set
                # refused
                detail = self.bridge.last_error()
                if self._make_room(type, f"bridge: {detail}"):
                    continue
                return None
            if effect_id == DIB_ERR_ACQUISITION:
                # read before the rebuild below replaces it
                detail = self.bridge.last_error()
                # The first refusal is often transient.  A second in a row
                # means the device stayed blocked, and only that is worth
                # the exception tracker, which surfaces ERROR in the UI
                # de-duplicated with a count.
                if self._priority_lost:
                    # the bridge's text goes last, as a tag: it varies with
                    # how the recovery went, and the exception tracker
                    # keeping those apart is the diagnosis
                    logging.error(
                        "FFB effects blocked: another application keeps "
                        "taking this device. Close other force feedback "
                        "software, or turn off the sim's own force "
                        "feedback, or - if using the DirectInput tap - "
                        "start TelemFFB before the sim and restart the sim "
                        "now, since the tap is set up as the sim starts. "
                        f"[bridge: {detail}]")
                    self._acquisition_warned = True
                self.note_priority_loss(detail)
                return None
            logging.error(f"create_effect failed ({effect_id}): {effect_names.get(type, type)} "
                          f"- {self.bridge.last_error()}")
            return None

        if self._acquisition_warned or self._priority_lost:
            logging.info("FFB priority restored - effects resuming")
            self._acquisition_warned = False
            self._priority_lost = False
            self._priority_retry_gap = 0.0
            self._next_priority_recovery = 0.0
        self._refused_types.discard(type)
        handle = DInputEffectHandle(self, effect_id, type)
        self._effect_handles.append(weakref.ref(handle, lambda x: self._effect_handles.remove(x)))
        return handle

    def reset_effects(self):
        logging.info("DInput: Reset device effects")
        for ref in self._effect_handles:
            effect = ref()
            if effect and effect.effect_id:
                self.bridge.effect_destroy(effect.effect_id)
                effect.invalidate()
        self._spring_cp.clear()
        time.sleep(0.01)
