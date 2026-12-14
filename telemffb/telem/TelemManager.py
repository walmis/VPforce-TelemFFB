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


import json
import logging
import os
import subprocess
import threading
import time
import socket
import psutil

from dataclasses import dataclass

from PyQt6.QtCore import QObject, pyqtSignal
from typing import Optional, Tuple, TYPE_CHECKING

import telemffb.globals as G
import telemffb.utils as utils
from telemffb.utils import dbprint
import telemffb.xmlutils as xmlutils
from telemffb import match_history
from telemffb.hw.ffb_rhino import HapticEffect
from telemffb.hw.moza_base_mode import (DINPUT, FORCE_SENSING, MozaBaseModeController,
                                        base_mode_settings_changed, force_sensing_base_settings,
                                        force_sensing_overrides, force_sensing_selected)
from telemffb.sim import aircrafts_dcs, aircrafts_il2, aircrafts_msfs_xp
from telemffb.sim.BaseTelemetryData import BaseTelemetryData
from telemffb.telem.SimConnectManager import SimConnectManager, RUNTIME_SOURCE_OVERRIDE
from telemffb.utils.TransformExpr import TransformExpr
from telemffb.utils import log_device_gains, upload_vpconf_profile

if TYPE_CHECKING:
    from telemffb.sim.aircraft_base import AircraftBase

@dataclass
class AircraftInfo:
    name: Optional[str]
    data_source: Optional[str]
    module: object
    sc_aircraft_type: Optional[str] = None
    sc_engine_type: Optional[int] = None


# The settings chain elevator trim-curve calibration drives. A class that
# excludes ANY link of it cannot be calibrated: helicopter classes exclude
# the lot, which is what makes this a fixed-wing-only feature.
TRIM_CAL_SETTING_CHAIN = {
    "joystick_trim_follow_curve_y",
    "joystick_trim_follow_use_curve_y",
    "trim_following",
}


def trim_cal_applies(sim, cls_name, device_type=None):
    """Whether elevator trim-curve calibration applies to an aircraft class.

    Availability is a per-class CONFIGURATION fact, taken from the same
    "!class" exclusion markers in defaults.xml that hide the curve settings
    rows for helicopter classes - one data source, no class names in code.
    Prereq VALUES are deliberately ignored: a user who has not enabled trim
    following yet is still a valid target (the whole chain defaults off out
    of the box); a class excluded anywhere along the chain is not.
    """
    if sim not in ("MSFS", "XPLANE"):
        return False
    try:
        _, removal = xmlutils.read_default_class_data(
            sim, cls_name, device_type or G.device_type)
    except Exception as e:
        logging.debug(f"trim-cal availability check failed: {e}")
        return False
    return not (removal and TRIM_CAL_SETTING_CHAIN.intersection(removal))


def aircraft_module_for_source(data_source):
    """The aircraft module that implements a telemetry source.

    Returns ``None`` for an unknown or missing source (a malformed packet)
    so the caller can decide; MSFS and X-Plane share one module, as do DCS
    and BMS.  Kept as a plain function so it can be reused by callers that
    have no telemetry frame - the effect preview builds aircraft from a
    sim name alone.
    """
    return {
        "MSFS": aircrafts_msfs_xp,
        "XPLANE": aircrafts_msfs_xp,
        "IL2": aircrafts_il2,
        "IL2K": aircrafts_il2,
        "DCS": aircrafts_dcs,
        "BMS": aircrafts_dcs,
    }.get(data_source)


def resolve_aircraft_config(the_sim, aircraft_name, input_modeltype='', device_type=None,
                            active_profile=None):
    """Resolve an aircraft's full setting set into constructor parameters.

    Pure: reads the XML cascade for ``the_sim``/``aircraft_name`` on
    ``device_type`` (default: this instance's device) and returns
    ``(params, cls_name, pattern, active_profile)``.  ``params`` is the
    sanitized name -> value dict ready for ``apply_settings``; ``cls_name``
    falls back to ``'Aircraft'`` when the model carries no class.

    Nothing here touches ``G`` beyond reading the device type, so it is
    safe to call with no sim running and without disturbing the settings
    manager's notion of the current model - ``get_aircraft_config`` is the
    live-telemetry wrapper that adds that state update.

    ``active_profile`` names the profile whose overrides apply; None takes
    the one mapped to the aircraft.  The offline editor can be on a
    profile other than the mapped one, and a caller showing that editor's
    values (the effect preview) has to name it.
    """
    if device_type is None:
        device_type = G.device_type
    params = {}
    cls_name, pattern, result = xmlutils.read_single_model(
        the_sim, aircraft_name, input_modeltype, device_type, active_profile)
    if active_profile is None:
        active_profile = xmlutils.get_active_profile_for_model(the_sim, cls_name, pattern)
    if cls_name == '':
        cls_name = 'Aircraft'
    for setting in result:
        k = setting['name']
        v = setting['value']
        u = setting['unit']
        if v is None:
            v = '0'
        # Attach the unit only when there is a value to attach it to. An
        # empty value (e.g. the shipped default for vne_override, which is
        # the documented "leave blank to use sim data") must stay empty:
        # concatenating a <unit> to it produced a bare unit string ("kt")
        # that to_number() returns verbatim, so the value reached aircraft
        # code as a string and crashed downstream arithmetic (`vne * ms2kt`).
        vu = (v + u) if v else v
        if setting['value'] != '-':
            params[k] = vu
            logging.debug(f"Got from Settings Manager: {k} : {vu}")
        else:
            logging.debug(f"Ignoring blank setting from Settings Manager: {k} : {vu}")
    params = force_sensing_overrides(utils.sanitize_dict(params))
    return params, cls_name, pattern, active_profile


def follow_editor_base_mode(the_sim, aircraft_name, input_modeltype='', active_profile=None):
    """Put a MOZA base with Force Sensing in the mode the aircraft in the
    offline settings editor asks for.

    Offline, telemetry is paused and no aircraft loads, so the base would
    otherwise keep the last loaded aircraft's mode while the user picks a
    spring mode, and the effect preview would play in that mode.  The
    editor's mode holds until the editor closes
    (``MozaBaseModeController.release_editor_mode``).
    """
    if not MozaBaseModeController.instance().offered():
        return
    try:
        params, *_ = resolve_aircraft_config(the_sim, aircraft_name, input_modeltype,
                                             active_profile=active_profile)
    except Exception:
        logging.exception("MOZA base: could not resolve the edited aircraft's settings")
        return
    TelemManager._handle_base_mode(params, editor=True)


def build_aircraft(data_source, aircraft_name, device_type=None, cls_name='',
                   private_effects=True, active_profile=None):
    """Construct and configure an aircraft instance with no telemetry.

    The same steps ``TelemManager`` takes when a new aircraft shows up in
    the stream - resolve the settings, pick the class, instantiate, apply -
    minus everything that belongs to a live session: no vpconf push, no
    command runner, no Configurator overrides, no SimConnect or X-Plane
    subscriptions, and no settings-manager state change.  Used by the
    effect preview, which needs a configured aircraft to drive effect
    methods against with synthetic frames.

    ``cls_name`` is a pre-known class ("JetAircraft"): the offline editor
    at CLASS scope has a class but no model, and the class-level cascade
    (sim + class + user overrides of both) only applies when the resolver
    is told the class.  A model that names its own class wins over it.

    Otherwise class resolution is by the model's configured class only.
    The SimConnect fallback (``resolve_aircraft_class_from_sc``) needs the
    aircraft category from a telemetry frame, which does not exist here;
    an MSFS model with no class configured comes back as the module's
    generic ``Aircraft``.

    ``private_effects`` (the default) gives the instance its own effect
    dispenser.  ``AircraftBase.__init__`` clears the dispenser it sees
    and the preview's cleanup destroys everything in it, so on the
    shared ``G.effects`` a build would wipe a live aircraft's effects -
    the springs a paused sim session keeps up, for one.  With a private
    table the live aircraft is untouched, so a preview can run with a
    sim loaded in the background (telemetry paused, as offline editing
    leaves it).

    Raises ``ValueError`` for an unknown ``data_source``.
    """
    module = aircraft_module_for_source(data_source)
    if module is None:
        raise ValueError(f"Unknown telemetry source {data_source!r}")
    params, resolved_cls, _pattern, _profile = resolve_aircraft_config(
        data_source, aircraft_name, cls_name or '', device_type, active_profile)
    aircraft_class = getattr(module, resolved_cls, None) or module.Aircraft
    logging.info(f"Building {aircraft_name!r} (class {resolved_cls}) for preview: "
                 f"{aircraft_class.__module__}.{aircraft_class.__name__}")
    if private_effects:
        # The dispenser has to be in place BEFORE __init__ runs, since
        # __init__ clears whatever ``self.effects`` resolves to.
        aircraft = aircraft_class.__new__(aircraft_class)
        aircraft._effects = utils.Dispenser(HapticEffect)
        aircraft.__init__(aircraft_name)
    else:
        aircraft = aircraft_class(aircraft_name)
    aircraft.apply_settings(params)
    return aircraft


