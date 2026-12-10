"""Where the Palco Livre window opens: centred, in the size and mode it was left in.

The last placement is stored next to the other app data and read back on the next
start. A stored size that no longer fits a screen (a monitor was unplugged, the
resolution changed) is dropped for the default instead of opening cut off.
"""

import json
import logging
import os
from dataclasses import asdict, dataclass

DEFAULT_SIZE = (1280, 720)
MIN_SIZE = (480, 320)
# Windows draws a few invisible pixels of resize border outside a window's frame.
_EDGE_TOLERANCE = 16
_MODES = ("normal", "maximized", "fullscreen")

# (left, top, width, height) of a screen's usable area, in pixels.
Rect = tuple[int, int, int, int]


@dataclass
class WindowState:
    """The window's restored rectangle, plus whether it was maximized or fullscreen."""

    x: int
    y: int
    width: int
    height: int
    mode: str = "normal"

    @property
    def rect(self) -> Rect:
        return (self.x, self.y, self.width, self.height)


def parse_size(text: str | None) -> tuple[int, int]:
    """A "width,height" string as numbers; the default size when it cannot be read."""
    try:
        width, height = (int(part) for part in (text or "").split(","))
    except ValueError:
        return DEFAULT_SIZE
    return (width, height) if width >= MIN_SIZE[0] and height >= MIN_SIZE[1] else DEFAULT_SIZE


def centered(size: tuple[int, int], area: Rect) -> WindowState:
    """A window of `size` in the middle of `area`, shrunk if the area is smaller."""
    left, top, area_w, area_h = area
    width, height = min(size[0], area_w), min(size[1], area_h)
    return WindowState(left + (area_w - width) // 2, top + (area_h - height) // 2, width, height)


def _fits(rect: Rect, areas: list[Rect]) -> bool:
    x, y, width, height = rect
    return any(
        x >= left - _EDGE_TOLERANCE
        and y >= top - _EDGE_TOLERANCE
        and x + width <= left + area_w + _EDGE_TOLERANCE
        and y + height <= top + area_h + _EDGE_TOLERANCE
        for left, top, area_w, area_h in areas
    )


def choose(saved: WindowState | None, default_size: tuple[int, int], areas: list[Rect]) -> WindowState:
    """The placement to open with: the saved one if it is whole on a screen, else centred.

    `areas` lists the usable area of each screen, the primary one first.
    """
    if saved is None or saved.mode not in _MODES:
        return centered(default_size, areas[0])
    valid = saved.width >= MIN_SIZE[0] and saved.height >= MIN_SIZE[1] and _fits(saved.rect, areas)
    if valid:
        return saved
    # Maximized and fullscreen adapt to whatever screen they open on; only the size
    # they return to when un-maximized falls back to the default.
    fallback = centered(default_size, areas[0])
    fallback.mode = saved.mode
    return fallback


def load(path: str) -> WindowState | None:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return WindowState(
            int(data["x"]), int(data["y"]), int(data["width"]), int(data["height"]), data["mode"]
        )
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logging.warning(f"Ignoring unreadable window state {path}: {exc}")
        return None


def save(path: str, state: WindowState) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(asdict(state), f)
    except OSError as exc:
        logging.warning(f"Could not save window state to {path}: {exc}")
