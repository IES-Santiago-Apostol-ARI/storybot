"""Tests for app.services.health_beacon — the idle-only warning beacon feed.

T20b: the beacon must reflect the CURRENT hardware state (an absent NFC
reader counts), not just the boot snapshot. Doubles only — no real hardware,
no pcscd, tiny intervals.
"""

import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.services.health_beacon import (
    HEALTH_INTERVAL_S,
    is_hardware_down,
    run_health_beacon,
)


def _status(*services: tuple[str, str]) -> dict:
    """Build a HardwareManager-style status dict from (name, status) pairs."""
    return {
        "hardware": {
            name: {"name": name, "is_mock": True, "status": st, "error_message": None}
            for name, st in services
        },
        "uptime_seconds": 0.0,
        "version": "0.1.0",
    }


async def _wait_until(pred, timeout: float = 2.0) -> None:
    """Poll pred() until true, bounded by timeout."""
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError("condition never reached")
        await asyncio.sleep(0.005)


class _FakeAnimator:
    """Records every set_health(down=...) call."""

    def __init__(self) -> None:
        self.calls: list[bool] = []

    def set_health(self, down: bool) -> None:
        self.calls.append(down)


class _FakeHardware:
    """Returns queued statuses from get_status(); last one repeats.

    An Exception in the queue is raised instead of returned. The nfc service
    is a plain object WITHOUT check_presence unless one is injected.
    """

    def __init__(self, statuses: list, nfc=None) -> None:
        self._statuses = list(statuses)
        self._nfc = nfc if nfc is not None else SimpleNamespace()

    def get_service(self, name: str):
        return self._nfc if name == "nfc" else None

    async def get_status(self) -> dict:
        item = self._statuses.pop(0) if len(self._statuses) > 1 else self._statuses[0]
        if isinstance(item, Exception):
            raise item
        return item


# ---------------------------------------------------------------------------
# is_hardware_down
# ---------------------------------------------------------------------------


def test_is_hardware_down_all_ok():
    """Every service ok/idle -> False."""
    status = _status(("nfc", "ok"), ("led", "ok"), ("audio", "ok"))
    assert is_hardware_down(status) is False


def test_is_hardware_down_any_error():
    """Any service in "error" -> True."""
    status = _status(("nfc", "ok"), ("led", "error"), ("audio", "ok"))
    assert is_hardware_down(status) is True


def test_is_hardware_down_nfc_not_connected():
    """An absent NFC reader counts as down."""
    status = _status(("nfc", "not_connected"), ("led", "ok"))
    assert is_hardware_down(status) is True


def test_is_hardware_down_led_audio_not_connected_ignored():
    """Only nfc's not_connected counts — led/audio are ignored."""
    status = _status(("led", "not_connected"), ("audio", "not_connected"))
    assert is_hardware_down(status) is False


def test_is_hardware_down_empty_dict():
    """No services at all -> False."""
    assert is_hardware_down({"hardware": {}}) is False