_config_mtime = 0
_future_config_update_time = time.time()
_pending_config_update = False
# time.time() of the last mtime stat(); None until the first check. The mtime()
# syscall previously ran on every telemetry frame (60-120 Hz). Config edits are
# human-scale, so re-statting at most once per _MTIME_CHECK_INTERVAL removes the
# per-frame filesystem I/O from the frame thread, at the cost of at most
# _MTIME_CHECK_INTERVAL of extra change-detection latency.
_last_mtime_check = None
_MTIME_CHECK_INTERVAL = 0.1

def config_has_changed(update=False) -> bool:
    # if update is true, update the current modified time
    global _config_mtime, _future_config_update_time, _pending_config_update, _last_mtime_check
    time_now = time.time()
    update_delay = 0.1  # Delay added here to avoid file access errors with multiple instances

    if _last_mtime_check is None or time_now - _last_mtime_check >= _MTIME_CHECK_INTERVAL:
        _last_mtime_check = time_now
        # Exact mtimes: two settings-form writes within one wall-clock second
        # (an erase right after another) must both register, and the form
        # only rebuilds off this detection while telemetry is live.
        tm = (os.path.getmtime(G.userconfig_path), os.path.getmtime(G.defaults_path))
        if not _config_mtime:
            # First real check: seed the baseline and report no change, to avoid
            # a spurious config load on the very first frame.
            _config_mtime = tm
        elif _config_mtime != tm:
            _future_config_update_time = time_now + update_delay
            _pending_config_update = True
            _config_mtime = tm
            logging.info(f'Config changed: Waiting {update_delay} seconds to read changes')

    if _pending_config_update and time_now >= _future_config_update_time:
        _pending_config_update = False
        logging.info(f'Config changed: {update_delay} second timer expired, reading changes')
        return True
    return False

def force_config_change() -> None:
    """Force the next config_has_changed() call to report a change, regardless
    of the file mtime. Used after a programmatic XML write (e.g. the DCS
    settings channel) where two writes in the same wall-clock second would
    otherwise produce an identical integer-second mtime and be missed."""
    global _pending_config_update, _future_config_update_time
    _pending_config_update = True
    _future_config_update_time = time.time()

