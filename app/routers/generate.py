"""Generate router — AI story generation endpoint."""

import asyncio
import json
import random
import shutil
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.config import get_settings
from app.services.atomic_io import write_json_atomic
from app.services.cover_prompt_builder import build_translated as build_cover_prompt
from app.services.led_animator import Mode
from app.services.led_effects import hex_to_rgb
from app.services.printer_handler import save_last_cover
from app.services.sentence_buffer import SentenceBuffer, ends_sentence
from app.services.swap_orchestrator import LlamaRelaunchError

router = APIRouter()

GENERATED_DIR = Path("content/generated")
# Played on the speaker when a new cover is printable from the image button.
COVER_CHIME = Path("static/children/assets/chime.wav")
MAX_GENERATED_STORIES = 5

# T12: the prompt asks for 3-5 paragraphs of 2-4 sentences, so a story is
# expected around this many sentences; the real total is unknown until the
# stream ends. The progress bar uses it as the denominator so the bar always
# advances and never fills before time.
EXPECTED_STORY_SENTENCES = 12


# LED-20 / D-21 (PLAN DECISION): the in-flight generation progress bar fills in
# a DEFINED NEUTRAL ACCENT — settings.led_accum_color — because during generation
# no story is saved yet (no led_color). Once the story is saved its real
# led_color governs playback (plan 04). Pinned by test_audio_ready_drives_
# progress_mode_with_accum_color so the color is verifiable, not undefined.
def _gen_progress_rgb() -> tuple[int, int, int]:
    return hex_to_rgb(get_settings().led_accum_color)


class StoryParameter(BaseModel):
    model_config = ConfigDict(extra="allow")
    category: str = Field(..., min_length=1)
    value: str = Field(..., min_length=1)


class StoryGenerateRequest(BaseModel):
    parameters: list[StoryParameter]


