"""Tests for NFC API endpoints."""

import asyncio
import json
import threading
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.dependencies import get_story_manager
from app.routers.nfc import router
from app.services.hardware_manager import HardwareManager
from app.services.nfc_handler import MockNFCService
from app.services.story_manager import StoryManager


@pytest.fixture
def mock_nfc_service():
    """Create a mock NFC service."""
    return MockNFCService()


@pytest.fixture
def mock_story_manager():
    """Create a mock story manager for card lookups."""
    manager = MagicMock(spec=StoryManager)
    manager.get_card.return_value = None
    return manager


@pytest.fixture
def hardware_with_nfc(mock_nfc_service):
    """Create hardware manager with NFC service registered."""
    hardware = HardwareManager()
    hardware.register_service("nfc", mock_nfc_service)
    return hardware


@pytest.fixture
def hardware_without_nfc():
    """Create hardware manager without NFC service."""
    return HardwareManager()


@pytest.fixture
def app_with_nfc(hardware_with_nfc, mock_story_manager):
    """Create test app with NFC service."""
    test_app = FastAPI()
    test_app.include_router(router)
    test_app.state.hardware = hardware_with_nfc
    test_app.state.story_manager = mock_story_manager

    async def override_sm():
        return mock_story_manager

    test_app.dependency_overrides[get_story_manager] = override_sm
    return test_app


@pytest.fixture
def app_without_nfc(hardware_without_nfc, mock_story_manager):
    """Create test app without NFC service."""
    test_app = FastAPI()
    test_app.include_router(router)
    test_app.state.hardware = hardware_without_nfc
    test_app.state.story_manager = mock_story_manager

    async def override_sm():
        return mock_story_manager

    test_app.dependency_overrides[get_story_manager] = override_sm
    return test_app


class TestNFCStatusEndpoint:
    """Test GET /api/nfc/status endpoint."""

    def test_nfc_status_returns_service_state(self, app_with_nfc):
        """GET /api/nfc/status returns NFC service status."""
        with TestClient(app_with_nfc) as client:
            response = client.get("/api/nfc/status")
            assert response.status_code == 200
            data = response.json()
            assert data["name"] == "nfc"
            assert "is_mock" in data
            assert "status" in data

    def test_nfc_status_shows_mock_flag(self, app_with_nfc):
        """GET /api/nfc/status correctly reports mock status."""
        with TestClient(app_with_nfc) as client:
            response = client.get("/api/nfc/status")
            data = response.json()
            assert data["is_mock"] is True  # MockNFCService

    def test_nfc_status_without_service(self, app_without_nfc):
        """GET /api/nfc/status handles missing service gracefully."""
        with TestClient(app_without_nfc) as client:
            response = client.get("/api/nfc/status")
            assert response.status_code == 200
            data = response.json()
            assert data["status"] == "not_connected"
            assert data["error_message"] == "NFC service not registered"
            assert data["is_mock"] is True


class TestNFCReadEndpoint:
    """Test GET /api/nfc/read SSE endpoint."""

    def test_nfc_read_without_service_returns_error_event(self, app_without_nfc):
        """GET /api/nfc/read returns error event when service missing."""
        client = TestClient(app_without_nfc)
        with client.stream("GET", "/api/nfc/read") as response:
            assert response.status_code == 200
            assert "text/event-stream" in response.headers.get("content-type", "")
            content = response.read().decode()
            assert "error" in content
            assert "NFC service not available" in content