class TelemManager(QObject, threading.Thread):
    telemetryReceived = pyqtSignal(object)
    eventReceived = pyqtSignal(tuple)

    aircraftUpdated = pyqtSignal()
    telemetryTimeout = pyqtSignal(bool)

    #: (source, stopped): stopped is the frame's STOP flag (MSFS paused or
    #: in its menus sends one such frame and nothing after).  Slots that
    #: only want the source may take one argument.
    first_frame_received = pyqtSignal(str, bool)
    sim_exited = pyqtSignal(str)   # emitted when a sim exit detected
    #: per-aircraft device swap, handled on the main thread (the device's
    #: read timer must live there); the payload is the devpath to acquire,
    #: or '' for the stored primary
    deviceSwapRequested = pyqtSignal(str)

    #: set by a finished vpconf push, consumed on the next frame; a class
    #: attribute so a manager built without __init__ still answers
    _reapply_overrides_pending = False

    #: set by request_effect_levels_reapply(), drained with the frame queue
    _levels_reapply_pending = False

    currentAircraft: Optional['AircraftBase'] = None
    currentAircraftName: Optional[str] = None
    currentDataSource: Optional[str] = None
    currentAircraftConfig: dict

    timed_out: bool = True
    last_frame_time: float
    numFrames: int = 0

    def __init__(self) -> None:
        QObject.__init__(self)
        threading.Thread.__init__(self, daemon=True)

        self._run = True
        self._cond = threading.Condition()
        self._data = None
        self._events = []
        # Guards "a frame is being processed" (the gate device teardown waits
        # on via frame_hold).  Deliberately separate from _cond: _cond is the
        # queue lock, held only to wait and drain; _processing_lock is held
        # across the actual (blocking, GIL-releasing) processing.  Keeping
        # them apart means the queue lock is never held while another thread
        # is blocked on it and we release/reacquire the GIL (log writes, HID
        # I/O, psutil scans) - that combination is what wedged the manager.
        self._processing_lock = threading.Lock()
        self._dropped_frames = 0
        self.last_frame_time = time.perf_counter()
        self.frame_times = []
        self.max_frame_time = 0
        self.timeout_sec = 0.2
        self._ipc_telem_data = {}
        #: X-Plane override name -> expression transform applied on receipt
        self._xplane_transforms: dict[str, TransformExpr] = {}
        #: X-Plane override names last subscribed with the plugin
        self._xplane_override_tags: set[str] = set()
        self._simconnect : Optional[SimConnectManager] = None
        self._gain_overrides_active = False
        self._reapply_overrides_pending = False
        self._levels_reapply_pending = False
        self.stop_state = False
        self.pause_state = False
        self._vpconf_deferred_frame = None   # single-slot buffer for a frame arriving during the startup vpconf push
        self._flushing_deferred = False      # True only while re-injecting the deferred frame (diagnostic logging)
        self._first_frame_from_sim = False
        self._sim_exit_signaled = False   # True after notify_sim_exited fires; prevents re-entrancy until reset_sim_connected() clears it
        self._process_check_deadline: Optional[float] = None  # perf_counter() timestamp of the next scheduled process check; None when inactive
        self._device_swap_attempt = None  # (aircraft, devpath) already requested - one attempt per aircraft
        self._last_aircraft_info = None   # the last frame's aircraft, for a config reload while the sim is paused
        self._shut_down = False           # set by on_shutdown(); frames after it are dropped


    def set_paused(self, pause_state: bool = False):
        self.pause_state = pause_state

    def frame_hold(self):
        """The lock excluding in-flight frame processing.

        Pausing only gates NEW frames; one already being processed (or
        buffered) keeps driving effects.  A device teardown pauses, then
        acquires this for the duration, so no frame ever writes to a
        half-switched device - the per-aircraft swap made that race a
        near-certainty, since the request originates mid-frame.

        This is the _processing_lock the run() loop holds across
        on_timeout/process_data/process_events - NOT the queue lock
        (_cond).  The queue lock must never be held across that work:
        a caller blocked on it (stop, the device switch) plus GIL
        hand-offs during the processing deadlocked the whole manager
        (the GIL hand-off hang), so the two concerns live on separate locks."""
        return self._processing_lock

    def reset_sim_connected(self):
        """Called by SimListenerManager.allStarted when all sim listeners have been
        (re)started.  Clears any leftover timeout / exit state from the previous
        sim session so the next telemetry frame is treated as a clean connection."""
        self._first_frame_from_sim = False
        self.timed_out = False
        self._sim_exit_signaled = False
        self._process_check_deadline = None

    @property
    def gain_overrides_active(self) -> bool:
        return self._gain_overrides_active

    @gain_overrides_active.setter
    def gain_overrides_active(self, active: bool) -> None:
        """Every write is forwarded to AppState, so the scope status
        indicators can never disagree with this flag."""
        self._gain_overrides_active = bool(active)
        app_state = getattr(G, 'app_state', None)
        if app_state is not None:
            app_state.set_own_gain_overrides_active(self._gain_overrides_active)

    def notify_sim_exited(self, src: str):
        """Called by any sim transport when it detects a clean exit.
        Stops active FFB effects, clears aircraft state, and emits sim_exited
        so that main.py connections can restart all listeners and reset the UI.
        Guarded against double-firing; resets automatically via reset_sim_connected()."""
        if self._sim_exit_signaled:
            logging.debug(f"notify_sim_exited({src}): already signaled, ignoring duplicate")
            return
        self._sim_exit_signaled = True
        self._process_check_deadline = None  # cancel any pending process check
        logging.info(f"Sim exit received from {src} - resetting sim listeners")
        if self.currentAircraft:
            try:
                self.currentAircraft.on_timeout()
            except Exception as e:
                # A crashing aircraft hook must not abort the rest of the
                # sim-exit cleanup (effect release, listener restart).
                logging.error(f"Aircraft on_timeout failed for {src}: {e}", exc_info=True)
            # Retire ahead of the sweep below, so a handler's own on_shutdown()
            # still sees its effects rather than ones already freed under it.
            self._retire_current_aircraft()
            # on_timeout() is *pause* semantics: with keep_forces_on_pause it
            # deliberately leaves the condition effects running so the stick
            # does not go limp mid-session.  A sim exit ends the session and the
            # handler has just been dropped, so without this those forces would
            # stay on the device with nothing left to manage them.  Frees each
            # effect individually - never a device reset, which would also wipe
            # effects the sim itself created.
            freed = HapticEffect.destroy_all()
            if freed:
                logging.info(f"Sim exit: freed {freed} effect(s) from the device")
        self.currentAircraftName = None
        self.currentDataSource = None
        self._last_aircraft_info = None
        self.sim_exited.emit(src)

    def _retire_current_aircraft(self):
        """Drop the current aircraft handler, giving it a chance to release resources.

        Every path that stops using a handler for good comes through here: sim exit, the
        load of a different aircraft, and application quit.  on_timeout() is not enough
        on its own - an aircraft change produces no timeout, so a handler that holds
        external state (an aircraft-side mode flag, say) would otherwise never be told
        it is finished.
        """
        # A handler's subscriptions end with it.  Cleared before the early return:
        # the next handler subscribes from its constructor, so nothing may be left
        # standing from whatever was loaded before.
        if self._simconnect is not None:
            self._simconnect.clear_runtime_simvars()
        if self.currentAircraft is None:
            return
        try:
            self.currentAircraft.on_shutdown()
        except Exception:
            logging.exception("Error shutting down aircraft handler")
        self.currentAircraft = None

    def on_shutdown(self):
        """Called on the application quit path, before the event loop stops.

        Frames keep arriving until the listeners stop.  With the handler retired the
        next one would read as a newly loaded aircraft and build a fresh handler,
        undoing the release the retired one just made, so they are dropped instead.
        """
        self._shut_down = True
        self._retire_current_aircraft()
        self.currentAircraftName = None

    def set_simconnect(self, sc : SimConnectManager):
        self._simconnect = sc

    @property
    def simconnect(self) -> Optional[SimConnectManager]:
        return self._simconnect

    def refresh_aircraft_profile(self) -> Optional[str]:
        """Re-resolve the loaded aircraft's class, pattern and active profile
        from the userconfig right now, on the caller's thread.

        The telemetry loop only re-resolves them when a frame notices the
        config file changed. After the new-aircraft wizard writes the type
        row and profile mapping, that frame may be a long way off (sim
        paused, sitting in a menu), and a setting changed before it arrives
        would be written against the stale ``None`` profile.

        Returns the resolved profile, or None when no aircraft is loaded.
        """
        name = self.currentAircraftName
        data_source = getattr(self, 'currentDataSource', None)
        if not name or not data_source:
            return None
        self.get_aircraft_config(name, data_source)
        return G.settings_mgr.active_profile

    def get_aircraft_config(self, aircraft_name, data_source) -> Tuple[dict, str]:
        """Resolve settings for a live aircraft and record it as the
        settings manager's current model.  ``data_source`` may carry a
        pre-known class after a dot (``"MSFS.Helicopter"``), as the
        SimConnect fallback passes it."""
        self.currentDataSource = data_source
        params = {}
        cls_name = "UNKNOWN"
        input_modeltype = ''
        try:
            if '.' in data_source:
                sim_temp, input_modeltype = data_source.split('.', 1)
                the_sim = sim_temp.replace('2020', '')
            else:
                the_sim = data_source

            params, cls_name, pattern, active_profile = resolve_aircraft_config(
                the_sim, aircraft_name, input_modeltype, G.device_type)

            G.settings_mgr.update_state_vars(
                current_sim=the_sim,
                current_aircraft_name=aircraft_name,
                current_class=cls_name,
                current_pattern=pattern,
                active_profile=active_profile)
            self._note_profile_change(the_sim, aircraft_name, pattern, active_profile)

            return params, cls_name

        except Exception as e:
            logging.exception(f"Error getting settings from Settings Manager:{e}")

    def _note_profile_change(self, sim, aircraft_name, pattern, active_profile):
        """The one collision the merge offer exists for: a type pattern of
        the user's and a shipped one both match this aircraft.  Left on the
        settings manager for the main window's prompt, and recomputed on
        every resolution, so an answered or merged pair drops off by
        itself.  The master records which pattern named the aircraft; a
        child instance resolves the same one and must not write it."""
        try:
            G.settings_mgr.profile_change = self._collision_offer(sim, aircraft_name) if pattern else None
            if pattern and G.master_instance:
                match_history.record_match(sim, aircraft_name, pattern)
        except Exception:
            logging.exception("Could not check the aircraft's profile against the patterns it matches")

    def recheck_profile_offer(self) -> None:
        """Recompute the collision offer for the loaded aircraft from what the
        settings manager holds, without re-resolving anything.  For a change
        to the record alone - a decline forgotten - which alters nothing about
        the aircraft.  Works even while a full re-resolve is pending and the
        loop's own aircraft name is cleared."""
        sm = G.settings_mgr
        sim, name, pattern = sm.current_sim, sm.current_aircraft_name, sm.current_pattern
        try:
            sm.profile_change = self._collision_offer(sim, name) if (sim and name and pattern) else None
        except Exception:
            logging.exception("Could not recheck the aircraft's profile against the patterns it matches")

    def _collision_offer(self, sim, aircraft_name):
        col = xmlutils.collision(sim, aircraft_name)
        if not col:
            return None
        # A decline was given against the built-in as it stood then; if the
        # shipped profile has changed since, the pair is open again.
        shipped = match_history.fingerprint(
            xmlutils.curated_rows_for_fingerprint(sim, col['curated']))
        if match_history.resolution(sim, col['user'], col['curated'], shipped):
            return None
        # A broader pattern of the user's may be the only thing naming some
        # other aircraft, so a merge from it copies and leaves it; one that
        # claims exactly what the built-in claims is dead weight after, and
        # moves.  When theirs wins, merging is a choice to give it up.
        keep = col['winner'] == 'curated' and not col['same_claim']
        return {'sim': sim, 'aircraft': aircraft_name, 'user': col['user'], 'curated': col['curated'],
                'winner': col['winner'], 'same_claim': col['same_claim'], 'keep': keep,
                'shipped': shipped}

    def keep_user_pattern(self, sim, aircraft_name) -> bool:
        """Record Keep mine for the aircraft's collision when the user's
        pattern is the one in effect.  The record is the one the offer
        dialog writes, so it lapses when the built-in changes.  Returns
        whether a record was made."""
        col = xmlutils.collision(sim, aircraft_name)
        if not col or not (col['winner'] == 'user' or col['user'] == col['curated']):
            return False
        shipped = match_history.fingerprint(
            xmlutils.curated_rows_for_fingerprint(sim, col['curated']))
        match_history.resolve(sim, col['user'], col['curated'], match_history.DECLINED, shipped)
        return True

    def quit(self):
        self._run = False
        self.join()

    def flush_deferred_startup_frame(self):
        """Deliver the last telemetry frame that arrived while the startup
        vpconf push had frame processing suspended (see submit_frame). Called
        by utils.init_vpconf_profile right after clearing the pending flag."""
        frame = self._vpconf_deferred_frame
        self._vpconf_deferred_frame = None
        if frame is None:
            return
        logging.info("Delivering telemetry frame deferred during the "
                     "startup vpconf push")
        # _flushing_deferred lets the drop/pause branches below distinguish a
        # re-injected startup frame (a real loss) from an ordinary dropped
        # frame, without logging on the per-frame hot path.
        self._flushing_deferred = True
        try:
            self.submit_frame(frame)
        finally:
            self._flushing_deferred = False

    def request_configurator_override_reapply(self) -> None:
        """Ask for this aircraft's gain overrides to be written again.

        A vpconf push writes every gain slider, so it lands on top of the
        overrides applied when the aircraft loaded: the push is asynchronous and
        the Configurator finishes ~100 ms after the overrides were written.
        Called by the push once the profile is actually on the device; the write
        itself waits for the telemetry thread, which is where overrides are
        normally applied.
        """
        if getattr(self, "currentAircraft", None) is None:
            # a startup or exit push with nothing loaded: no aircraft means no
            # overrides of its own, and one that loads later writes them itself
            return
        self._reapply_overrides_pending = True
        # wake the loop rather than wait out its timeout: a paused sim sends no
        # frames, and until this runs the device holds the profile's gains
        with self._cond:
            self._cond.notify()

    def request_effect_levels_reapply(self) -> None:
        """Ask the loop to re-send every live effect through the current
        effect levels (``HapticEffect.reapply_levels``).  Any thread.

        The flag is part of the loop's wait condition, so the loop wakes
        at once whether or not telemetry is flowing, and a request made
        while a pass is running gets a pass of its own.  Requests made
        before the loop gets to them share one replay.
        """
        with self._cond:
            self._levels_reapply_pending = True
            self._cond.notify()

    def _reapply_configurator_overrides(self) -> None:
        """Write this aircraft's gain overrides again after a vpconf push.

        Announced before the write, not after: the gains line that follows reads
        the device, and a read that fails says nothing at all.
        """
        if not self._reapply_overrides_pending or G.vpconf_init_pending:
            return
        self._reapply_overrides_pending = False
        params = getattr(self, "currentAircraftConfig", None)
        if not params:
            return
        logging.info("Re-applying the configurator gain overrides the vpconf push overwrote")
        self._handle_configurator_overrides(params,
                                            context="gain overrides re-applied after vpconf")

    def submit_frame(self, data_in: bytes):
        if G.vpconf_init_pending:
            # Startup vpconf push not complete yet (reset by
            # utils.init_vpconf_profile, which then flushes the frame stashed
            # here). DEFER the frame instead of discarding it: while MSFS sits
            # in the menus the SimConnect stop latch delivers exactly ONE
            # telemetry packet, and dropping it in this window left the master
            # instance with no aircraft until a camera-state change — a
            # milliseconds-wide race, master-only, maddeningly intermittent.
            if self._vpconf_deferred_frame is None:
                # log once per window (empty->full); overwrites stay silent
                logging.info("Deferring telemetry frame during startup vpconf push")
            self._vpconf_deferred_frame = data_in
            return
        if self.pause_state:
            # don't process frames while paused state True
            if self._flushing_deferred:
                logging.warning("Deferred startup frame swallowed by pause_state gate")
            return

        data : str
        if isinstance(data_in, bytes):
            data = data_in.decode("utf-8")
        else:
            data = str(data_in)

        with self._cond:
            if data.startswith("Ev="):
                self._events.append(data.lstrip("Ev="))
                self._cond.notify()
            else:
                if self._data is not None:
                    # The previous frame was not consumed yet: it is the
                    # one to drop.  The newest frame is the one worth
                    # processing, for latency and because it may be the
                    # last one before the sim pauses (MSFS marks that frame
                    # STOP), after which nothing follows to replace it.
                    self._dropped_frames += 1
                    if self._flushing_deferred:
                        logging.warning("Deferred startup frame replaced a pending "
                                        "frame on re-inject")
                    logging.debug(f"Dropped frame (total {self._dropped_frames})")
                self._data = data
                self._cond.notify()  # notify waiting thread of new data

    def process_events(self, events=None):
        """Dispatch buffered Ev= events to the current aircraft.

        ``events`` is the already-drained list handed over by the run()
        loop (processed outside the queue lock).  When omitted, drains
        self._events in place - the historical self-draining behaviour
        for direct callers."""
        if events is None:
            events = self._events
            self._events = []
        while events:
            ev = events.pop(0)
            ev = ev.split(";")

            if self.currentAircraft:
                self.currentAircraft.on_event(*ev)
            self.eventReceived.emit(tuple(ev))
            continue

    def get_changed_params(self, params):
        diff_dict = {}

        # Check for new keys or keys with different values
        for key, new_value in params.items():
            if key not in self.currentAircraftConfig or self.currentAircraftConfig[key] != new_value:
                diff_dict[key] = new_value
        logging.debug(f"get_changed_settings: {diff_dict.items()}")
        self.currentAircraftConfig.update(diff_dict)
        return diff_dict

    def process_data(self, data):
        """Main telemetry data processing pipeline."""
        if self._shut_down:
            return
        parsed_data = self._parse_telemetry_data(data)
        aircraft_info = self._extract_aircraft_info(parsed_data)

        self._handle_aircraft_changes(aircraft_info, parsed_data)
        self._handle_config_changes(aircraft_info)
        self._apply_xplane_transforms(parsed_data)
        self._process_current_aircraft_telemetry(parsed_data)
        self._handle_ipc_and_plotting(parsed_data)
        self._emit_telemetry(parsed_data)
        if not self._first_frame_from_sim:
            self._first_frame_from_sim = True
            self.first_frame_received.emit(parsed_data.get('src', None),
                                           bool(parsed_data.get('STOP', 0)))

    def _parse_telemetry_data(self, data) -> BaseTelemetryData:
        """Parse raw telemetry data and calculate frame timing metrics."""
        data = data.split(";")
        telem_data = BaseTelemetryData({"FFBType": G.device_type})

        # Calculate frame timing
        self._update_frame_timing(telem_data)

        # Parse telemetry parameters
        for param in data:
            try:
                if len(param):
                    section, conf = param.split("=", 1)  # the first = ends the key
                    values = conf.split("~")
                    telem_data[section] = [utils.to_number(v) for v in values] if len(values) > 1 else utils.to_number(conf)
            except Exception:
                logging.exception("Error Parsing Parameter: %s", repr(param))

        # Merge IPC telemetry data
        self._merge_ipc_telemetry(telem_data)

        return telem_data

    def _update_frame_timing(self, telem_data: BaseTelemetryData):
        """Update frame timing metrics and add to telemetry data."""
        current_frame_time = int((time.perf_counter() - self.last_frame_time) * 1000)
        self.frame_times.append(current_frame_time)

        if len(self.frame_times) > 500:
            self.frame_times.pop(0)

        # Check for frame time threshold violations
        if current_frame_time > self.max_frame_time and len(self.frame_times) > 40:
            threshold = 100
            if current_frame_time > threshold:
                logging.debug(f'*!*!*!* - Frametime threshold of {threshold}ms exceeded: time = {current_frame_time}ms')
            self.max_frame_time = current_frame_time

        telem_data["frameTimes"] = [current_frame_time, max(self.frame_times)]
        telem_data["maxFrameTime"] = f"{round(self.max_frame_time, 3)}"
        telem_data["avgFrameTime"] = f"{round(sum(self.frame_times) / len(self.frame_times), 3):.3f}"

        self.last_frame_time = time.perf_counter()

    def _merge_ipc_telemetry(self, telem_data: BaseTelemetryData):
        """Merge telemetry data from child instances via IPC."""
        if G.master_instance and G.launched_instances:
            self._ipc_telem_data = G.ipc_instance._ipc_telem
            if self._ipc_telem_data:
                telem_data.update(self._ipc_telem_data)
                self._ipc_telem_data.clear()

    def _extract_aircraft_info(self, telem_data: BaseTelemetryData) -> AircraftInfo:
        """Extract aircraft information and determine the appropriate module."""
        aircraft_name = telem_data.get("N")
        data_source = telem_data.get("src", None)

        # module is None when data_source is missing or unrecognised (e.g.
        # a malformed packet); the SimConnect category and engine type only
        # exist for MSFS, where they drive the class fallback.
        module = aircraft_module_for_source(data_source)
        sc_aircraft_type = None
        sc_engine_type = None
        if data_source == "MSFS":
            sc_aircraft_type = telem_data.get("SimconnectCategory", None)
            sc_engine_type = telem_data.get("EngineType", 4)

        return AircraftInfo(
            name=aircraft_name,
            data_source=data_source,
            module=module,
            sc_aircraft_type=sc_aircraft_type,
            sc_engine_type=sc_engine_type,
        )

    def _handle_aircraft_changes(self, aircraft_info: AircraftInfo, telem_data: BaseTelemetryData):
        """Handle aircraft changes and initialization."""
        aircraft_name = aircraft_info.name

        if aircraft_name and aircraft_name != self.currentAircraftName:
            if self.currentAircraft is None or aircraft_name != self.currentAircraftName:
                self._initialize_new_aircraft(aircraft_info, telem_data)
            self.currentAircraftName = aircraft_name
        self._last_aircraft_info = aircraft_info

    def _initialize_new_aircraft(self, aircraft_info: AircraftInfo, telem_data: BaseTelemetryData):
        """Initialize a new aircraft when it changes."""
        aircraft_name = aircraft_info.name
        data_source = aircraft_info.data_source

        logging.info(f"New aircraft loaded {aircraft_name}: resetting current aircraft config")

        # An aircraft change produces no timeout, so the outgoing handler is retired
        # explicitly here.  Without this a handler that sets state on the sim side has
        # no point at which to clear it, and that state leaks into the next aircraft.
        self._retire_current_aircraft()
        self.currentAircraftConfig = {}

        params, cls_name = self.get_aircraft_config(aircraft_name, data_source)
        Aircraft_Class = self._resolve_aircraft_class(aircraft_info, cls_name, params)

        self._handle_device_selection(aircraft_name, params)
        self._handle_base_mode(params)
        vpconf_pushed = self._handle_vpconf_setup(params)
        self._handle_command_runner(params)
        self._handle_configurator_overrides(params, vpconf_pushed=vpconf_pushed)

        logging.info(f"Creating handler for [blue]{aircraft_name}[/blue]: [dim]{Aircraft_Class.__module__}.{Aircraft_Class.__name__}[/dim]")

        # Create and configure new aircraft instance
        self.currentAircraft : AircraftBase = Aircraft_Class(aircraft_name)
        self.currentAircraft.apply_settings(params)
        self.currentAircraftConfig = params
        # the class actually built, not the one the settings resolved: an
        # aircraft with no profile gets its class from SimConnect, and the
        # resolved name is empty
        self._stamp_trim_cal_availability(data_source, Aircraft_Class.__name__)

        self._setup_simconnect_overrides(aircraft_name, data_source)
        self._setup_xpplugin_overrides(aircraft_name, data_source)
        # self._update_settings_ui()
        self.aircraftUpdated.emit()

    def _handle_device_selection(self, aircraft_name, params):
        """Acquire the device this aircraft asks for (per-aircraft swap).

        The ``joystick_device`` aircraft setting stores the devpath of one
        of the joystick role's configured devices; absent or empty means
        the user's primary.  The swap is EPHEMERAL - the stored settings
        are never touched, so a restart, or the next aircraft without a
        preference, comes back up on the primary.  Only the joystick
        instance acts: the setting addresses the one role that can hold
        alternate devices.

        The switch itself runs on the main thread (the device's read
        timer must live there), so this emits and finishes the current
        pass on the old device; the switch forces an aircraft reload
        whose second pass finds the right device already in place.  One
        request per aircraft: a swap that fails (device unplugged) falls
        back to the primary on the main-thread side and is not retried
        until another aircraft loads.
        """
        if G.device_type != 'joystick':
            return
        primary = str(G.system_settings.get('devpath_joystick', '') or '')
        value = str(params.get('joystick_device', '') or '')
        wanted = primary if value in ('', 'primary') else value
        if wanted != primary:
            configured = {primary} | {
                str(G.system_settings.get(f'devpath_joystick_{slot}', '') or '')
                for slot in (2, 3)}
            if wanted not in configured:
                logging.warning(
                    f"'{aircraft_name}' asks for a device that is no "
                    f"longer configured ({wanted}) - staying on the "
                    "primary device")
                wanted = primary
        current = str(getattr(G, 'device_devpath', '') or '')
        if wanted == current and getattr(G, 'device_connection_status', False):
            return
        request = (aircraft_name, wanted)
        if self._device_swap_attempt == request:
            return
        self._device_swap_attempt = request
        which = 'primary device' if wanted == primary else wanted
        logging.info(f"'{aircraft_name}' asks for {which} - requesting a "
                     "device swap")
        self.deviceSwapRequested.emit('' if wanted == primary else wanted)

    def _stamp_trim_cal_availability(self, data_source, cls_name):
        """Evaluate ONCE per aircraft load whether elevator trim-curve
        calibration applies to this aircraft, and stamp the instance so UI
        consumers (the main-window discovery prompt) read a plain attribute.

        The rule itself lives in :func:`trim_cal_applies`, which the
        Utilities menu action consults too, so the prompt and the dialog
        can never disagree about which aircraft can be calibrated.
        """
        ac = self.currentAircraft
        if ac is None:
            return
        ds = str(data_source or "")
        sim = "MSFS" if "MSFS" in ds else ("XPLANE" if "XPLANE" in ds else None)
        ac._trim_cal_available = bool(
            sim and hasattr(ac, "get_trim_calibrator")
            and trim_cal_applies(sim, cls_name))

    def _resolve_aircraft_class(self, aircraft_info: AircraftInfo, cls_name, params):
        """Resolve the appropriate aircraft class to use."""
        Aircraft_Class = getattr(aircraft_info.module, cls_name, None)
        if Aircraft_Class:
            logging.debug(f"CLASS={Aircraft_Class.__name__}")

        if not Aircraft_Class or Aircraft_Class.__name__ == "Aircraft":
            Aircraft_Class = self.resolve_aircraft_class_from_sc(aircraft_info, params)

        return Aircraft_Class

    @staticmethod
    def _device_has_gains() -> bool:
        """VPConf profiles and Configurator gain overrides only apply to
        devices with Configurator gain sliders (VPforce hardware)."""
        caps = getattr(HapticEffect.device, 'caps', None)
        return caps is None or caps.has_gains

    def _handle_vpconf_setup(self, params) -> bool:
        """Handle VPConf profile setup for the aircraft.

        Returns whether a profile was pushed.  A push writes every gain slider,
        so the caller knows the outgoing aircraft's gain overrides are gone
        without undoing them itself.
        """
        # Nothing to do (and no dereference) without a live device.  A
        # push arriving while the device is dead is dropped here, but
        # the firmware holds profiles in RAM only, so the recovery
        # replay (main._replay_device_setup) re-pushes the current
        # context's profile when the device comes back.
        if not HapticEffect.device_alive():
            return False
        if not self._device_has_gains():
            if "vpconf" in params:
                logging.info("vpconf profile configured but this device has no Configurator gains; skipping")
            return False
        if "vpconf" in params:
            if G.current_vpconf_profile != params.get('vpconf', None) or G.force_reload_aircraft_trigger:
                # the push is async; it latches G.vpconf_configurator_gains itself
                # once the Configurator has actually applied the profile
                upload_vpconf_profile(params['vpconf'], HapticEffect.device.serial)
                G.force_reload_aircraft_trigger = False
                return True
            return False
        return self._handle_global_vpconf_default()

    def _handle_global_vpconf_default(self) -> bool:
        """Handle global VPConf default profile setup.  Returns whether it pushed."""
        # Same drop rule as _handle_vpconf_setup: a push while the device
        # is dead is dropped here; the recovery replay re-pushes the
        # global default on the device's return, since the firmware
        # profile is RAM-only and died with the power cycle.
        if not HapticEffect.device_alive():
            return False
        load_global = G.system_settings.get("enableVPConfGlobalDefault", False)
        global_path = G.system_settings.get("pathVPConfStartup", "")
        if load_global and global_path != G.current_vpconf_profile:
            logging.info("Aircraft changed, current loaded vpconf no longer applicable, reloading configured global default profile")
            upload_vpconf_profile(global_path, HapticEffect.device.serial)
            return True
        return False

    @staticmethod
    def _handle_base_mode(params, editor=False):
        """Put a MOZA base with Force Sensing in the mode the aircraft's spring
        mode asks for: Force Sensing for 'MOZA Force Sensing', with the base
        settings the aircraft overrides, DirectInput for any other.
        ``editor`` asks for the aircraft in the offline settings editor
        rather than the loaded one."""
        if 'spring_mode' not in params:
            return
        selected = force_sensing_selected(params)
        controller = MozaBaseModeController.instance()
        request = controller.request_editor_mode if editor else controller.request_mode
        request(FORCE_SENSING if selected else DINPUT, force_sensing_base_settings(params))
        if selected and not controller.offered():
            logging.warning("Spring mode is 'MOZA Force Sensing', but the device in use is not a "
                            "MOZA base with Force Sensing: TelemFFB renders no spring for it")

    def _handle_command_runner(self, params):
        """Handle command runner execution for the aircraft."""
        if params.get('command_runner_enabled', False):
            command = params.get('command_runner_command', '')
            if command and 'Enter full path' not in command:
                try:
                    subprocess.Popen(command, shell=True)
                except Exception as e:
                    logging.error(f"Error running Command Executor for model: {e}")

    def _handle_configurator_overrides(self, params, context="gain overrides",
                                      vpconf_pushed=False):
        """Write this aircraft's gain overrides, or undo the last one's.

        The device is only written when the aircraft has overrides of its own,
        or when the aircraft before it had some and nothing else is about to
        set every slider anyway.  ``vpconf_pushed`` says a profile push is on
        its way for this aircraft: it writes all seven sliders, so the previous
        aircraft's overrides need no undoing and a revert here would be a write
        the profile immediately overwrites.

        ``context`` names the write in the gains log; the re-apply after a push
        must not repeat the first pass's wording, which the log deduplicates.
        """
        if not self._device_has_gains():
            if params.get('configurator_override_enabled', False):
                logging.info("configurator overrides enabled but this device has no Configurator gains; skipping")
            return

        overrides_on = params.get('configurator_override_enabled', False)
        state = params.get('configurator_gains', 'none') if overrides_on else 'none'
        if state != "none":
            state = json.loads(state)
            G.gain_override_dialog.set_gains_from_state(state)
            G.current_configurator_gains = state
            self.gain_overrides_active = any(sub.get('enabled', False) for sub in state.values())
            log_device_gains(context)
            return

        if not self.gain_overrides_active:
            return                      # nothing of ours is on the device
        self.gain_overrides_active = False
        if vpconf_pushed:
            return                      # the profile sets every slider itself
        G.gain_override_dialog.set_gains_from_object(G.vpconf_configurator_gains)
        log_device_gains(f"{context} reverted")

    def _current_class_name(self) -> Optional[str]:
        """The class the loaded aircraft actually resolved to - what its
        class-scoped overrides are keyed on.  The stored ``type`` string is
        not enough: an unmapped MSFS aircraft lands on a generic class by
        engine type, and that class's rows must apply too."""
        aircraft = getattr(self, 'currentAircraft', None)
        return type(aircraft).__name__ if aircraft is not None else None

    def _setup_simconnect_overrides(self, aircraft_name, data_source):
        """Setup SimConnect variable overrides for MSFS aircraft."""
        if data_source == "MSFS" and aircraft_name:
            overrides = xmlutils.read_sc_overrides(aircraft_name, sim=data_source,
                                                   cls=self._current_class_name())
            # Replaced as a set, so a row the user deleted is unsubscribed too.
            self._simconnect.clear_runtime_simvars(RUNTIME_SOURCE_OVERRIDE)
            for sv in overrides:
                self._simconnect.add_simvar(name=sv['name'], var=sv['var'], sc_unit=sv['sc_unit'], scale=sv['scale'],
                                            source=RUNTIME_SOURCE_OVERRIDE)
            self._simconnect._resubscribe()

    def _setup_xpplugin_overrides(self, aircraft_name, data_source):
        """Setup Dataref variable overrides for XPLANE aircraft.  A numeric
        scale is applied by the plugin; an expression is applied here when
        the value arrives (``_apply_xplane_transforms``).

        An override whose name is a built-in telemetry item replaces that
        item (plugin 18102026 and later).  A row dropped since the last call
        (a config edit, a class change) is unsubscribed here; at an aircraft
        change the plugin has already dropped every subscription itself."""
        self._xplane_transforms = {}
        if data_source != "XPLANE" or aircraft_name == '':
            self._xplane_override_tags = set()
            return
        d1 = xmlutils.read_sc_overrides(aircraft_name, sim=data_source,
                                        cls=self._current_class_name())
        tags = {sv['name'] for sv in d1}
        for tag in self._xplane_override_tags - tags:
            self.unsubscribe_xplane_dataref(tag)
        self._xplane_override_tags = tags
        for sv in d1:
            scale, transform = self._xplane_scale(sv['scale'], sv['name'])
            # the plugin rounds after its own conversion; a value
            # transformed here arrives with more decimals to work from
            precision = 3
            if transform is not None:
                self._xplane_transforms[sv['name']] = transform
                precision = 6
            self._send_to_xpplugin(f"SUBSCRIBE:dataref={sv['var']},type={sv['sc_unit']},tag={sv['name']},"
                                   f"precision={precision},conversion={scale}")

    def subscribe_xplane_dataref(self, tag: str, dataref: str, dtype: str = "float", precision: int = 6) -> None:
        """Have the X-Plane plugin report ``dataref`` under ``tag`` in every frame.

        A subscription under a tag the plugin already reports replaces it.

        :param tag: the telemetry name the value arrives under
        :param dataref: the dataref path
        :param dtype: the dataref's type as the plugin names it
        :param precision: decimals the plugin rounds the value to
        """
        self._send_to_xpplugin(f"SUBSCRIBE:dataref={dataref},type={dtype},tag={tag},"
                               f"precision={precision},conversion=1.0")

    def unsubscribe_xplane_dataref(self, tag: str) -> None:
        """Have the X-Plane plugin stop reporting ``tag``."""
        self._send_to_xpplugin(f"UNSUBSCRIBE:tag={tag}")

    def _send_to_xpplugin(self, line: str) -> None:
        if not getattr(self, "_socket", None):
            self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, 0)
        try:
            self._socket.sendto(bytes(line, "utf-8"), ("127.0.0.1", 34391))
        except OSError:
            logging.warning(f"X-Plane plugin: sending {line!r} failed", exc_info=True)

    @staticmethod
    def _xplane_scale(scale, name):
        """The plugin's conversion factor and the transform applied on
        receipt, for one override's stored scale: a plain number goes to the
        plugin; an expression goes out as 1.0 and is applied here; no
        transform is 1.0.  The plugin parses the field with no fallback."""
        try:
            transform = TransformExpr.from_setting(scale)
        except (TypeError, ValueError):
            logging.warning(f"X-Plane override {name!r}: transform {scale!r} is not a number "
                            "or a valid expression; sending 1.0")
            return 1.0, None
        if transform is None:
            return 1.0, None
        try:
            return float(scale), None
        except (TypeError, ValueError):
            return 1.0, transform

    def _apply_xplane_transforms(self, telem_data: BaseTelemetryData):
        """Apply the X-Plane overrides' expression transforms to the tagged
        values of a frame."""
        if not self._xplane_transforms or telem_data.get("src") != "XPLANE":
            return
        for name, transform in list(self._xplane_transforms.items()):
            value = telem_data.get(name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            try:
                telem_data[name] = transform.apply(value)
            except Exception:
                logging.exception(f"X-Plane override {name!r}: transform failed and is no longer applied")
                del self._xplane_transforms[name]

    # def _update_settings_ui(self):
    #     """Update settings UI if visible."""
    #     if G.settings_mgr.isVisible():
    #         G.settings_mgr.b_getcurrentmodel.click()

    def _handle_config_changes(self, aircraft_info: AircraftInfo):
        """Handle configuration changes for existing aircraft."""
        if self.currentAircraft and config_has_changed():
            xmlutils.update_roots()  # ride the same logic and Update the xml tree in xmlutils when the config changes
            logging.info("Configuration has changed, reloading")
            aircraft_name = aircraft_info.name
            data_source = aircraft_info.data_source

            params, cls_name = self.get_aircraft_config(aircraft_name, data_source)
            updated_params = self.get_changed_params(params)
            self.currentAircraft.apply_settings(updated_params)

            # the user picked a different device for the LOADED aircraft:
            # the swap must not wait for the next aircraft change
            if 'joystick_device' in updated_params:
                self._handle_device_selection(aircraft_name, params)
            if base_mode_settings_changed(updated_params):
                self._handle_base_mode(params)

            vpconf_pushed = self._handle_vpconf_setup(params)
            self._handle_command_runner(params)
            self._handle_configurator_overrides_update(params, vpconf_pushed=vpconf_pushed)

            if "type" in updated_params:
                self._recreate_aircraft_with_new_type(aircraft_info, params, cls_name)

            self._setup_simconnect_overrides(aircraft_name, data_source)
            self._setup_xpplugin_overrides(aircraft_name, data_source)
            self.aircraftUpdated.emit()

    def _handle_configurator_overrides_update(self, params, vpconf_pushed=False):
        """The same rules as the aircraft-load path, for a settings change on
        the loaded aircraft: write this aircraft's overrides, or undo the ones
        it no longer has - unless a profile push is about to set every slider."""
        self._handle_configurator_overrides(params, context="gain overrides updated",
                                            vpconf_pushed=vpconf_pushed)

    def _recreate_aircraft_with_new_type(self, aircraft_info: AircraftInfo, params, cls_name):
        """Recreate aircraft instance when type changes."""
        # The class changed under a live aircraft, so the outgoing handler is finished
        # even though the aircraft itself has not changed and no timeout fired.  This is
        # the path a user takes to opt *out* of a class, so it is exactly when a handler
        # holding sim-side state has to clear it - otherwise that state is inherited by
        # a class that knows nothing about it.  No-ops when currentAircraft is None.
        self._retire_current_aircraft()
        Aircraft_Class = getattr(aircraft_info.module, cls_name, None)
        self.currentAircraft = Aircraft_Class(aircraft_info.name)
        self.currentAircraft.apply_settings(params)
        self.currentAircraftConfig = params
        self._stamp_trim_cal_availability(aircraft_info.data_source, cls_name)

    def _process_current_aircraft_telemetry(self, telem_data: BaseTelemetryData):
        """Process telemetry for the current aircraft."""
        if self.currentAircraft:
            # A just-(re)opened device has no input snapshot until its
            # first report arrives, and the aircraft mixins read input
            # every frame assuming it is always there - hold frames for
            # the moment that takes (a device switch mid-session is when
            # this window actually gets hit).
            device = HapticEffect.device
            if device is not None:
                try:
                    if device.get_input() is None:
                        logging.debug(
                            "Telemetry frame skipped: no input report "
                            "from the device yet")
                        return
                except Exception:
                    pass
            try:
                _tm = time.perf_counter()
                self.currentAircraft._last_telem_data = self.currentAircraft._telem_data.copy()
                self.currentAircraft._telem_data = telem_data
                self.currentAircraft.on_telemetry(telem_data)
                telem_data["perf"] = f"{(time.perf_counter() - _tm) * 1000:.3f}ms"
            except Exception:
                logging.exception(".on_telemetry Exception")

    def _handle_ipc_and_plotting(self, telem_data: BaseTelemetryData):
        """Handle IPC telemetry sending and plotting."""
        # Send locally generated telemetry to master
        if G.child_instance and self.currentAircraft:
            ipc_telem = self.currentAircraft._ipc_telem
            if ipc_telem:
                G.ipc_instance.send_ipc_telem(ipc_telem)
                self.currentAircraft._ipc_telem.clear()

        # The plot process, when the Monitor page has started one
        if G.plot_process is not None:
            G.plot_process.send_frame(telem_data)

        # Handle plotting
        if G.args.plot:
            for item in G.args.plot:
                if item in telem_data:
                    if G.child_instance or G.launched_instances:
                        utils.teleplot.sendTelemetry(item, telem_data[item], instance=G.device_type)
                    else:
                        utils.teleplot.sendTelemetry(item, telem_data[item])

    def _emit_telemetry(self, telem_data: BaseTelemetryData):
        """Emit telemetry signal safely."""
        try:
            self.telemetryReceived.emit(telem_data)
        except:
            pass  # Qt object may be destroyed on exit

    def resolve_aircraft_class_from_sc(self, aircraft_info: AircraftInfo, params):
        """Resolve the aircraft class based on SimConnect data."""
        aircraftClass = None
        aircraft_name = aircraft_info.name
        data_source = aircraft_info.data_source
        module = aircraft_info.module
        sc_aircraft_type = aircraft_info.sc_aircraft_type
        sc_engine_type = aircraft_info.sc_engine_type

        if data_source == "MSFS":
            if sc_aircraft_type == "Helicopter":
                logging.warning("Aircraft definition not found, using SimConnect Data (Helicopter Type)")
                type_cfg, cls_name = self.get_aircraft_config(aircraft_name, "MSFS.Helicopter")
                params.update(type_cfg)
                aircraftClass = module.Helicopter
            elif sc_aircraft_type == "Jet":
                logging.warning("Aircraft definition not found, using SimConnect Data (Jet Type)")
                type_cfg, cls_name = self.get_aircraft_config(aircraft_name, "MSFS.JetAircraft")
                params.update(type_cfg)
                aircraftClass = module.JetAircraft
            elif sc_aircraft_type == "Airplane":
                if sc_engine_type == 0:     # Piston
                    logging.warning("Aircraft definition not found, using SimConnect Data (Propeller Type)")
                    type_cfg, cls_name = self.get_aircraft_config(aircraft_name, "MSFS.PropellerAircraft")
                    params.update(type_cfg)
                    aircraftClass = module.PropellerAircraft
                elif sc_engine_type == 1:     # Jet
                    logging.warning("Aircraft definition not found, using SimConnect Data (Jet Type)")
                    type_cfg, cls_name = self.get_aircraft_config(aircraft_name, "MSFS.JetAircraft")
                    params.update(type_cfg)
                    aircraftClass = module.JetAircraft
                elif sc_engine_type == 2:   # None
                    logging.warning("Aircraft definition not found, using SimConnect Data (Glider Type)")
                    type_cfg, cls_name = self.get_aircraft_config(aircraft_name, "MSFS.GliderAircraft")
                    params.update(type_cfg)
                    aircraftClass = module.GliderAircraft
                elif sc_engine_type == 3:   # Heli
                    logging.warning("Aircraft definition not found, using SimConnect Data (Helo Type)")
                    type_cfg, cls_name = self.get_aircraft_config(aircraft_name, "MSFS.Helicopter")
                    params.update(type_cfg)
                    aircraftClass = module.Helicopter
                elif sc_engine_type == 5:   # Turboprop
                    logging.warning("Aircraft definition not found, using SimConnect Data (Turboprop Type)")
                    type_cfg, cls_name = self.get_aircraft_config(aircraft_name, "MSFS.TurbopropAircraft")
                    params.update(type_cfg)
                    aircraftClass = module.TurbopropAircraft
                elif sc_engine_type == 6:   # Electric - just use PropellerAircraft type for this
                    logging.warning("Aircraft definition not found, using SimConnect Data (Propeller Type)")
                    type_cfg, cls_name = self.get_aircraft_config(aircraft_name, "MSFS.PropellerAircraft")
                    params.update(type_cfg)
                    aircraftClass = module.PropellerAircraft
            else:
                logging.warning(f"Aircraft definition not found, using default class for {aircraft_name}")
                aircraftClass = module.Aircraft
        else:
            logging.warning(f"Aircraft definition not found, using default class for {aircraft_name}")
            aircraftClass = module.Aircraft

        return aircraftClass

    def getTelemValue(self, key):
        if self.currentAircraft:
            return self.currentAircraft._telem_data.get(key, None)

    def force_config_change(self) -> None:
        """Force a config re-read on the next frame (see module-level
        force_config_change). Called after a programmatic XML write so the
        change is picked up even if the file mtime didn't advance a whole
        second."""
        force_config_change()

    def on_timeout(self):
        """Called by the run() loop each time the telemetry condition variable times out
        without receiving new data.  Fires once per timeout event (guarded by timed_out)
        to stop active FFB effects and signal the UI.  The run() loop then arms the
        process-check deadline so _check_sim_process() is called periodically until
        telemetry resumes or the sim process disappears."""
        if self.currentAircraft and not self.timed_out:
            src = self._loaded_sim() or 'unknown'
            logging.info(
                f"Telemetry timeout from {src} — no data received for {self.timeout_sec * 1000:.0f}ms. "
                f"Process status will be checked every {self._PROCESS_CHECK_INTERVAL:.0f}s."
            )
            try:
                self.currentAircraft.on_timeout()
            except Exception as e:
                # A crashing aircraft hook must not block the timed_out
                # transition, or it would re-fire (and re-log with a stack
                # trace) on every timeout cycle.  One error per episode.
                logging.error(f"Aircraft on_timeout failed for {src}: {e}", exc_info=True)
            self.telemetryTimeout.emit(True)
            self.timed_out = True
            G.settings_mgr.timed_out = True

    # Mapping from the telemetry 'src' tag to the list of known OS process names for
    # that sim.  Multiple names per entry cover platform variants (Windows .exe vs.
    # native Linux binary) and multiple sim versions (e.g. MSFS 2020 / 2024).
    # Matching in _check_sim_process() is case-insensitive via psutil.process_iter().
    _SIM_PROCESS_NAMES: dict = {
        'DCS':    ['DCS.exe', 'DCS'],
        # IL2 keeps watching Korea's executable too: a Korea install whose
        # startup.cfg still names the shared port arrives as IL2, and must
        # not be declared exited while IL2Series.exe is running
        'IL2':    ['IL-2.exe', 'IL-2', 'IL2Series.exe'],
        'IL2K':   ['IL2Series.exe'],
        'MSFS':   ['FlightSimulator.exe', 'FlightSimulator2024.exe'],
        'BMS':    ['Falcon BMS.exe', 'falcon'],
        'XPLANE': ['X-Plane.exe', 'X-Plane-x86_64', 'X-Plane'],
    }
    _PROCESS_CHECK_INTERVAL = 5.0   # seconds between successive process checks while telemetry is timed out
    _PROCESS_CHECK_DELAY    = 5.0   # grace period (seconds) after the first timeout before the first check fires

    def _loaded_sim(self) -> Optional[str]:
        """The sim the current aircraft came from.  An aircraft loaded while
        the sim sat paused has processed no frame yet, so its source falls
        back to the one it was resolved from."""
        if not self.currentAircraft:
            return None
        src = self.currentAircraft._telem_data.get('src')
        if not src and self.currentDataSource:
            src = self.currentDataSource.split('.', 1)[0].replace('2020', '')
        return src or None

    @staticmethod
    def sim_process_running(src: str) -> Optional[bool]:
        """Whether the process of the sim with this 'src' tag is running.

        :returns: ``None`` when it cannot be told: the sim is not in
            _SIM_PROCESS_NAMES, or the process list could not be read.
        """
        process_names = TelemManager._SIM_PROCESS_NAMES.get(src)
        if not process_names:
            return None
        names_lower = {n.lower() for n in process_names}
        try:
            return any((p.info['name'] or '').lower() in names_lower
                       for p in psutil.process_iter(['name']))
        except Exception as e:
            logging.error(f"Process check for {src} failed ({e})")
            return None

    def _check_sim_process(self) -> None:
        """Universal sim-exit detector, called periodically by the run() loop while
        telemetry is timed out.

        Rationale: not all sims send an explicit exit signal over their telemetry
        transport (IL2 being the primary example).  By watching the OS process list
        after a timeout we can detect a sim exit for any supported sim without
        requiring per-sim exit handling in each transport.

        Behaviour:
        - Looks up the active sim's process with sim_process_running().
        - If the sim process is still running, logs and returns — no action taken.
        - If the sim process is gone, calls notify_sim_exited() which stops FFB
          effects, clears aircraft state, and triggers a full listener restart.
        - If it cannot tell (sim not in the table, process list unreadable) the
          sim is assumed to still be running, so it never fires a false exit.
        """
        if self._sim_exit_signaled:
            return
        src = self._loaded_sim()
        if not src:
            return
        running = self.sim_process_running(src)
        if running is None:
            return   # unknown sim or unreadable process list: never fire a false exit
        if running:
            logging.debug(f"Process check: {src} is still running")
        else:
            logging.info(f"Process check: {src} process not found ({self._SIM_PROCESS_NAMES[src]})— treating as sim exit")
            self.notify_sim_exited(src)

    def _safe_call(self, what: str, fn) -> None:
        """Run a per-frame/per-event hook without letting exceptions kill this thread.

        The TelemManager thread is the only consumer of telemetry for every
        aircraft; a single unhandled exception (e.g. from a device that was
        never opened or was hot-unplugged) used to terminate the thread and
        freeze FFB permanently.  Exceptions here are logged with a stack
        trace and the loop continues - the same isolation the per-aircraft
        on_telemetry path already has.
        """
        try:
            fn()
        except Exception as e:
            logging.error(f"TelemManager {what} failed: {e}", exc_info=True)

    def run(self):
        """Main telemetry processing loop.

        Waits on a condition variable for incoming telemetry data or events.
        If the wait times out (no data received within telemTimeout ms) it:
          1. Calls on_timeout() once to stop FFB effects and signal the UI.
          2. Arms a delayed deadline (_PROCESS_CHECK_DELAY seconds after the first
             timeout) so brief pauses don't trigger a false exit detection.
          3. Fires _check_sim_process() on each subsequent interval
             (_PROCESS_CHECK_INTERVAL seconds) until data resumes or the sim
             process disappears, at which point notify_sim_exited() is called.

        When data arrives after a timeout the timeout state is cleared and the
        process-check deadline is cancelled — telemetry has resumed normally.

        Lock discipline: _cond (the queue lock) is held only to wait for work
        and to atomically drain _data/_events.  The processing itself runs
        under _processing_lock (the frame_hold gate), never while _cond is
        held.  The processing releases and reacquires the GIL (log stream
        writes, HID I/O, psutil scans); holding a lock that other threads
        (stop, the device switch) are blocked on across those hand-offs
        deadlocked the manager, so the two concerns use separate locks.
        """
        self.timeout_sec = int(G.system_settings.get('telemTimeout', 200))/1000.0
        logging.info(f"Telemetry timeout: {self.timeout_sec}")
        self._run = True
        while self._run:
            with self._cond:
                if not self._events and not self._data and not self._levels_reapply_pending:
                    # Nothing pending: sleep until work arrives or the
                    # telemetry timeout elapses.  wait() releases _cond, so
                    # producers and frame_hold callers are never blocked by
                    # an idle loop.
                    wait_returned = self._cond.wait(self.timeout_sec)
                else:
                    wait_returned = True
                # Atomically take everything pending.  submit_frame is the
                # only other accessor of _data/_events and it always holds
                # _cond, so this snapshot is safe to process outside.
                data = self._data
                self._data = None
                events = self._events
                self._events = []
                levels_reapply = self._levels_reapply_pending
                self._levels_reapply_pending = False

            with self._processing_lock:
                # Every loop pass, not just the ones carrying a frame: gains live
                # on the device, and a sim sitting paused after the aircraft
                # loaded (which is exactly when a vpconf push lands) delivers no
                # frames at all.  On this thread because every other gain write
                # happens here.
                self._safe_call("_reapply_configurator_overrides",
                                self._reapply_configurator_overrides)
                if levels_reapply:
                    self._safe_call("reapply_levels", HapticEffect.reapply_levels)
                if not wait_returned:
                    # A paused sim sends no frames, and a profile edit
                    # (the new-aircraft wizard included) must not wait
                    # for one: re-check the config against the last
                    # frame's aircraft.  Not while telemetry is paused: the
                    # offline editor owns the settings manager's aircraft
                    # context then, and resolving the live aircraft would
                    # overwrite it, pointing the editor's reads and writes at
                    # the wrong profile.  The change stays pending and is
                    # picked up once telemetry resumes.
                    self._safe_call("on_timeout", self.on_timeout)
                    info = self._last_aircraft_info
                    if info is not None and self.currentAircraft is not None and not self.pause_state:
                        self._safe_call("_handle_config_changes",
                                        lambda: self._handle_config_changes(info))

                    # Arm the process-check deadline on the first timeout.
                    # The _PROCESS_CHECK_DELAY grace period lets us ignore brief
                    # pauses (e.g. loading screens) before declaring a sim exit.
                    if self.timed_out and self._process_check_deadline is None:
                        self._process_check_deadline = (
                            time.perf_counter() + self._PROCESS_CHECK_DELAY
                        )

                    # Fire a process check when the deadline is reached, then
                    # reschedule for the next interval so we keep polling until
                    # telemetry resumes or the sim process is gone.
                    if (self._process_check_deadline is not None
                            and time.perf_counter() >= self._process_check_deadline):
                        self._process_check_deadline = (
                            time.perf_counter() + self._PROCESS_CHECK_INTERVAL
                        )
                        self._safe_call("_check_sim_process", self._check_sim_process)

                    continue

                if data:
                    if self.timed_out:
                        # Data has resumed after a timeout — clear timeout state and
                        # cancel the process-check so it doesn't fire spuriously.
                        logging.info("Telemetry resumed after timeout")
                        self.telemetryTimeout.emit(False)
                        self.timed_out = False
                        self._process_check_deadline = None  # sim resumed; cancel check

                    G.settings_mgr.timed_out = False
                    self._safe_call("process_data", lambda: self.process_data(data))

                if events:
                    self._safe_call("process_events",
                                    lambda: self.process_events(events))
