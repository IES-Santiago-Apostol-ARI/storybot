"""Tests for hardware manager."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.services.base import HardwareService
from app.services.hardware_manager import HardwareManager, RescanInProgressError
from app.services.nfc_handler import MockNFCService


class MockService(HardwareService):
    """Mock hardware service for testing."""

    def __init__(self, name: str, is_mock: bool = True):
        self._name = name
        self._is_mock = is_mock
        self._initialized = False
        self._error = None

    @property
    def is_mock(self) -> bool:
        return self._is_mock

    @property
    def name(self) -> str:
        return self._name

    async def get_status(self) -> dict:
        if self._error:
            return {
                "name": self._name,
                "is_mock": self._is_mock,
                "status": "error",
                "error_message": self._error,
            }
        return {
            "name": self._name,
            "is_mock": self._is_mock,
            "status": "ok" if self._initialized else "not_connected",
        }

    async def initialize(self) -> None:
        self._initialized = True

    async def shutdown(self) -> None:
        self._initialized = False


@pytest.fixture
async def hardware_manager():
    """Create a HardwareManager instance."""
    manager = HardwareManager()
    yield manager
    # Cleanup
    await manager.shutdown()


class TestHardwareManager:
    """Test HardwareManager functionality."""

    @pytest.mark.asyncio
    async def test_get_status_returns_dict_with_service_states(self, hardware_manager):
        """HardwareManager.get_status() returns dict with service states."""
        status = await hardware_manager.get_status()
        assert isinstance(status, dict)
        assert "hardware" in status
        assert "uptime_seconds" in status
        assert "version" in status

    @pytest.mark.asyncio
    async def test_rescan_triggers_detection_of_all_services(
        self, hardware_manager, monkeypatch
    ):
        """HardwareManager.rescan() triggers detection of all services."""
        # detect_hardware must be called before rescan per new contract (Plan 17-03).
        # Use monkeypatch so TESTING is restored to its session value afterward —
        # a bare ``del os.environ["TESTING"]`` leaks and breaks later tests that
        # depend on the conftest-set TESTING (e.g. the LED factory mock path).
        monkeypatch.setenv("TESTING", "1")
        await hardware_manager.detect_hardware(ai_enabled=True)
        monkeypatch.delenv("TESTING")

        # Register a mock service
        mock_service = MockService("test_service")
        hardware_manager.register_service("test_service", mock_service)

        # Rescan should trigger detection
        await hardware_manager.rescan()

        # Verify service was detected
        status = await hardware_manager.get_status()
        assert "test_service" in status["hardware"]

    @pytest.mark.asyncio
    async def test_register_service_adds_to_registry(self, hardware_manager):
        """Registering a service adds it to the registry."""
        mock_service = MockService("nfc")
        hardware_manager.register_service("nfc", mock_service)

        status = await hardware_manager.get_status()
        assert "nfc" in status["hardware"]

    def test_get_service_returns_registered_instance(self, hardware_manager):
        """get_service(name) returns the registered HardwareService instance."""
        mock_service = MockService("led")
        hardware_manager.register_service("led", mock_service)

        retrieved = hardware_manager.get_service("led")
        assert retrieved is mock_service

    def test_get_service_returns_none_for_unknown(self, hardware_manager):
        """get_service(name) returns None for an unregistered service name."""
        result = hardware_manager.get_service("nonexistent")
        assert result is None

    @pytest.mark.asyncio
    async def test_shutdown_cleans_up_all_services(self, hardware_manager):
        """HardwareManager.shutdown() cleans up all services."""
        mock_service = MockService("audio")
        await mock_service.initialize()
        hardware_manager.register_service("audio", mock_service)

        # Verify service is initialized
        status_before = await mock_service.get_status()
        assert status_before["status"] == "ok"

        # Shutdown manager
        await hardware_manager.shutdown()

        # Verify service was cleaned up
        status_after = await mock_service.get_status()
        assert status_after["status"] == "not_connected"


class TestRescanShutsDownReplacedServices:
    """rescan() must shut down the services it replaces (IMPROVEMENTS 1.6).

    Without this the old NFC CardMonitor observer keeps firing and Piper
    (~400 MB) is loaded a second time while the old engine is still alive.
    """

    @pytest.mark.asyncio
    async def test_rescan_shuts_down_replaced_nfc_service(
        self, hardware_manager, monkeypatch
    ):
        """The old nfc service's shutdown() is awaited before re-detection."""
        monkeypatch.setenv("TESTING", "1")
        await hardware_manager.detect_hardware(ai_enabled=False)

        spy_nfc = MockService("nfc")
        spy_nfc.shutdown = AsyncMock()
        hardware_manager.register_service("nfc", spy_nfc)

        await hardware_manager.rescan()

        spy_nfc.shutdown.assert_awaited_once()
        assert (
            hardware_manager._services["nfc"] is not spy_nfc
        ), "IMPROVEMENTS 1.6: rescan must replace the old service instance"

    @pytest.mark.asyncio
    async def test_rescan_does_not_shut_down_gpio(self, hardware_manager, monkeypatch):
        """gpio is registered by the lifespan, not detect_hardware — leave it."""
        monkeypatch.setenv("TESTING", "1")
        await hardware_manager.detect_hardware(ai_enabled=False)

        gpio = MockService("gpio")
        gpio.shutdown = AsyncMock()
        hardware_manager.register_service("gpio", gpio)

        await hardware_manager.rescan()

        gpio.shutdown.assert_not_awaited()
        assert hardware_manager._services["gpio"] is gpio

    @pytest.mark.asyncio
    async def test_rescan_survives_failing_old_service_shutdown(
        self, hardware_manager, monkeypatch
    ):
        """A raising shutdown() on an old service must not abort the rescan."""
        monkeypatch.setenv("TESTING", "1")
        await hardware_manager.detect_hardware(ai_enabled=False)

        bad_audio = MockService("audio")
        bad_audio.shutdown = AsyncMock(side_effect=RuntimeError("boom"))
        hardware_manager.register_service("audio", bad_audio)

        await hardware_manager.rescan()

        bad_audio.shutdown.assert_awaited_once()
        status = await hardware_manager.get_status()
        assert "audio" in status["hardware"]