# ---------------------------------------------------------------------------
# run_health_beacon loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_beacon_feeds_down_and_back():
    """(*) The loop pushes down=True when a service errors and back to
    False when it recovers."""
    hw = _FakeHardware(
        [
            _status(("nfc", "ok")),
            _status(("nfc", "error")),
            _status(("nfc", "ok")),
        ]
    )
    animator = _FakeAnimator()
    task = asyncio.create_task(run_health_beacon(hw, animator, interval_s=0.01))
    try:
        await _wait_until(lambda: len(animator.calls) >= 3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert animator.calls[:3] == [False, True, False]


@pytest.mark.asyncio
async def test_beacon_survives_status_failure_and_warns_once_per_streak(capsys):
    """(*) A get_status() that raises does not kill the loop and is logged
    once per failure streak (led_health_feed_failed)."""
    hw = _FakeHardware(
        [
            RuntimeError("boom"),
            RuntimeError("boom"),
            _status(("nfc", "ok")),
        ]
    )
    animator = _FakeAnimator()
    task = asyncio.create_task(run_health_beacon(hw, animator, interval_s=0.01))
    try:
        # Two failures then a success: the loop must still be alive and feed.
        await _wait_until(lambda: len(animator.calls) >= 1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    err = capsys.readouterr().err
    assert err.count("led_health_feed_failed") == 1
    # The loop may complete extra iterations before the cancel lands.
    assert set(animator.calls) == {False}


@pytest.mark.asyncio
async def test_beacon_cancel_propagates():
    """(*) Cancelling the task ends it with CancelledError (no swallow)."""
    hw = _FakeHardware([_status(("nfc", "ok"))])
    animator = _FakeAnimator()
    task = asyncio.create_task(run_health_beacon(hw, animator, interval_s=3600))
    await asyncio.sleep(0.01)  # let the loop reach its sleep
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_beacon_tolerates_service_without_check_presence():
    """(*) An nfc service without check_presence (mocks, other services)
    does not fail the loop."""
    hw = _FakeHardware([_status(("nfc", "ok"))])  # nfc has no check_presence
    animator = _FakeAnimator()
    task = asyncio.create_task(run_health_beacon(hw, animator, interval_s=0.01))
    try:
        await _wait_until(lambda: len(animator.calls) >= 1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    # The loop may complete extra iterations before the cancel lands.
    assert set(animator.calls) == {False}


@pytest.mark.asyncio
async def test_beacon_calls_check_presence_when_available():
    """The loop re-checks the reader via check_presence before get_status."""
    checked: list[int] = []

    async def check_presence() -> None:
        checked.append(1)

    nfc = SimpleNamespace(check_presence=check_presence)
    hw = _FakeHardware([_status(("nfc", "ok"))], nfc=nfc)
    animator = _FakeAnimator()
    task = asyncio.create_task(run_health_beacon(hw, animator, interval_s=0.01))
    try:
        await _wait_until(lambda: len(animator.calls) >= 1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert checked, "check_presence was never called"


# ---------------------------------------------------------------------------
# Lifespan wiring: the task is created and terminated at shutdown
# ---------------------------------------------------------------------------


class TestLifespanBeaconTask:
    """The lifespan creates the beacon task (when there is an animator) and
    cancels + awaits it BEFORE hardware.shutdown()."""

    def test_lifespan_creates_and_cancels_beacon_task(self, monkeypatch):
        """(*) The beacon task starts at startup and is cancelled at shutdown."""
        from app.main import app

        monkeypatch.setenv("TESTING", "1")
        started = asyncio.Event()
        cancelled: list[bool] = []

        async def fake_beacon(hardware, animator, interval_s=HEALTH_INTERVAL_S):
            started.set()
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        monkeypatch.setattr("app.main.run_health_beacon", fake_beacon)
        with TestClient(app):
            deadline = time.monotonic() + 2.0
            while not started.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert started.is_set(), "lifespan never started the beacon task"
        assert cancelled == [True], "beacon task was not cancelled at shutdown"

    def test_beacon_cancelled_before_hardware_shutdown(self, monkeypatch):
        """The beacon is cancelled BEFORE hardware.shutdown(), like the
        other background writers."""
        from app.main import app
        from app.services.hardware_manager import HardwareManager

        monkeypatch.setenv("TESTING", "1")
        order: list[str] = []

        async def fake_beacon(hardware, animator, interval_s=HEALTH_INTERVAL_S):
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                order.append("beacon_cancelled")
                raise

        real_shutdown = HardwareManager.shutdown

        async def spy_shutdown(self):
            order.append("hardware_shutdown")
            return await real_shutdown(self)

        monkeypatch.setattr("app.main.run_health_beacon", fake_beacon)
        monkeypatch.setattr(HardwareManager, "shutdown", spy_shutdown)
        with TestClient(app):
            pass
        assert "beacon_cancelled" in order
        assert "hardware_shutdown" in order
        assert order.index("beacon_cancelled") < order.index("hardware_shutdown")
