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

"""Vibrations on a MOZA base in Force Sensing mode, through MOZA's SDK.

In Force Sensing the base ignores DirectInput effects but plays the effects
MOZA's SDK sends, as long as its FFB source takes them (``Main_CtrlModeSet``
0 or 2).  The channel is open only while the base is in Force Sensing, and
only periodic effects go through it.

The base plays SDK effects only while the host keeps reading its motor
torque, as MOZA Cockpit does: the channel reads it every 0.1 s while open.
"""

import logging
import threading
import weakref
from typing import Optional

from telemffb.hw.moza_effect_handle import ACCEPTED, MozaEffectHandle
from telemffb.hw.moza_sdk import ERR_OK, VT_INT, VT_UINT

#: the commands the channel sends, with their request argument counts
COMMANDS = {
    'new': ('MainCtrl_FfbNewEffect', 2),
    'periodic': ('MainCtrl_FfbPeriodic', 9),
    'operation': ('MainCtrl_FfbEffectOperation', 2),
    'control': ('MainCtrl_FfbControl', 1),
}
PARAM_TORQUE = 'Main_Steer_TorqueOutX'

CTRL_START_CALC, CTRL_RESET = 1, 2
OP_STOP, OP_FREE = 0, 2
#: the effect indexes the SDK takes; the host picks them
SLOTS = range(1, 81)

TORQUE_READ_INTERVAL_S = 0.1
#: consecutive failed torque reads before a warning
TORQUE_READ_FAILURES_WARNED = 50


class MozaEffectChannel:
    """The SDK side of one MOZA base's effects.

    :meth:`open` and :meth:`close` run on the base-mode worker thread; the
    effect calls come from whichever thread drives the effects.  One lock
    covers every call that uses the base's handle, so a closed channel never
    sends on it.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._sdk = None
        self._handle = None
        self._cmd: dict = {}
        self._free: set = set()
        self._effects = weakref.WeakSet()
        self._create_warned = False
        self._reader: Optional[threading.Thread] = None
        self._reader_stop = threading.Event()

    @property
    def is_open(self) -> bool:
        return self._sdk is not None

    def open(self, sdk, handle) -> bool:
        """Reset the base's SDK effects, start its effect calculation and the
        torque reads.  False when the base lacks a command the channel needs
        or refuses to start."""
        if self.is_open:
            return True
        cmd = {}
        for key, (name, arg_count) in COMMANDS.items():
            info = sdk.command_info(handle, name)
            if info is None or info[1] != arg_count:
                found = 'missing' if info is None else f"takes {info[1]} arguments, not {arg_count}"
                logging.warning(f"MOZA SDK command {name} {found}; vibrations are not felt in Force Sensing")
                return False
            cmd[key] = info[0]
        torque_id = sdk.parameter_id(handle, PARAM_TORQUE)
        if torque_id is None:
            logging.warning(f"MOZA base has no {PARAM_TORQUE}; vibrations are not felt in Force Sensing")
            return False
        sdk.send_sync(handle, cmd['control'], [(VT_INT, CTRL_RESET)])
        rc, _ = sdk.send_sync(handle, cmd['control'], [(VT_INT, CTRL_START_CALC)])
        if rc != ERR_OK:
            logging.warning(f"MOZA base did not start its effect calculation ({rc}); "
                            "vibrations are not felt in Force Sensing")
            return False
        with self._lock:
            self._sdk, self._handle, self._cmd = sdk, handle, cmd
            self._free = set(SLOTS)
            self._create_warned = False
        self._reader_stop.clear()
        self._reader = threading.Thread(target=self._read_torque, args=(sdk, handle, torque_id),
                                        name="MozaTorqueRead", daemon=True)
        self._reader.start()
        logging.info("MOZA base: vibrations play through the MOZA SDK")
        return True

    def close(self):
        """Drop every SDK effect: their owners re-create them on DirectInput."""
        with self._lock:
            if self._sdk is None:
                return
            sdk, handle, control = self._sdk, self._handle, self._cmd['control']
            for effect in list(self._effects):
                effect.invalidate()
            self._effects.clear()
            self._sdk = self._handle = None
            self._cmd = {}
            self._free = set()
        self._reader_stop.set()
        if self._reader is not None and self._reader is not threading.current_thread():
            self._reader.join(timeout=2.0)
        self._reader = None
        sdk.send_sync(handle, control, [(VT_INT, CTRL_RESET)])
        logging.info("MOZA base: vibrations no longer play through the MOZA SDK")

    def create_effect(self, effect_type: int) -> Optional[MozaEffectHandle]:
        """Register a periodic effect on the base; None when the channel is
        closed or the base refused it."""
        with self._lock:
            if self._sdk is None:
                return None
            if not self._free:
                self._warn_create(f"no free effect index for {effect_type}")
                return None
            index = min(self._free)
            rc, reply = self._sdk.send_sync(self._handle, self._cmd['new'],
                                            [(VT_UINT, effect_type), (VT_UINT, index)])
            if rc != ERR_OK or not reply:
                self._warn_create(f"registering effect {effect_type} at index {index} failed ({rc}, {reply})")
                return None
            self._free.discard(index)
            self._free.discard(reply)
            effect = MozaEffectHandle(self, reply, effect_type)
            self._effects.add(effect)
            return effect

    def send(self, effect: MozaEffectHandle, command: str, args) -> Optional[int]:
        """Send an effect's command without waiting; None when the effect is
        no longer on the base."""
        with self._lock:
            if self._sdk is None or not effect.effect_id:
                return None
            return self._sdk.send(self._handle, self._cmd[command], args)

    def free(self, effect: MozaEffectHandle):
        """Stop and free an effect; its index is reused once the base frees it."""
        with self._lock:
            if self._sdk is None or not effect.effect_id:
                return
            index = effect.effect_id
            self._sdk.send(self._handle, self._cmd['operation'], [(VT_UINT, index), (VT_UINT, OP_STOP)])
            rc = self._sdk.send(self._handle, self._cmd['operation'], [(VT_UINT, index), (VT_UINT, OP_FREE)])
            if rc in ACCEPTED:
                self._free.add(index)
            self._effects.discard(effect)

    def _warn_create(self, text):
        if not self._create_warned:
            self._create_warned = True
            logging.warning(f"MOZA SDK: {text}")

    def _read_torque(self, sdk, handle, torque_id):
        failures = 0
        while not self._reader_stop.wait(TORQUE_READ_INTERVAL_S):
            with self._lock:
                if self._handle != handle:
                    return
                rc = sdk.fetch(handle, torque_id)
            failures = 0 if rc in ACCEPTED else failures + 1
            if failures == TORQUE_READ_FAILURES_WARNED:
                logging.warning(f"MOZA base: torque reads failing ({rc}); vibrations may stop")
