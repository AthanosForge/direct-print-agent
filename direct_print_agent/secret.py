# Copyright 2026 Fernando Magdaleno Delgado
# License MIT (see the LICENSE file).
"""Keep the agent token encrypted at rest on Windows (DPAPI), without extra libraries.

The machine scope is used so the token also works when the agent runs as SYSTEM (at startup). It stops
the configuration file from being useful on another computer; on Linux the file is chmod 600 instead.
"""

from __future__ import annotations

import base64
import ctypes
import sys

CRYPTPROTECT_UI_FORBIDDEN = 0x1
CRYPTPROTECT_LOCAL_MACHINE = 0x4
ENTROPY = b"direct-print-agent"


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def available() -> bool:
    return sys.platform == "win32"


def _blob(buffer) -> _Blob:
    return _Blob(len(buffer) - 1, ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))


def _call(function, data: bytes, flags: int) -> bytes:
    # The buffers must stay referenced until the call returns.
    data_buffer = ctypes.create_string_buffer(data)
    entropy_buffer = ctypes.create_string_buffer(ENTROPY)
    out = _Blob()
    if not function(
        ctypes.byref(_blob(data_buffer)),
        None,
        ctypes.byref(_blob(entropy_buffer)),
        None,
        None,
        flags,
        ctypes.byref(out),
    ):
        raise OSError(ctypes.get_last_error() or "DPAPI failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def protect(text: str) -> str:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    raw = _call(crypt32.CryptProtectData, text.encode(), CRYPTPROTECT_UI_FORBIDDEN | CRYPTPROTECT_LOCAL_MACHINE)
    return base64.b64encode(raw).decode()


def unprotect(value: str) -> str:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    return _call(crypt32.CryptUnprotectData, base64.b64decode(value), CRYPTPROTECT_UI_FORBIDDEN).decode()