class TestDetectHardwareTTSVoice:
    """detect_hardware must load the configured tts_voice (IMPROVEMENTS 1.7)."""

    @pytest.mark.asyncio
    async def test_detect_hardware_passes_configured_tts_voice(self, monkeypatch):
        """TTSEngine.initialize receives Settings.tts_voice, not a hardcoded voice."""
        from app.config import Settings

        monkeypatch.setenv("TESTING", "1")
        hw = HardwareManager()
        with (
            patch("app.config.ConfigManager") as mock_cm,
            patch("app.services.tts_engine.TTSEngine") as mock_tts,
        ):
            mock_cm.return_value.load.return_value = Settings(
                tts_voice="es_ES-custom-voice",
                tts_speaker="F",
                tts_length_scale=1.5,
            )
            mock_tts.return_value.initialize = AsyncMock()
            await hw.detect_hardware(ai_enabled=True)
            mock_tts.return_value.initialize.assert_awaited_once_with(
                model_name="es_ES-custom-voice",
                length_scale=1.5,
                speaker="F",
            )
        await hw.shutdown()

    @pytest.mark.asyncio
    async def test_tts_speed_divides_effective_length_scale(self, monkeypatch):
        """PLAN.md Task 2: length_scale passed to Piper is
        tts_length_scale / tts_speed (speed is the inverse of duration)."""
        from app.config import Settings

        monkeypatch.setenv("TESTING", "1")
        hw = HardwareManager()
        with (
            patch("app.config.ConfigManager") as mock_cm,
            patch("app.services.tts_engine.TTSEngine") as mock_tts,
        ):
            mock_cm.return_value.load.return_value = Settings(
                tts_length_scale=1.5,
                tts_speed=1.25,
            )
            mock_tts.return_value.initialize = AsyncMock()
            await hw.detect_hardware(ai_enabled=True)
            kwargs = mock_tts.return_value.initialize.await_args.kwargs
            assert kwargs["length_scale"] == pytest.approx(1.2)
        await hw.shutdown()


