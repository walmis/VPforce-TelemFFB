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

"""ctypes binding to MOZA's Flight SDK (``MOZA_SDK.dll``).

The SDK reaches a MOZA base through MOZA's DeviceService, not through
DirectInput, so it works while DirectLink holds the base.  Only what TelemFFB
needs is bound: listing the flight bases, opening one, reading and writing its
parameters by name, and sending its commands (the FFB effect commands among
them).

The DLL needs a newer C++ runtime than the one PyQt6 bundles; see
:mod:`telemffb.hw.msvc_runtime`.  The calls named ``*_sync`` and :meth:`read`
and :meth:`write` wait for the base, so callers keep them off the main
thread; :meth:`send` and :meth:`fetch` return at once.
"""

import ctypes
import logging
import os
import sys
import time
from ctypes import (CFUNCTYPE, POINTER, Structure, Union, byref, c_char, c_char_p, c_double,
                    c_int, c_int32, c_int64, c_uint8, c_uint16, c_uint32, c_uint64, c_void_p)
from typing import List, Optional, Tuple

DLL_NAME = "MOZA_SDK.dll"

ERR_OK = 0
ERR_ALREADY_INITIALIZED = 5
ERR_PENDING = 16

DEVICE_CATEGORY_AS = 2          # MOZA_DC_AS: flight products
DEVICE_TYPE_FLIGHTBASE = 1      # MOZA_DT_AS_FLIGHTBASE
DEVICE_STATE_NORMAL = 1         # MOZA_DS_NORMAL

VT_INT = 2
VT_UINT = 3
VT_LIST = 8


class _DeviceInfo(Structure):
    """MOZA_DEVICE_INFO (moza.h, pack 1)."""
    _pack_ = 1
    _fields_ = [('id', c_uint32), ('name', c_char * 64), ('portName', c_char * 256),
                ('vendorId', c_uint16), ('productId', c_uint16), ('category', c_int),
                ('type', c_int), ('state', c_int), ('hidDeviceCount', c_uint8),
                ('reserved', c_void_p)]


class _Buffer(Structure):
    _pack_ = 1
    _fields_ = [('data', c_void_p), ('size', c_uint32)]


class _ValueData(Union):
    _pack_ = 1
    _fields_ = [('intValue', c_int64), ('uintValue', c_uint64), ('doubleValue', c_double),
                ('boolValue', c_uint8), ('buffer', _Buffer)]


class _Value(Structure):
    """MOZA_VALUE (moza.h, pack 1)."""
    _pack_ = 1
    _fields_ = [('type', c_int), ('data', _ValueData)]


class _CommandInfo(Structure):
    """MOZA_COMMAND_INFO (moza.h, pack 1)."""
    _pack_ = 1
    _fields_ = [('id', c_int32), ('name', c_char * 64), ('requestArgumentsCount', c_uint8),
                ('responseArgumentsCount', c_uint8), ('reserved', c_void_p)]


class _LogContext(Structure):
    """MOZA_LOG_CONTEXT (moza.h, natural alignment)."""
    _fields_ = [('level', c_int), ('message', c_void_p), ('messageSize', c_uint32),
                ('category', c_void_p), ('categorySize', c_uint32),
                ('reserved', ctypes.c_size_t * 4)]


_LOG_CALLBACK = CFUNCTYPE(None, POINTER(_LogContext), c_void_p)

#: MOZA_LOG_LEVEL values at or above this reach the TelemFFB log as warnings
_LOG_WARNING = 2


def _is_routine(text: str) -> bool:
    """SDK warnings that are routine, and harmless:

    - MOZA's DeviceService 1.1.x sends a status message every few seconds
      that SDK 1.0.0.6 does not know, each reported as an unhandled message
      ("未处理消息 MsgType: ...").
    - At start the SDK looks for the DeviceService beside the running program
      first, and fails there ("设备服务启动失败，来源: 当前exe ..."), then
      starts the one MOZA Cockpit installed, saying it carries on despite an
      unreadable or different version ("... 仍尝试启动 ...").  A failure to
      start Cockpit's (source 注册表, the registry) stays a warning.
    """
    if "未处理" in text and "MsgType" in text:
        return True
    if "仍尝试启动" in text:
        return True
    return "启动失败" in text and "当前exe" in text


