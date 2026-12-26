"""NFC router with SSE endpoints for card tap events.

NFC Integration Flow:
---------------------

Admin Panel (Teacher):
    1. EventSource('/api/nfc/read') connects to SSE stream
    2. On 'card' event with UID, display prompt to assign card
    3. POST /api/stories/{id}/nfc with {"nfc_uid": "..."} to assign
    4. Story is now linked to the physical NFC card

Kiosk (Child):
    1. EventSource('/api/nfc/read') connects to SSE stream
    2. On 'card' event with UID, GET /api/stories/nfc/{uid}
    3. If story found, trigger playback with LED feedback
    4. Child hears their personalized story

Card Type Routing (v1.2):
    - story cards: existing playback flow, clear session
    - parameter cards: add to session buffer, emit enriched SSE
    - go cards: emit session params, clear session
    - unknown cards: emit card_type="unknown"
"""

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from typing import cast

from fastapi import APIRouter, Depends, Request
from sse_starlette import EventSourceResponse

from app.dependencies import get_hardware, get_story_manager
from app.services.hardware_manager import HardwareManager
from app.services.led_animator import Mode
from app.services.nfc_handler import NFCService
from app.services.session_manager import SessionManager
from app.services.story_manager import StoryManager

router = APIRouter(prefix="/api/nfc", tags=["nfc"])

# Global session — one kiosk = one session
session_manager = SessionManager(timeout_seconds=30)


class _CardTapHub:
    """Fan-out hub: every card tap is processed exactly ONCE and the
    resulting event is delivered to each open /api/nfc/read connection of
    the same hardware.

    One task per hub drains the tap queue in order; _on_tap is called from
    the reader thread and only schedules the UID onto the loop. The hub
    exists only while at least one connection is open, so it never holds
    event-loop references or stale services.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._taps: asyncio.Queue[str] = asyncio.Queue()
        self._queues: list[asyncio.Queue] = []
        self._task: asyncio.Task | None = None
        # Most recent connection wins for story_manager / animator lookup.
        self._story_manager: StoryManager | None = None
        self._app = None

    def attach(self, app, story_manager: StoryManager) -> None:
        """Point the hub at the most recent connection's dependencies."""
        self._app = app
        self._story_manager = story_manager

    def add_queue(self) -> asyncio.Queue:
        """Add this connection's delivery queue; start the drain task once."""
        queue: asyncio.Queue = asyncio.Queue()
        self._queues.append(queue)
        if self._task is None:
            self._task = self._loop.create_task(self._run())
        return queue

    def detach(self, queue: asyncio.Queue) -> bool:
        """Remove a connection queue; True when this was the last one."""
        self._queues.remove(queue)
        return not self._queues

    def cancel(self) -> None:
        """Cancel the drain task. Synchronous on purpose: the caller must
        do this BEFORE any await so a concurrent connection creates a fresh
        hub instead of inheriting a half-closed one."""
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def _on_tap(self, uid: str) -> None:
        """Reader-thread callback: only hand the UID to the loop."""
        self._loop.call_soon_threadsafe(self._taps.put_nowait, uid)

    async def _run(self) -> None:
        """Single drain task: process each tap once, fan the event out."""
        while True:
            uid = await self._taps.get()
            try:
                event = await self._process(uid)
            except Exception as e:
                # A broken tap (e.g. StoryIndexError on a damaged index)
                # must not kill the stream: log and serve the next tap.
                # CancelledError is a BaseException, so it propagates.
                print(
                    json.dumps({"event": "nfc_tap_failed", "reason": type(e).__name__}),
                    file=sys.stderr,
                )
                continue
            for queue in list(self._queues):
                queue.put_nowait(event)

    async def _process(self, uid: str) -> dict:
        """Process one tap — the logic that used to live inline in the SSE
        generator, unchanged (events, lights, session)."""
        # attach() always runs before the drain task is created.
        assert self._app is not None
        assert self._story_manager is not None

        # Phase 33-05 D-01: reach the engine via the SAFE getattr pattern.
        # tests/test_api/test_nfc.py builds TestClient(app) WITHOUT a context
        # manager, so the lifespan never runs and app.state.led_animator is
        # never set; direct attribute access would raise AttributeError
        # (T-33-11). Every call below is None-guarded so a missing engine
        # degrades to no LED feedback rather than breaking the NFC SSE stream.
        animator = getattr(self._app.state, "led_animator", None)

        card = await asyncio.to_thread(self._story_manager.get_card, uid)

        card_type = card.get("type") if card else None
        if card_type not in ("story", "parameter", "go"):
            # Unregistered card, or one without a recognized type: same
            # unknown event, and NO lights and NO session side effects.
            return {
                "event": "card",
                "data": json.dumps({"uid": uid, "card_type": "unknown"}),
            }
        if card_type == "story":
            session_manager.clear()
            # LED-13 / D-11: brief neutral/white confirmation flash
            # (D-19 rate-limited inside the engine — a double-tap shows
            # one flash). Driven through the engine, the sole writer.
            if animator is not None:
                animator.flash(255, 255, 255, ms=200)
            return {
                "event": "card",
                "data": json.dumps({"uid": uid, "card_type": "story"}),
            }
        if card_type == "parameter":
            # SessionManager has side effects on each tap — call it
            # exactly once and reuse its return value for the count.
            params = session_manager.add_parameter(card)
            n = len(params)
            # LED-19 / D-20: drive Mode.PARAM with n_params from the
            # session so each parameter tap lights one more pixel from
            # index 0 in the neutral accumulation color. Mode.PARAM
            # renders led_effects.param_fill(n_params=n). NOT PROGRESS
            # / THINKING — parameter accumulation is its own mode.
            if animator is not None:
                animator.set_mode(Mode.PARAM, n_params=n)
            return {
                "event": "card",
                "data": json.dumps(
                    {
                        "uid": uid,
                        "card_type": "parameter",
                        "category": card.get("category", ""),
                        "value": card.get("value", ""),
                        "emoji": card.get("emoji", ""),
                        "label": card.get("label", ""),
                    }
                ),
            }
        # go
        params = session_manager.get_and_clear()
        # LED-14 / D-11: distinct longer celebratory green flash
        # (~400 ms) for the "start!" moment. Same rate-limited
        # overlay slot as the tap flash. Driven through the engine.
        if animator is not None:
            animator.flash(0, 255, 0, ms=400)
        return {
            "event": "card",
            "data": json.dumps(
                {
                    "uid": uid,
                    "card_type": "go",
                    "parameters": params,
                }
            ),
        }