class TestDetectHardwareAiGated:
    """Tests for detect_hardware(ai_enabled) TTS gating (Plan 17-03, CONTEXT.md D-14/D-15/D-16)."""

    @pytest.fixture
    def hw(self):
        """Create a fresh HardwareManager for each test."""
        return HardwareManager()

    @pytest.mark.asyncio
    async def test_signature_requires_ai_enabled_argument(self, hw, monkeypatch):
        """Calling detect_hardware() with no argument raises TypeError (D-15: no default)."""
        monkeypatch.setenv("TESTING", "1")
        with pytest.raises(TypeError):
            await hw.detect_hardware()

    @pytest.mark.asyncio
    async def test_ai_enabled_true_registers_tts_service(self, hw, monkeypatch):
        """When ai_enabled=True, TTS is instantiated and registered (preserves Phase 16 behavior)."""
        monkeypatch.setenv("TESTING", "1")
        await hw.detect_hardware(ai_enabled=True)
        status = await hw.get_status()
        assert (
            "tts" in status["hardware"]
        ), "Plan 17-03: tts must be registered when ai_enabled=True"

    @pytest.mark.asyncio
    async def test_ai_enabled_false_does_not_register_tts_service(
        self, hw, monkeypatch
    ):
        """When ai_enabled=False, tts is NOT registered and get_status omits it (D-16)."""
        monkeypatch.setenv("TESTING", "1")
        await hw.detect_hardware(ai_enabled=False)
        status = await hw.get_status()
        assert (
            "tts" not in status["hardware"]
        ), "Plan 17-03: tts must NOT be in hardware status when ai_enabled=False (D-16)"

    @pytest.mark.asyncio
    async def test_ai_enabled_false_does_not_call_tts_initialize(self, hw, monkeypatch):
        """TTSEngine.initialize is never called when ai_enabled=False (D-14: no RAM cost)."""
        monkeypatch.setenv("TESTING", "1")
        with patch("app.services.tts_engine.TTSEngine") as mock_tts:
            mock_tts.return_value.initialize = AsyncMock()
            await hw.detect_hardware(ai_enabled=False)
            mock_tts.assert_not_called()

    @pytest.mark.asyncio
    async def test_ai_enabled_false_still_registers_nfc_led_audio(
        self, hw, monkeypatch
    ):
        """Non-TTS peripherals are untouched by ai_enabled=False (D-15)."""
        monkeypatch.setenv("TESTING", "1")
        await hw.detect_hardware(ai_enabled=False)
        status = await hw.get_status()
        for key in ("nfc", "led", "audio"):
            assert (
                key in status["hardware"]
            ), f"Plan 17-03: {key} must still be registered when ai_enabled=False"

    @pytest.mark.asyncio
    async def test_rescan_preserves_ai_enabled_false(self, hw, monkeypatch):
        """rescan() does not forget that ai_enabled=False (CONTEXT.md Deferred Ideas)."""
        monkeypatch.setenv("TESTING", "1")
        await hw.detect_hardware(ai_enabled=False)
        await hw.rescan()
        status = await hw.get_status()
        assert (
            "tts" not in status["hardware"]
        ), "Plan 17-03: rescan must preserve ai_enabled=False — tts still absent"

    @pytest.mark.asyncio
    async def test_rescan_preserves_ai_enabled_true(self, hw, monkeypatch):
        """rescan() preserves ai_enabled=True — tts remains registered."""
        monkeypatch.setenv("TESTING", "1")
        await hw.detect_hardware(ai_enabled=True)
        await hw.rescan()
        status = await hw.get_status()
        assert (
            "tts" in status["hardware"]
        ), "Plan 17-03: rescan must preserve ai_enabled=True — tts still present"


class _BoomService:
    """Hardware double whose initialize() raises; tracks shutdown calls."""

    def __init__(self, name: str):
        self._name = name
        self.shutdown_count = 0

    @property
    def is_mock(self) -> bool:
        return True

    async def get_status(self) -> dict:
        return {"name": self._name, "is_mock": True, "status": "ok"}

    async def initialize(self, **kwargs) -> None:
        raise RuntimeError(f"{self._name} init boom")

    async def shutdown(self) -> None:
        self.shutdown_count += 1


class _LoadedTts:
    """TTS double reporting the model as loaded (or not)."""

    def __init__(self, loaded: bool = True):
        self.is_loaded = loaded
        self.shutdown_count = 0
        self.initialize_count = 0

    @property
    def is_mock(self) -> bool:
        return False

    async def get_status(self) -> dict:
        return {"name": "tts", "is_mock": False, "status": "ok"}

    async def initialize(self) -> None:
        self.initialize_count += 1

    async def shutdown(self) -> None:
        self.shutdown_count += 1


class _RecordingNfc(MockNFCService):
    """Mock NFC recording the order of initialize/start_polling calls."""

    def __init__(self):
        super().__init__()
        self.events: list[str] = []

    async def initialize(self) -> None:
        self.events.append("initialize")
        await super().initialize()

    async def start_polling(self, callback) -> None:
        self.events.append("start_polling")
        await super().start_polling(callback)