def _forward_log(ctx_ptr, _user):
    try:
        ctx = ctx_ptr.contents
        if not ctx.message:
            return
        text = ctypes.string_at(ctx.message, ctx.messageSize).decode("utf-8", "replace").strip()
        if ctx.level >= _LOG_WARNING and not _is_routine(text):
            logging.warning(f"MOZA SDK: {text}")
        else:
            logging.debug(f"MOZA SDK: {text}")
    except Exception:
        pass


def dll_path() -> Optional[str]:
    """Where ``MOZA_SDK.dll`` is: beside the executable or in the bundle
    when frozen, in ``dll/`` from source.  None when it is absent."""
    if getattr(sys, "frozen", False):
        beside_exe = os.path.dirname(sys.executable)
        bundled = getattr(sys, "_MEIPASS", beside_exe)
        candidates = [os.path.join(beside_exe, DLL_NAME), os.path.join(bundled, DLL_NAME)]
    else:
        root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
        candidates = [os.path.join(root, "dll", DLL_NAME)]
    return next((c for c in candidates if os.path.isfile(c)), None)


class MozaSdk:
    """One loaded and initialized ``MOZA_SDK.dll``.

    Calls may come from several threads, as MOZA Cockpit's do.  Whoever closes
    a base's handle makes sure no other thread is still using it.
    """

    def __init__(self, path: str):
        self._dll = ctypes.CDLL(path)
        d = self._dll
        d.Moza_Initialize.restype = c_int
        d.Moza_Shutdown.restype = None
        d.Moza_GetSdkVersionString.restype = c_char_p
        d.Moza_SetLogCallback.argtypes = [_LOG_CALLBACK, c_void_p]
        d.Moza_DeviceGetList.argtypes = [POINTER(_DeviceInfo), POINTER(c_uint32)]
        d.Moza_DeviceOpen.argtypes = [c_uint32, POINTER(c_void_p)]
        d.Moza_DeviceClose.argtypes = [c_void_p]
        d.Moza_DeviceParameterGetIdByName.argtypes = [c_void_p, c_char_p, POINTER(c_int32)]
        d.Moza_DeviceParameterFetchSync.argtypes = [c_void_p, c_int32, c_int32, POINTER(_Value)]
        d.Moza_DeviceParameterSetValueSync.argtypes = [c_void_p, c_int32, POINTER(_Value),
                                                       c_int32, POINTER(_Value)]
        d.Moza_DeviceParameterFetch.argtypes = [c_void_p, c_int32]
        d.Moza_DeviceParameterFetch.restype = c_int
        d.Moza_ValueCreate.argtypes = [c_int, POINTER(_Value), c_uint32]
        d.Moza_ValueCreate.restype = c_uint8
        d.Moza_ValueDestroy.argtypes = [POINTER(_Value)]
        d.Moza_ValueDestroy.restype = None
        d.Moza_DeviceCommandGetInfoByName.argtypes = [c_void_p, c_char_p, POINTER(_CommandInfo)]
        d.Moza_DeviceCommandSend.argtypes = [c_void_p, c_int32, POINTER(_Value)]
        d.Moza_DeviceCommandSendSync.argtypes = [c_void_p, c_int32, POINTER(_Value), c_int32,
                                                 POINTER(_Value)]
        # referenced for the life of the DLL: the SDK calls it from its own threads
        self._log_callback = _LOG_CALLBACK(_forward_log)
        d.Moza_SetLogCallback(self._log_callback, None)
        self.version = (d.Moza_GetSdkVersionString() or b"?").decode(errors="replace")
        rc = d.Moza_Initialize()
        if rc not in (ERR_OK, ERR_ALREADY_INITIALIZED):
            raise OSError(f"Moza_Initialize failed ({rc})")

    def flight_bases(self, timeout_s: float = 5.0) -> List[Tuple[int, int, int, str]]:
        """The connected flight bases as ``(id, vendor_id, product_id, name)``.

        The DeviceService fills its list asynchronously after initialization,
        so an empty list is retried until ``timeout_s``.
        """
        deadline = time.monotonic() + timeout_s
        while True:
            infos = (_DeviceInfo * 32)()
            count = c_uint32(32)
            rc = self._dll.Moza_DeviceGetList(infos, byref(count))
            bases = [(i.id, i.vendorId, i.productId, i.name.decode(errors="replace"))
                     for i in infos[:count.value] if rc == ERR_OK
                     and i.category == DEVICE_CATEGORY_AS and i.type & DEVICE_TYPE_FLIGHTBASE
                     and i.state == DEVICE_STATE_NORMAL]
            if bases or time.monotonic() >= deadline:
                return bases
            time.sleep(0.25)

    def open(self, device_id: int) -> Optional[int]:
        handle = c_void_p()
        rc = self._dll.Moza_DeviceOpen(device_id, byref(handle))
        if rc != ERR_OK or not handle.value:
            logging.warning(f"MOZA SDK: opening base {device_id} failed ({rc})")
            return None
        return handle.value

    def close(self, handle: int):
        self._dll.Moza_DeviceClose(handle)

    def parameter_id(self, handle: int, name: str) -> Optional[int]:
        """The base's id for parameter ``name``, None when it has no such parameter."""
        pid = c_int32(-1)
        rc = self._dll.Moza_DeviceParameterGetIdByName(handle, name.encode(), byref(pid))
        return pid.value if rc == ERR_OK else None

    def read(self, handle: int, parameter_id: int, timeout_ms: int = 1000) -> Optional[Tuple[int, int]]:
        """Fetch a parameter from the base (not the SDK's cache): ``(value type, value)``,
        None on failure or a non-integer value."""
        value = _Value()
        rc = self._dll.Moza_DeviceParameterFetchSync(handle, parameter_id, timeout_ms, byref(value))
        if rc != ERR_OK or value.type not in (VT_INT, VT_UINT):
            return None
        number = value.data.intValue if value.type == VT_INT else value.data.uintValue
        return value.type, int(number)

    def write(self, handle: int, parameter_id: int, value_type: int, value: int,
              timeout_ms: int = 1000) -> int:
        """Write an integer parameter and wait for the base's reply; the SDK's result code."""
        v = _Value()
        v.type = value_type
        if value_type == VT_INT:
            v.data.intValue = value
        else:
            v.data.uintValue = value
        return self._dll.Moza_DeviceParameterSetValueSync(handle, parameter_id, byref(v),
                                                          timeout_ms, None)

    def fetch(self, handle: int, parameter_id: int) -> int:
        """Ask the base for a parameter without waiting for the answer; the SDK's result code."""
        return self._dll.Moza_DeviceParameterFetch(handle, parameter_id)

    def command_info(self, handle: int, name: str) -> Optional[Tuple[int, int]]:
        """``(command id, request argument count)``, None when the base has no such command."""
        info = _CommandInfo()
        if self._dll.Moza_DeviceCommandGetInfoByName(handle, name.encode(), byref(info)) != ERR_OK:
            return None
        return info.id, info.requestArgumentsCount

    def send(self, handle: int, command_id: int, args: List[Tuple[int, int]]) -> int:
        """Send a command without waiting for the reply; the SDK's result code.

        ``args`` is the request as one flat list of ``(VT_INT or VT_UINT, value)``:
        the SDK flattens a request's nested structs.
        """
        value = self._pack(args)
        try:
            return self._dll.Moza_DeviceCommandSend(handle, command_id, byref(value))
        finally:
            self._dll.Moza_ValueDestroy(byref(value))

    def send_sync(self, handle: int, command_id: int, args: List[Tuple[int, int]],
                  timeout_ms: int = 300) -> Tuple[int, Optional[int]]:
        """Send a command and wait for the reply: ``(result code, the reply's first
        number)``, the number None when there is none."""
        value = self._pack(args)
        reply = _Value()
        try:
            rc = self._dll.Moza_DeviceCommandSendSync(handle, command_id, byref(value), timeout_ms,
                                                      byref(reply))
            return rc, (self._first_number(reply) if rc == ERR_OK else None)
        finally:
            self._dll.Moza_ValueDestroy(byref(value))
            self._dll.Moza_ValueDestroy(byref(reply))

    def _pack(self, args) -> _Value:
        value = _Value()
        if not self._dll.Moza_ValueCreate(VT_LIST, byref(value), len(args)):
            raise OSError("Moza_ValueCreate failed")
        items = ctypes.cast(value.data.buffer.data, POINTER(_Value))
        for i, (value_type, number) in enumerate(args):
            item = items[i]
            item.type = value_type
            if value_type == VT_INT:
                item.data.intValue = number
            else:
                item.data.uintValue = number
        return value

    @staticmethod
    def _first_number(value: _Value) -> Optional[int]:
        while value.type == VT_LIST and value.data.buffer.size:
            value = _Value.from_address(value.data.buffer.data)
        if value.type == VT_INT:
            return int(value.data.intValue)
        if value.type == VT_UINT:
            return int(value.data.uintValue)
        return None

    def shutdown(self):
        self._dll.Moza_Shutdown()
