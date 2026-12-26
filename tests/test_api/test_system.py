"""Tests for system API endpoints."""

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def client(monkeypatch):
    """Create test client with lifespan context.

    Force AI enabled so TTS is loaded and hardware status includes it.
    """
    monkeypatch.setenv("STORYBOT_AI", "1")
    with TestClient(app) as c:
        yield c


class TestSystemEndpoints:
    """Test system endpoint functionality."""

    def test_root_returns_ok(self, client):
        """GET / redirects to children's kiosk interface."""
        response = client.get("/", follow_redirects=False)
        assert response.status_code == 307  # Temporary redirect
        assert response.headers["location"] == "/children/"

    def test_system_status_returns_hardware_state(self, client):
        """GET /api/system/status returns SystemStatus."""
        response = client.get("/api/system/status")
        assert response.status_code == 200
        data = response.json()
        assert "hardware" in data
        assert "uptime_seconds" in data
        assert "version" in data
        assert data["version"] == "0.1.0"

        # Verify all 4 services are present
        hardware = data["hardware"]
        assert "tts" in hardware
        assert "nfc" in hardware
        assert "led" in hardware
        assert "audio" in hardware

        # Verify each service has is_mock flag
        for service_name, service_state in hardware.items():
            assert "is_mock" in service_state
            assert "status" in service_state
            assert service_state["name"] == service_name

    def test_system_rescan_triggers_detection(self, client):
        """POST /api/system/rescan returns updated status."""
        response = client.post("/api/system/rescan")
        assert response.status_code == 200
        data = response.json()
        assert "hardware" in data
        assert "uptime_seconds" in data
        assert "version" in data

        # Verify all 4 services after rescan
        hardware = data["hardware"]
        assert "tts" in hardware
        assert "nfc" in hardware
        assert "led" in hardware
        assert "audio" in hardware


class TestSystemEventsStream:
    """Test the GPIO→kiosk SSE channel (GET /api/system/events)."""

    @pytest.mark.asyncio
    async def test_events_streams_published_interrupt(self):
        """An event published on the hub AFTER a connection subscribes reaches it.

        kiosk_events is an EventHub (fan-out), so the publish must happen once
        the stream is open and subscribed — a publish before any subscriber is
        broadcast to nobody (by design; that is what stops zombie consumers from
        buffering/stealing).

        The infinite SSE stream cannot be driven through TestClient (the test
        transport buffers the complete body, so headers never return), so —
        mirroring TestNFCEventStreamLogic — the route handler is invoked
        directly and its body iterator consumed in-loop.
        """
        import asyncio
        from types import SimpleNamespace

        from app.routers.system import system_events
        from app.services.event_hub import EventHub

        hub = EventHub()
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(kiosk_events=hub))
        )
        response = await system_events(request)
        assert "text/event-stream" in response.media_type

        stream = response.body_iterator
        first_event = asyncio.ensure_future(stream.__anext__())
        # Let the generator run until it subscribes and awaits its queue.
        for _ in range(10):
            if hub._subscribers:
                break
            await asyncio.sleep(0)
        assert hub._subscribers, "stream never subscribed to the hub"

        hub.put_nowait({"type": "interrupt"})
        event = await asyncio.wait_for(first_event, timeout=2)
        assert event["event"] == "interrupt"
        assert "interrupt" in event["data"]

        # Disconnect: the generator's finally must release the subscription.
        await stream.aclose()
        assert not hub._subscribers


