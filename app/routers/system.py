"""System status endpoints."""

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator
from enum import Enum

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sse_starlette import EventSourceResponse

from app.dependencies import get_hardware, get_led_animator, get_story_manager
from app.models.system import SystemStatus
from app.services.hardware_manager import HardwareManager, RescanInProgressError
from app.services.led_animator import Mode
from app.services.led_effects import hex_to_rgb
from app.services.platform_detect import detect_platform
from app.services.story_manager import StoryManager

router = APIRouter()


class LEDRequest(BaseModel):
    """LED color control request."""

    color: str = Field(..., description="Hex color like #FF0000")
    brightness: float = Field(
        1.0, ge=0.0, le=1.0, description="Brightness multiplier (0.0-1.0)"
    )

    @field_validator("color")
    @classmethod
    def validate_hex_color(cls, v: str) -> str:
        """Validate hex color format."""
        if not re.match(r"^#[0-9A-Fa-f]{6}$", v):
            raise ValueError("Invalid hex color format")
        return v


class LEDState(str, Enum):
    """Semantic LED playback-lifecycle states (D-02).

    Str-based Enum so Pydantic validates the request ``state`` against the
    exact member set and rejects unknown values with 422 automatically
    (ASVS V5 default-deny — T-33-06 mitigation). There is NO per-frame
    brightness field on this route (D-02 shape locked), so the endpoint
    cannot be abused to re-create a second writer.
    """

    PLAYBACK = "playback"
    PAUSE = "pause"
    RESUME = "resume"
    IDLE = "idle"
    ENDED = "ended"
    THINKING = "thinking"


class LEDStateRequest(BaseModel):
    """Semantic LED state request (D-02 additive endpoint).

    The client sends a semantic state + a story identifier; the backend
    resolves ``led_color`` via ``story_manager`` (D-03) and drives the
    engine. There is no color/brightness field here on purpose.
    """

    state: LEDState
    story_id: str | None = None
    nfc_uid: str | None = None


def _load_story_params(story_id: str | None) -> list[dict]:
    """Load generation parameters for a story (D-07/D-10).

    Curated ``Story`` objects carry no ``parameters`` field; AI-generated
    stories persist them under ``content/generated/<id>/story.json``. Returns
    the saved ``parameters`` list when that file exists, else ``[]`` (a curated
    story yields ``[]`` and the image button falls back to a title-based prompt).
    """
    if not story_id:
        return []
    import json
    from pathlib import Path

    path = Path("content/generated") / story_id / "story.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
        params = data.get("parameters", [])
        return params if isinstance(params, list) else []
    except Exception:
        return []


@router.get("/status", response_model=SystemStatus)
async def get_system_status(
    hardware: HardwareManager = Depends(get_hardware),
) -> SystemStatus:
    """Get system status including all hardware services.

    Returns:
        SystemStatus with hardware states, uptime, and version
    """
    status_dict = await hardware.get_status()
    status_dict["platform"] = detect_platform()
    return SystemStatus(**status_dict)


@router.post("/rescan", response_model=SystemStatus)
async def rescan_hardware(
    request: Request,
    hardware: HardwareManager = Depends(get_hardware),
    animator=Depends(get_led_animator),
) -> SystemStatus:
    """Rescan for hardware changes.

    Returns:
        Updated SystemStatus after rescan

    Raises:
        HTTPException: 409 if a rescan is already in progress
    """
    old_tts = hardware.get_service("tts")

    def relink() -> None:
        # CR-02: rescan re-creates the "led" service, so re-point the
        # sole-writer engine at the freshly-probed driver; otherwise it would
        # keep writing to the orphaned old driver (split-brain / dual SPI
        # owners).
        if animator is not None:
            animator.set_driver(hardware.get_service("led"))
        # The interrupt button must stop the NEW audio player, not the one
        # the rescan just replaced.
        dispatcher = getattr(request.app.state, "gpio_dispatcher", None)
        if dispatcher is not None:
            dispatcher.set_audio_player(hardware.get_service("audio"))
        # A brand-new TTS engine needs a fresh pipeline. app.state is global,
        # so skip under TESTING (same guard as main.py) — it would leak into
        # other tests.
        new_tts = hardware.get_service("tts")
        if (
            new_tts is not None
            and new_tts is not old_tts
            and not os.environ.get("TESTING")
        ):
            from app.services.tts_pipeline import TTSPipeline

            request.app.state.tts_pipeline = TTSPipeline(synthesizer=new_tts)

    try:
        status_dict = await hardware.rescan(relink=relink)
    except RescanInProgressError:
        raise HTTPException(
            status_code=409, detail="Ya hay un reescaneo de hardware en curso"
        )
    # Same criterion as main.py: any service reporting "error" lights the
    # idle-only warning beacon.
    if animator is not None:
        any_down = any(
            svc.get("status") == "error"
            for svc in status_dict.get("hardware", {}).values()
        )
        animator.set_health(down=any_down)
    status_dict["platform"] = detect_platform()
    return SystemStatus(**status_dict)


