"""Headless Chrome over the DevTools Protocol for `freefall run --mode browser`.

The browser runs with its own temporary profile and no visible window, so the
user can keep working in their own browser. Frames are page screenshots;
scroll/click/type/press commands are sent through CDP (never OS input).
"""
from __future__ import annotations

import base64
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from typing import Any

from PIL import Image

from ..capture.gate import downscale
from ..types import DisplayGeometry


class CdpError(RuntimeError):
    pass


def find_chrome() -> str:
    env = os.environ.get("FREEFALL_CHROME")
    candidates: list[str | None] = [env] if env else []
    if sys.platform == "win32":
        for root in (os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                     os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                     os.environ.get("LOCALAPPDATA", "")):
            if root:
                candidates.append(os.path.join(root, "Google", "Chrome", "Application", "chrome.exe"))
    for name in ("google-chrome", "chrome", "chromium", "chromium-browser", "msedge", "microsoft-edge"):
        candidates.append(shutil.which(name))
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    raise CdpError("Chrome/Chromium not found; install Google Chrome or set FREEFALL_CHROME to chrome.exe")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


SPECIAL_KEYS: dict[str, tuple[str, str, int, str | None]] = {
    "end": ("End", "End", 35, None),
    "home": ("Home", "Home", 36, None),
    "pagedown": ("PageDown", "PageDown", 34, None),
    "pageup": ("PageUp", "PageUp", 33, None),
    "space": (" ", "Space", 32, " "),
    "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, None),
    "escape": ("Escape", "Escape", 27, None),
    "backspace": ("Backspace", "Backspace", 8, None),
    "forwarddelete": ("Delete", "Delete", 46, None),
    "delete": ("Delete", "Delete", 46, None),
    "left": ("ArrowLeft", "ArrowLeft", 37, None),
    "up": ("ArrowUp", "ArrowUp", 38, None),
    "right": ("ArrowRight", "ArrowRight", 39, None),
    "down": ("ArrowDown", "ArrowDown", 40, None),
}
PUNCT_KEYS: dict[str, tuple[str, int]] = {
    "=": ("Equal", 187), "-": ("Minus", 189), ".": ("Period", 190), "/": ("Slash", 191),
    ",": ("Comma", 188), ";": ("Semicolon", 186), "'": ("Quote", 222), "[": ("BracketLeft", 219),
    "]": ("BracketRight", 221), "\\": ("Backslash", 220), "`": ("Backquote", 192),
}
MOD_BITS = {"option": 1, "control": 2, "cmd": 4, "shift": 8}  # CDP modifiers: Alt, Ctrl, Meta, Shift
MOD_ALIASES = {"alt": "option", "ctrl": "control", "meta": "cmd", "command": "cmd", "win": "cmd", "super": "cmd"}
SCROLL_KEYS = {"end", "home", "pagedown", "pageup", "space", "up", "down", "left", "right"}
BUTTONS = {"left": (1, 1), "right": (2, 2), "middle": (4, 4)}  # CDP button id, buttons bitmask while pressed


def key_spec(name: str, *, shift: bool = False, printable: bool = True) -> tuple[str, str, int, str | None]:
    """Canonical Freefall key name -> (key, code, windowsVirtualKeyCode, text to insert)."""
    if name in SPECIAL_KEYS:
        key, code, vk, text = SPECIAL_KEYS[name]
        return key, code, vk, (text if printable else None)
    if len(name) == 1:
        if name.isalpha():
            upper = name.upper()
            text = (upper if shift else name.lower()) if printable else None
            return (upper if shift else name.lower()), f"Key{upper}", ord(upper), text
        if name.isdigit():
            return name, f"Digit{name}", ord(name), (name if printable else None)
        if name in PUNCT_KEYS:
            code, vk = PUNCT_KEYS[name]
            return name, code, vk, (name if printable else None)
    raise ValueError(f"key {name!r} is not supported in browser mode")