class TestLEDEndpoints:
    """Test LED control endpoints."""

    def test_set_led_color_with_valid_hex(self, client):
        """POST /api/system/led with valid hex color returns success."""
        response = client.post("/api/system/led", json={"color": "#FF0000"})
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"
        assert data["color"] == "#FF0000"
        assert "rgb" in data
        assert data["rgb"] == [255, 0, 0]

    def test_set_led_color_with_brightness(self, client):
        """POST /api/system/led with brightness applies brightness multiplier."""
        response = client.post(
            "/api/system/led", json={"color": "#FF0000", "brightness": 0.5}
        )
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"
        assert data["color"] == "#FF0000"
        assert data["rgb"] == [127, 0, 0]  # 255 * 0.5 = 127

    def test_set_led_color_with_invalid_hex_format(self, client):
        """POST /api/system/led with invalid hex format returns 422."""
        response = client.post("/api/system/led", json={"color": "FF0000"})  # Missing #
        assert response.status_code == 422

    def test_set_led_color_with_invalid_hex_values(self, client):
        """POST /api/system/led with invalid hex values returns 422."""
        response = client.post(
            "/api/system/led", json={"color": "#GGGGGG"}  # Invalid hex chars
        )
        assert response.status_code == 422

    def test_set_led_color_with_invalid_hex_length(self, client):
        """POST /api/system/led with invalid hex length returns 422."""
        response = client.post("/api/system/led", json={"color": "#FFF"})  # Too short
        assert response.status_code == 422

    def test_set_led_color_with_invalid_brightness(self, client):
        """POST /api/system/led with brightness > 1.0 returns 422."""
        response = client.post(
            "/api/system/led", json={"color": "#FF0000", "brightness": 1.5}
        )
        assert response.status_code == 422

    def test_turn_off_led(self, client):
        """POST /api/system/led/off turns off LED."""
        # First set a color
        client.post("/api/system/led", json={"color": "#FF0000"})

        # Then turn off
        response = client.post("/api/system/led/off")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "ok"

    def test_various_hex_colors(self, client):
        """POST /api/system/led converts various hex colors correctly."""
        test_cases = [
            ("#00FF00", [0, 255, 0]),
            ("#0000FF", [0, 0, 255]),
            ("#FFFFFF", [255, 255, 255]),
            ("#000000", [0, 0, 0]),
            ("#FF00FF", [255, 0, 255]),
        ]

        for hex_color, expected_rgb in test_cases:
            response = client.post("/api/system/led", json={"color": hex_color})
            assert response.status_code == 200
            data = response.json()
            assert data["rgb"] == expected_rgb

    def test_led_routes_through_engine_not_service(self, client):
        """
        LED-06: Verify /api/system/led routes through the animator, not the driver.
        Selector: -k routes_through_engine
        """
        from unittest.mock import MagicMock

        # Spy on animator and service
        animator = app.state.led_animator
        service = animator._led_service if hasattr(animator, "_led_service") else None

        if animator is None or service is None:
            pytest.fail("Animator or service missing from state")

        animator.set_base = MagicMock(side_effect=animator.set_base)
        service.set_color = MagicMock(side_effect=service.set_color)

        client.post("/api/system/led", json={"color": "#FF0000"})

        # Assert animator was called, but driver was NOT called directly by the route
        assert animator.set_base.called
        assert not service.set_color.called

    def test_led_returns_503_when_animator_missing(self, client, monkeypatch):
        """
        LED-09: Verify /api/system/led returns 503 when animator is not initialized.
        Selector: -k animator_missing
        """
        # Temporarily remove animator from state
        monkeypatch.setattr(app.state, "led_animator", None)

        response = client.post("/api/system/led", json={"color": "#FF0000"})
        assert response.status_code == 503