@router.post("/led")
async def set_led_color(
    request: LEDRequest,
    animator=Depends(get_led_animator),
):
    """Set LED color via the animation engine (sole writer, D-11).

    Args:
        request: LED request with color (hex) and optional brightness
        animator: LedAnimator engine instance (None when not running)

    Returns:
        Status response with color and RGB values

    Raises:
        HTTPException: 503 if the LED engine is not running (D-12)
    """
    if animator is None:
        raise HTTPException(status_code=503, detail="LED engine not available")

    r, g, b = hex_to_rgb(request.color)
    # Apply brightness
    r = int(r * request.brightness)
    g = int(g * request.brightness)
    b = int(b * request.brightness)

    await animator.set_base(r, g, b)
    return {"status": "ok", "color": request.color, "rgb": [r, g, b]}


@router.post("/led/off")
async def turn_off_led(
    animator=Depends(get_led_animator),
):
    """Turn off LED via the animation engine (sole writer, D-11).

    Args:
        animator: LedAnimator engine instance (None when not running)

    Returns:
        Status response

    Raises:
        HTTPException: 503 if the LED engine is not running (D-12)
    """
    if animator is None:
        raise HTTPException(status_code=503, detail="LED engine not available")

    await animator.off()
    return {"status": "ok"}


@router.post("/led/state")
async def set_led_state(
    http_request: Request,
    request: LEDStateRequest,
    animator=Depends(get_led_animator),
    story_manager: StoryManager = Depends(get_story_manager),
):
    """Drive the LED engine into a semantic playback-lifecycle state (D-02).

    Additive — does NOT overload :http:post:`/api/system/led` (D-02 / Phase 32
    sole-writer rule). The route is the SOLE writer's driver: it resolves the
    story ``led_color`` backend-side via ``story_manager`` (D-03) and calls the
    engine's concrete API. The engine is the only thing that writes the strip.

    State mapping (D-12 authoritative pause mechanism — ``pause`` is a ``_paused``
    flag on PLAYBACK, NOT a separate ``Mode``)::

        playback -> animator.set_mode(Mode.PLAYBACK, color=rgb)
        pause    -> animator.pause()       (freeze breath; do NOT set_mode)
        resume   -> animator.resume()      (re-anchor _phase0; do NOT set_mode)
        idle     -> animator.set_mode(Mode.IDLE)
        ended    -> animator.set_mode(Mode.IDLE)  (cross-fades to idle, LED-22)
        thinking -> animator.set_mode(Mode.THINKING)

    Args:
        request: ``LEDStateRequest`` — validated semantic state + optional
            story identifier (``nfc_uid`` takes precedence over ``story_id``).
        animator: LedAnimator engine instance (None when not running).
        story_manager: StoryManager used to resolve ``led_color`` (D-03).

    Returns:
        ``{"status": "ok", "state": <state>, "rgb": [r,g,b] | null}`` — the
        resolved RGB is included only when a story identifier resolved a color.

    Raises:
        HTTPException: 503 if the LED engine is not running (mirrors /led).
    """
    # T-33-08: never assume the engine exists; mirror the /led 503-on-None.
    if animator is None:
        raise HTTPException(status_code=503, detail="LED engine not available")

    # D-03: resolve the story's led_color backend-side. NFC uid takes
    # precedence; fall back to story_id; None when neither resolves (the
    # engine falls back gracefully — T-33-07 accept disposition).
    rgb: tuple[int, int, int] | None = None
    story = None
    if request.nfc_uid:
        story = await asyncio.to_thread(story_manager.get_story_by_nfc, request.nfc_uid)
    elif request.story_id:
        story = await asyncio.to_thread(story_manager.get_story, request.story_id)
    if story is not None and getattr(story, "led_color", None):
        rgb = hex_to_rgb(story.led_color)

    state = request.state

    # KIOSK-01 (D-06/D-07): track the currently-playing story server-side by
    # piggybacking this handler. Set a minimal snapshot {story_id, params,
    # title} on app.state.playback on PLAYBACK (reusing the story resolved
    # above — its title feeds the image button's D-10 fallback); clear it on
    # IDLE/ENDED; leave it untouched on PAUSE/RESUME.
    previous = getattr(http_request.app.state, "playback", None)
    if state == LEDState.PLAYBACK:
        if story is not None:
            resolved_story_id = getattr(story, "id", None)
            http_request.app.state.playback = {
                "story_id": resolved_story_id,
                "params": _load_story_params(resolved_story_id),
                "title": getattr(story, "title", "") or "",
                "has_own_cover": bool(getattr(story, "cover_image", None)),
                "cover_image": getattr(story, "cover_image", None),
            }
    elif state in (LEDState.IDLE, LEDState.ENDED):
        http_request.app.state.playback = None

    # Image button prints content/last-cover: refresh it when a recorded story
    # ends, or is abandoned mid-playback (kiosk drops to idle with a snapshot
    # still set), so a child can print a cover without hearing the whole
    # story. Live generated stories never resolve here (synthetic id);
    # generate.py copies theirs.
    from app.services.printer_handler import save_story_cover

    if state == LEDState.ENDED and story is not None:
        await asyncio.to_thread(save_story_cover, story.id, story.cover_image)
    elif state == LEDState.IDLE and previous and previous.get("story_id"):
        await asyncio.to_thread(
            save_story_cover, previous["story_id"], previous.get("cover_image")
        )

    if state == LEDState.PLAYBACK:
        # D-13: PLAYBACK is a base mode; pass the resolved color so the
        # breathing effect renders in the story color. None is acceptable —
        # the engine keeps the last mode_color.
        animator.set_mode(Mode.PLAYBACK, color=rgb)
    elif state == LEDState.PAUSE:
        # D-12: authoritative pause — freeze the breath via the _paused flag,
        # NOT a set_mode call.
        animator.pause()
    elif state == LEDState.RESUME:
        # D-12: resume re-anchors _phase0 so the breath continues smoothly.
        animator.resume()
    elif state == LEDState.IDLE:
        animator.set_mode(Mode.IDLE)
    elif state == LEDState.ENDED:
        # LED-12 / D-12: ended cross-fades to idle (Mode.IDLE renders the
        # configured idle glow).
        animator.set_mode(Mode.IDLE)
    elif state == LEDState.THINKING:
        animator.set_mode(Mode.THINKING)

    return {"status": "ok", "state": state.value, "rgb": list(rgb) if rgb else None}