class TestNFCReadEventStream:
    """Test NFC read event stream logic directly."""

    def _mock_request(self):
        """Build a mock Request whose app.state has NO led_animator (exercises
        the Phase 33-05 None-guard — animator is reached via getattr)."""
        request = MagicMock()
        # MagicMock auto-creates attributes, so getattr(request.app.state,
        # "led_animator", None) would return a child MagicMock, not None. Force
        # AttributeError on app.state.led_animator so getattr returns the default.
        del request.app.state.led_animator
        return request

    @pytest.mark.asyncio
    async def test_event_stream_yields_error_without_service(self):
        """Event stream yields error when NFC service not available."""
        from app.routers.nfc import read_nfc_cards

        mock_hardware = MagicMock()
        mock_hardware.get_service.return_value = None
        mock_story_manager = MagicMock()

        response = await read_nfc_cards(
            request=self._mock_request(),
            hardware=mock_hardware,
            story_manager=mock_story_manager,
        )

        # Get the generator from the response
        event_gen = response.body_iterator

        # Get first event (dict with 'event' and 'data' keys)
        event = await event_gen.__anext__()
        assert event["event"] == "error"
        assert "NFC service not available" in event["data"]

    @pytest.mark.asyncio
    async def test_event_stream_starts_polling(self):
        """Event stream starts NFC polling when service available."""
        from app.routers.nfc import read_nfc_cards

        mock_nfc = AsyncMock()
        mock_nfc.start_polling = AsyncMock()
        mock_nfc.stop_polling = AsyncMock()

        mock_hardware = MagicMock()
        mock_hardware.get_service.return_value = mock_nfc
        mock_story_manager = MagicMock()

        response = await read_nfc_cards(
            request=self._mock_request(),
            hardware=mock_hardware,
            story_manager=mock_story_manager,
        )
        event_gen = response.body_iterator

        # The generator should have started - trigger it
        # We need to cancel it since it's an infinite loop
        task = asyncio.create_task(event_gen.__anext__())

        # Give it time to start
        await asyncio.sleep(0.1)

        # Cancel and cleanup
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        # Verify polling was started
        mock_nfc.start_polling.assert_called_once()

    @pytest.mark.asyncio
    async def test_event_stream_yields_card_data(self):
        """Event stream yields card UID when card tapped."""

        from app.routers.nfc import read_nfc_cards

        callback_holder = {}

        async def mock_start_polling(callback):
            callback_holder["cb"] = callback

        mock_nfc = MagicMock()
        mock_nfc.start_polling = mock_start_polling
        mock_nfc.stop_polling = AsyncMock()

        mock_hardware = MagicMock()
        mock_hardware.get_service.return_value = mock_nfc
        mock_story_manager = MagicMock()
        mock_story_manager.get_card.return_value = None

        response = await read_nfc_cards(
            request=self._mock_request(),
            hardware=mock_hardware,
            story_manager=mock_story_manager,
        )
        event_gen = response.body_iterator

        # Start consuming the generator
        async def get_event():
            return await event_gen.__anext__()

        task = asyncio.create_task(get_event())
        await asyncio.sleep(0.1)  # Let polling start

        # Simulate card tap
        test_uid = "04:A3:5B:C2:D4:30"
        callback_holder["cb"](test_uid)

        # Get the event (dict with 'event' and 'data' keys)
        event = await asyncio.wait_for(task, timeout=1.0)

        # Verify event contains UID
        assert event["event"] == "card"
        assert test_uid in event["data"]

        # Cleanup
        await mock_nfc.stop_polling()

    @pytest.mark.asyncio
    async def test_event_stream_unregisters_from_replaced_service(self):
        """T14: if a rescan replaces the NFC service while the stream is open,
        the finally must unregister card_callback from the CURRENT service."""
        from app.routers.nfc import read_nfc_cards

        first = MagicMock()
        first.start_polling = AsyncMock()
        first.stop_polling = AsyncMock()
        second = MagicMock()
        second.start_polling = AsyncMock()
        second.stop_polling = AsyncMock()

        current = {"svc": first}
        mock_hardware = MagicMock()
        mock_hardware.get_service.side_effect = lambda name: current["svc"]
        mock_story_manager = MagicMock()

        response = await read_nfc_cards(
            request=self._mock_request(),
            hardware=mock_hardware,
            story_manager=mock_story_manager,
        )
        event_gen = response.body_iterator
        task = asyncio.create_task(event_gen.__anext__())
        await asyncio.sleep(0.05)  # let the stream start polling
        current["svc"] = second  # rescan replaces the service
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        second.stop_polling.assert_awaited_once()
        first.stop_polling.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_event_stream_close_with_no_service_does_not_raise(self):
        """T14: get_service("nfc") returning None at close must not raise."""
        from app.routers.nfc import read_nfc_cards

        svc = MagicMock()
        svc.start_polling = AsyncMock()
        svc.stop_polling = AsyncMock()
        mock_hardware = MagicMock()
        mock_hardware.get_service.side_effect = [svc, None]
        mock_story_manager = MagicMock()

        response = await read_nfc_cards(
            request=self._mock_request(),
            hardware=mock_hardware,
            story_manager=mock_story_manager,
        )
        event_gen = response.body_iterator
        task = asyncio.create_task(event_gen.__anext__())
        await asyncio.sleep(0.05)
        task.cancel()
        # If the finally raised, the task would end with that error instead
        # of CancelledError.
        with pytest.raises(asyncio.CancelledError):
            await task
        svc.stop_polling.assert_not_awaited()


