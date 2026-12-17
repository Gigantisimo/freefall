"""Per-window capture for Background mode (Windows only, Pillow ImageGrab window=PrintWindow).

Frames contain the target window only, so the agent can keep working while the
window is covered. Apps that do not render through PrintWindow (some WinUI/GPU
windows, minimized windows) return a blank image; we fail closed rather than
falling back to a full-screen frame.
"""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

from PIL import ImageGrab

from ..capture.gate import downscale

DWMWA_EXTENDED_FRAME_BOUNDS = 9


class PrintWindowError(RuntimeError):
    pass


if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

    def _dpi_aware() -> None:
        try:
            _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            pass
else:  # pragma: no cover - imported only on Windows
    _user32 = _dwmapi = None

    def _dpi_aware() -> None:
        pass


def window_bounds(hwnd: int) -> tuple[int, int, int, int]:
    """Visible window rectangle (left, top, width, height) in physical pixels."""
    if _user32 is None:
        raise PrintWindowError("PrintWindow capture is only available on Windows")
    _dpi_aware()
    rect = wintypes.RECT()
    try:
        hr = _dwmapi.DwmGetWindowAttribute(int(hwnd), DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect))
    except Exception:
        hr = -1
    if hr != 0 or rect.right - rect.left < 2 or rect.bottom - rect.top < 2:
        if not _user32.GetWindowRect(int(hwnd), ctypes.byref(rect)):
            raise PrintWindowError(f"window {hwnd} not found (it may have closed)")
    w, h = rect.right - rect.left, rect.bottom - rect.top
    if w < 2 or h < 2:
        raise PrintWindowError(f"window {hwnd} has no usable rectangle (minimized?)")
    return int(rect.left), int(rect.top), int(w), int(h)


class PrintWindowBackend:
    """Grab one target window with Pillow's PrintWindow wrapper; updates display geometry."""

    name = "printwindow"

    def __init__(self, hwnd: int) -> None:
        _dpi_aware()
        self.hwnd = int(hwnd)

    def grab(self, display, max_edge: int):
        left, top, width, height = window_bounds(self.hwnd)
        try:
            img = ImageGrab.grab(window=self.hwnd)
        except Exception as exc:
            raise PrintWindowError(f"PrintWindow capture failed: {exc}") from None
        if img is None or img.width < 2 or img.height < 2:
            raise PrintWindowError("PrintWindow returned an empty image")
        try:
            lo, hi = img.convert("L").getextrema()
        except Exception:
            lo, hi = 0, 255
        if lo == 0 and hi == 0:
            raise PrintWindowError(
                "PrintWindow returned a black frame (WinUI/GPU apps often do; try --bg-capture screen or --mode browser)"
            )
        # The frame and the UIA element rectangles must share one coordinate space:
        # keep the display geometry in sync with the window's current screen bounds.
        display.x, display.y = float(left), float(top)
        display.width_pt, display.height_pt = float(width), float(height)
        display.scale = 1.0
        return downscale(img.convert("RGB"), max_edge)