class TestRescanRoute:
    """T14: POST /api/system/rescan relinks consumers and feeds the beacon."""

    def test_rescan_repoints_gpio_dispatcher_audio(self, client):
        """After rescan the dispatcher stops the CURRENT audio player."""
        response = client.post("/api/system/rescan")
        assert response.status_code == 200
        dispatcher = app.state.gpio_dispatcher
        assert dispatcher is not None
        assert dispatcher._audio_player is app.state.hardware.get_service("audio")

    def test_rescan_set_health_down_when_service_fails(self, client, monkeypatch):
        """A service failing during rescan lights the warning beacon."""
        from unittest.mock import patch

        animator = app.state.led_animator
        health_calls: list[bool] = []
        monkeypatch.setattr(
            animator, "set_health", lambda down: health_calls.append(down)
        )
        with patch(
            "app.services.audio_player.create_audio_player",
            side_effect=RuntimeError("boom"),
        ):
            response = client.post("/api/system/rescan")
        assert response.status_code == 200
        assert health_calls == [True]

    def test_rescan_set_health_up_when_all_ok(self, client, monkeypatch):
        """No failing service → beacon down=False.

        The NFC factory is patched to MockNFCService: an absent reader now
        counts as down (not_connected), and this host may have no reader.
        ``TTSEngine.load_model`` is faked so the test does not need the
        Piper voice model downloaded on this machine (clean CI).
        """
        from unittest.mock import patch

        from app.services.nfc_handler import MockNFCService
        from app.services.tts_engine import TTSEngine

        async def _fake_load_model(self, model_name="es_ES-sharvard-medium"):
            self._model_loaded = True
            return True

        monkeypatch.setattr(TTSEngine, "load_model", _fake_load_model)

        animator = app.state.led_animator
        health_calls: list[bool] = []
        monkeypatch.setattr(
            animator, "set_health", lambda down: health_calls.append(down)
        )
        with patch("app.services.nfc_handler.create_nfc_service", MockNFCService):
            response = client.post("/api/system/rescan")
        assert response.status_code == 200
        assert health_calls == [False]

    def test_rescan_set_health_down_when_reader_absent(self, client, monkeypatch):
        """(*) An absent NFC reader (not_connected) lights the beacon."""
        from unittest.mock import patch

        class _AbsentNfc:
            async def get_status(self):
                return {
                    "name": "nfc",
                    "is_mock": True,
                    "status": "not_connected",
                    "error_message": "absent",
                }

            async def initialize(self):
                pass

            async def shutdown(self):
                pass

            def subscribers(self):
                return []

        animator = app.state.led_animator
        health_calls: list[bool] = []
        monkeypatch.setattr(
            animator, "set_health", lambda down: health_calls.append(down)
        )
        with patch("app.services.nfc_handler.create_nfc_service", lambda: _AbsentNfc()):
            response = client.post("/api/system/rescan")
        assert response.status_code == 200
        assert health_calls == [True]

    def test_rescan_conflict_when_in_progress(self, client, monkeypatch):
        """A second rescan while one is in flight answers 409."""
        from app.services.hardware_manager import RescanInProgressError

        async def busy(relink=None):
            raise RescanInProgressError("busy")

        monkeypatch.setattr(app.state.hardware, "rescan", busy)
        response = client.post("/api/system/rescan")
        assert response.status_code == 409

    @pytest.mark.asyncio
    async def test_rescan_route_rebuilds_tts_pipeline_for_new_tts(self, monkeypatch):
        """Without TESTING and with a brand-new tts, app.state.tts_pipeline
        uses the new engine. The route function is called directly with a
        fake request — not the global app."""
        from types import SimpleNamespace

        from app.routers.system import rescan_hardware
        from app.services.hardware_manager import HardwareManager

        monkeypatch.delenv("TESTING", raising=False)
        hw = HardwareManager()
        old_tts = object()
        hw.register_service("tts", old_tts)
        new_tts = object()

        async def fake_rescan(relink=None):
            hw._services["tts"] = new_tts
            if relink is not None:
                relink()
            return {"hardware": {}, "uptime_seconds": 0.0, "version": "0.1.0"}

        monkeypatch.setattr(hw, "rescan", fake_rescan)
        state = SimpleNamespace(gpio_dispatcher=None, tts_pipeline=None)
        request = SimpleNamespace(app=SimpleNamespace(state=state))
        await rescan_hardware(request=request, hardware=hw, animator=None)
        assert state.tts_pipeline is not None
        assert state.tts_pipeline._synth is new_tts

    @pytest.mark.asyncio
    async def test_rescan_route_keeps_pipeline_for_same_tts(self, monkeypatch):
        """Same tts instance before/after rescan → pipeline untouched."""
        from types import SimpleNamespace

        from app.routers.system import rescan_hardware
        from app.services.hardware_manager import HardwareManager

        monkeypatch.delenv("TESTING", raising=False)
        hw = HardwareManager()
        same_tts = object()
        hw.register_service("tts", same_tts)

        async def fake_rescan(relink=None):
            if relink is not None:
                relink()
            return {"hardware": {}, "uptime_seconds": 0.0, "version": "0.1.0"}

        monkeypatch.setattr(hw, "rescan", fake_rescan)
        state = SimpleNamespace(gpio_dispatcher=None, tts_pipeline="KEEP")
        request = SimpleNamespace(app=SimpleNamespace(state=state))
        await rescan_hardware(request=request, hardware=hw, animator=None)
        assert state.tts_pipeline == "KEEP"

    @pytest.mark.asyncio
    async def test_rescan_route_relinks_dispatcher_audio(self, monkeypatch):
        """relink re-points the dispatcher at the current audio service."""
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from app.routers.system import rescan_hardware
        from app.services.hardware_manager import HardwareManager

        hw = HardwareManager()
        audio = object()
        hw.register_service("audio", audio)
        dispatcher = MagicMock()

        async def fake_rescan(relink=None):
            if relink is not None:
                relink()
            return {"hardware": {}, "uptime_seconds": 0.0, "version": "0.1.0"}

        monkeypatch.setattr(hw, "rescan", fake_rescan)
        state = SimpleNamespace(gpio_dispatcher=dispatcher, tts_pipeline=None)
        request = SimpleNamespace(app=SimpleNamespace(state=state))
        await rescan_hardware(request=request, hardware=hw, animator=None)
        dispatcher.set_audio_player.assert_called_once_with(audio)