def _save_generated_story(
    story_id: str,
    text: str,
    parameters: list[dict],
    dest: Path,
    segments: list[dict] | None = None,
) -> None:
    story_dir = dest / story_id
    story_dir.mkdir(parents=True, exist_ok=True)
    story_data = {
        "id": story_id,
        "text": text,
        "parameters": parameters,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if segments is not None:
        story_data["segments"] = segments
    write_json_atomic(
        story_dir / "story.json", story_data, indent=2, ensure_ascii=False
    )


def _discard_unsaved(story_id: str) -> None:
    """Remove the generated dir of a story that was never saved.

    Deliberately synchronous: in the cancelled-stream path anyio re-cancels
    every await, so the cleanup must not suspend.
    """
    if (GENERATED_DIR / story_id / "story.json").exists():
        return
    shutil.rmtree(GENERATED_DIR / story_id, ignore_errors=True)


# Cover jobs outlive their SSE request: a kiosk that aborts the stream (the
# interrupt button) must not cancel the swap cycle mid-way, and an interrupted
# story still gets a cover for the GPIO image button. Strong refs keep the
# running tasks alive.
_cover_tasks: set[asyncio.Task] = set()


async def _make_cover(
    story_id, params, orchestrator, story_manager, audio=None, release_llama=None
):
    """Draw the cover for *params* and make it the image button's last-cover.

    Attaches it to the saved story when *story_manager* is given (None when the
    story was interrupted before it was saved). Returns the orchestrator's
    ``(preview_path, print_path, gen_seconds)``.
    """
    # Spanish cards -> English prompt; llama-server is still up here.
    positive, negative = await build_cover_prompt(params)
    # Random seed (like the GPIO image button and the admin sticker
    # button) so the same parameters never draw the same sticker
    # twice. It used to be crc32(story_id), which made a regeneration
    # of the same story pixel-identical.
    seed = random.randint(0, 2**32 - 1)
    # The story's llama reservation is released right before the swap: the
    # prompt translation above is done, and with no await between here and
    # the call no sticker can slip in between.
    if release_llama is not None:
        release_llama()
    # The orchestrator bounds the SD worker internally (WORKER_TIMEOUT_S) and
    # always restarts llama in a finally, so it must NOT be wrapped in an
    # external asyncio.wait_for — that cancelled the swap mid-cycle and left
    # llama-server permanently dead.
    result = await orchestrator.generate_cover_for_story(
        story_id, positive, negative, seed
    )
    preview_path, print_path, _gen_seconds = result
    if preview_path and print_path:
        if story_manager is not None:
            await asyncio.to_thread(
                story_manager.attach_cover,
                story_id,
                str(preview_path),
                str(print_path),
            )
        # The GPIO image button prints the last story's cover.
        await asyncio.to_thread(save_last_cover, Path(print_path))
        # Tell whoever is near the printer the image button has a new cover,
        # even when the kiosk aborted the stream. A missing speaker must not
        # fail the cover.
        if audio is not None:
            try:
                await audio.play(COVER_CHIME)
            except Exception as e:
                print(
                    json.dumps(
                        {"event": "cover_chime_failed", "reason": type(e).__name__}
                    ),
                    file=sys.stderr,
                )
    return result


def _cover_task_done(task: asyncio.Task) -> None:
    _cover_tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        # An aborted request no longer awaits its cover: log failures here.
        print(
            json.dumps(
                {
                    "event": "cover_task_failed",
                    "reason": type(task.exception()).__name__,
                }
            ),
            file=sys.stderr,
        )


async def _cover_job(
    story_id, params, orchestrator, story_manager, audio, discard, release_llama=None
):
    """Run the cover job; when *discard* is set, drop the unsaved story's
    folder once the job is over — whatever the outcome (success, failure,
    discard or cancellation)."""
    try:
        return await _make_cover(
            story_id, params, orchestrator, story_manager, audio, release_llama
        )
    finally:
        if discard:
            _discard_unsaved(story_id)


def _start_cover(
    story_id,
    params,
    orchestrator,
    story_manager,
    audio=None,
    discard=False,
    release_llama=None,
) -> asyncio.Task:
    task = asyncio.create_task(
        _cover_job(
            story_id, params, orchestrator, story_manager, audio, discard, release_llama
        )
    )
    _cover_tasks.add(task)
    task.add_done_callback(_cover_task_done)
    if release_llama is not None:

        def _release_on_done(_t: asyncio.Task) -> None:
            # Covers a translation failure and a task cancelled before its
            # first step: the reservation must not outlive the cover job.
            release_llama()

        task.add_done_callback(_release_on_done)
    return task


def _cover_event(event_type: str, data: dict) -> str:
    wrapped = {event_type: data}
    return f"data: {json.dumps(wrapped, ensure_ascii=False)}\n\n"


@router.post("/api/generate/story")
async def generate_story(request: StoryGenerateRequest, fastapi_request: Request):
    if not fastapi_request.app.state.ai_enabled:
        return JSONResponse(
            status_code=503,
            content={"error": "AI not available on this device"},
        )
    if not request.parameters:
        return JSONResponse(status_code=400, content={"error": "parameters required"})

    params = [p.model_dump() for p in request.parameters]

    story_generator = fastapi_request.app.state.story_generator
    tts_pipeline = getattr(fastapi_request.app.state, "tts_pipeline", None)
    story_manager = getattr(fastapi_request.app.state, "story_manager", None)
    orchestrator = getattr(fastapi_request.app.state, "swap_orchestrator", None)
    hardware = getattr(fastapi_request.app.state, "hardware", None)
    audio = hardware.get_service("audio") if hardware is not None else None
    # Phase 33-05 D-01: reach the engine via the SAFE getattr pattern —
    # tests/test_api/test_generate.py builds TestClient(app) WITHOUT a context
    # manager, so the lifespan never runs and app.state.led_animator is never
    # set; direct attribute access would raise AttributeError (T-33-11). Every
    # call below is None-guarded so a missing engine degrades to no LED
    # feedback rather than breaking the generation stream.
    animator = getattr(fastapi_request.app.state, "led_animator", None)

    story_id = str(uuid.uuid4())
    collected_text: list[str] = []
    segments: list[dict] = []
    # One narrator per story: pick the speaker (random M/F for sharvard,
    # per settings.tts_speaker) once and hold it for every segment.
    story_speaker = tts_pipeline.pick_speaker() if tts_pipeline else None
    # Shared with stream(): an interrupted stream starts the cover itself.
    progress = {
        "cover_started": False,
        "story_saved": False,
        "llama_reserved": False,
    }

    def release_llama() -> None:
        """Release this story's llama reservation exactly once.

        The first call decrements the orchestrator's writing counter; later
        calls are no-ops. Deliberately synchronous: the stream's finally runs
        under cancellation, where any await would be re-cancelled.
        """
        if progress["llama_reserved"]:
            progress["llama_reserved"] = False
            if orchestrator is not None:
                orchestrator.story_writing_finished()

    async def _stream_body():
        buf = SentenceBuffer()
        seg_index = 0
        truncated = False
        start_time = time.monotonic()
        first_token_emitted = False

        async def _synth_and_events(sentence):
            """Synthesize one sentence and yield its SSE event(s).

            Appends the segment meta to ``segments`` and drives the LED
            progress/error modes. Shared by the main loop and the flush path
            (IMPROVEMENTS.md 2.1) — behavior identical in both.
            """
            nonlocal seg_index
            meta = await tts_pipeline.synthesize_segment(
                sentence,
                GENERATED_DIR / story_id,
                index=seg_index,
                speaker_id=story_speaker,
            )
            url = (
                f"/static/generated/{story_id}/{meta['audio']}"
                if meta.get("audio")
                else None
            )
            audio_event = {
                "audio_ready": {
                    "index": meta["index"],
                    "url": url,
                    "text": meta["text"],
                },
                "done": False,
            }
            if meta.get("error"):
                audio_event["audio_ready"]["error"] = meta["error"]
            yield f"data: {json.dumps(audio_event, ensure_ascii=False)}\n\n"
            segments.append(meta)
            seg_index += 1

            # Task 12: structured timing for TTS segment synthesis.
            print(
                json.dumps(
                    {
                        "event": "gen_segment_synth",
                        "story_id": story_id,
                        "index": meta["index"],
                        "chars": len(meta["text"]),
                        "ms": (time.monotonic() - start_time) * 1000,
                    }
                ),
                file=sys.stderr,
            )

            # LED-20 / D-21 (PLAN DECISION): each audio_ready advances the
            # per-pixel progress bar with i = segments done and n = the
            # expected story length (T12: EXPECTED_STORY_SENTENCES, grown to
            # i + 1 if the story runs longer), in the defined neutral accent
            # (settings.led_accum_color -> _gen_progress_rgb()) because no
            # story led_color exists mid-stream. n >= i + 1 keeps i < n, so
            # the bar always advances and never fills before time. Driven
            # through the engine, the sole writer. None-guarded.
            if animator is not None:
                animator.set_mode(
                    Mode.PROGRESS,
                    i=seg_index,
                    n=max(EXPECTED_STORY_SENTENCES, seg_index + 1),
                    color=_gen_progress_rgb(),
                )
            # LED-15 / D-09 / D-15: a per-segment synth error drives the
            # engine into gentle amber error mode (never red, never strobe).
            # The engine auto-fades back (D-16).
            if meta.get("error") and animator is not None:
                animator.set_mode(Mode.ERROR)

        # LED-17 / D-08: generation start drives the thinking comet through the
        # engine (sole writer). Cross-fades from idle (LED-22, handled by the
        # engine). None-guarded — T-33-11.
        if animator is not None:
            animator.set_mode(Mode.THINKING)

        # Self-heal: a prior cover swap that timed out or was cancelled can
        # leave llama-server stopped, which otherwise wedges every later
        # generation with "Failed to connect to llama-server". Bring it back
        # before generating (no-op when already up). Mid-swap this waits for
        # the previous story's cover to finish (up to ~2 min) rather than
        # failing, so THINKING is already on screen/LEDs. None-guarded — T-33-11.
        if orchestrator is not None:
            await orchestrator.ensure_llama_running()
            # Reserve llama for the whole story: no cover or sticker swap may
            # stop llama-server mid-writing. No await between the wait and the
            # reservation — a cancelled wait must not count.
            orchestrator.story_writing_started()
            progress["llama_reserved"] = True

        async for event in story_generator.generate_story(params):
            data = json.dumps(event, ensure_ascii=False)
            yield f"data: {data}\n\n"
            if event.get("text"):
                collected_text.append(event["text"])

                # Task 12: structured timing for first LLM token arrival.
                if not first_token_emitted:
                    first_token_emitted = True
                    print(
                        json.dumps(
                            {
                                "event": "gen_first_token",
                                "story_id": story_id,
                                "ms": (time.monotonic() - start_time) * 1000,
                            }
                        ),
                        file=sys.stderr,
                    )

                # Feed text to sentence buffer
                completed = buf.feed(event["text"])
                for sentence in completed:
                    if tts_pipeline:
                        async for chunk in _synth_and_events(sentence):
                            yield chunk

            # LED-15 / D-09: a stream-level generation error (the LLM/TTS
            # pipeline emitted {"error": ...}) drives the engine into error
            # mode through the sole writer. None-guarded.
            if event.get("error") and animator is not None:
                animator.set_mode(Mode.ERROR)

            if event.get("error") and event.get("done"):
                # Terminal failure: the kiosk stops reading on this event.
                # Do not synthesize the buffered tail, do not save, do not
                # draw a cover — the finally discards whatever audio landed.
                return

            if event.get("done"):
                truncated = bool(event.get("truncated"))
                break

        # Flush remaining buffer
        # IMPROVEMENTS.md 3.2 / T13: on finish_reason == "length" the buffer
        # tail may be a mid-word fragment, not a sentence — drop it from
        # narration and from the saved text (a story ending one sentence
        # early beats one that stops mid-word). With the T13 splitting a
        # complete last sentence waits in the buffer (no trailing space), so
        # check pending() BEFORE flush(): a tail that ends a sentence is
        # narrated and saved like any other; only a tail that does not end a
        # sentence — including a signs-only remainder like "¿", which
        # flush() no longer returns — is dropped. All-fragment stories save
        # nothing at all.
        if truncated:
            tail = buf.pending()
            if tail and not ends_sentence(tail):
                buf.flush()  # discard the tail — it is not a sentence
                full_text = "".join(collected_text).rstrip()
                if full_text.endswith(tail):
                    full_text = full_text[: -len(tail)].rstrip()
                collected_text[:] = [full_text] if full_text else []
                print(
                    json.dumps(
                        {
                            "event": "story_truncated",
                            "story_id": story_id,
                            "dropped_chars": len(tail),
                        }
                    ),
                    file=sys.stderr,
                )
        remaining = buf.flush()
        for sentence in remaining:
            if tts_pipeline:
                async for chunk in _synth_and_events(sentence):
                    yield chunk

        # T12: the story is fully synthesized — switch the engine to the
        # playback breath so the lights follow the narration. BEFORE the
        # yield: a kiosk "ended"/"idle" sent on receipt must not be
        # overwritten afterwards. No segment with audio -> no mode change.
        if animator is not None and any(s.get("audio") for s in segments):
            animator.set_mode(Mode.PLAYBACK, color=_gen_progress_rgb())

        # Kiosk contract (IMPROVEMENTS.md 1.1): every audio segment has now
        # been emitted. The {"text": None, "done": true} sentinel above CANNOT
        # serve as the end-of-audio signal — it arrives before the flushed
        # tail. The kiosk marks its playback queue complete here and keeps
        # reading the stream for cover_ready/cover_failed.
        yield f"data: {json.dumps({'audio_complete': True, 'done': False})}\n\n"

        # Task 12: structured timing for pipeline completion.
        full_text = "".join(collected_text)
        print(
            json.dumps(
                {
                    "event": "gen_complete",
                    "story_id": story_id,
                    "segments": len(segments),
                    "chars": len(full_text),
                    "total_ms": (time.monotonic() - start_time) * 1000,
                    "truncated": truncated,
                }
            ),
            file=sys.stderr,
        )

        if collected_text:
            # Task 3 (PLAN.md): cap generated stories at MAX_GENERATED_STORIES.
            # Prune just BEFORE saving (not after): with a skewed clock the
            # new story would look like the oldest and be deleted first.
            # Synchronous, like the save itself — no await between the prune
            # and progress["story_saved"] = True, so a disconnect can never
            # land in between. A prune failure must not block the save.
            if story_manager is not None:
                try:
                    story_manager.prune_generated(MAX_GENERATED_STORIES - 1)
                except Exception as e:
                    print(
                        json.dumps(
                            {"event": "prune_failed", "reason": type(e).__name__}
                        ),
                        file=sys.stderr,
                    )
            _save_generated_story(
                story_id,
                "".join(collected_text),
                params,
                GENERATED_DIR,
                segments=segments,
            )
            progress["story_saved"] = True

        # Cover generation (after story save, audio fully flushed)
        if collected_text and orchestrator and story_manager:
            progress["cover_started"] = True
            try:
                cover_task = _start_cover(
                    story_id,
                    params,
                    orchestrator,
                    story_manager,
                    audio,
                    release_llama=release_llama,
                )
                # shield: a client disconnect cancels this wait, not the job —
                # the cover still lands as last-cover for the image button.
                preview_path, print_path, gen_seconds = await asyncio.shield(cover_task)

                if preview_path and print_path:
                    # Task 12: structured timing for cover generation.
                    print(
                        json.dumps(
                            {
                                "event": "cover_generated",
                                "story_id": story_id,
                                "gen_seconds": gen_seconds,
                            }
                        ),
                        file=sys.stderr,
                    )
                    yield _cover_event(
                        "cover_ready",
                        {
                            "preview_url": (
                                f"/static/generated/{story_id}/cover-preview.png"
                            ),
                            "print_url": (
                                f"/static/generated/{story_id}/cover-print.png"
                            ),
                            "gen_seconds": gen_seconds,
                        },
                    )
                else:
                    yield _cover_event(
                        "cover_failed", {"reason": "orchestrator returned None"}
                    )
            except LlamaRelaunchError:
                if animator is not None:
                    animator.set_mode(Mode.ERROR)
                yield _cover_event("cover_failed", {"reason": "llama_relaunch_failed"})
            except Exception as e:
                if animator is not None:
                    animator.set_mode(Mode.ERROR)
                yield _cover_event("cover_failed", {"reason": type(e).__name__})

    async def stream():
        """Resilience wrapper around the stream body (IMPROVEMENTS.md 1.4).

        The LED engine only ever leaves THINKING/PROGRESS when someone tells
        it to — on a client disconnect (GeneratorExit) nobody will send the
        'ended' state, and an unexpected exception would kill the SSE with no
        error event. Both paths must reset the engine.
        """
        inner = _stream_body()
        finished = False
        try:
            async for chunk in inner:
                yield chunk
            finished = True
        except (GeneratorExit, asyncio.CancelledError):
            # Kiosk aborted mid-generation (interrupt button, tab closed, or
            # the ASGI server cancelling the task on disconnect — uvicorn
            # delivers CancelledError, not GeneratorExit): settle the engine
            # back to idle. Exception: playback may have already started (the
            # kiosk can begin another story), so the engine is not ours to
            # reset. A MagicMock animator reports a Mock for _mode — never
            # equal to Mode.PLAYBACK — so the reset still fires.
            if (
                animator is not None
                and getattr(animator, "_mode", None) != Mode.PLAYBACK
            ):
                animator.set_mode(Mode.IDLE)
            raise
        except Exception as e:
            # Unexpected failure (TTS raise, disk error, ...): end the stream
            # with a terminal error event; ERROR mode auto-fades (D-16).
            if animator is not None:
                animator.set_mode(Mode.ERROR)
            finished = True
            yield f"data: {json.dumps({'error': type(e).__name__, 'done': True})}\n\n"
        finally:
            try:
                await inner.aclose()
            finally:
                if not finished and not progress["cover_started"] and orchestrator:
                    # Interrupted (kiosk aborted the request) before the cover
                    # step: the cover depends only on the cards, so still draw
                    # it in the background — the image button prints it without
                    # the child having to listen to the whole story. An unsaved
                    # story's folder is discarded once the cover work is done.
                    # The cover job holds the llama reservation until its swap
                    # starts, so no sticker can cut in front of it.
                    progress["cover_started"] = True
                    _start_cover(
                        story_id,
                        params,
                        orchestrator,
                        story_manager if progress["story_saved"] else None,
                        audio,
                        discard=not progress["story_saved"],
                        release_llama=release_llama,
                    )
                else:
                    # No cover task is holding the reservation (terminal error,
                    # unexpected exception, no orchestrator/manager/text, or
                    # the cover already released it): release it here —
                    # otherwise the robot would never draw again until a
                    # reboot. When a cover task IS running it owns the
                    # reservation and releases it itself. Everything below is
                    # synchronous: this finally may run under cancellation.
                    if not progress["cover_started"]:
                        release_llama()
                    if not progress["story_saved"] and not progress["cover_started"]:
                        _discard_unsaved(story_id)

    return StreamingResponse(stream(), media_type="text/event-stream")
