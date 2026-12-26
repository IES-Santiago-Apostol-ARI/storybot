"""StoryBot FastAPI application."""

# T16: finish an interrupted OTA rollback BEFORE importing FastAPI or the rest
# of app (modules read content/config.json at import time and may fail with
# half-installed dependencies). Skipped under TESTING; the recovery tests call
# the function directly. Must stay above the app imports — hence E402.
import os

if not os.environ.get("TESTING"):
    from app.services.update_recovery import recover_interrupted_update

    recover_interrupted_update()

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.config import get_config_manager
from app.routers.bt import router as bt_router
from app.routers.capabilities import router as capabilities_router
from app.routers.cards import router as cards_router
from app.routers.generate import router as generate_router
from app.routers.generated import router as generated_router
from app.routers.nfc import router as nfc_router
from app.routers.printer import router as printer_router
from app.routers.stickers import router as stickers_router
from app.routers.stories import router as stories_router
from app.routers.system import router as system_router
from app.routers.updates import router as updates_router
from app.routers.wifi import router as wifi_router
from app.services.capability_probe import probe_capability
from app.services.hardware_manager import HardwareManager
from app.services.health_beacon import is_hardware_down, run_health_beacon
from app.services.origin_guard import OriginGuardMiddleware
from app.services.story_generator import StoryGenerator
from app.services.story_manager import StoryIndexError, StoryManager
from app.services.swap_orchestrator import SwapOrchestrator
from app.services.tts_pipeline import TTSPipeline


