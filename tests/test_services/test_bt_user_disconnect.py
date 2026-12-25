"""T10: «Desconectar» is a user decision — it must survive polls, restarts,
boot reconnect and the monitor's retry loop until someone presses
«Conectar»/«Emparejar» again.

Hardware-free: real BtDeviceStore on tmp_path, doubles for the bus and the
audio router, fake clocks/sleeps and events only — no fixed pauses, no
pactl, no bluetoothctl, no real D-Bus (PELIGRO).
"""

import asyncio
import json
from pathlib import Path

import pytest

from app.bt_boot_reconnect import run_once
from app.services import bt_audio
from app.services.bt_manager import RealBtManager
from app.services.bt_monitor import BtMonitor
from app.services.bt_store import BtDeviceStore

# Save the REAL _run_pactl at import time: the conftest autouse fixture
# replaces the module attribute for every test (PELIGRO), but the timeout
# test below exercises the real function with the subprocess seam swapped.
_REAL_RUN_PACTL = bt_audio._run_pactl

SPEAKER_MAC = "AA:BB:CC:00:11:22"
PRINTER_MAC = "04:68:74:2F:17:5C"


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class _FakeManager:
    """Bus-free manager double: records connect/disconnect calls.

    ``connect_hook`` (an async callable) is awaited INSIDE connect so a test
    can hold a connect attempt open while simulating a user disconnect.
    """

    def __init__(self, store: BtDeviceStore) -> None:
        self._store = store
        self.connect_calls: list[tuple] = []
        self.disconnect_calls: list = []
        self.connect_ok = True
        self.connect_hook = None

    async def get_last_speaker(self):
        return self._store.get_last_speaker()

    async def connect(self, mac, user=False):
        self.connect_calls.append((mac, user))
        if self.connect_hook is not None:
            await self.connect_hook()
        return {"ok": self.connect_ok}

    async def disconnect(self, mac=None):
        self.disconnect_calls.append(mac)
        return {"ok": True}

    async def is_connected(self, mac):
        return False


class _RouteSpy:
    """Audio router double recording bt/wired calls with queued outcomes.

    ``wired_results`` queues per-call outcomes: a bool is returned, an
    exception instance is raised. Default outcome: True.
    """

    def __init__(self) -> None:
        self.bt_calls: list[str] = []
        self.wired_calls: list = []
        self.wired_results: list = []

    async def route_to_bt(self, mac):
        self.bt_calls.append(mac)
        return True

    async def route_to_wired(self):
        self.wired_calls.append(None)
        if self.wired_results:
            item = self.wired_results.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        return True


