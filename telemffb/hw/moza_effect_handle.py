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

"""A periodic effect on a MOZA base in Force Sensing mode, played through
MOZA's SDK (see :mod:`telemffb.hw.moza_effect_channel`).

Only what a vibration needs is sent: strength, period, direction and
duration.  Envelopes, offset and phase are left out.
"""

from typing import TYPE_CHECKING

from telemffb.hw import ffb_backend
from telemffb.hw.ffb_rhino import effect_names
from telemffb.hw.moza_sdk import ERR_OK, ERR_PENDING, VT_INT, VT_UINT

if TYPE_CHECKING:
    from telemffb.hw.moza_effect_channel import MozaEffectChannel

#: the SDK's full-scale magnitude
FULL_SCALE = 32767
#: the SDK's duration for an effect that plays until stopped
DURATION_INFINITE = 0xFFFF
#: enableAxis: the effect follows its direction
DIRECTION_ENABLE = 4
OP_STOP, OP_START = 0, 1

ACCEPTED = (ERR_OK, ERR_PENDING)


def sdk_direction(direction_deg: float) -> int:
    """A DirectInput direction (degrees, where the force comes from) as the
    SDK's (hundredths of a degree, where the force pushes toward)."""
    return (round(direction_deg) + 180) % 360 * 100


class MozaEffectHandle(ffb_backend.BaseEffectHandle):
    def __init__(self, channel: "MozaEffectChannel", effect_id: int, effect_type: int) -> None:
        super().__init__()
        self._channel = channel
        self.effect_id = effect_id
        self.type = effect_type
        self._started = False
        self._sent = None

    def __bool__(self) -> bool:
        return bool(self.effect_id and self.type)

    def __del__(self):
        try:
            self.destroy()
        except Exception:
            pass

    @property
    def name(self):
        return effect_names.get(self.type)

    def __repr__(self):
        return f"MozaEffectHandle({self.effect_id}, {self.name})"

    @property
    def started(self):
        return self._started

    def invalidate(self):
        """The base dropped the effect: the owning HapticEffect re-creates it
        on its next start, wherever periodic effects play then."""
        self.effect_id = 0
        self._started = False
        self._sent = None

    def forget_playback(self):
        self._started = False

    def start(self, loopCount=1, override=False):
        if self.effect_id:
            rc = self._channel.send(self, 'operation', [(VT_UINT, self.effect_id), (VT_UINT, OP_START)])
            self._started = rc in ACCEPTED
        return self

    def stop(self):
        if self._started:
            self._channel.send(self, 'operation', [(VT_UINT, self.effect_id), (VT_UINT, OP_STOP)])
        self._started = False
        return self

    def destroy(self):
        if self.effect_id:
            self._channel.free(self)
        self.effect_id = None
        self._started = False
        self._sent = None

    def setPeriodic(self, freq, magnitude, direction, duration=0, **kwargs):
        if not self.effect_id:
            return self
        magnitude = min(max(magnitude, 0.0), 1.0)
        self._magnitude = magnitude
        period_ms = max(1, round(1000.0 / freq)) if freq else 1
        duration_ms = min(max(int(duration), 1), DURATION_INFINITE - 1) if duration else DURATION_INFINITE
        args = [(VT_UINT, self.effect_id), (VT_INT, round(magnitude * FULL_SCALE)), (VT_INT, 0),
                (VT_UINT, 0), (VT_UINT, period_ms), (VT_UINT, duration_ms), (VT_UINT, DIRECTION_ENABLE),
                (VT_UINT, sdk_direction(direction)), (VT_UINT, 0)]
        if args != self._sent and self._channel.send(self, 'periodic', args) in ACCEPTED:
            self._sent = args
        return self

    def setEffect(self, **kwargs):
        return self

    def setEnvelope(self, envelope):
        return self

    def setCondition(self, condition):
        return self

    def setConstantForce(self, magnitude, direction, **kwargs):
        return self