@router.get("/events")
async def system_events(request: Request) -> EventSourceResponse:
    """Stream server→kiosk events (GPIO buttons) via Server-Sent Events.

    Subscribes to ``app.state.kiosk_events`` (an :class:`EventHub`), the
    fan-out hub the GpioDispatcher publishes to when a physical button fires.
    Each connection gets its OWN queue so every connected kiosk page receives
    every event — a second/zombie SSE consumer can no longer steal an interrupt
    from the tab playing a story. Each queued dict carries a ``type`` and is
    emitted as an SSE event of that name so the kiosk can
    ``addEventListener("interrupt")`` (return home) and
    ``addEventListener("image")`` (show generated cover).

    The hub only exists once the lifespan has run; when it is missing (e.g. a
    bare TestClient with no lifespan) the stream closes immediately rather than
    raising. The subscription is always released on disconnect/cancel.
    """

    async def event_stream() -> AsyncIterator[dict]:
        hub = getattr(request.app.state, "kiosk_events", None)
        if hub is None:
            return
        queue = hub.subscribe()
        try:
            while True:
                event = await queue.get()
                yield {
                    "event": event.get("type", "message"),
                    "data": json.dumps(event),
                }
        finally:
            hub.unsubscribe(queue)

    return EventSourceResponse(event_stream(), media_type="text/event-stream")


@router.post("/poweroff")
async def poweroff_system():
    """Initiate system poweroff.

    Starts the configured poweroff command as a detached subprocess so the
    FastAPI event loop is not blocked. Returns immediately with status ok.

    Returns:
        Status response confirming the poweroff command was initiated.
    """
    from app.services.system_control import poweroff

    await poweroff()
    return {"status": "ok"}
