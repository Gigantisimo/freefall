"""Windows Background mode: UIA element tables, element actions, and the pointer lockout (offline)."""
import asyncio
from types import SimpleNamespace

import pytest

from freefall.act.cdp_browser import CdpBrowser, key_spec
from freefall.act.executor import Executor
from freefall.act.uia_win import WindowsUia
from freefall.clock import SessionClock
from freefall.commands import Command, Rejected, parse_line
from freefall.elements import parse_table
from freefall.types import DisplayGeometry, Frame

W, H = 100, 80
TABLE = parse_table({
    "table": "t1", "frame_seq": 3, "frame": [W, H],
    "elements": [
        {"n": 1, "role": "AXTextField", "placeholder": "Name", "id": "name", "x": 4, "y": 4, "w": 60, "h": 16},
        {"n": 2, "role": "AXButton", "title": "Save", "id": "save", "x": 70, "y": 4, "w": 24, "h": 16},
    ],
})


class FakeBackend:
    def __init__(self, fail=None):
        self.calls, self.fail, self.events = [], fail, []

    def post(self, event):
        self.events.append(event)

    def act(self, verb, n, text=None):
        self.calls.append((verb, n, text))
        if self.fail:
            raise RuntimeError(self.fail)
        return "InvokePattern"


def run(executor, cmd):
    return asyncio.run(executor.execute(cmd, None))


def test_element_commands_go_to_the_element_backend_not_the_pointer():
    fake = FakeBackend()
    ex = Executor(FakeBackend(), SessionClock(), live=True, element_backend=fake, background=True)
    r = run(ex, parse_line("press #2", elements=TABLE))
    assert r.error is None and r.injected is True and r.events == []
    r = run(ex, parse_line('type #1 "hello"', elements=TABLE))
    assert r.error is None and r.injected is True
    r = run(ex, parse_line("focus #1", elements=TABLE))
    assert r.error is None
    assert fake.calls == [("el_press", 2, None), ("el_type", 1, "hello"), ("el_focus", 1, None)]
    assert fake.events == []  # nothing was posted as mouse/keyboard input


def test_dry_run_element_commands_are_planned_but_not_executed():
    fake = FakeBackend()
    ex = Executor(FakeBackend(), SessionClock(), live=False, element_backend=fake, background=True)
    r = run(ex, parse_line("press #2", elements=TABLE))
    assert r.error is None and r.injected is False and fake.calls == []


def test_element_backend_error_is_reported_for_feedback():
    fake = FakeBackend(fail="stale_target: element #2 changed name; read a new table")
    ex = Executor(FakeBackend(), SessionClock(), live=True, element_backend=fake, background=True)
    r = run(ex, parse_line("press #2", elements=TABLE))
    assert r.error and "stale_target" in r.error and r.injected is False


def test_element_commands_still_require_a_backend():
    for background in (True, False):
        ex = Executor(FakeBackend(), SessionClock(), live=True, background=background)
        r = run(ex, parse_line("press #2", elements=TABLE))
        assert r.error == "element commands need a client with an element table"


def test_background_mode_refuses_pointer_and_keyboard_but_allows_element_actions():
    fake_backend, fake_elements = FakeBackend(), FakeBackend()
    ex = Executor(fake_backend, SessionClock(), live=True, element_backend=fake_elements, background=True)
    for line, args in [("click 10 20", None), ("move 5 5", None), ('type "hello"', None),
                       ("press return", None), ("scroll 10 10 0 3", None), ("drag 1 1 5 5", None),
                       ("hold control", None), ("release control", None)]:
        r = run(ex, parse_line(line, **({"elements": TABLE} if args else {})))
        assert r.error and "background mode" in r.error, line
    assert fake_backend.events == [] and fake_elements.calls == []
    # The model can still talk to the user and wait.
    assert run(ex, parse_line('say "hi"')).error is None
    assert run(ex, parse_line('type #1 "x"', elements=TABLE)).error is None
    assert fake_elements.calls == [("el_type", 1, "x")]