class TestNFCMultiConnectionTaps:
    """T19: one tap is processed exactly once and the resulting event fans
    out to every open /api/nfc/read connection of the same hardware."""

    @pytest.fixture(autouse=True)
    def _clean_session(self):
        """The module session is global — isolate every test."""
        from app.routers import nfc as nfc_module

        nfc_module.session_manager.clear()
        yield
        nfc_module.session_manager.clear()

    def _mock_request(self, animator=None):
        """Mock Request like TestNFCReadEventStream, optionally WITH an
        animator on app.state (default: none, exercising the None-guard)."""
        request = MagicMock()
        del request.app.state.led_animator
        if animator is not None:
            request.app.state.led_animator = animator
        return request

    async def _connect(self, hardware, story_manager, request=None):
        """Open one SSE connection; returns (generator, first-event task)."""
        from app.routers.nfc import read_nfc_cards

        response = await read_nfc_cards(
            request=request or self._mock_request(),
            hardware=hardware,
            story_manager=story_manager,
        )
        gen = response.body_iterator
        task = asyncio.create_task(gen.__anext__())
        await asyncio.sleep(0.05)  # let the stream register
        return gen, task

    async def _events(self, gen, first_task, n):
        """Collect n events: the pending first task, then direct __anext__."""
        events = [await asyncio.wait_for(first_task, 1.0)]
        for _ in range(n - 1):
            events.append(await asyncio.wait_for(gen.__anext__(), 1.0))
        return events

    async def _close(self, gen, task=None):
        """Close one connection: cancel its pending __anext__, then aclose."""
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await gen.aclose()

    @staticmethod
    def _param_card(uid):
        return {
            "type": "parameter",
            "uid": uid,
            "category": "cat",
            "value": "val",
            "emoji": "em",
            "label": "lab",
        }

    @pytest.mark.asyncio
    async def test_two_connections_one_tap_processed_once(self):
        """(*) Two connections, one idea tap: n_params=1 exactly once, the
        idea stays in the session and both receive the same event."""
        from app.routers.nfc import session_manager

        hardware = HardwareManager()
        nfc = MockNFCService()
        hardware.register_service("nfc", nfc)
        sm = MagicMock()
        sm.get_card.return_value = self._param_card("AA:BB")

        gen1, task1 = await self._connect(hardware, sm)
        gen2, task2 = await self._connect(hardware, sm)

        nfc.simulate_tap("AA:BB")

        e1 = await asyncio.wait_for(task1, 1.0)
        e2 = await asyncio.wait_for(task2, 1.0)
        assert e1 == e2
        assert json.loads(e1["data"])["card_type"] == "parameter"
        # Processed exactly once: a second processing would toggle the
        # parameter back OUT of the session (n_params would be 0).
        assert len(session_manager.get_session()["parameters"]) == 1

        await self._close(gen1, task1)
        await self._close(gen2, task2)

    @pytest.mark.asyncio
    async def test_two_connections_two_ideas_and_go_single_flash(self):
        """(*) Two connections, two ideas + go: both receive the two ideas
        in order and there is exactly one green flash."""
        hardware = HardwareManager()
        nfc = MockNFCService()
        hardware.register_service("nfc", nfc)
        animator = MagicMock()
        cards = {
            "ID1": self._param_card("ID1"),
            "ID2": self._param_card("ID2"),
            "GO": {"type": "go"},
        }
        sm = MagicMock()
        sm.get_card.side_effect = lambda uid: cards.get(uid)

        gen1, task1 = await self._connect(hardware, sm, self._mock_request(animator))
        gen2, task2 = await self._connect(hardware, sm, self._mock_request(animator))

        nfc.simulate_tap("ID1")
        nfc.simulate_tap("ID2")
        nfc.simulate_tap("GO")

        ev1 = await self._events(gen1, task1, 3)
        ev2 = await self._events(gen2, task2, 3)
        assert ev1 == ev2
        types = [json.loads(e["data"])["card_type"] for e in ev1]
        assert types == ["parameter", "parameter", "go"]
        assert len(json.loads(ev1[2]["data"])["parameters"]) == 2
        # One flash per tap — no double processing.
        animator.flash.assert_called_once_with(0, 255, 0, ms=400)
        assert animator.set_mode.call_count == 2

        await self._close(gen1, task1)
        await self._close(gen2, task2)

    @pytest.mark.asyncio
    async def test_story_card_single_flash(self):
        """(*) A story card on two connections: one white flash only."""
        hardware = HardwareManager()
        nfc = MockNFCService()
        hardware.register_service("nfc", nfc)
        animator = MagicMock()
        sm = MagicMock()
        sm.get_card.return_value = {"type": "story"}

        gen1, task1 = await self._connect(hardware, sm, self._mock_request(animator))
        gen2, task2 = await self._connect(hardware, sm, self._mock_request(animator))

        nfc.simulate_tap("ST:1")

        e1 = await asyncio.wait_for(task1, 1.0)
        e2 = await asyncio.wait_for(task2, 1.0)
        assert e1 == e2
        assert json.loads(e1["data"])["card_type"] == "story"
        animator.flash.assert_called_once_with(255, 255, 255, ms=200)

        await self._close(gen1, task1)
        await self._close(gen2, task2)

    @pytest.mark.asyncio
    async def test_missing_or_unknown_type_is_unknown_event(self):
        """(*) Card without type and with an invented type: unknown event,
        no lights, no session — and the next tap still works."""
        from app.routers.nfc import session_manager

        hardware = HardwareManager()
        nfc = MockNFCService()
        hardware.register_service("nfc", nfc)
        animator = MagicMock()
        sm = MagicMock()

        gen1, task1 = await self._connect(hardware, sm, self._mock_request(animator))

        sm.get_card.return_value = {"uid": "NO:TYPE"}
        nfc.simulate_tap("NO:TYPE")
        e1 = await asyncio.wait_for(task1, 1.0)
        assert json.loads(e1["data"])["card_type"] == "unknown"

        sm.get_card.return_value = {"type": "warp", "uid": "WARP"}
        nfc.simulate_tap("WARP")
        e2 = await asyncio.wait_for(gen1.__anext__(), 1.0)
        assert json.loads(e2["data"])["card_type"] == "unknown"

        # Neither tap touched lights or session.
        assert not animator.flash.called
        assert not animator.set_mode.called
        assert session_manager.get_session()["parameters"] == []

        # The next tap works normally.
        sm.get_card.return_value = self._param_card("OK:1")
        nfc.simulate_tap("OK:1")
        e3 = await asyncio.wait_for(gen1.__anext__(), 1.0)
        assert json.loads(e3["data"])["card_type"] == "parameter"
        assert len(session_manager.get_session()["parameters"]) == 1

        await self._close(gen1, task1)

    @pytest.mark.asyncio
    async def test_failing_tap_logged_and_next_tap_served(self, capsys):
        """(*) get_card raises on one tap: nfc_tap_failed on stderr and the
        next tap reaches both connections."""
        from app.services.story_manager import StoryIndexError

        hardware = HardwareManager()
        nfc = MockNFCService()
        hardware.register_service("nfc", nfc)
        sm = MagicMock()
        sm.get_card.side_effect = [StoryIndexError("damaged"), None]

        gen1, task1 = await self._connect(hardware, sm)
        gen2, task2 = await self._connect(hardware, sm)

        nfc.simulate_tap("BAD")
        await asyncio.sleep(0.1)  # let the hub process and log
        err = capsys.readouterr().err
        assert "nfc_tap_failed" in err
        assert "StoryIndexError" in err

        nfc.simulate_tap("GOOD")
        e1 = await asyncio.wait_for(task1, 1.0)
        e2 = await asyncio.wait_for(task2, 1.0)
        assert e1 == e2
        assert json.loads(e1["data"])["card_type"] == "unknown"

        await self._close(gen1, task1)
        await self._close(gen2, task2)

    @pytest.mark.asyncio
    async def test_disconnect_one_of_two_then_both(self):
        """One of two leaves: the other keeps receiving. Both leave: no
        polling, no hub, no pending task — and a later tap changes nothing.
        Reconnecting works again."""
        from app.routers import nfc as nfc_module
        from app.routers.nfc import session_manager

        hardware = HardwareManager()
        nfc = MockNFCService()
        hardware.register_service("nfc", nfc)
        sm = MagicMock()
        sm.get_card.return_value = self._param_card("AA:BB")

        gen1, task1 = await self._connect(hardware, sm)
        gen2, task2 = await self._connect(hardware, sm)
        hub = nfc_module._card_tap_hubs[hardware]
        drain_task = hub._task

        await self._close(gen1, task1)

        # The remaining connection keeps receiving.
        nfc.simulate_tap("AA:BB")
        e2 = await asyncio.wait_for(task2, 1.0)
        assert json.loads(e2["data"])["card_type"] == "parameter"

        await self._close(gen2, task2)

        assert nfc.is_polling is False
        assert hardware not in nfc_module._card_tap_hubs
        await asyncio.sleep(0.05)
        assert drain_task.cancelled()

        # A later tap changes nothing: the session keeps the parameter from
        # the first tap (a live hub would have toggled it back out).
        nfc.simulate_tap("AA:BB")
        await asyncio.sleep(0.05)
        assert len(session_manager.get_session()["parameters"]) == 1

        # Reconnecting works.
        gen3, task3 = await self._connect(hardware, sm)
        sm.get_card.return_value = self._param_card("CC:DD")
        nfc.simulate_tap("CC:DD")
        e3 = await asyncio.wait_for(task3, 1.0)
        assert json.loads(e3["data"])["card_type"] == "parameter"
        assert len(session_manager.get_session()["parameters"]) == 2
        await self._close(gen3, task3)

    @pytest.mark.asyncio
    async def test_rapid_taps_all_processed_in_order(self):
        """Very fast consecutive taps: all processed, in order."""
        hardware = HardwareManager()
        nfc = MockNFCService()
        hardware.register_service("nfc", nfc)
        sm = MagicMock()
        sm.get_card.side_effect = lambda uid: self._param_card(uid)

        gen1, task1 = await self._connect(hardware, sm)
        gen2, task2 = await self._connect(hardware, sm)

        for uid in ("U1", "U2", "U3"):
            nfc.simulate_tap(uid)

        ev1 = await self._events(gen1, task1, 3)
        ev2 = await self._events(gen2, task2, 3)
        assert ev1 == ev2
        uids = [json.loads(e["data"])["uid"] for e in ev1]
        assert uids == ["U1", "U2", "U3"]

        await self._close(gen1, task1)
        await self._close(gen2, task2)

    @pytest.mark.asyncio
    async def test_tap_from_other_thread_arrives(self):
        """A tap fired from a non-loop thread reaches the connection."""
        hardware = HardwareManager()
        nfc = MockNFCService()
        hardware.register_service("nfc", nfc)
        sm = MagicMock()
        sm.get_card.return_value = None

        gen1, task1 = await self._connect(hardware, sm)

        thread = threading.Thread(target=nfc.simulate_tap, args=("TH:1",))
        thread.start()
        thread.join()

        e1 = await asyncio.wait_for(task1, 1.0)
        assert json.loads(e1["data"])["uid"] == "TH:1"

        await self._close(gen1, task1)

    @pytest.mark.asyncio
    async def test_rescan_with_two_connections(self, monkeypatch):
        """rescan() with two open connections: a tap on the NEW service is
        processed once and reaches both; closing them leaves the new service
        without subscribers."""
        hardware = HardwareManager()
        hardware._ai_enabled = False
        first = MockNFCService()
        hardware.register_service("nfc", first)
        second = MockNFCService()
        monkeypatch.setattr(
            "app.services.nfc_handler.create_nfc_service", lambda: second
        )

        async def nfc_only_detect(ai_enabled):
            # rescan() is what is under test; only the NFC leg of
            # detect_hardware matters here (no real led/audio probing).
            async def create_nfc():
                from app.services.nfc_handler import create_nfc_service

                return create_nfc_service()

            await hardware._detect_service("nfc", create_nfc)

        monkeypatch.setattr(hardware, "detect_hardware", nfc_only_detect)

        sm = MagicMock()
        sm.get_card.return_value = {"type": "go"}
        gen1, task1 = await self._connect(hardware, sm)
        gen2, task2 = await self._connect(hardware, sm)

        await hardware.rescan()

        second.simulate_tap("GO")
        e1 = await asyncio.wait_for(task1, 1.0)
        e2 = await asyncio.wait_for(task2, 1.0)
        assert e1 == e2
        assert json.loads(e1["data"])["card_type"] == "go"

        await self._close(gen1, task1)
        await self._close(gen2, task2)
        assert second.subscribers() == []
        assert first.subscribers() == []

    @pytest.mark.asyncio
    async def test_start_polling_failure_leaves_no_hub(self):
        """start_polling raises: the connection fails as today and no hub
        nor task is left behind."""
        from app.routers import nfc as nfc_module
        from app.routers.nfc import read_nfc_cards

        hardware = HardwareManager()
        nfc = MagicMock()
        nfc.start_polling = AsyncMock(side_effect=RuntimeError("boom"))
        nfc.stop_polling = AsyncMock()
        hardware.register_service("nfc", nfc)
        sm = MagicMock()

        before = asyncio.all_tasks()
        response = await read_nfc_cards(
            request=self._mock_request(),
            hardware=hardware,
            story_manager=sm,
        )
        gen = response.body_iterator
        with pytest.raises(RuntimeError):
            await gen.__anext__()

        assert hardware not in nfc_module._card_tap_hubs
        new_tasks = asyncio.all_tasks() - before
        await asyncio.sleep(0.05)
        assert all(t.done() for t in new_tasks)

    @pytest.mark.asyncio
    async def test_two_hardware_managers_do_not_mix(self):
        """Two HardwareManager instances: their hubs stay separate."""
        hw_a = HardwareManager()
        nfc_a = MockNFCService()
        hw_a.register_service("nfc", nfc_a)
        hw_b = HardwareManager()
        nfc_b = MockNFCService()
        hw_b.register_service("nfc", nfc_b)
        sm = MagicMock()
        sm.get_card.return_value = {"type": "go"}

        gen_a, task_a = await self._connect(hw_a, sm)
        gen_b, task_b = await self._connect(hw_b, sm)

        nfc_a.simulate_tap("A")
        ea = await asyncio.wait_for(task_a, 1.0)
        assert json.loads(ea["data"])["card_type"] == "go"

        # Connection B receives nothing from A's tap.
        await asyncio.sleep(0.1)
        assert not task_b.done()

        nfc_b.simulate_tap("B")
        eb = await asyncio.wait_for(task_b, 1.0)
        assert json.loads(eb["data"])["card_type"] == "go"

        await self._close(gen_a, task_a)
        await self._close(gen_b, task_b)
