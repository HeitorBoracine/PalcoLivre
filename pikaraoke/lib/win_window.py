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


# ----------------------------------------------------------------------
# Placement: open where it was left, remember where it is left
# ----------------------------------------------------------------------

_MONITORINFO_PRIMARY = 1
_WS_CAPTION = 0x00C00000


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def _make_dpi_aware() -> None:
    """Report real pixels, so rectangles match what the screen draws at any scaling."""
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        ctypes.windll.user32.SetProcessDPIAware()


def _monitor_info(handle) -> _MonitorInfo:
    info = _MonitorInfo()
    info.cbSize = ctypes.sizeof(_MonitorInfo)
    ctypes.windll.user32.GetMonitorInfoW(handle, ctypes.byref(info))
    return info


def work_areas() -> list[tuple[int, int, int, int]]:
    """Usable area (left, top, width, height) of every screen, the primary one first."""
    _make_dpi_aware()
    user32 = ctypes.windll.user32
    found: list[tuple[bool, tuple[int, int, int, int]]] = []
    cb_type = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
    )

    def cb(handle, _hdc, _rect, _lparam):
        info = _monitor_info(handle)
        w = info.rcWork
        found.append(
            (
                bool(info.dwFlags & _MONITORINFO_PRIMARY),
                (w.left, w.top, w.right - w.left, w.bottom - w.top),
            )
        )
        return True

    user32.EnumDisplayMonitors(None, None, cb_type(cb), 0)
    found.sort(key=lambda item: not item[0])
    return [area for _primary, area in found]


def read_state(hwnd: int, previous):
    """The window's current WindowState; `previous` supplies the normal size while it is not normal."""
    from pikaraoke.lib.window_state import WindowState

    user32 = ctypes.windll.user32
    if user32.IsIconic(hwnd):
        return None
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    monitor = _monitor_info(user32.MonitorFromWindow(hwnd, 2))  # MONITOR_DEFAULTTONEAREST
    m = monitor.rcMonitor
    covers = rect.left <= m.left and rect.top <= m.top and rect.right >= m.right and rect.bottom >= m.bottom
    has_caption = user32.GetWindowLongW(hwnd, -16) & _WS_CAPTION == _WS_CAPTION  # GWL_STYLE
    if covers and not has_caption:
        mode = "fullscreen"
    elif user32.IsZoomed(hwnd):
        mode = "maximized"
    else:
        return WindowState(
            rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top, "normal"
        )
    if previous is None:
        return None
    return WindowState(previous.x, previous.y, previous.width, previous.height, mode)


def _move_window(hwnd: int, state) -> None:
    # SWP_NOZORDER | SWP_NOACTIVATE
    ctypes.windll.user32.SetWindowPos(
        hwnd, None, state.x, state.y, state.width, state.height, 0x0004 | 0x0010
    )


def keep_window_placement(pid: int, initial, on_change, timeout_s: float = 40.0) -> None:
    """In the background: put `pid`'s window at `initial`, then report each new placement."""
    if sys.platform != "win32":
        return
    threading.Thread(
        target=_track_placement,
        args=(pid, initial, on_change, timeout_s),
        daemon=True,
        name="window-placement",
    ).start()


def _track_placement(pid: int, initial, on_change, timeout_s: float) -> None:
    try:
        _make_dpi_aware()
        deadline = time.monotonic() + timeout_s
        hwnd = None
        while time.monotonic() < deadline and hwnd is None:
            windows = _top_windows_of(pid)
            hwnd = windows[0] if windows else None
            if hwnd is None:
                time.sleep(0.005)
        if hwnd is None:
            return
        # Chrome settles its own position while starting, so the saved one is applied
        # repeatedly for a moment, then left to the user.
        user32 = ctypes.windll.user32
        settle_until = time.monotonic() + 1.5
        if initial.mode == "maximized":
            # --start-maximized is ignored by app windows: set the size it returns to,
            # then maximize it.
            _move_window(hwnd, initial)
        while time.monotonic() < settle_until:
            if initial.mode == "normal":
                _move_window(hwnd, initial)
            elif initial.mode == "maximized" and not user32.IsZoomed(hwnd):
                user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
            time.sleep(0.03)
        known = initial
        while ctypes.windll.user32.IsWindow(hwnd):
            current = read_state(hwnd, known)
            if current is not None and current != known:
                known = current
                on_change(current)
            time.sleep(0.5)
    except Exception as exc:  # noqa: BLE001 - placement is a convenience only
        logging.debug(f"Window placement tracking stopped: {exc}")
