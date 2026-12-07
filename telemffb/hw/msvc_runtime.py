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

"""Load Windows' own C++ runtime ahead of the older one PyQt6 bundles.

PyQt6 ships ``msvcp140.dll`` 14.26, and Windows loads a DLL name only once
per process, so every later module gets that copy.  ``MOZA_SDK.dll`` is
built with a newer toolset and crashes on it.  When the system's copy is
newer, loading it first makes the whole process share it; Microsoft keeps
the 14.x runtime backward compatible, so PyQt6 runs on it as before.

Must run before anything imports PyQt6.  Imports only the standard library.
"""

import ctypes
import importlib.util
import os
import sys
from typing import Optional, Tuple

RUNTIME_DLLS = ("msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll", "msvcp140_atomic_wait.dll")


def file_version(path: str) -> Optional[Tuple[int, int, int, int]]:
    """A DLL's file version from its version resource, None when unreadable."""
    try:
        version = ctypes.windll.version
        size = version.GetFileVersionInfoSizeW(path, None)
        if not size:
            return None
        buffer = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(path, 0, size, buffer):
            return None
        info = ctypes.c_void_p()
        length = ctypes.c_uint()
        if not version.VerQueryValueW(buffer, "\\", ctypes.byref(info), ctypes.byref(length)):
            return None
        # VS_FIXEDFILEINFO: dwSignature, dwStrucVersion, dwFileVersionMS, dwFileVersionLS
        ms, ls = (ctypes.c_uint32 * 4).from_address(info.value)[2:4]
        return ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF
    except (AttributeError, OSError, ValueError):
        return None


def _bundled_runtime() -> Optional[str]:
    """PyQt6's own ``msvcp140.dll``, found without importing PyQt6."""
    folders = []
    try:
        spec = importlib.util.find_spec("PyQt6")
        folders += list(spec.submodule_search_locations or []) if spec else []
    except (ImportError, ValueError):
        pass
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        folders.append(os.path.join(meipass, "PyQt6"))
    for folder in folders:
        path = os.path.join(folder, "Qt6", "bin", RUNTIME_DLLS[0])
        if os.path.isfile(path):
            return path
    return None


def prefer_system_runtime() -> bool:
    """Load the system's C++ runtime when it is newer than PyQt6's.  Returns
    whether it did."""
    if sys.platform != "win32":
        return False
    system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    system_copy = os.path.join(system32, RUNTIME_DLLS[0])
    bundled = _bundled_runtime()
    if bundled is None or not os.path.isfile(system_copy):
        return False
    system_version, bundled_version = file_version(system_copy), file_version(bundled)
    if system_version is None or bundled_version is None or system_version <= bundled_version:
        return False
    for name in RUNTIME_DLLS:
        path = os.path.join(system32, name)
        if os.path.isfile(path):
            try:
                ctypes.WinDLL(path)
            except OSError:
                return False
    return True
