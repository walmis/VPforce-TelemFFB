"""The force frame calibrator's device interface over the DirectInput
device this instance drives."""
import logging
from typing import Optional, Tuple

from telemffb.calibration.force_frame import Axes, AxisSpring
from telemffb.hw.ffb_dinput import DInputEffectHandle, ForceFrame
from telemffb.hw.ffb_rhino import (EFFECT_CONSTANT, EFFECT_SPRING,
                                   FFBReport_SetCondition)


class LiveCalibrationDevice:
    """``CalibrationDevice`` for a connected ``DInputFFBDevice``.

    The stimuli go to effect handles of the device directly: outside the
    aircraft effect table, and outside the effect levels, so a measurement
    is neither scaled by the user's levels nor silenced by the mute.  Each
    call is one parameter update, and the handle drops an update that
    repeats the last one.  A handle the device invalidated (a device reset
    mid-run) is re-created on the next call, so the calibrator may send
    its stimuli every tick.
    """

    def __init__(self, device):
        self._device = device
        self._spring: Optional[DInputEffectHandle] = None
        self._constant: Optional[DInputEffectHandle] = None

    def read_axes(self) -> Optional[Axes]:
        report = self._device.get_input()
        if report is None:
            return None
        return report.axisXY()

    def set_frame(self, frame: Optional[ForceFrame]) -> None:
        self._device.set_force_frame_override(frame)

    def set_axis_inversion(self, value: Optional[Tuple[bool, bool]]) -> None:
        self._device.set_axis_inversion_override(value)

    def single_axis_device(self) -> bool:
        return self._device.single_mapped_axis() is not None

    def _effect(self, current: Optional[DInputEffectHandle],
                effect_type: int) -> Optional[DInputEffectHandle]:
        """``current`` while it still addresses a device effect, else a new
        handle; None when the device refuses one."""
        if current is not None and current.effect_id:
            return current
        handle = self._device.create_effect(effect_type)
        if handle:
            logging.info("Force frame calibration effect created: %d (%s)"
                         % (handle.effect_id, handle.name))
        return handle

    @staticmethod
    def _condition(axis: int, block: Optional[AxisSpring]) -> FFBReport_SetCondition:
        """One axis's condition; no block is a slack axis."""
        cond = FFBReport_SetCondition(parameterBlockOffset=axis)
        if block is not None:
            cond.set_offset(float(block.offset))
            cond.set_coefficient(float(block.coefficient))
            cond.set_saturation(float(block.saturation))
        return cond

    def spring(self, x: Optional[AxisSpring], y: Optional[AxisSpring]) -> None:
        self._spring = self._effect(self._spring, EFFECT_SPRING)
        if self._spring is None:
            return
        self._spring.setConditions(self._condition(0, x), self._condition(1, y))
        if not self._spring.started:
            self._spring.start()

    def constant(self, magnitude: float, direction_deg: int) -> None:
        if not magnitude:
            if self._constant is not None:
                self._constant.stop()
            return
        self._constant = self._effect(self._constant, EFFECT_CONSTANT)
        if self._constant is None:
            return
        self._constant.setConstantForce(float(magnitude), direction_deg)
        if not self._constant.started:
            self._constant.start()

    def stop_all(self) -> None:
        for handle in (self._spring, self._constant):
            if handle is not None:
                handle.stop()

    def release(self) -> None:
        for handle in (self._spring, self._constant):
            if handle is not None:
                handle.destroy()
        self._spring = self._constant = None
