"""Windows Background mode: UIA element tables, element actions, and the pointer lockout (offline)."""
import asyncio
from types import SimpleNamespace

import pytest

from freefall.act.executor import Executor
from freefall.act.uia_win import WindowsUia
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.elements import parse_table
from freefall.types import DisplayGeometry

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


def test_uia_act_error_and_probe_failure_are_reported():
    uia = WindowsUia("nope")
    uia._call = lambda req, timeout=None: {"ok": False, "error": "no running process named 'nope'"}
    from freefall.act.uia_win import UiaError
    with pytest.raises(UiaError, match="no running process"):
        uia.probe()
    uia._call = lambda req, timeout=None: {"ok": False, "error": "stale_target: element #1 is gone"}
    with pytest.raises(UiaError, match="stale_target"):
        uia.act("el_press", 1)
