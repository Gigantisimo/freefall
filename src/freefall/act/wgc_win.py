"""Per-window capture with Windows.Graphics.Capture (WinRT) for WinUI/GPU windows.

Optional backend: needs the `wgc` extra (`pip install -e ".[wgc]"`). One worker
thread owns the WinRT/COM objects and keeps the newest frame (cursor and yellow
border off); `grab()` can then be called from any thread. Frames are the
window's own pixels, so it works while the window is covered.
"""
from __future__ import annotations

import asyncio
import threading
import time

from PIL import Image

from ..capture.gate import downscale
from .printwindow import window_bounds


class WgcError(RuntimeError):
    pass


def _load_winrt():
    try:
        import winrt.runtime as wrt
        from winrt.windows.ai.machinelearning import LearningModelDevice, LearningModelDeviceKind
        from winrt.windows.graphics.capture import Direct3D11CaptureFramePool
        from winrt.windows.graphics.capture.interop import create_for_window
        from winrt.windows.graphics.directx import DirectXPixelFormat
        from winrt.windows.graphics.imaging import BitmapBufferAccessMode, SoftwareBitmap
    except Exception as exc:  # pragma: no cover - only on Windows with the extra installed
        raise WgcError(
            "Windows.Graphics.Capture needs the optional WinRT packages: pip install -e \".[wgc]\""
        ) from exc
    return {
        "wrt": wrt, "LearningModelDevice": LearningModelDevice, "LearningModelDeviceKind": LearningModelDeviceKind,
        "Direct3D11CaptureFramePool": Direct3D11CaptureFramePool, "create_for_window": create_for_window,
        "DirectXPixelFormat": DirectXPixelFormat, "BitmapBufferAccessMode": BitmapBufferAccessMode,
        "SoftwareBitmap": SoftwareBitmap,
    }


def _await(op):
    async def run():
        return await op

    return asyncio.run(run())


def _image_from_frame(api: dict, frame) -> Image.Image:
    sb = api["SoftwareBitmap"].create_copy_from_surface_async(frame.surface)
    try:
        sb = sb.get_results()
    except Exception:
        sb = _await(sb)
    mb = sb.lock_buffer(api["BitmapBufferAccessMode"].READ)
    ref = mb.create_reference()
    try:
        data = bytes(ref)
        desc = mb.get_plane_description(0)
        return Image.frombuffer(
            "RGBA", (sb.pixel_width, sb.pixel_height), data, "raw", "BGRA", desc.stride, 1
        ).convert("RGB")
    finally:
        for obj in (ref, mb, sb):
            try:
                obj.close()
            except Exception:
                pass


class WgcWindowBackend:
    """Grab one top-level window through Windows.Graphics.Capture; updates display geometry."""

    name = "wgc"

    def __init__(self, hwnd: int) -> None:
        self.hwnd = int(hwnd)
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._cond = threading.Condition()
        self._img: Image.Image | None = None
        self._error: str | None = None

    def _run(self) -> None:
        api = None
        session = pool = None
        try:
            api = _load_winrt()
            try:
                api["wrt"].init_apartment()
            except Exception:
                pass  # this thread already has an apartment
            device = api["LearningModelDevice"](api["LearningModelDeviceKind"].DIRECTX_HIGH_PERFORMANCE).direct3d11_device
            item = api["create_for_window"](self.hwnd)
            pool = api["Direct3D11CaptureFramePool"].create_free_threaded(
                device, api["DirectXPixelFormat"].B8_G8_R8_A8_UINT_NORMALIZED, 2, item.size
            )
            session = pool.create_capture_session(item)
            for attr, val in (("is_border_required", False), ("is_cursor_capture_enabled", False)):
                try:
                    setattr(session, attr, val)
                except Exception:
                    pass
            session.start_capture()
            self._ready.set()
            while not self._stop.is_set():
                frame = pool.try_get_next_frame()
                if frame is None:
                    self._stop.wait(0.015)
                    continue
                try:
                    img = _image_from_frame(api, frame)
                finally:
                    try:
                        frame.close()
                    except Exception:
                        pass
                with self._cond:
                    self._img = img
                    self._cond.notify_all()
                self._stop.wait(0.005)
        except Exception as exc:
            with self._cond:
                self._error = str(exc) or type(exc).__name__
                self._cond.notify_all()
            self._ready.set()
        finally:
            for obj in (session, pool):
                try:
                    if obj is not None and hasattr(obj, "close"):
                        obj.close()
                except Exception:
                    pass

    def _start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="freefall-wgc", daemon=True)
        self._thread.start()

    def grab(self, display, max_edge: int) -> Image.Image:
        if self._stop.is_set():
            raise WgcError("Windows.Graphics.Capture backend is closed")
        self._start()
        if not self._ready.wait(timeout=8.0):
            raise WgcError("Windows.Graphics.Capture did not start in time")
        with self._cond:
            deadline = time.monotonic() + 2.5
            while self._img is None and self._error is None:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cond.wait(timeout=min(left, 0.25))
            if self._img is None:
                detail = self._error or "no frame arrived (window closed, minimized or protected?)"
                raise WgcError(f"Windows.Graphics.Capture failed: {detail}")
            img = self._img
        try:
            left, top, width, height = window_bounds(self.hwnd)
            display.x, display.y = float(left), float(top)
            display.width_pt, display.height_pt = float(width), float(height)
            display.scale = 1.0
        except Exception:
            pass  # keep the previous geometry if the window is mid-move
        return downscale(img, max_edge)

    def close(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