# hardware → hub. The hub exists only while some connection is open.
_card_tap_hubs: dict[HardwareManager, _CardTapHub] = {}


@router.get("/read")
async def read_nfc_cards(
    request: Request,
    hardware: HardwareManager = Depends(get_hardware),
    story_manager: StoryManager = Depends(get_story_manager),
) -> EventSourceResponse:
    """Stream NFC card tap events via Server-Sent Events.

    Returns SSE stream with enriched events including card_type:
    {"uid": "04:A3:5B:C2:D4:30", "card_type": "story"}
    {"uid": "...", "card_type": "parameter", "category": "...", ...}
    {"uid": "...", "card_type": "go"}
    {"uid": "...", "card_type": "unknown"}
    """

    async def event_stream() -> AsyncIterator[dict]:
        """Generate SSE events for NFC card taps."""
        nfc_service = hardware.get_service("nfc")
        if not nfc_service:
            yield {
                "event": "error",
                "data": json.dumps({"error": "NFC service not available"}),
            }
            return

        # Connect step 1 (synchronous): get or create this hardware's hub,
        # add this connection's queue.
        loop = asyncio.get_running_loop()
        hub = _card_tap_hubs.get(hardware)
        if hub is None:
            hub = _CardTapHub(loop)
            _card_tap_hubs[hardware] = hub
        hub.attach(request.app, story_manager)
        queue = hub.add_queue()

        try:
            # Connect step 2: register on EVERY connection, not just the
            # first — start_polling ignores a repeated callback, and this
            # way the reader recovers if a rescan lost the registration.
            await cast(NFCService, nfc_service).start_polling(hub._on_tap)
            while True:
                yield await queue.get()
        finally:
            # Disconnect: remove this connection's queue. If it was the
            # last, BEFORE any await, drop the hub and cancel its task —
            # a connection arriving at the same time then creates a fresh
            # hub instead of inheriting a half-closed one.
            last = hub.detach(queue)
            if last:
                _card_tap_hubs.pop(hardware, None)
                hub.cancel()
                # Unregister from the service registered NOW: a rescan may
                # have replaced it while the stream was open (the old one
                # is gone).
                current = hardware.get_service("nfc")
                if current is not None:
                    await cast(NFCService, current).stop_polling(hub._on_tap)

    return EventSourceResponse(event_stream(), media_type="text/event-stream")


@router.get("/status")
async def get_nfc_status(
    hardware: HardwareManager = Depends(get_hardware),
) -> dict:
    """Get NFC service status."""
    nfc_service = hardware.get_service("nfc")
    if not nfc_service:
        return {
            "name": "nfc",
            "is_mock": True,
            "status": "not_connected",
            "error_message": "NFC service not registered",
        }

    return await nfc_service.get_status()
