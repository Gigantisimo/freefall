"""Windows UI Automation element tables and actions for Background mode.

The COM/UIA work runs in a persistent PowerShell helper (uia_helper.ps1, .NET
UIAutomationClient), so no new Python dependency is needed. Elements are read
from one target app only; password fields are never included or acted on.
"""
from __future__ import annotations

import asyncio
import json
import queue
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from ..elements import ElementTable, parse_table


class UiaError(RuntimeError):
    pass


def _helper_script() -> Path:
    return Path(__file__).with_name("uia_helper.ps1")


class WindowsUia:
    """Element-table provider (`wait_for`/`for_frame`) and action backend (`act`)."""

    def __init__(self, app: str, ring=None, display=None, timeout: float = 20.0, *,
                 pid: int | None = None, hwnd: int | None = None) -> None:
        self.app = app.strip()
        self.ring = ring
        self.display = display
        self.timeout = timeout
        self.pid = int(pid) if pid else None
        self.hwnd = int(hwnd) if hwnd else None
        self.last_error: str | None = None
        self.window: dict | None = None
        self._proc: subprocess.Popen | None = None
        self._lines: "queue.Queue[str | None]" = queue.Queue()
        self._lock = threading.Lock()
        self._latest: ElementTable | None = None
        self._closed = False

    # ------------------------------------------------------------- helper process
    def _ensure(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        script = _helper_script()
        if not script.is_file():
            raise UiaError(f"UI Automation helper script is missing: {script}")
        exe = shutil.which("powershell") or "powershell"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._lines = queue.Queue()
        self._proc = subprocess.Popen(
            [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1, creationflags=flags,
        )
        threading.Thread(target=self._reader, args=(self._proc, self._lines), name="freefall-uia-reader",
                         daemon=True).start()

    @staticmethod
    def _reader(proc, lines: "queue.Queue[str | None]") -> None:
        try:
            for line in proc.stdout or ():
                lines.put(line)
        finally:
            lines.put(None)

    def _call(self, request: dict, timeout: float | None = None) -> dict:
        with self._lock:
            self._ensure()
            proc = self._proc
            assert proc is not None and proc.stdin is not None
            try:
                proc.stdin.write(json.dumps(request, ensure_ascii=True) + "\n")
                proc.stdin.flush()
            except OSError as exc:
                raise UiaError(f"UI Automation helper is not running ({exc})") from None
            wait = self.timeout if timeout is None else timeout
            try:
                line = self._lines.get(timeout=wait)
            except queue.Empty:
                raise UiaError(f"UI Automation helper timed out after {wait:.0f}s") from None
            if line is None:
                err = ""
                try:
                    err = (proc.stderr.read() or "").strip()[-300:]
                except Exception:
                    pass
                raise UiaError("UI Automation helper exited" + (f": {err}" if err else ""))
            try:
                resp = json.loads(line)
            except json.JSONDecodeError:
                raise UiaError(f"UI Automation helper sent invalid JSON: {line[:120]!r}") from None
            if not isinstance(resp, dict):
                raise UiaError("UI Automation helper sent a non-object response")
            return resp

    # ------------------------------------------------------------------ element API
    def _target(self) -> dict:
        req: dict = {"app": self.app}
        if self.pid:
            req["pid"] = self.pid
        if self.hwnd:
            req["hwnd"] = self.hwnd
        return req

    def probe(self) -> dict:
        resp = self._call({"op": "probe", **self._target()})
        if not resp.get("ok"):
            raise UiaError(str(resp.get("error") or f"target app {self.app!r} was not found"))
        self.window = resp
        if resp.get("hwnd"):
            self.hwnd = int(resp["hwnd"])
        return resp

    def _mapping(self, width: int, height: int):
        from .mapping import Mapping

        frame = self.ring.newest() if self.ring is not None else None
        if frame is not None and frame.width == width and frame.height == height:
            return Mapping.for_frame(frame)
        d = (frame.display if frame is not None else None) or self.display
        if d is not None:
            return Mapping(width, height, d.x, d.y, d.width_pt, d.height_pt, d.display_id)
        return Mapping(width, height, 0.0, 0.0, float(width), float(height), 0)

    def read_table(self, seq: int, width: int, height: int) -> ElementTable:
        resp = self._call({"op": "table", **self._target()})
        if not resp.get("ok"):
            raise UiaError(str(resp.get("error") or "UI Automation table read failed"))
        self.window = resp.get("window") or self.window
        mapping = self._mapping(width, height)
        sw, sh = max(1, mapping.shot_w), max(1, mapping.shot_h)
        pw, ph = max(1e-6, mapping.width_pt), max(1e-6, mapping.height_pt)

        def shot(gx: float, gy: float) -> tuple[float, float]:
            lx = min(max(gx - mapping.origin_x, 0.0), pw)
            ly = min(max(gy - mapping.origin_y, 0.0), ph)
            return lx * sw / pw, ly * sh / ph

        raw = []
        for e in resp.get("elements") or []:
            left, top = float(e.get("x", 0)), float(e.get("y", 0))
            right, bottom = left + float(e.get("w", 0)), top + float(e.get("h", 0))
            x0, y0 = shot(left, top)
            x1, y1 = shot(right, bottom)
            item = {
                "n": int(e["n"]), "role": e.get("role") or "AXGroup",
                "x": int(round(x0)), "y": int(round(y0)),
                "w": max(1, int(round(x1 - x0))), "h": max(1, int(round(y1 - y0))),
            }
            for k in ("title", "label", "placeholder", "id", "value"):
                v = e.get(k)
                if isinstance(v, str) and v:
                    item[k] = v
            if e.get("enabled") is False:
                item["enabled"] = False
            raw.append(item)
        payload = {
            "table": str(resp.get("table") or "uia")[:64], "frame_seq": int(seq),
            "frame": [int(width), int(height)], "elements": raw, "truncated": False,
        }
        table = parse_table(payload)
        table.frame_seq = int(seq)
        self._latest = table
        return table

    async def wait_for(self, seq: int, width: int, height: int, timeout: float = 0.3) -> ElementTable | None:
        try:
            table = await asyncio.to_thread(self.read_table, seq, width, height)
            self.last_error = None
            return table
        except Exception as exc:
            self.last_error = str(exc)[:300]
            return None

    def for_frame(self, width: int, height: int) -> ElementTable | None:
        t = self._latest
        return t if t is not None and t.fits(width, height) else None

    # ------------------------------------------------------------------- action API
    def act(self, verb: str, n: int, text: str | None = None, *, direction: str | None = None,
            count: int = 1, force_raw: bool = False) -> str:
        req = {"op": "act", "verb": verb, "n": int(n)}
        if text is not None:
            req["text"] = text
        if verb == "el_scroll":
            req["direction"] = direction or "down"
            req["count"] = int(count)
        if force_raw:
            req["force_raw"] = True  # tests: skip UIA patterns and exercise raw window messages
        resp = self._call(req)
        if not resp.get("ok"):
            raise UiaError(str(resp.get("error") or "UI Automation action failed")[:300])
        return str(resp.get("via") or "")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write('{"op": "quit"}\n')
                proc.stdin.flush()
                proc.wait(timeout=1.5)
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
