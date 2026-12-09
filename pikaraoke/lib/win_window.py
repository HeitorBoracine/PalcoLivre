"""Windows only: give the splash window the Palco Livre icon on the taskbar.

Chrome's app window shows Chrome's own icon. Two things change that: the window's
icon (WM_SETICON), and the window's AppUserModelID, which makes Windows group it
as its own program instead of under Chrome. Everything here is best effort: a
failure only leaves the default icon.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from ctypes import wintypes

AUMID = "PalcoLivre.Splash"


def brand_windows_of_process(pid: int, ico_path: str, timeout_s: float = 40.0) -> None:
    """In the background, put the app icon on the windows `pid` opens."""
    if sys.platform != "win32":
        return
    threading.Thread(
        target=_run, args=(pid, ico_path, timeout_s), daemon=True, name="brand-window"
    ).start()


def _run(pid: int, ico_path: str, timeout_s: float) -> None:
    try:
        user32 = ctypes.windll.user32
        user32.LoadImageW.restype = wintypes.HANDLE
        big = user32.LoadImageW(None, ico_path, 1, 256, 256, 0x10)  # IMAGE_ICON, LR_LOADFROMFILE
        small = user32.LoadImageW(None, ico_path, 1, 16, 16, 0x10)
        if not big and not small:
            return
        # Catch the window the moment Chrome creates it (even before it is shown), so
        # the taskbar never flashes Chrome's icon: poll fast until it appears, keep
        # re-applying briefly (Chrome sets its own icon and ID while starting), then
        # only refresh the icon now and then.
        deadline = time.monotonic() + timeout_s
        settled_at: float | None = None
        while time.monotonic() < deadline:
            windows = _top_windows_of(pid)
            for hwnd in windows:
                user32.SendMessageW(hwnd, 0x0080, 1, big)  # WM_SETICON, ICON_BIG
                user32.SendMessageW(hwnd, 0x0080, 0, small)  # ICON_SMALL
                _set_app_id(hwnd, AUMID)
            if windows and settled_at is None:
                settled_at = time.monotonic()
            if settled_at is None:
                time.sleep(0.005)
            elif time.monotonic() - settled_at < 3.0:
                time.sleep(0.02)
            else:
                time.sleep(2.0)
    except Exception as exc:  # noqa: BLE001 - cosmetic only
        logging.debug(f"Could not set the window icon: {exc}")


def _top_windows_of(pid: int) -> list[int]:
    user32 = ctypes.windll.user32
    found: list[int] = []
    cb_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _lparam):
        owner = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and not user32.GetWindow(hwnd, 4):
            buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, buf, 64)
            if buf.value == "Chrome_WidgetWin_1":
                found.append(hwnd)
        return True

    user32.EnumWindows(cb_type(cb), 0)
    return found


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid(text: str) -> _GUID:
    g = _GUID()
    ctypes.oledll.ole32.CLSIDFromString(text, ctypes.byref(g))
    return g


class _PropertyKey(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", wintypes.DWORD)]


class _PropVariant(ctypes.Structure):
    _fields_ = [
        ("vt", ctypes.c_ushort),
        ("r1", ctypes.c_ushort),
        ("r2", ctypes.c_ushort),
        ("r3", ctypes.c_ushort),
        ("ptr", ctypes.c_void_p),
        ("pad", ctypes.c_void_p),
    ]


def _set_app_id(hwnd: int, app_id: str) -> None:
    """Set System.AppUserModel.ID on the window through its IPropertyStore."""
    ole32, shell32 = ctypes.windll.ole32, ctypes.windll.shell32
    ole32.CoTaskMemAlloc.restype = ctypes.c_void_p
    ole32.CoTaskMemAlloc.argtypes = [ctypes.c_size_t]
    iid = _guid("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")  # IPropertyStore
    store = ctypes.c_void_p()
    hr = shell32.SHGetPropertyStoreForWindow(
        wintypes.HWND(hwnd), ctypes.byref(iid), ctypes.byref(store)
    )
    if hr != 0 or not store.value:
        return
    vtbl = ctypes.cast(
        ctypes.cast(store, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p)
    )
    key = _PropertyKey(_guid("{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}"), 5)
    raw = (app_id + "\0").encode("utf-16-le")
    mem = ole32.CoTaskMemAlloc(len(raw))
    ctypes.memmove(mem, raw, len(raw))
    var = _PropVariant(vt=31, ptr=mem)  # VT_LPWSTR
    proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
    set_value = proto(vtbl[6])
    commit = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtbl[7])
    release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])
    try:
        set_value(store, ctypes.byref(key), ctypes.byref(var))
        commit(store)
    finally:
        ole32.CoTaskMemFree(ctypes.c_void_p(mem))
        release(store)
