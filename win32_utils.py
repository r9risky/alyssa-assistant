"""Shared 64-bit-safe Win32 ctypes prototypes for user32, kernel32, and shell32.

Without explicit argtypes/restype, ctypes marshals HWND handles as 32-bit signed
c_int, truncating handles above 2^31 - 1 and rejecting pseudo-handles like
HWND_TOPMOST (-1) on 64-bit Windows.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

WNDENUMPROC = (
    ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    if hasattr(ctypes, "WINFUNCTYPE")
    else ctypes.CFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
)

HWND_TOPMOST = wintypes.HWND(-1)
HWND_NOTOPMOST = wintypes.HWND(-2)


def _set_proto(dll, name: str, argtypes: list, restype) -> None:
    fn = getattr(dll, name, None)
    if fn is None:
        return
    try:
        fn.argtypes = argtypes
        fn.restype = restype
    except (AttributeError, TypeError):
        pass


def configure_user32(user32):
    """Apply 64-bit-safe argtypes/restype to common user32 window/input APIs."""
    if user32 is None:
        return None
    _set_proto(user32, "GetForegroundWindow", [], wintypes.HWND)
    _set_proto(user32, "IsWindow", [wintypes.HWND], wintypes.BOOL)
    _set_proto(user32, "IsWindowVisible", [wintypes.HWND], wintypes.BOOL)
    _set_proto(user32, "IsIconic", [wintypes.HWND], wintypes.BOOL)
    _set_proto(user32, "GetWindowRect", [wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL)
    _set_proto(user32, "GetClientRect", [wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL)
    _set_proto(user32, "ClientToScreen", [wintypes.HWND, ctypes.POINTER(wintypes.POINT)], wintypes.BOOL)
    _set_proto(user32, "GetWindowTextLengthW", [wintypes.HWND], ctypes.c_int)
    _set_proto(user32, "GetWindowTextW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int)
    _set_proto(user32, "GetClassNameW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int)
    _set_proto(
        user32,
        "GetWindowThreadProcessId",
        [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)],
        wintypes.DWORD,
    )
    _set_proto(user32, "ShowWindow", [wintypes.HWND, ctypes.c_int], wintypes.BOOL)
    _set_proto(user32, "ShowWindowAsync", [wintypes.HWND, ctypes.c_int], wintypes.BOOL)
    _set_proto(user32, "SetForegroundWindow", [wintypes.HWND], wintypes.BOOL)
    _set_proto(
        user32,
        "SetWindowPos",
        [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT],
        wintypes.BOOL,
    )
    _set_proto(
        user32,
        "PostMessageW",
        [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM],
        wintypes.BOOL,
    )
    _set_proto(user32, "EnumWindows", [WNDENUMPROC, wintypes.LPARAM], wintypes.BOOL)
    _set_proto(user32, "GetAsyncKeyState", [ctypes.c_int], ctypes.c_short)
    _set_proto(user32, "MapVirtualKeyW", [wintypes.UINT, wintypes.UINT], wintypes.UINT)
    _set_proto(user32, "SetCursorPos", [ctypes.c_int, ctypes.c_int], wintypes.BOOL)
    _set_proto(user32, "SendInput", [wintypes.UINT, ctypes.c_void_p, ctypes.c_int], wintypes.UINT)
    return user32


def configure_kernel32(kernel32):
    """Apply 64-bit-safe argtypes/restype to common kernel32 console APIs."""
    if kernel32 is None:
        return None
    _set_proto(kernel32, "GetConsoleWindow", [], wintypes.HWND)
    return kernel32


def configure_shell32(shell32):
    """Apply 64-bit-safe argtypes/restype to common shell32 APIs."""
    if shell32 is None:
        return None
    _set_proto(
        shell32,
        "SHEmptyRecycleBinW",
        [wintypes.HWND, wintypes.LPCWSTR, wintypes.DWORD],
        ctypes.c_uint32,
    )
    return shell32