def test_uia_table_maps_screen_rects_into_frame_pixels_and_drops_off_frame():
    frame = SimpleNamespace(width=1280, height=720, display=DisplayGeometry(1, 0.0, 0.0, 1920.0, 1080.0, 1.0, True))
    uia = WindowsUia("calc", ring=SimpleNamespace(newest=lambda: frame))
    seen = []

    def fake_call(req, timeout=None):
        seen.append(req)
        return {
            "ok": True, "table": "tbl-9", "window": {"title": "Calculator", "hwnd": 1},
            "elements": [
                {"n": 1, "role": "AXButton", "title": "OK", "id": "ok", "x": 960, "y": 540, "w": 192, "h": 108,
                 "enabled": True},
                {"n": 2, "role": "AXTextField", "title": "", "placeholder": "Name", "id": "name", "x": 0, "y": 0,
                 "w": 150, "h": 75, "enabled": True, "value": "hello"},
                {"n": 3, "role": "AXButton", "title": "off-frame", "x": 3000, "y": 3000, "w": 20, "h": 20},
            ],
        }

    uia._call = fake_call
    table = uia.read_table(seq=7, width=1280, height=720)
    assert table.table == "tbl-9" and table.frame_seq == 7 and (table.width, table.height) == (1280, 720)
    assert set(table.elements) == {1, 2}  # #3 lands outside the frame and is dropped
    assert table.elements[1]["x"] == 640 and table.elements[1]["y"] == 360
    assert table.elements[1]["w"] == 128 and table.elements[1]["h"] == 72
    assert "button \"OK\" @704,396" in table.lines("pixels")[0]
    assert uia.for_frame(1280, 720) is table and uia.for_frame(100, 100) is None
    assert seen[0] == {"op": "table", "app": "calc"}

    def fake_act(req, timeout=None):
        seen.append(req)
        return {"ok": True, "via": "ValuePattern"}

    uia._call = fake_act
    assert uia.act("el_type", 2, "hi") == "ValuePattern"
    assert seen[-1] == {"op": "act", "verb": "el_type", "n": 2, "text": "hi"}


def test_scroll_element_lines_parse_against_the_table():
    p = parse_line("scroll #2 down", elements=TABLE)
    assert isinstance(p, Command) and p.verb == "el_scroll"
    assert (p.args["el"], p.args["direction"], p.args["count"], p.args["table"]) == (2, "down", 1, "t1")
    p = parse_line("scroll #2 UP 3", elements=TABLE)
    assert p.verb == "el_scroll" and p.args["direction"] == "up" and p.args["count"] == 3 and p.raw == "scroll #2 up 3"
    assert parse_line("scroll #1 left 10", elements=TABLE).args["direction"] == "left"
    for line, why in [("scroll #2 sideways", "up, down, left or right"), ("scroll #2 down 0", "1 to 10"),
                      ("scroll #2 down 11", "1 to 10"), ("scroll #2 down two", "1 to 10")]:
        p = parse_line(line, elements=TABLE)
        assert isinstance(p, Rejected) and why in p.reason, (line, p)
    assert "no element #9" in parse_line("scroll #9 down", elements=TABLE).reason
    assert "no element table" in parse_line("scroll #2 down", elements=None).reason
    # Numeric pixel scrolling is unchanged.
    s = parse_line("scroll 10 20 0 800", width=100, height=80)
    assert s.verb == "scroll" and s.args["dy"] == 800


def test_scroll_element_commands_reach_the_element_backend():
    class ScrollBackend(FakeBackend):
        def act(self, verb, n, text=None, **kw):
            self.kwargs = kw
            return super().act(verb, n, text)

    fake = ScrollBackend()
    ex = Executor(FakeBackend(), SessionClock(), live=True, element_backend=fake, background=True)
    r = run(ex, parse_line("scroll #2 down 3", elements=TABLE))
    assert r.error is None and r.injected is True and fake.calls == [("el_scroll", 2, None)]
    assert fake.kwargs == {"direction": "down", "count": 3}


def test_direct_backend_handles_input_commands_instead_of_os_events():
    class Direct:
        def __init__(self):
            self.calls = []

        def execute_command(self, cmd, frame):
            self.calls.append(cmd.verb)

    direct = Direct()
    ex = Executor(FakeBackend(), SessionClock(), live=True, direct_backend=direct)
    r = run(ex, parse_line("click 10 20"))
    assert r.error is None and r.injected is True and direct.calls == ["click"]
    dry = Executor(FakeBackend(), SessionClock(), live=False, direct_backend=direct)
    r = run(dry, parse_line('type "hello"'))
    assert r.error is None and r.injected is False and direct.calls == ["click"]