class NoCacheStaticFiles(StaticFiles):
    """StaticFiles wrapper that adds Cache-Control headers.

    Two cases:

    - Media (audio/image): ``no-store`` — never cache, always fetch fresh.
    - Kiosk code/markup (.js/.css/.html): ``no-cache, must-revalidate`` — the
      browser may keep a copy but MUST revalidate (If-None-Match) before using
      it, so a deployed JS/HTML change is always picked up. Plain StaticFiles
      sends only ETag/Last-Modified with no Cache-Control, which lets Firefox
      heuristically reuse a stale ``script.js`` for minutes/hours after a
      deploy — that is what left the kiosk running old code with no GPIO
      interrupt listener.
    """

    async def get_response(self, path: str, scope) -> Response:
        """Get response with Cache-Control headers for media and code assets."""
        response = await super().get_response(path, scope)

        # Media: never cache.
        if path.endswith(
            (".mp3", ".wav", ".m4a", ".ogg", ".jpg", ".jpeg", ".png", ".webp")
        ):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        # Kiosk code/markup: always revalidate so deploys are never stale.
        # A directory request ("/children/") reaches here as path "." and is
        # served as index.html by html=True, so it matches no extension —
        # check the resolved content type too, or the one file that loads all
        # the others is the one file the kiosk never refreshes.
        elif path.endswith((".js", ".css", ".html")) or response.headers.get(
            "content-type", ""
        ).startswith("text/html"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"

        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager.

    Initialize hardware manager, config, and story manager on startup.
    Shutdown services on shutdown.
    """
    import os

    # Startup
    hardware = HardwareManager()
    # The shared process-wide manager (IMPROVEMENTS.md 2.3): reload()/save()
    # on app.state.config propagates to every get_settings() caller.
    config = get_config_manager()
    story_manager = StoryManager()

    # Store in app state
    app.state.hardware = hardware
    app.state.config = config
    app.state.story_manager = story_manager

    # D-07 / D-12 step 2: probe capability and set both attributes atomically.
    profile = probe_capability()
    app.state.capability = profile
    app.state.ai_enabled = profile.ai_enabled

    # D-12 step 3: AI services only when ai_enabled (D-09 — no stub, no None).
    if profile.ai_enabled:
        app.state.story_generator = StoryGenerator()
        app.state.swap_orchestrator = SwapOrchestrator()

    # Phase 16 D-18: attach printer service for /api/printer/print (router
    # added in 16-04).
    try:
        from app.services.printer_handler import create_printer_service

        app.state.printer = create_printer_service()
    except (
        Exception
    ) as e:  # pragma: no cover — defensive; factory is contracted to never raise
        import json
        import sys

        app.state.printer = None

        print(
            json.dumps({"event": "printer_init_failed", "reason": type(e).__name__}),
            file=sys.stderr,
        )

    # D-08: overwrite capability.printer from probe default (False) to actual result.
    app.state.capability = app.state.capability.model_copy(
        update={
            "printer": app.state.printer is not None
            and not getattr(app.state.printer, "is_mock", True)
        }
    )

    # Phase 16 D-13: 7-day disk hygiene for content/generated/<uuid>/ and for
    # content/stories/<uuid>/ dirs the index no longer references.
    import asyncio

    # Never sweep under pytest: the sweeps delete real content, and a test that
    # repoints only part of StoryManager's dirs (index in tmp, tree on disk)
    # makes live content look unreferenced. Tests that exercise the sweeps opt
    # in with STORYBOT_SWEEP_TEST=1 after repointing every dir at a tmp tree.
    _under_test = os.environ.get("TESTING") or os.environ.get("STORYBOT_LIFESPAN_TEST")
    try:
        if not _under_test or os.environ.get("STORYBOT_SWEEP_TEST"):
            from app.services.generated_sweeper import (
                sweep_generated,
                sweep_orphan_story_dirs,
            )

            await asyncio.to_thread(sweep_generated, story_manager)
            await asyncio.to_thread(sweep_orphan_story_dirs, story_manager)
    except Exception as e:
        import json
        import sys

        print(
            json.dumps({"event": "sweep_failed", "reason": type(e).__name__}),
            file=sys.stderr,
        )

    # Phase 23 D-06: boot-time update check (skip during testing).
    if not os.environ.get("TESTING"):
        try:
            from app.services.update_manager import create_update_manager

            update_mgr = create_update_manager()
            result = await asyncio.wait_for(update_mgr.check_update(), timeout=10)
            app.state.update_available = result.get("update_available", False)
            app.state.update_info = result
        except Exception as e:
            import json
            import sys

            print(
                json.dumps(
                    {
                        "event": "boot_update_check_failed",
                        "reason": type(e).__name__,
                    }
                ),
                file=sys.stderr,
            )
            app.state.update_available = False
            app.state.update_info = {}
    else:
        app.state.update_available = False
        app.state.update_info = {}

    # Initialize config
    _ = config.load()

    # Initialize hardware detection — D-15: pass ai_enabled explicitly.
    # Isolate failures: a single peripheral fault (corrupt config, pyscard
    # import in RealNFCService._start_monitor) must degrade, not kill, boot.
    try:
        await hardware.detect_hardware(ai_enabled=profile.ai_enabled)
    except Exception as e:
        import json
        import sys

        print(
            json.dumps({"event": "hardware_detect_failed", "reason": type(e).__name__}),
            file=sys.stderr,
        )

    # Phase 32 LED-06: construct the LedAnimator render engine on the
    # already-probed led driver and start its loop UNCONDITIONALLY (D-12 /
    # Pitfall 1 — NO TESTING guard, so the loop runs over MockLEDService in CI
    # and /led can route through the engine). The engine is the sole writer.
    led_animator_task = None
    try:
        from app.services.led_animator import LedAnimator

        app.state.led_animator = LedAnimator(hardware.get_service("led"))
        led_animator_task = asyncio.create_task(app.state.led_animator.run())
        # Expose the task on the engine for lifecycle observation (LED-06 test).
        app.state.led_animator._run_task = led_animator_task

        # Phase 33 D-10 / LED-18: arm the engine-internal boot sweep one-shot so
        # it exercises the SPI/MockLEDService path once on startup, then settles
        # to idle. The sweep is engine-internal; the lifespan only arms it.
        app.state.led_animator.set_mode("boot")

        # Phase 33 D-05 / LED-21: feed the idle-only health-beacon status sink.
        # Derive a "a hardware service is down" flag from HardwareManager status
        # (is_hardware_down: any service in "error", or an absent NFC reader)
        # and feed it via set_health. The beacon's idle-only SUPPRESSION lives
        # in the engine (D-14) — the lifespan only supplies status.
        try:
            hw_status = await hardware.get_status()
            app.state.led_animator.set_health(down=is_hardware_down(hw_status))
        except Exception as e:
            import json
            import sys

            print(
                json.dumps(
                    {
                        "event": "led_health_feed_failed",
                        "reason": type(e).__name__,
                    }
                ),
                file=sys.stderr,
            )
    except Exception as e:
        import json
        import sys

        print(
            json.dumps(
                {"event": "led_animator_init_failed", "reason": type(e).__name__}
            ),
            file=sys.stderr,
        )
        app.state.led_animator = None

    # T20b: keep the idle-only beacon fed with the CURRENT hardware state
    # (set_health is only called at boot/rescan otherwise). Created only when
    # the engine exists; cancelled + awaited at shutdown BEFORE hardware.shutdown().
    health_beacon_task = None
    if getattr(app.state, "led_animator", None) is not None:
        health_beacon_task = asyncio.create_task(
            run_health_beacon(hardware, app.state.led_animator)
        )

    # Wire TTS pipeline to loaded engine (D-12 step 8: skip when ai disabled or testing)
    if profile.ai_enabled and not os.environ.get("TESTING"):
        tts_engine = hardware.get_service("tts")
        if tts_engine:
            app.state.tts_pipeline = TTSPipeline(synthesizer=tts_engine)

    # Ensure content directory exists (skip during testing)
    if not os.environ.get("TESTING"):
        content_dir = Path("content/stories")
        content_dir.mkdir(parents=True, exist_ok=True)

        # Ensure stories index exists. Only when there is no index AND no
        # backup: a damaged index with a valid .bak must be recovered by
        # StoryManager, not overwritten with an empty one at boot.
        index_file = content_dir / "stories.json"
        backup_file = content_dir / "stories.json.bak"
        if not index_file.exists() and not backup_file.exists():
            import json

            index_file.write_text(
                json.dumps(
                    {"version": 2, "stories": {}, "nfc_to_story": {}, "cards": {}}
                )
            )

    # Phase 23 D-13: clear .update-state flag on successful boot. T16: also
    # clear the .update-journal (mark first, then journal) — a surviving
    # journal would make the next boot think a rollback was interrupted.
    import json
    import sys

    from app.services.update_recovery import clear_update_marks

    # Relative path, as before: the service's WorkingDirectory is the repo.
    if clear_update_marks(Path(".update-state").parent):
        print(
            json.dumps({"event": "update_state_flag_cleared"}),
            file=sys.stderr,
        )

    # Phase 35 GPIO-05: register gpio service, create shared queue + task,
    # cancel on shutdown. Placed after led_animator, before bt_monitor.
    gpio_task = None
    try:
        from app.services.gpio_handler import create_gpio_service

        gpio_service = create_gpio_service()
        app.state.gpio_events = asyncio.Queue()  # shared; Phase 36 consumes
        await gpio_service.initialize(app.state.gpio_events)
        hardware.register_service("gpio", gpio_service)
        app.state.gpio_service = gpio_service
        gpio_task = asyncio.create_task(gpio_service.run(app.state.gpio_events))
        app.state.gpio_task = gpio_task
    except Exception as e:  # pragma: no cover — defensive; factory never raises
        print(
            json.dumps({"event": "gpio_init_failed", "reason": type(e).__name__}),
            file=sys.stderr,
        )

    # Phase 36 BTN-01/07: GpioDispatcher consumes from gpio_events and routes
    # the four button actions (power/interrupt/animation/image). Cancel on
    # shutdown. app.state.playback is the live PlaybackState snapshot holder
    # (set/cleared by POST /api/system/led/state, D-06/D-07).
    app.state.playback = None
    gpio_dispatcher_task = None
    try:
        from app.services.event_hub import EventHub
        from app.services.gpio_dispatcher import GpioDispatcher

        # Fan-out hub (not a bare Queue): every connected kiosk page must
        # receive every button event. A single Queue would let a second/zombie
        # SSE consumer steal interrupts from the tab playing a story.
        app.state.kiosk_events = EventHub()
        app.state.gpio_dispatcher = GpioDispatcher(
            gpio_events=app.state.gpio_events,
            kiosk_events=app.state.kiosk_events,
            audio_player=hardware.get_service("audio"),
            led_animator=getattr(app.state, "led_animator", None),
            printer=getattr(app.state, "printer", None),
            playback_holder=app.state,
        )
        gpio_dispatcher_task = asyncio.create_task(app.state.gpio_dispatcher.run())
        app.state.gpio_dispatcher_task = gpio_dispatcher_task
    except Exception as e:  # pragma: no cover — defensive
        print(
            json.dumps(
                {"event": "gpio_dispatcher_init_failed", "reason": type(e).__name__}
            ),
            file=sys.stderr,
        )

    # Phase 28 BOOT-04: start health monitor in background (skip during testing).
    bt_monitor_task = None
    if not os.environ.get("TESTING"):
        try:
            from app.services.bt_audio import route_to_bt, route_to_wired
            from app.services.bt_manager import create_bt_manager
            from app.services.bt_monitor import BtMonitor

            app.state.bt_monitor = BtMonitor(
                manager=create_bt_manager(),
                route_to_wired=route_to_wired,
                route_to_bt=route_to_bt,
                failure_threshold=3,
            )
            bt_monitor_task = asyncio.create_task(app.state.bt_monitor.run())
        except Exception as e:
            print(
                json.dumps(
                    {"event": "bt_monitor_init_failed", "reason": type(e).__name__}
                ),
                file=sys.stderr,
            )

    yield

    # Shutdown
    # Phase 32 LED-06 / CR-01: stop the animation loop BEFORE closing hardware.
    # The animator is a *continuous* ~30 FPS writer (unlike bt_monitor), so it
    # must be cancelled + gathered first; otherwise the loop keeps issuing SPI
    # writes against the device that hardware.shutdown() just closed and repaints
    # over the shutdown turn_off(), leaving the strip lit.
    if led_animator_task:
        led_animator_task.cancel()
        await asyncio.gather(led_animator_task, return_exceptions=True)

    # T20b: stop the health beacon before closing hardware — it polls
    # hardware.get_status() and feeds the animator, same reason as the
    # animator loop itself.
    if health_beacon_task:
        health_beacon_task.cancel()
        await asyncio.gather(health_beacon_task, return_exceptions=True)

    # Phase 35 GPIO-05: cancel gpio background task before hardware shutdown.
    if gpio_task:
        gpio_task.cancel()
        await asyncio.gather(gpio_task, return_exceptions=True)

    # Phase 36 BTN-07: cancel gpio dispatcher before hardware shutdown.
    if gpio_dispatcher_task:
        gpio_dispatcher_task.cancel()
        await asyncio.gather(gpio_dispatcher_task, return_exceptions=True)

    # Phase 28 BOOT-04: clean cancel of health monitor — before hardware
    # shutdown. BtMonitor.run() is a live writer: its polling loop calls
    # route_to_wired / route_to_bt, which reorganize the audio sink while the
    # audio service is being torn down. Same reason the LED animator is
    # cancelled first.
    if bt_monitor_task:
        bt_monitor_task.cancel()
        await asyncio.gather(bt_monitor_task, return_exceptions=True)
    app.state.bt_monitor = None

    # A cover swap cut short here would leave llama-server stopped.
    swap_orchestrator = getattr(app.state, "swap_orchestrator", None)
    if swap_orchestrator is not None:
        await swap_orchestrator.shutdown()

    await hardware.shutdown()


app = FastAPI(
    title="StoryBot",
    description="Storytelling robot for children",
    version="0.1.0",
    lifespan=lifespan,
)


@app.exception_handler(StoryIndexError)
async def story_index_error_handler(
    request: Request, exc: StoryIndexError
) -> JSONResponse:
    """A damaged story library is a server-side condition: 503, nothing changed."""
    return JSONResponse(status_code=503, content={"detail": str(exc)})


class NoStoreApiMiddleware:
    """Send ``Cache-Control: no-store`` on every /api/* response.

    API responses had no Cache-Control, so Firefox heuristically cached them.
    The Jetson boots offline with its clock at 1970, which makes a cached
    response (Date in 2026) look fresh forever: the kiosk kept rendering a
    stale empty ``/api/stories`` and never showed saved stories. Pure ASGI
    (not BaseHTTPMiddleware) so SSE streams pass through untouched.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return

        async def send_no_store(message):
            if message["type"] == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower() != b"cache-control"
                ]
                headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_no_store)


# Added BEFORE NoStoreApiMiddleware: the last added is the outermost, so the
# guard's 403 rejections also carry Cache-Control: no-store.
app.add_middleware(OriginGuardMiddleware)
app.add_middleware(NoStoreApiMiddleware)


@app.get("/")
async def root():
    """Redirect root to children's kiosk interface."""
    return RedirectResponse(url="/children/")


# Include routers
app.include_router(system_router, prefix="/api/system", tags=["system"])
app.include_router(nfc_router)
app.include_router(stories_router)
app.include_router(cards_router)
app.include_router(capabilities_router)
app.include_router(generate_router, tags=["generate"])
app.include_router(generated_router)
app.include_router(stickers_router)
app.include_router(printer_router)
app.include_router(wifi_router)
app.include_router(bt_router)
app.include_router(updates_router)

# Mount static files for story content (with no-cache for audio).
# The content dirs are CREATED here, not just checked: nothing creates
# content/generated before the first generation (install.sh only makes
# stories/interactive/images), and a mount decided at import time would
# otherwise be missing until the next restart — first story's audio 404s.
stories_static_dir = Path("content/stories")
stories_static_dir.mkdir(parents=True, exist_ok=True)
app.mount(
    "/static/stories",
    NoCacheStaticFiles(directory=str(stories_static_dir)),
    name="stories",
)

generated_static_dir = Path("content/generated")
generated_static_dir.mkdir(parents=True, exist_ok=True)
app.mount(
    "/static/generated",
    NoCacheStaticFiles(directory=str(generated_static_dir)),
    name="generated",
)

# Mount children's kiosk interface.
# NoCacheStaticFiles (not plain StaticFiles): the kiosk runs unattended and is
# updated in place, so script.js/index.html must always revalidate — otherwise
# Firefox serves stale JS after a deploy and new features (e.g. the GPIO
# interrupt listener) never load.
children_static_dir = Path("static/children")
if children_static_dir.exists():
    app.mount(
        "/children",
        NoCacheStaticFiles(directory=str(children_static_dir), html=True),
        name="children",
    )

# Mount admin panel (html=True enables index.html serving).
# NoCacheStaticFiles: with plain StaticFiles the browser reused a stale
# script.js after a deploy, so new admin buttons rendered with no handler.
admin_static_dir = Path("static/admin")
if admin_static_dir.exists():
    app.mount(
        "/admin",
        NoCacheStaticFiles(directory=str(admin_static_dir), html=True),
        name="admin",
    )

# Mount shared theme directory.
# NoCacheStaticFiles: theme.css is loaded by the unattended kiosk too, so it
# needs the same always-revalidate treatment as /children (see above) or a
# deployed color/theme change never reaches the screen.
shared_static_dir = Path("static/shared")
if shared_static_dir.exists():
    app.mount(
        "/shared",
        NoCacheStaticFiles(directory=str(shared_static_dir)),
        name="shared",
    )
