"""Hardware service manager."""

import json
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Any, cast

from app.models.system import HardwareState, SystemStatus
from app.services.base import HardwareService


class RescanInProgressError(RuntimeError):
    """Raised when a second rescan starts while one is already running."""


class HardwareManager:
    """Manage hardware services and detect hardware."""

    def __init__(self) -> None:
        """Initialize hardware manager."""
        self._services: dict[str, HardwareService] = {}
        # name → error message of the last failed detection attempt. Failed
        # services are NOT registered (get_service returns None, which every
        # consumer already tolerates); get_status still reports them as error
        # so the boot warning light keeps shining.
        self._failed: dict[str, str] = {}
        self._rescan_in_progress = False
        self._start_time = time.time()
        self._version = "0.1.0"

    def register_service(self, name: str, service: HardwareService) -> None:
        """Register a hardware service.

        Args:
            name: Service name (e.g., "nfc", "led", "audio")
            service: HardwareService instance
        """
        self._services[name] = service
        self._failed.pop(name, None)

    def get_service(self, name: str) -> HardwareService | None:
        """Return a registered hardware service, or None when absent."""
        return self._services.get(name)

    async def get_status(self) -> dict:
        """Get status of all hardware services.

        Returns:
            dict with SystemStatus data
        """
        hardware_states = {}

        # Snapshot the dicts: there are awaits inside the loops and a
        # concurrent rescan would mutate them mid-iteration.
        for name, service in list(self._services.items()):
            try:
                service_status = await service.get_status()
                hardware_states[name] = HardwareState(**service_status)
            except Exception as e:
                # If service fails to report status, mark as error
                hardware_states[name] = HardwareState(
                    name=name,
                    is_mock=getattr(service, "is_mock", True),
                    status="error",
                    error_message=str(e),
                )

        # Services whose detection failed are not registered, but the boot
        # warning light (status == "error") must keep shining for them.
        for name, message in list(self._failed.items()):
            hardware_states[name] = HardwareState(
                name=name,
                is_mock=False,
                status="error",
                error_message=message,
            )

        status = SystemStatus(
            hardware=hardware_states,
            uptime_seconds=time.time() - self._start_time,
            version=self._version,
        )
        return status.model_dump()

    async def _detect_service(
        self,
        name: str,
        create: Callable[[], Awaitable[HardwareService]] | None,
        initialize: bool = True,
    ) -> None:
        """Detect one hardware service in isolation.

        Shuts the old instance down first (a failing shutdown never blocks),
        then creates the new one via *create*, initializes it and registers
        it. NFC subscribers of the old instance are read BEFORE its shutdown
        (which clears them) and re-subscribed AFTER initialize() — addObserver
        fires immediately for a card resting on the reader, which would
        replay the story.

        On failure: a JSON line goes to stderr, the half-started service is
        shut down if it was created, nothing is registered, and the error is
        recorded in self._failed. *create* None only shuts the old service
        down (used when ai_enabled drops the TTS engine).
        """
        old_service = self._services.pop(name, None)
        subscribers: list[Callable[[str], None]] = []
        if old_service is not None:
            get_subscribers = getattr(old_service, "subscribers", None)
            if callable(get_subscribers):
                subscribers = list(get_subscribers())
            try:
                await old_service.shutdown()
            except Exception:
                # A failing old service must not block the rescan
                pass
        if create is None:
            return

        service = None
        try:
            service = await create()
            if initialize:
                await service.initialize()
            for cb in subscribers:
                # Only NFC services carry subscribers; the manager is
                # service-agnostic, so Any is the honest type here.
                await cast(Any, service).start_polling(cb)
            self.register_service(name, service)
        except Exception as e:
            print(
                json.dumps(
                    {
                        "event": "hardware_service_failed",
                        "service": name,
                        "reason": type(e).__name__,
                    }
                ),
                file=sys.stderr,
            )
            if service is not None:
                try:
                    await service.shutdown()
                except Exception:
                    pass
            self._failed[name] = str(e) or type(e).__name__

    async def detect_hardware(self, ai_enabled: bool) -> None:
        """Detect available hardware and register services.

        When ai_enabled is False, the Piper TTS engine is NOT loaded
        (CONTEXT.md D-14, D-15). Other peripherals always probe.

        Each service is probed in its own try/except: a failing service is
        recorded in self._failed and left unregistered instead of taking the
        whole detection down. "gpio" is registered by the lifespan, not here —
        leave it alone.
        """
        self._ai_enabled: bool = ai_enabled

        async def create_tts() -> HardwareService:
            from app.config import ConfigManager
            from app.services.tts_engine import TTSEngine

            tts_engine = TTSEngine()
            try:
                tts_cfg = ConfigManager().load()
                await tts_engine.initialize(
                    model_name=tts_cfg.tts_voice,
                    # tts_speed is a user-facing speed multiplier; Piper's
                    # length_scale is its inverse (>1 = slower), so divide.
                    length_scale=tts_cfg.tts_length_scale / tts_cfg.tts_speed,
                    speaker=tts_cfg.tts_speaker,
                )
            except Exception:
                # Half-started engine: shut it down so the ~400MB model
                # attempt doesn't leak, then let _detect_service record it.
                try:
                    await tts_engine.shutdown()
                except Exception:
                    pass
                raise
            return tts_engine

        async def create_nfc() -> HardwareService:
            from app.services.nfc_handler import create_nfc_service

            return create_nfc_service()

        async def create_led() -> HardwareService:
            from app.services.led_controller import create_led_service

            return create_led_service()

        async def create_audio() -> HardwareService:
            from app.services.audio_player import create_audio_player

            return create_audio_player()

        # TTS: keep a loaded engine across rescans — reloading Piper (~400MB)
        # on every rescan is wasted work, and app.state.tts_pipeline may still
        # point at the current instance. create_tts initializes the engine
        # itself (it needs the voice config), so skip the generic initialize.
        old_tts = self._services.get("tts")
        if ai_enabled and old_tts is not None and getattr(old_tts, "is_loaded", False):
            pass
        elif ai_enabled:
            await self._detect_service("tts", create_tts, initialize=False)
        else:
            await self._detect_service("tts", None)

        await self._detect_service("nfc", create_nfc)
        await self._detect_service("led", create_led)
        await self._detect_service("audio", create_audio)

    async def rescan(self, relink: Callable[[], None] | None = None) -> dict:
        """Rescan for hardware changes.

        Args:
            relink: optional callback invoked after detect_hardware and before
                get_status, still inside the in-progress guard — consumers
                re-point at the new services while a second rescan cannot
                leave them pointing at None.

        Raises:
            RescanInProgressError: if a rescan is already running.

        Returns:
            Updated SystemStatus dict
        """
        if self._rescan_in_progress:
            raise RescanInProgressError("A rescan is already in progress")
        self._rescan_in_progress = True
        try:
            await self.detect_hardware(ai_enabled=self._ai_enabled)
            if relink is not None:
                relink()
            return await self.get_status()
        finally:
            self._rescan_in_progress = False

    async def shutdown(self) -> None:
        """Shutdown all hardware services."""
        for service in self._services.values():
            try:
                await service.shutdown()
            except Exception:
                # Ignore shutdown errors
                pass
        self._services.clear()
        self._failed.clear()