def test_cdp_browser_maps_frame_commands_to_css_pixels():
    browser = CdpBrowser("https://example.test/", width=1280, height=720)
    calls = []

    def fake_call(method, params=None, timeout=None):
        calls.append((method, params or {}))
        return {}

    browser._call = fake_call
    frame = Frame(jpeg=b"", width=640, height=360, t=0.0, display=DisplayGeometry(1, 0.0, 0.0, 1280.0, 720.0, 1.0, True))
    browser.execute_command(parse_line("scroll 320 180 0 400", width=640, height=360), frame)
    method, params = calls[-1]
    assert method == "Runtime.evaluate" and "top: 800" in params["expression"]
    calls.clear()
    browser.execute_command(parse_line("click 320 180", width=640, height=360), frame)
    pressed = [p for m, p in calls if m == "Input.dispatchMouseEvent" and p["type"] == "mousePressed"]
    assert pressed and pressed[0]["x"] == 641.0 and pressed[0]["y"] == 361.0 and pressed[0]["button"] == "left"
    calls.clear()
    browser.execute_command(parse_line("press end"), frame)
    assert "scrollTo" in calls[-1][1]["expression"]
    calls.clear()
    browser.execute_command(parse_line('type "привет"'), frame)
    assert calls == [("Input.insertText", {"text": "привет"})]
    calls.clear()
    browser.execute_command(parse_line("press control+a"), frame)
    kinds = [(m, p["type"], p["modifiers"]) for m, p in calls]
    assert kinds == [("Input.dispatchKeyEvent", "rawKeyDown", 2), ("Input.dispatchKeyEvent", "keyUp", 2)]
    with pytest.raises(ValueError, match="hold/release"):
        browser.execute_command(parse_line("hold control"), frame)


def test_cdp_key_spec_maps_common_keys():
    assert key_spec("end")[:3] == ("End", "End", 35)
    assert key_spec("a")[:3] == ("a", "KeyA", 65) and key_spec("a")[3] == "a"
    assert key_spec("a", printable=False)[3] is None
    with pytest.raises(ValueError):
        key_spec("f13")


def test_uia_act_scroll_request_and_hwnd_targeting():
    seen = []

    def fake_call(req, timeout=None):
        seen.append(req)
        if req["op"] == "table":
            return {"ok": True, "table": "t1", "window": {"title": "W", "hwnd": 77},
                    "elements": [{"n": 1, "role": "AXScrollArea", "title": "Page", "x": 0, "y": 0, "w": 100, "h": 100}]}
        if req["op"] == "probe":
            return {"ok": True, "title": "W", "hwnd": 77}
        return {"ok": True, "via": "ScrollPattern"}

    uia = WindowsUia("chrome", hwnd=0x4D, pid=1234)
    uia._call = fake_call
    frame = SimpleNamespace(width=100, height=100, display=DisplayGeometry(1, 0.0, 0.0, 100.0, 100.0, 1.0, True))
    uia.ring = SimpleNamespace(newest=lambda: frame)
    uia.probe()
    assert seen[0] == {"op": "probe", "app": "chrome", "pid": 1234, "hwnd": 77}
    table = uia.read_table(seq=2, width=100, height=100)
    assert table.elements[1]["role"] == "AXScrollArea"
    assert seen[1]["op"] == "table" and seen[1]["pid"] == 1234 and seen[1]["hwnd"] == 77
    assert uia.act("el_scroll", 1, direction="down", count=2) == "ScrollPattern"
    assert seen[-1] == {"op": "act", "verb": "el_scroll", "n": 1, "direction": "down", "count": 2}


def test_uia_act_force_raw_sends_the_flag_for_raw_window_message_tests():
    seen = []

    def fake_call(req, timeout=None):
        seen.append(req)
        return {"ok": True, "via": "raw:WM_SETTEXT"}

    uia = WindowsUia("app")
    uia._call = fake_call
    assert uia.act("el_type", 3, "hello", force_raw=True) == "raw:WM_SETTEXT"
    assert seen[-1] == {"op": "act", "verb": "el_type", "n": 3, "text": "hello", "force_raw": True}
    uia.act("el_press", 4)
    assert "force_raw" not in seen[-1]


def test_wgc_backend_reports_missing_optional_extra(monkeypatch):
    import freefall.act.wgc_win as wgc
    from freefall.act.wgc_win import WgcError, WgcWindowBackend

    def missing():
        raise WgcError('Windows.Graphics.Capture needs the optional WinRT packages: pip install -e ".[wgc]"')

    monkeypatch.setattr(wgc, "_load_winrt", missing)
    b = WgcWindowBackend(123)
    try:
        with pytest.raises(WgcError, match="optional WinRT packages"):
            b.grab(DisplayGeometry(1, 0.0, 0.0, 100.0, 100.0, 1.0, True), 1280)
    finally:
        b.close()


def test_uia_act_error_and_probe_failure_are_reported():
    uia = WindowsUia("nope")
    uia._call = lambda req, timeout=None: {"ok": False, "error": "no running process named 'nope'"}
    from freefall.act.uia_win import UiaError
    with pytest.raises(UiaError, match="no running process"):
        uia.probe()
    uia._call = lambda req, timeout=None: {"ok": False, "error": "stale_target: element #1 is gone"}
    with pytest.raises(UiaError, match="stale_target"):
        uia.act("el_press", 1)