class CdpBrowser:
    """Backend/capturer for a headless Chrome page controlled over CDP."""

    name = "cdp"

    def __init__(self, url: str, *, width: int = 1440, height: int = 900, timeout: float = 25.0) -> None:
        self.url = url
        self.width, self.height = int(width), int(height)
        self.timeout = timeout
        self.viewport = (self.width, self.height)
        self.geometry = DisplayGeometry(1, 0.0, 0.0, float(width), float(height), 1.0, True)
        self._proc: subprocess.Popen | None = None
        self._ws = None
        self._profile: str | None = None
        self._port: int | None = None
        self._msg_id = 0
        self._lock = threading.RLock()

    # ------------------------------------------------------------- lifecycle
    def start(self) -> dict:
        exe = find_chrome()
        self._port = _free_port()
        self._profile = tempfile.mkdtemp(prefix="freefall-cdp-")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        args = [
            exe, "--headless=new", f"--user-data-dir={self._profile}", "--no-first-run",
            "--no-default-browser-check", "--disable-sync", "--disable-extensions", "--disable-background-networking",
            "--disable-component-update", "--disable-features=Translate,ChromeSignin", "--disable-gpu",
            "--force-device-scale-factor=1", f"--window-size={self.width},{self.height}",
            f"--remote-debugging-port={self._port}", "--remote-allow-origins=*", "--new-window", self.url,
        ]
        self._proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, creationflags=flags)
        deadline = time.monotonic() + self.timeout
        ws_url = None
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                raise CdpError(f"Chrome exited early (code {self._proc.returncode})")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self._port}/json", timeout=1) as resp:
                    targets = json.load(resp)
            except Exception:
                time.sleep(0.2)
                continue
            pages = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
            if pages:
                ws_url = pages[0]["webSocketDebuggerUrl"]
                break
            time.sleep(0.2)
        if not ws_url:
            self.close()
            raise CdpError("Chrome did not expose a page target over CDP")
        try:
            self._connect(ws_url)
            self._wait_loaded()
            try:
                vp = json.loads(self.eval("JSON.stringify({w: window.innerWidth, h: window.innerHeight})"))
                if int(vp.get("w", 0)) > 0 and int(vp.get("h", 0)) > 0:
                    self.viewport = (int(vp["w"]), int(vp["h"]))
                    self.geometry.width_pt, self.geometry.height_pt = float(self.viewport[0]), float(self.viewport[1])
            except Exception:
                pass
        except Exception:
            self.close()
            raise
        return {"url": self.url, "viewport": self.viewport, "title": self.title()}

    def _connect(self, ws_url: str) -> None:
        from websockets.sync.client import connect

        kwargs: dict[str, Any] = {"open_timeout": 10, "close_timeout": 1, "max_size": 64 << 20}
        try:
            self._ws = connect(ws_url, proxy=None, **kwargs)
        except TypeError:
            self._ws = connect(ws_url, **kwargs)

    def _wait_loaded(self) -> None:
        deadline = time.monotonic() + self.timeout
        wants_http = self.url.startswith(("http://", "https://"))
        while time.monotonic() < deadline:
            try:
                st = json.loads(self.eval("JSON.stringify({ready: document.readyState, url: location.href})"))
                if st.get("ready") == "complete" and (not wants_http or str(st.get("url", "")).startswith(("http://", "https://"))):
                    return
            except Exception:
                pass
            time.sleep(0.2)
        raise CdpError(f"page did not finish loading within {self.timeout:.0f}s: {self.url}")

    def close(self) -> None:
        with self._lock:
            ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                if sys.platform == "win32":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=8,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                else:
                    proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self._profile:
            shutil.rmtree(self._profile, ignore_errors=True)
            self._profile = None

    # ------------------------------------------------------------------- CDP
    def _call(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
        with self._lock:
            if self._ws is None:
                raise CdpError("browser is not running")
            self._msg_id += 1
            msg_id = self._msg_id
            try:
                self._ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
            except Exception as exc:
                raise CdpError(f"CDP send failed: {exc}") from None
            end = time.monotonic() + (timeout or 15.0)
            while True:
                left = end - time.monotonic()
                if left <= 0:
                    raise CdpError(f"CDP {method} timed out")
                try:
                    raw = self._ws.recv(timeout=left)
                except Exception as exc:
                    raise CdpError(f"CDP {method} failed: {exc}") from None
                try:
                    data = json.loads(raw)
                except Exception:
                    continue
                if data.get("id") != msg_id:
                    continue  # a CDP event or an older reply
                if "error" in data:
                    err = data["error"]
                    raise CdpError(f"CDP {method}: {err.get('message', err) if isinstance(err, dict) else err}")
                return data.get("result") or {}

    def eval(self, expression: str, *, await_promise: bool = False, timeout: float | None = None) -> Any:
        res = self._call("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                              "awaitPromise": await_promise}, timeout=timeout)
        if res.get("exceptionDetails"):
            detail = res["exceptionDetails"]
            text = detail.get("text") or (detail.get("exception") or {}).get("description") or "JS exception"
            raise CdpError(str(text)[:200])
        return (res.get("result") or {}).get("value")

    def _scroll_js(self, body: str) -> None:
        expr = (f"(() => {{ {body}; return new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(true)))); }})()")
        self._call("Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True}, timeout=10)

    def title(self) -> str:
        try:
            return str(self.eval("document.title") or "")
        except Exception:
            return ""

    # --------------------------------------------------------------- capture
    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        res = self._call("Page.captureScreenshot", {"format": "png", "fromSurface": True,
                                                    "captureBeyondViewport": False}, timeout=15)
        data = res.get("data")
        if not data:
            raise CdpError("Chrome returned an empty screenshot")
        try:
            img = Image.open(io.BytesIO(base64.b64decode(data))).convert("RGB")
        except Exception as exc:
            raise CdpError(f"bad screenshot from Chrome: {exc}") from None
        return downscale(img, max_edge)

    # -------------------------------------------------------------- commands
    def _mapping(self, frame):
        from .mapping import Mapping

        if frame is not None:
            return Mapping.for_frame(frame)
        return Mapping(self.viewport[0], self.viewport[1], 0.0, 0.0, float(self.viewport[0]),
                       float(self.viewport[1]), 0)

    def _mouse(self, kind: str, x: float, y: float, **extra: Any) -> None:
        params = {"type": kind, "x": round(float(x), 2), "y": round(float(y), 2), **extra}
        self._call("Input.dispatchMouseEvent", params, timeout=10)

    def _click(self, x: float, y: float, button: str, count: int) -> None:
        button_id, mask = BUTTONS.get(button, BUTTONS["left"])
        self._mouse("mouseMoved", x, y, button="none", buttons=0)
        count = max(1, min(3, int(count)))
        for c in range(1, count + 1):
            self._mouse("mousePressed", x, y, button=button, buttons=mask, clickCount=c)
            self._mouse("mouseReleased", x, y, button=button, buttons=0, clickCount=c)

    def _press(self, keys: list[str]) -> None:
        mods, main = 0, None
        for raw in keys:
            k = MOD_ALIASES.get(str(raw).lower(), str(raw).lower())
            if k in MOD_BITS:
                mods |= MOD_BITS[k]
            else:
                main = k
        if main is None:
            raise ValueError("press needs a key plus optional modifiers")
        if mods == 0 and main in SCROLL_KEYS:
            self._scroll_key(main)
            return
        printable = not (mods & (1 | 2 | 4))
        key, code, vk, text = key_spec(main, shift=bool(mods & 8), printable=printable)
        base = {"key": key, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": mods}
        if text:
            self._call("Input.dispatchKeyEvent", {"type": "keyDown", **base, "text": text, "unmodifiedText": text})
        else:
            self._call("Input.dispatchKeyEvent", {"type": "rawKeyDown", **base})
        self._call("Input.dispatchKeyEvent", {"type": "keyUp", **base})

    def _scroll_key(self, name: str) -> None:
        if name == "end":
            body = "window.scrollTo({top: document.documentElement.scrollHeight, left: window.scrollX, behavior: 'instant'})"
        elif name == "home":
            body = "window.scrollTo({top: 0, left: window.scrollX, behavior: 'instant'})"
        elif name in ("pagedown", "space"):
            body = "window.scrollBy({top: Math.round(window.innerHeight * 0.9), behavior: 'instant'})"
        elif name == "pageup":
            body = "window.scrollBy({top: -Math.round(window.innerHeight * 0.9), behavior: 'instant'})"
        elif name == "down":
            body = "window.scrollBy({top: 120, behavior: 'instant'})"
        elif name == "up":
            body = "window.scrollBy({top: -120, behavior: 'instant'})"
        elif name == "right":
            body = "window.scrollBy({left: 120, behavior: 'instant'})"
        else:  # left
            body = "window.scrollBy({left: -120, behavior: 'instant'})"
        self._scroll_js(body)

    def execute_command(self, cmd, frame) -> None:
        """Run one parsed Freefall input command against the page via CDP."""
        verb, a = cmd.verb, cmd.args
        mapping = self._mapping(frame)
        if verb in {"move", "click", "double", "drag"}:
            if frame is None:
                raise CdpError("no page frame yet; wait for a screenshot")
        if verb == "move":
            x, y = mapping.to_global(a["x"], a["y"])
            self._mouse("mouseMoved", x, y, button="none", buttons=0)
        elif verb == "click":
            x, y = mapping.to_global(a["x"], a["y"])
            self._click(x, y, a.get("button", "left"), a.get("count", 1))
        elif verb == "double":
            x, y = mapping.to_global(a["x"], a["y"])
            self._click(x, y, "left", 2)
        elif verb == "drag":
            x1, y1 = mapping.to_global(a["x1"], a["y1"])
            x2, y2 = mapping.to_global(a["x2"], a["y2"])
            self._mouse("mouseMoved", x1, y1, button="none", buttons=0)
            self._mouse("mousePressed", x1, y1, button="left", buttons=1, clickCount=1)
            for i in range(1, 6):
                t = i / 5
                self._mouse("mouseMoved", x1 + (x2 - x1) * t, y1 + (y2 - y1) * t, button="left", buttons=1)
            self._mouse("mouseReleased", x2, y2, button="left", buttons=0, clickCount=1)
        elif verb == "scroll":
            dx, dy = mapping.scale_delta(a["dx"], a["dy"])
            if round(dx, 3) or round(dy, 3):
                self._scroll_js(f"window.scrollBy({{left: {round(float(dx), 2)}, top: {round(float(dy), 2)}, behavior: 'instant'}})")
        elif verb == "type":
            text = a.get("text") or ""
            if text:
                self._call("Input.insertText", {"text": text}, timeout=10)
        elif verb == "press":
            self._press(list(a.get("keys") or []))
        elif verb in {"hold", "release"}:
            raise ValueError("hold/release are not supported in browser mode; use press KEY+KEY or type")
        else:
            raise ValueError(f"command {verb!r} is not supported in browser mode")