class _RouteRecorder:
    """Records calls to a patched bt_audio routing function; returns True."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def __call__(self, *args):
        self.calls.append(args)
        return True


def _seam_returning(value):
    """Async seam double accepting arbitrary args and returning ``value``."""

    async def _stub(*args, **kwargs):
        return value

    return _stub


def _seam_raising(exc):
    """Async seam double accepting arbitrary args and raising ``exc``."""

    async def _stub(*args, **kwargs):
        raise exc

    return _stub


def _make_monitor(store, spy, healthy):
    """A (BtMonitor, _FakeManager) pair over a route spy + mutable probe."""
    mgr = _FakeManager(store)

    async def probe(mac):
        return healthy["v"]

    monitor = BtMonitor(
        manager=mgr,
        route_to_wired=spy.route_to_wired,
        route_to_bt=spy.route_to_bt,
        probe=probe,
    )
    return monitor, mgr


def _seed_store(tmp_path, mac=SPEAKER_MAC, name="JBL"):
    store = BtDeviceStore(tmp_path / "bt.json")
    store.save_last_speaker(name, mac)
    return store


# ---------------------------------------------------------------------------
# 1. (*) User disconnect blocks the monitor: off AND on speaker.
# ---------------------------------------------------------------------------


async def test_user_disconnect_blocks_reconnect_off_and_on(tmp_path):
    """After «Desconectar»: 10 polls with the speaker OFF and 10 with it ON
    must produce zero connect, zero route_to_bt and health_state
    'disconnected' — the mark survives until someone presses Connect/Pair."""
    store = _seed_store(tmp_path)
    store.set_user_disconnected(SPEAKER_MAC, True)
    spy = _RouteSpy()
    healthy = {"v": False}
    monitor, mgr = _make_monitor(store, spy, healthy)

    # 10 polls, speaker OFF.
    for _ in range(10):
        await asyncio.wait_for(monitor.poll_once(), 5)
    assert mgr.connect_calls == []
    assert spy.bt_calls == []
    assert monitor.health_state == "disconnected"
    assert monitor.sink == "wired"

    # 10 polls, speaker ON — the mark still stands.
    healthy["v"] = True
    for _ in range(10):
        await asyncio.wait_for(monitor.poll_once(), 5)
    assert mgr.connect_calls == []
    assert spy.bt_calls == []
    assert monitor.health_state == "disconnected"


# ---------------------------------------------------------------------------
# 2. (*) The mark survives a restart (fresh manager + monitor) and boot.
# ---------------------------------------------------------------------------


async def test_user_disconnect_survives_restart_and_boot(tmp_path):
    store = _seed_store(tmp_path)
    store.set_user_disconnected(SPEAKER_MAC, True)

    # Fresh manager + monitor over the SAME file (reboot).
    spy = _RouteSpy()
    healthy = {"v": True}
    monitor, mgr = _make_monitor(BtDeviceStore(tmp_path / "bt.json"), spy, healthy)
    for _ in range(3):
        await asyncio.wait_for(monitor.poll_once(), 5)
    assert mgr.connect_calls == []
    assert spy.bt_calls == []
    assert monitor.health_state == "disconnected"

    # run_once at boot must not connect either.
    events = []

    def log(event, **kw):
        events.append(event)

    boot_mgr = _FakeManager(BtDeviceStore(tmp_path / "bt.json"))

    async def no_sleep(delay):
        return None

    result = await asyncio.wait_for(
        run_once(boot_mgr, spy.route_to_wired, no_sleep, log=log), 5
    )
    assert result == 0
    assert boot_mgr.connect_calls == []
    assert "bt_boot_user_disconnected" in events


# ---------------------------------------------------------------------------
# 3. An INVOLUNTARY drop still reconnects and routes back to BT.
# ---------------------------------------------------------------------------


async def test_involuntary_disconnect_still_reconnects(tmp_path):
    store = _seed_store(tmp_path)
    spy = _RouteSpy()
    healthy = {"v": True}
    monitor, mgr = _make_monitor(store, spy, healthy)

    # First healthy poll routes to BT.
    await asyncio.wait_for(monitor.poll_once(), 5)
    assert spy.bt_calls == [SPEAKER_MAC]

    # Involuntary drop (NO mark): fallback to wired + retry connect.
    healthy["v"] = False
    await asyncio.wait_for(monitor.poll_once(), 5)
    assert monitor.sink == "wired"
    assert len(mgr.connect_calls) == 1
    # The monitor never passes user=True — that would clear the mark.
    assert mgr.connect_calls[0][1] is False

    # Speaker back: routes to BT again.
    healthy["v"] = True
    await asyncio.wait_for(monitor.poll_once(), 5)
    assert spy.bt_calls == [SPEAKER_MAC, SPEAKER_MAC]
    assert monitor.health_state == "connected"


# ---------------------------------------------------------------------------
# 4. (*) connect(user=True) clears the mark; connect() without user does not;
#     pair clears it. The next healthy poll routes back to BT.
# ---------------------------------------------------------------------------


async def test_connect_user_flag_clears_mark(tmp_path, monkeypatch):
    store = _seed_store(tmp_path)
    store.set_user_disconnected(SPEAKER_MAC, True)
    mgr = RealBtManager(store=store)
    mgr._connect_device = _seam_returning(None)
    monkeypatch.setattr(bt_audio, "route_to_bt", _RouteRecorder())

    # Without user=True the mark must stand.
    res = await asyncio.wait_for(mgr.connect(SPEAKER_MAC), 5)
    assert res["ok"] is True
    assert store.get_last_speaker()["user_disconnected"] is True

    # With user=True the mark is cleared BEFORE connecting.
    res = await asyncio.wait_for(mgr.connect(SPEAKER_MAC, user=True), 5)
    assert res["ok"] is True
    assert "user_disconnected" not in store.get_last_speaker()


async def test_pair_clears_mark(tmp_path, monkeypatch):
    store = _seed_store(tmp_path)
    store.set_user_disconnected(SPEAKER_MAC, True)
    mgr = RealBtManager(store=store)
    mgr._pair_device = _seam_returning(None)
    monkeypatch.setattr(bt_audio, "route_to_bt", _RouteRecorder())

    async def _no_register(bus):
        return None

    monkeypatch.setattr("app.services.bt_manager.register_agent", _no_register)
    res = await asyncio.wait_for(mgr.pair(SPEAKER_MAC, "JBL"), 5)
    assert res["ok"] is True
    assert "user_disconnected" not in store.get_last_speaker()


async def test_after_user_connect_monitor_routes_and_reconnects(tmp_path):
    """Leaving the mark: the first healthy poll routes to BT again and a
    later involuntary drop reconnects as before."""
    store = _seed_store(tmp_path)
    store.set_user_disconnected(SPEAKER_MAC, True)
    spy = _RouteSpy()
    healthy = {"v": True}
    monitor, mgr = _make_monitor(store, spy, healthy)

    # Mark stands: no BT routing, no connect.
    await asyncio.wait_for(monitor.poll_once(), 5)
    assert spy.bt_calls == []
    assert mgr.connect_calls == []

    # User connects (connect(user=True) clears the mark).
    store.set_user_disconnected(SPEAKER_MAC, False)
    await asyncio.wait_for(monitor.poll_once(), 5)
    assert spy.bt_calls == [SPEAKER_MAC]
    assert monitor.sink == "bt"
    assert monitor.health_state == "connected"

    # Later involuntary drop: the monitor reconnects.
    healthy["v"] = False
    await asyncio.wait_for(monitor.poll_once(), 5)
    assert len(mgr.connect_calls) == 1
    assert mgr.connect_calls[0][1] is False


async def test_mock_connect_user_clears_mark():
    """MockBtManager equivalence: disconnect sets the mark, connect(user=True)
    clears it, connect() without user does not."""
    from app.services.bt_manager import MockBtManager

    mgr = MockBtManager()
    await mgr.disconnect()  # target = pre-seeded speaker
    last = await mgr.get_last_speaker()
    assert last["user_disconnected"] is True

    await mgr.connect(SPEAKER_MAC)  # no user: mark stands
    last = await mgr.get_last_speaker()
    assert last["user_disconnected"] is True

    await mgr.connect(SPEAKER_MAC, user=True)
    last = await mgr.get_last_speaker()
    assert "user_disconnected" not in last


# ---------------------------------------------------------------------------
# 5. (*) «Desconectar» pressed while a monitor connect is in flight.
# ---------------------------------------------------------------------------


async def test_disconnect_during_monitor_connect(tmp_path):
    store = _seed_store(tmp_path)
    spy = _RouteSpy()
    healthy = {"v": False}
    monitor, mgr = _make_monitor(store, spy, healthy)

    started = asyncio.Event()
    release = asyncio.Event()

    async def hook():
        started.set()
        await release.wait()

    mgr.connect_hook = hook
    task = asyncio.create_task(monitor.poll_once())
    await asyncio.wait_for(started.wait(), 5)

    # User presses «Desconectar» while the connect is in flight.
    store.set_user_disconnected(SPEAKER_MAC, True)
    release.set()
    await asyncio.wait_for(task, 5)

    # The monitor re-read the speaker after a successful connect, saw the
    # mark and disconnected.
    assert mgr.disconnect_calls == [SPEAKER_MAC]


# ---------------------------------------------------------------------------
# 6. (*) Disconnect during the boot wait: run_once must not reconnect.
# ---------------------------------------------------------------------------


async def test_boot_disconnect_during_wait(tmp_path):
    store = _seed_store(tmp_path)
    mgr = _FakeManager(store)
    mgr.connect_ok = False  # speaker off: boot keeps backing off
    spy = _RouteSpy()
    events = []

    def log(event, **kw):
        events.append(event)

    async def sleep_hook(delay):
        # User presses «Desconectar» while boot waits.
        store.set_user_disconnected(SPEAKER_MAC, True)

    result = await asyncio.wait_for(
        run_once(mgr, spy.route_to_wired, sleep_hook, log=log), 5
    )
    assert result == 0
    # Only the first attempt happened; the marked speaker is never retried.
    assert len(mgr.connect_calls) == 1
    assert "bt_boot_user_disconnected" in events


# ---------------------------------------------------------------------------
# 7. (*) /status: connected_mac only when the monitor says "connected".
# ---------------------------------------------------------------------------


def _status_app():
    """Minimal FastAPI app with only the bt router (no heavy lifespan)."""
    from fastapi import FastAPI

    from app.routers.bt import router

    app = FastAPI()
    app.include_router(router)
    return app


def _status_connected_mac(app, monitor):
    from fastapi.testclient import TestClient

    app.state.bt_monitor = monitor
    with TestClient(app) as c:
        return c.get("/api/bt/status").json()


def _fresh_monitor(tmp_path):
    store = _seed_store(tmp_path)
    spy = _RouteSpy()
    monitor, _ = _make_monitor(store, spy, {"v": True})
    return monitor


def test_status_connected_mac_only_when_connected(tmp_path):
    app = _status_app()

    # No first verdict yet: the initial "connected" attribute reports
    # "unknown" and connected_mac is None.
    monitor = _fresh_monitor(tmp_path)
    assert monitor.health_state == "connected"  # attribute unchanged
    data = _status_connected_mac(app, monitor)
    assert data["health_state"] == "unknown"
    assert data["connected_mac"] is None

    for state in ("wired-fallback", "reconnecting", "disconnected"):
        monitor = _fresh_monitor(tmp_path)
        monitor.health_state = state
        monitor._last_mac = SPEAKER_MAC
        data = _status_connected_mac(app, monitor)
        assert data["connected_mac"] is None, state

    # "connected" with a verdict: the MAC is reported.
    monitor = _fresh_monitor(tmp_path)
    monitor.note_connected(SPEAKER_MAC, "JBL")
    data = _status_connected_mac(app, monitor)
    assert data["health_state"] == "connected"
    assert data["connected_mac"] == SPEAKER_MAC


# ---------------------------------------------------------------------------
# 8. (*) API flow: /connect ok -> /status MAC at once; /disconnect and
#     /forget ok -> None.
# ---------------------------------------------------------------------------


def test_api_connect_disconnect_forget_status(tmp_path):
    app = _status_app()
    monitor = _fresh_monitor(tmp_path)
    app.state.bt_monitor = monitor

    from fastapi.testclient import TestClient

    with TestClient(app) as c:
        r = c.post("/api/bt/connect", json={"mac": SPEAKER_MAC})
        assert r.status_code == 200
        assert r.json() == {"ok": True}
        # /status gives the MAC immediately (no waiting for the next poll).
        data = c.get("/api/bt/status").json()
        assert data["connected_mac"] == SPEAKER_MAC

        r = c.post("/api/bt/disconnect", json={"mac": SPEAKER_MAC})
        assert r.status_code == 200
        assert r.json() == {"ok": True}
        data = c.get("/api/bt/status").json()
        assert data["connected_mac"] is None

        r = c.post("/api/bt/forget", json={"mac": SPEAKER_MAC})
        assert r.status_code == 200
        assert r.json() == {"ok": True}
        data = c.get("/api/bt/status").json()
        assert data["connected_mac"] is None


# ---------------------------------------------------------------------------
# 9. (*) forget: stored speaker -> wired + memory cleared; printer MAC ->
#     nothing touched; DoesNotExist counts as already forgotten.
# ---------------------------------------------------------------------------


async def test_forget_stored_speaker_routes_wired_and_clears(tmp_path, monkeypatch):
    store = _seed_store(tmp_path)
    mgr = RealBtManager(store=store)  # fresh manager, _connected_mac None
    mgr._forget_device = _seam_returning(None)
    wired = _RouteRecorder()
    monkeypatch.setattr(bt_audio, "route_to_wired", wired)

    res = await asyncio.wait_for(mgr.forget(SPEAKER_MAC), 5)
    assert res == {"ok": True}
    assert store.get_last_speaker() is None
    assert wired.calls == [()]


async def test_forget_printer_mac_touches_nothing(tmp_path, monkeypatch):
    """app/routers/printer.py forgets the OLD PRINTER: with another MAC
    neither memory nor audio may be touched."""
    store = _seed_store(tmp_path)
    mgr = RealBtManager(store=store)
    mgr._forget_device = _seam_returning(None)
    wired = _RouteRecorder()
    monkeypatch.setattr(bt_audio, "route_to_wired", wired)

    res = await asyncio.wait_for(mgr.forget(PRINTER_MAC), 5)
    assert res == {"ok": True}
    last = store.get_last_speaker()
    assert last is not None
    assert last["mac"] == SPEAKER_MAC
    assert wired.calls == []


async def test_forget_does_not_exist_counts_as_forgotten(tmp_path, monkeypatch):
    from dbus_fast.errors import DBusError

    store = _seed_store(tmp_path)
    mgr = RealBtManager(store=store)
    mgr._forget_device = _seam_raising(
        DBusError("org.bluez.Error.DoesNotExist", "gone")
    )
    wired = _RouteRecorder()
    monkeypatch.setattr(bt_audio, "route_to_wired", wired)

    res = await asyncio.wait_for(mgr.forget(SPEAKER_MAC), 5)
    assert res == {"ok": True}
    assert store.get_last_speaker() is None
    assert wired.calls == [()]


# ---------------------------------------------------------------------------
# 10. (*) disconnect: NotConnected / UnknownObject count as already
#     disconnected; any other error restores the mark and returns ok False.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "etype",
    [
        "org.bluez.Error.NotConnected",
        "org.freedesktop.DBus.Error.UnknownObject",
    ],
)
async def test_disconnect_already_disconnected_counts_as_ok(
    tmp_path, monkeypatch, etype
):
    from dbus_fast.errors import DBusError

    store = _seed_store(tmp_path)
    mgr = RealBtManager(store=store)
    mgr._disconnect_device = _seam_raising(DBusError(etype, "x"))
    wired = _RouteRecorder()
    monkeypatch.setattr(bt_audio, "route_to_wired", wired)

    res = await asyncio.wait_for(mgr.disconnect(SPEAKER_MAC), 5)
    assert res == {"ok": True}
    # The mark was set BEFORE disconnecting and stays.
    assert store.get_last_speaker()["user_disconnected"] is True
    assert wired.calls == [()]


async def test_disconnect_other_error_restores_mark(tmp_path, monkeypatch):
    from dbus_fast.errors import DBusError

    store = _seed_store(tmp_path)
    mgr = RealBtManager(store=store)
    mgr._disconnect_device = _seam_raising(DBusError("org.bluez.Error.Failed", "x"))
    wired = _RouteRecorder()
    monkeypatch.setattr(bt_audio, "route_to_wired", wired)

    res = await asyncio.wait_for(mgr.disconnect(SPEAKER_MAC), 5)
    assert res["ok"] is False
    # The mark went back to how it was (absent before -> absent after).
    assert "user_disconnected" not in store.get_last_speaker()
    assert wired.calls == []


async def test_disconnect_other_error_restores_previous_mark(tmp_path, monkeypatch):
    """If the mark was ALREADY set, a failed disconnect must not clear it."""
    from dbus_fast.errors import DBusError

    store = _seed_store(tmp_path)
    store.set_user_disconnected(SPEAKER_MAC, True)
    mgr = RealBtManager(store=store)
    mgr._disconnect_device = _seam_raising(DBusError("org.bluez.Error.Failed", "x"))
    monkeypatch.setattr(bt_audio, "route_to_wired", _RouteRecorder())

    res = await asyncio.wait_for(mgr.disconnect(SPEAKER_MAC), 5)
    assert res["ok"] is False
    assert store.get_last_speaker()["user_disconnected"] is True


async def test_disconnect_falls_back_to_stored_speaker(tmp_path, monkeypatch):
    """disconnect() with no argument targets the stored speaker (fresh
    manager, _connected_mac None)."""
    store = _seed_store(tmp_path)
    mgr = RealBtManager(store=store)
    calls = []

    async def _rec(*args, **kwargs):
        calls.append(args)

    mgr._disconnect_device = _rec
    wired = _RouteRecorder()
    monkeypatch.setattr(bt_audio, "route_to_wired", wired)

    res = await asyncio.wait_for(mgr.disconnect(), 5)
    assert res == {"ok": True}
    assert calls and calls[0][1] == SPEAKER_MAC
    assert store.get_last_speaker()["user_disconnected"] is True
    assert wired.calls == [()]


# ---------------------------------------------------------------------------
# Mark-write failures must never block connect/disconnect.
# ---------------------------------------------------------------------------


async def test_mark_write_failure_does_not_block_connect(tmp_path, monkeypatch):
    store = _seed_store(tmp_path)

    def _boom(mac, value):
        raise OSError("disk full")

    monkeypatch.setattr(store, "set_user_disconnected", _boom)
    mgr = RealBtManager(store=store)
    mgr._connect_device = _seam_returning(None)
    monkeypatch.setattr(bt_audio, "route_to_bt", _RouteRecorder())

    res = await asyncio.wait_for(mgr.connect(SPEAKER_MAC, user=True), 5)
    assert res == {"ok": True}


async def test_mark_write_failure_does_not_block_disconnect(tmp_path, monkeypatch):
    store = _seed_store(tmp_path)

    def _boom(mac, value):
        raise OSError("disk full")

    monkeypatch.setattr(store, "set_user_disconnected", _boom)
    mgr = RealBtManager(store=store)
    mgr._disconnect_device = _seam_returning(None)
    wired = _RouteRecorder()
    monkeypatch.setattr(bt_audio, "route_to_wired", wired)

    res = await asyncio.wait_for(mgr.disconnect(SPEAKER_MAC), 5)
    assert res == {"ok": True}
    assert wired.calls == [()]


# ---------------------------------------------------------------------------
# 11. (*) route_to_wired returning False (or raising) must be retried: sink
#     only becomes "wired" when a call actually succeeds.
# ---------------------------------------------------------------------------


async def test_wired_route_false_twice_then_true(tmp_path):
    """Fallen speaker: route_to_wired False, False, True -> called three
    times; sink == 'wired' only after the third."""
    store = _seed_store(tmp_path)
    spy = _RouteSpy()
    spy.wired_results = [False, False, True]
    healthy = {"v": False}
    monitor, mgr = _make_monitor(store, spy, healthy)

    await asyncio.wait_for(monitor.poll_once(), 5)
    assert len(spy.wired_calls) == 1
    assert monitor.sink != "wired"
    assert monitor.health_state == "reconnecting"

    await asyncio.wait_for(monitor.poll_once(), 5)
    assert len(spy.wired_calls) == 2
    assert monitor.sink != "wired"

    await asyncio.wait_for(monitor.poll_once(), 5)
    assert len(spy.wired_calls) == 3
    assert monitor.sink == "wired"
    # The connect retries kept going the whole time.
    assert len(mgr.connect_calls) == 3


async def test_wired_route_false_with_mark_retried(tmp_path):
    """Marked speaker: the wired switch is retried on every poll until it
    succeeds; no connect ever happens."""
    store = _seed_store(tmp_path)
    store.set_user_disconnected(SPEAKER_MAC, True)
    spy = _RouteSpy()
    spy.wired_results = [False, True]
    healthy = {"v": True}
    monitor, mgr = _make_monitor(store, spy, healthy)

    await asyncio.wait_for(monitor.poll_once(), 5)
    assert len(spy.wired_calls) == 1
    assert monitor.sink != "wired"
    assert monitor.health_state == "disconnected"

    await asyncio.wait_for(monitor.poll_once(), 5)
    assert len(spy.wired_calls) == 2
    assert monitor.sink == "wired"
    assert mgr.connect_calls == []


async def test_wired_route_false_after_forget_retried(tmp_path):
    """No remembered speaker (forgotten): route_to_wired only when the sink
    is still 'bt', and retried until it succeeds."""
    store = _seed_store(tmp_path)
    store.clear()
    spy = _RouteSpy()
    spy.wired_results = [False, True]
    healthy = {"v": True}
    monitor, mgr = _make_monitor(store, spy, healthy)
    monitor.sink = "bt"

    await asyncio.wait_for(monitor.poll_once(), 5)
    assert len(spy.wired_calls) == 1
    assert monitor.sink == "bt"  # route failed: stays until it succeeds
    assert monitor.health_state == "disconnected"

    await asyncio.wait_for(monitor.poll_once(), 5)
    assert len(spy.wired_calls) == 2
    assert monitor.sink == "wired"
    assert mgr.connect_calls == []


async def test_wired_route_exception_retried(tmp_path):
    """A raising route_to_wired counts as failure too: sink stays and the
    next poll retries."""
    store = _seed_store(tmp_path)
    spy = _RouteSpy()
    spy.wired_results = [RuntimeError("pactl down"), True]
    healthy = {"v": False}
    monitor, _ = _make_monitor(store, spy, healthy)

    await asyncio.wait_for(monitor.poll_once(), 5)
    assert monitor.sink != "wired"
    assert monitor.health_state == "reconnecting"

    await asyncio.wait_for(monitor.poll_once(), 5)
    assert monitor.sink == "wired"


# ---------------------------------------------------------------------------
# 12. (*) _run_pactl timeout: kill + wait, ("", "timeout", -1).
# ---------------------------------------------------------------------------


async def test_run_pactl_timeout_kills_and_waits(monkeypatch):
    """A pactl that never finishes is killed and awaited; the seam returns
    ("", "timeout", -1). Uses the REAL _run_pactl saved at import time with
    the subprocess seam substituted — no real pactl is ever spawned."""

    class _HangingProc:
        def __init__(self):
            self.killed = False
            self.waited = False

        async def communicate(self):
            await asyncio.Event().wait()  # never finishes

        def kill(self):
            self.killed = True

        async def wait(self):
            self.waited = True

    proc = _HangingProc()

    async def fake_exec(*args, **kwargs):
        return proc

    monkeypatch.setattr(bt_audio.asyncio, "create_subprocess_exec", fake_exec)
    # Shrink the deadline instead of waiting the real 3 s.
    monkeypatch.setattr(bt_audio, "PACTL_TIMEOUT_S", 0.05)

    result = await asyncio.wait_for(_REAL_RUN_PACTL("list", "short", "sinks"), 5)
    assert result == ("", "timeout", -1)
    assert proc.killed is True
    assert proc.waited is True


def test_pactl_timeout_constant():
    assert bt_audio.PACTL_TIMEOUT_S == 3.0


# ---------------------------------------------------------------------------
# 13. (*) BtDeviceStore robustness: corrupt bytes, unreadable file, bad
#     last_speaker shapes -> None. And the mark helpers.
# ---------------------------------------------------------------------------


def test_get_last_speaker_non_utf8_bytes(tmp_path):
    path = tmp_path / "bt.json"
    path.write_bytes(b'{"last_speaker": {"mac": "\xff\xfe"}}')
    assert BtDeviceStore(path).get_last_speaker() is None


def test_get_last_speaker_oserror(tmp_path, monkeypatch):
    """No read permission (simulated OSError) -> None, never raises."""
    path = tmp_path / "bt.json"
    path.write_text('{"last_speaker": {"mac": "AA:BB:CC:00:11:22"}}')
    store = BtDeviceStore(path)

    def _boom(self, *args, **kwargs):
        raise PermissionError("no read permission")

    monkeypatch.setattr(Path, "read_text", _boom)
    assert store.get_last_speaker() is None


def test_get_last_speaker_list_returns_none(tmp_path):
    path = tmp_path / "bt.json"
    path.write_text('{"last_speaker": [1, 2, 3]}')
    assert BtDeviceStore(path).get_last_speaker() is None


def test_get_last_speaker_without_mac_returns_none(tmp_path):
    path = tmp_path / "bt.json"
    path.write_text('{"last_speaker": {"name": "JBL"}}')
    assert BtDeviceStore(path).get_last_speaker() is None


def test_set_user_disconnected_writes_inside_last_speaker(tmp_path):
    store = _seed_store(tmp_path)
    store.set_user_disconnected(SPEAKER_MAC, True)
    data = json.loads((tmp_path / "bt.json").read_text())
    speaker = data["last_speaker"]
    assert speaker["user_disconnected"] is True
    # Other fields preserved.
    assert speaker["name"] == "JBL"
    assert speaker["mac"] == SPEAKER_MAC
    assert "last_connected" in speaker


def test_set_user_disconnected_case_insensitive(tmp_path):
    store = _seed_store(tmp_path)
    store.set_user_disconnected(SPEAKER_MAC.lower(), True)
    assert store.get_last_speaker()["user_disconnected"] is True


def test_set_user_disconnected_other_mac_noop(tmp_path):
    store = _seed_store(tmp_path)
    store.set_user_disconnected(PRINTER_MAC, True)
    assert "user_disconnected" not in store.get_last_speaker()


def test_set_user_disconnected_false_removes_key(tmp_path):
    store = _seed_store(tmp_path)
    store.set_user_disconnected(SPEAKER_MAC, True)
    store.set_user_disconnected(SPEAKER_MAC, False)
    assert "user_disconnected" not in store.get_last_speaker()


def test_set_user_disconnected_missing_file_noop(tmp_path):
    store = BtDeviceStore(tmp_path / "does_not_exist.json")
    store.set_user_disconnected(SPEAKER_MAC, True)  # must not raise
    assert store.get_last_speaker() is None


def test_save_last_speaker_drops_mark(tmp_path):
    """Pairing (save_last_speaker) clears the mark."""
    store = _seed_store(tmp_path)
    store.set_user_disconnected(SPEAKER_MAC, True)
    store.save_last_speaker("JBL", SPEAKER_MAC)
    assert "user_disconnected" not in store.get_last_speaker()


# ---------------------------------------------------------------------------
# Monitor note_* methods + status() verdict reporting.
# ---------------------------------------------------------------------------


def test_note_connected_sets_state_for_next_poll(tmp_path):
    monitor = _fresh_monitor(tmp_path)
    monitor.note_connected(SPEAKER_MAC, "JBL")
    assert monitor.health_state == "connected"
    assert monitor.sink == "unknown"  # next poll must route
    assert monitor._fail_count == 0
    status = monitor.status()
    assert status["health_state"] == "connected"
    assert status["device_mac"] == SPEAKER_MAC
    assert status["device_name"] == "JBL"


def test_note_disconnected_keeps_sink(tmp_path):
    monitor = _fresh_monitor(tmp_path)
    monitor.sink = "bt"
    monitor.note_disconnected()
    assert monitor.health_state == "disconnected"
    # sink intentionally unchanged so the next poll repeats the wired switch.
    assert monitor.sink == "bt"


def test_status_keys_unchanged(tmp_path):
    monitor = _fresh_monitor(tmp_path)
    assert set(monitor.status().keys()) == {
        "sink",
        "health_state",
        "device_mac",
        "device_name",
    }


# ---------------------------------------------------------------------------
# T10-r2 point 5: never open a real D-Bus. MessageBus(...).connect() is
# substituted for every test in this module (the RealBtManager tests above
# replace the _connect_device/_disconnect_device seams but still construct
# the bus itself).
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _block_real_dbus(monkeypatch):
    """Substitute app.services.bt_manager.MessageBus with a bus-free double."""

    class _FakeBus:
        def disconnect(self):
            pass

    class _FakeMessageBus:
        def __init__(self, *args, **kwargs):
            pass

        async def connect(self):
            return _FakeBus()

    monkeypatch.setattr("app.services.bt_manager.MessageBus", _FakeMessageBus)


def _capture_manager_logs(monkeypatch):
    """Capture bt_manager structured log events; returns the event list."""
    events = []

    def _log(event, **kw):
        events.append(event)

    monkeypatch.setattr("app.services.bt_manager._log_event", _log)
    return events


# ---------------------------------------------------------------------------
# T10-r2 point 1: RealBtManager.disconnect and forget NEVER raise —
# app/routers/printer.py relies on it.
# ---------------------------------------------------------------------------


async def test_disconnect_wired_route_failure_still_ok(tmp_path, monkeypatch):
    """route_to_wired raising (e.g. no pactl) must not escape disconnect:
    the speaker is already disconnected -> {"ok": True}, bt_wired_route_failed
    logged, the monitor retries the cable."""
    store = _seed_store(tmp_path)
    mgr = RealBtManager(store=store)
    mgr._disconnect_device = _seam_returning(None)
    events = _capture_manager_logs(monkeypatch)

    async def _boom():
        raise FileNotFoundError("pactl")

    monkeypatch.setattr(bt_audio, "route_to_wired", _boom)
    res = await asyncio.wait_for(mgr.disconnect(SPEAKER_MAC), 5)
    assert res == {"ok": True}
    assert store.get_last_speaker()["user_disconnected"] is True
    assert "bt_wired_route_failed" in events


async def test_forget_wired_route_failure_still_ok(tmp_path, monkeypatch):
    """Same for forget: a raising route_to_wired is logged and swallowed —
    the device is already forgotten -> {"ok": True}."""
    store = _seed_store(tmp_path)
    mgr = RealBtManager(store=store)
    mgr._forget_device = _seam_returning(None)
    events = _capture_manager_logs(monkeypatch)

    async def _boom():
        raise FileNotFoundError("pactl")

    monkeypatch.setattr(bt_audio, "route_to_wired", _boom)
    res = await asyncio.wait_for(mgr.forget(SPEAKER_MAC), 5)
    assert res == {"ok": True}
    assert store.get_last_speaker() is None
    assert "bt_wired_route_failed" in events


async def test_forget_store_clear_failure_still_routes_wired(tmp_path, monkeypatch):
    """A failing _store.clear() must not skip the wired route: it is
    attempted anyway, bt_forget_failed is logged and the result is
    {"ok": False, "error": <type>}."""
    store = _seed_store(tmp_path)

    def _boom():
        raise OSError("disk full")

    monkeypatch.setattr(store, "clear", _boom)
    mgr = RealBtManager(store=store)
    mgr._forget_device = _seam_returning(None)
    wired = _RouteRecorder()
    events = _capture_manager_logs(monkeypatch)
    monkeypatch.setattr(bt_audio, "route_to_wired", wired)

    res = await asyncio.wait_for(mgr.forget(SPEAKER_MAC), 5)
    assert res == {"ok": False, "error": "OSError"}
    assert wired.calls == [()]
    assert "bt_forget_failed" in events


# ---------------------------------------------------------------------------
# T10-r2 point 2: «Desconectar» pressed while the BOOT connect is in flight.
# ---------------------------------------------------------------------------


async def test_boot_disconnect_during_connect(tmp_path):
    """After an ok connect, boot re-reads the speaker: the mark set while
    the connect was in flight wins — disconnect, log
    bt_boot_user_disconnected and return 0."""
    store = _seed_store(tmp_path)
    mgr = _FakeManager(store)
    started = asyncio.Event()
    release = asyncio.Event()

    async def hook():
        started.set()
        await release.wait()

    mgr.connect_hook = hook
    events = []

    def log(event, **kw):
        events.append(event)

    async def no_sleep(delay):
        return None

    spy = _RouteSpy()
    task = asyncio.create_task(run_once(mgr, spy.route_to_wired, no_sleep, log=log))
    await asyncio.wait_for(started.wait(), 5)
    # User presses «Desconectar» while the connect is in flight.
    store.set_user_disconnected(SPEAKER_MAC, True)
    release.set()
    result = await asyncio.wait_for(task, 5)
    assert result == 0
    assert mgr.disconnect_calls == [SPEAKER_MAC]
    assert "bt_boot_user_disconnected" in events
    assert "bt_boot_connected" not in events


# ---------------------------------------------------------------------------
# T10-r2 point 3: after the monitor's own disconnect (mark set during its
# connect), sink goes "unknown" so the next poll re-asserts the cable.
# ---------------------------------------------------------------------------


async def test_monitor_disconnect_during_connect_resets_sink(tmp_path):
    store = _seed_store(tmp_path)
    spy = _RouteSpy()
    healthy = {"v": False}
    monitor, mgr = _make_monitor(store, spy, healthy)
    started = asyncio.Event()
    release = asyncio.Event()

    async def hook():
        started.set()
        await release.wait()

    mgr.connect_hook = hook
    task = asyncio.create_task(monitor.poll_once())
    await asyncio.wait_for(started.wait(), 5)
    store.set_user_disconnected(SPEAKER_MAC, True)
    release.set()
    await asyncio.wait_for(task, 5)
    assert mgr.disconnect_calls == [SPEAKER_MAC]
    # sink reset so the next poll re-asserts the wired route.
    assert monitor.sink == "unknown"
    assert monitor.health_state == "disconnected"

    # Next poll with the mark: the cable is (re)asserted.
    await asyncio.wait_for(monitor.poll_once(), 5)
    assert len(spy.wired_calls) == 2
    assert monitor.sink == "wired"


# ---------------------------------------------------------------------------
# T10-r2 point 4: a panel press beats an in-flight poll (_note_seq).
# ---------------------------------------------------------------------------


async def test_note_during_probe_wins_over_poll(tmp_path):
    """«Desconectar» during the probe: the late healthy verdict must not
    touch anything; the next poll (mark set) goes back to the cable."""
    store = _seed_store(tmp_path)
    spy = _RouteSpy()
    monitor, mgr = _make_monitor(store, spy, {"v": True})
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_probe(mac):
        started.set()
        await release.wait()
        return True  # healthy verdict arrives too late

    monitor.probe = slow_probe
    task = asyncio.create_task(monitor.poll_once())
    await asyncio.wait_for(started.wait(), 5)
    # User presses «Desconectar» while the probe is in flight.
    store.set_user_disconnected(SPEAKER_MAC, True)
    monitor.note_disconnected()
    release.set()
    await asyncio.wait_for(task, 5)

    status = monitor.status()
    assert status["health_state"] == "disconnected"
    assert spy.bt_calls == []
    # Next poll with the mark: back to the cable.
    await asyncio.wait_for(monitor.poll_once(), 5)
    assert spy.wired_calls
    assert monitor.sink == "wired"


async def test_note_during_route_to_bt_wins_over_poll(tmp_path):
    """«Desconectar» during route_to_bt: the poll sets sink="unknown" and
    leaves health_state alone; the next poll (mark set) goes to the cable."""
    store = _seed_store(tmp_path)
    spy = _RouteSpy()
    monitor, mgr = _make_monitor(store, spy, {"v": True})
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_route_bt(mac):
        started.set()
        await release.wait()
        return True

    monitor.route_to_bt = slow_route_bt
    task = asyncio.create_task(monitor.poll_once())
    await asyncio.wait_for(started.wait(), 5)
    # User presses «Desconectar» while route_to_bt is in flight.
    store.set_user_disconnected(SPEAKER_MAC, True)
    monitor.note_disconnected()
    release.set()
    await asyncio.wait_for(task, 5)

    # sink forced to "unknown"; health_state untouched by the poll.
    assert monitor.sink == "unknown"
    assert monitor.health_state == "disconnected"
    assert monitor.status()["health_state"] == "disconnected"
    # Next poll with the mark: back to the cable.
    await asyncio.wait_for(monitor.poll_once(), 5)
    assert spy.wired_calls
    assert monitor.sink == "wired"