class TestHardwareServiceIsolation:
    """T14: a failing service must not take the other services down."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing", ["tts", "nfc", "led", "audio"])
    @pytest.mark.parametrize("fail_at", ["factory", "initialize"])
    async def test_failing_service_isolated(self, monkeypatch, failing, fail_at):
        """One service failing (factory or initialize) leaves the rest working.

        The failed service is not registered, its half-started instance is
        shut down, and get_status reports it as error with its message.
        """
        monkeypatch.setenv("TESTING", "1")
        boom = _BoomService(failing)

        def factory_boom():
            raise RuntimeError("factory boom")

        factory_target = {
            "tts": "app.services.tts_engine.TTSEngine",
            "nfc": "app.services.nfc_handler.create_nfc_service",
            "led": "app.services.led_controller.create_led_service",
            "audio": "app.services.audio_player.create_audio_player",
        }[failing]
        if fail_at == "factory":
            monkeypatch.setattr(factory_target, factory_boom)
        else:
            monkeypatch.setattr(factory_target, lambda: boom)

        hw = HardwareManager()
        await hw.detect_hardware(ai_enabled=True)

        assert hw.get_service(failing) is None
        for other in ("tts", "nfc", "led", "audio"):
            if other != failing:
                assert hw.get_service(other) is not None
        status = await hw.get_status()
        entry = status["hardware"][failing]
        assert entry["status"] == "error"
        expected = "factory boom" if fail_at == "factory" else f"{failing} init boom"
        assert expected in entry["error_message"]
        if fail_at == "initialize":
            assert boom.shutdown_count == 1
        await hw.shutdown()

    @pytest.mark.asyncio
    async def test_failed_service_recovers_on_next_rescan(self, monkeypatch):
        """A service that failed and works on the next rescan stops being error."""
        monkeypatch.setenv("TESTING", "1")
        calls = {"n": 0}

        def flaky_factory():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return MockNFCService()

        monkeypatch.setattr(
            "app.services.nfc_handler.create_nfc_service", flaky_factory
        )
        hw = HardwareManager()
        await hw.detect_hardware(ai_enabled=False)
        status = await hw.get_status()
        assert status["hardware"]["nfc"]["status"] == "error"

        await hw.rescan()
        status = await hw.get_status()
        assert hw.get_service("nfc") is not None
        assert status["hardware"]["nfc"]["status"] != "error"
        await hw.shutdown()


class TestRescanKeepsLoadedVoice:
    """T14: a loaded TTS engine survives rescan — no shutdown, no reload."""

    @pytest.mark.asyncio
    async def test_rescan_keeps_loaded_voice(self, monkeypatch):
        """Loaded voice: same instance after rescan, no shutdown/initialize."""
        monkeypatch.setenv("TESTING", "1")
        hw = HardwareManager()
        await hw.detect_hardware(ai_enabled=True)
        loaded = _LoadedTts(loaded=True)
        hw.register_service("tts", loaded)
        with patch("app.services.tts_engine.TTSEngine") as mock_tts:
            mock_tts.return_value.initialize = AsyncMock()
            await hw.rescan()
        assert hw.get_service("tts") is loaded
        assert loaded.shutdown_count == 0
        assert loaded.initialize_count == 0
        mock_tts.assert_not_called()
        await hw.shutdown()

    @pytest.mark.asyncio
    async def test_rescan_replaces_unloaded_voice(self, monkeypatch):
        """Unloaded voice: replaced by a fresh engine, old one shut down."""
        from app.config import Settings

        monkeypatch.setenv("TESTING", "1")
        hw = HardwareManager()
        await hw.detect_hardware(ai_enabled=True)
        unloaded = _LoadedTts(loaded=False)
        hw.register_service("tts", unloaded)
        with (
            patch("app.services.tts_engine.TTSEngine") as mock_tts,
            patch("app.config.ConfigManager") as mock_cm,
        ):
            mock_cm.return_value.load.return_value = Settings(
                tts_voice="es_ES-test",
                tts_speaker="F",
                tts_length_scale=1.0,
            )
            mock_tts.return_value.initialize = AsyncMock()
            await hw.rescan()
        assert hw.get_service("tts") is not unloaded
        assert unloaded.shutdown_count == 1
        await hw.shutdown()


class TestRescanPreservesNfcSubscribers:
    """T14: rescan must carry the NFC subscribers over to the new service."""

    @pytest.mark.asyncio
    async def test_rescan_preserves_nfc_subscribers(self, monkeypatch):
        """A tap on the new service reaches the old subscriber exactly once,
        and the new service subscribes AFTER initialize()."""
        monkeypatch.setenv("TESTING", "1")
        monkeypatch.setattr(
            "app.services.nfc_handler.create_nfc_service", lambda: MockNFCService()
        )
        hw = HardwareManager()
        await hw.detect_hardware(ai_enabled=False)
        old = hw.get_service("nfc")
        seen: list[str] = []
        await old.start_polling(lambda uid: seen.append(uid))

        new = _RecordingNfc()
        monkeypatch.setattr("app.services.nfc_handler.create_nfc_service", lambda: new)
        await hw.rescan()

        assert hw.get_service("nfc") is new
        assert new.events == ["initialize", "start_polling"]
        new.simulate_tap("AA:BB:CC:01")
        assert seen == ["AA:BB:CC:01"]
        await hw.shutdown()


class TestRescanGuard:
    """T14: two concurrent rescans — the second raises, the flag is released."""

    @pytest.mark.asyncio
    async def test_second_rescan_raises_while_first_runs(self, monkeypatch):
        """A rescan in flight makes the second one raise RescanInProgressError;
        once the first finishes, rescanning works again."""
        monkeypatch.setenv("TESTING", "1")
        hw = HardwareManager()
        await hw.detect_hardware(ai_enabled=False)

        gate = asyncio.Event()
        real_detect = hw.detect_hardware

        async def slow_detect(ai_enabled: bool) -> None:
            await gate.wait()
            await real_detect(ai_enabled)

        hw.detect_hardware = slow_detect
        first = asyncio.create_task(hw.rescan())
        await asyncio.sleep(0)  # let the first rescan reach the gate
        with pytest.raises(RescanInProgressError):
            await hw.rescan()
        gate.set()
        await first
        await hw.rescan()  # repeatable once finished
        await hw.shutdown()

    @pytest.mark.asyncio
    async def test_rescan_not_blocked_after_failure(self, monkeypatch):
        """If detect_hardware raises, the next rescan is not blocked."""
        monkeypatch.setenv("TESTING", "1")
        hw = HardwareManager()
        await hw.detect_hardware(ai_enabled=False)
        real_detect = hw.detect_hardware
        calls = {"n": 0}

        async def flaky_detect(ai_enabled: bool) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            await real_detect(ai_enabled)

        hw.detect_hardware = flaky_detect
        with pytest.raises(RuntimeError):
            await hw.rescan()
        await hw.rescan()  # must not raise RescanInProgressError
        await hw.shutdown()


class TestRescanRelink:
    """T14: rescan(relink=...) calls relink once, with new services registered."""

    @pytest.mark.asyncio
    async def test_relink_called_once_with_new_services(self, monkeypatch):
        """relink runs after detect_hardware — the new services are live."""
        monkeypatch.setenv("TESTING", "1")
        hw = HardwareManager()
        await hw.detect_hardware(ai_enabled=False)
        calls = {"n": 0}
        seen: dict = {}

        def relink() -> None:
            calls["n"] += 1
            seen["nfc"] = hw.get_service("nfc")

        await hw.rescan(relink=relink)
        assert calls["n"] == 1
        assert seen["nfc"] is hw.get_service("nfc")
        assert seen["nfc"] is not None
        await hw.shutdown()


class TestGetStatusConcurrentMutation:
    """T20b: get_status iterates over snapshots — a concurrent rescan
    registering services (or recording failures) mid-loop must not raise."""

    @pytest.mark.asyncio
    async def test_get_status_survives_registration_during_iteration(self):
        """(*) Registering a service and a failure while get_status awaits
        inside its loop does not raise RuntimeError."""

        class SlowService(HardwareService):
            async def get_status(self) -> dict:
                # Yield to the event loop while get_status is iterating.
                await asyncio.sleep(0.02)
                return {
                    "name": "slow",
                    "is_mock": True,
                    "status": "ok",
                    "error_message": None,
                }

        hw = HardwareManager()
        hw.register_service("slow", SlowService())
        hw._failed["gone"] = "boom"

        async def mutate() -> None:
            await asyncio.sleep(0.01)
            hw.register_service("late", SlowService())
            hw._failed["new"] = "boom2"

        task = asyncio.create_task(mutate())
        status = await hw.get_status()  # must not raise
        await task
        assert "slow" in status["hardware"]
        assert "gone" in status["hardware"]
        await hw.shutdown()