class TestLEDStatePlaybackTracking:
    """KIOSK-01 (D-06/D-07): POST /api/system/led/state sets/clears the
    ``app.state.playback`` snapshot ``{story_id, params, title}``.

    Selector: -k playback_state
    """

    class _StubStory:
        """Minimal Story stand-in resolvable by story_manager.get_story."""

        def __init__(self, id, title, led_color="#FF0000", cover_image=None):
            self.id = id
            self.title = title
            self.led_color = led_color
            self.nfc_uid = None
            self.cover_image = cover_image

    def test_playback_state_sets_snapshot(self, client, monkeypatch):
        """state=playback resolves the story and sets the snapshot."""
        story = self._StubStory("story-123", "Cuento de Ana")
        monkeypatch.setattr(
            app.state.story_manager,
            "get_story",
            lambda sid: story if sid == "story-123" else None,
        )
        app.state.playback = None

        response = client.post(
            "/api/system/led/state",
            json={"state": "playback", "story_id": "story-123"},
        )
        assert response.status_code == 200

        snap = app.state.playback
        assert snap is not None
        assert snap["story_id"] == "story-123"
        assert snap["title"] == "Cuento de Ana"

    def test_playback_state_idle_clears_snapshot(self, client):
        """state=idle clears app.state.playback back to None."""
        app.state.playback = {"story_id": "story-123", "params": [], "title": "x"}
        response = client.post("/api/system/led/state", json={"state": "idle"})
        assert response.status_code == 200
        assert app.state.playback is None

    def test_playback_state_ended_clears_snapshot(self, client):
        """state=ended clears app.state.playback back to None."""
        app.state.playback = {"story_id": "story-123", "params": [], "title": "x"}
        response = client.post("/api/system/led/state", json={"state": "ended"})
        assert response.status_code == 200
        assert app.state.playback is None

    def test_playback_state_pause_resume_ignored(self, client):
        """state=pause/resume leave app.state.playback untouched (D-06)."""
        snap = {"story_id": "story-123", "params": [], "title": "x"}
        app.state.playback = snap

        assert (
            client.post("/api/system/led/state", json={"state": "pause"}).status_code
            == 200
        )
        assert app.state.playback == snap

        assert (
            client.post("/api/system/led/state", json={"state": "resume"}).status_code
            == 200
        )
        assert app.state.playback == snap

    def test_playback_state_has_own_cover_true(self, client, monkeypatch):
        """A curated story with cover_image sets has_own_cover=True in the snapshot."""
        story = self._StubStory("story-123", "Cuento de Ana", cover_image="cover.jpg")
        monkeypatch.setattr(
            app.state.story_manager,
            "get_story",
            lambda sid: story if sid == "story-123" else None,
        )
        app.state.playback = None

        response = client.post(
            "/api/system/led/state",
            json={"state": "playback", "story_id": "story-123"},
        )
        assert response.status_code == 200

        snap = app.state.playback
        assert snap is not None
        assert snap["has_own_cover"] is True

    def test_playback_state_has_own_cover_false(self, client, monkeypatch):
        """A story without cover_image sets has_own_cover=False in the snapshot."""
        story = self._StubStory("story-123", "Cuento de Ana", cover_image=None)
        monkeypatch.setattr(
            app.state.story_manager,
            "get_story",
            lambda sid: story if sid == "story-123" else None,
        )
        app.state.playback = None

        response = client.post(
            "/api/system/led/state",
            json={"state": "playback", "story_id": "story-123"},
        )
        assert response.status_code == 200

        snap = app.state.playback
        assert snap is not None
        assert snap["has_own_cover"] is False
