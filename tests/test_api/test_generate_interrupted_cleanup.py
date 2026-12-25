"""Interrupted/failed generations leave no audio on disk and no stuck LEDs.

A kiosk that aborts the SSE request (interrupt button, tab closed) or an ASGI
server that cancels the task (uvicorn, ASGI 2.3) must not leave the LED engine
in THINKING, nor a half-written story folder behind. A failed generation must
never cost a saved story.

Every test points generate.GENERATED_DIR and printer_handler.LAST_COVER at
tmp_path and uses doubles for the orchestrator and build_cover_prompt — no
sudo, no systemctl, no real image process, no writes to the real content/.
"""

import asyncio
import json
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.routers import generate
from app.routers.generate import StoryGenerateRequest, generate_story
from app.services import printer_handler
from app.services.led_animator import Mode
from app.services.story_manager import StoryManager

BODY = StoryGenerateRequest(parameters=[{"category": "personaje", "value": "robot"}])


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    """Point the generated dir and the last-cover file at tmp_path."""
    generated = tmp_path / "generated"
    generated.mkdir()
    monkeypatch.setattr(generate, "GENERATED_DIR", generated)
    last_cover = tmp_path / "last-cover"
    monkeypatch.setattr(printer_handler, "LAST_COVER", last_cover)
    return generated, last_cover


@pytest.fixture(autouse=True)
def cover_prompt_double(monkeypatch):
    """Never build a real prompt / never touch the real image pipeline."""
    monkeypatch.setattr(
        generate, "build_cover_prompt", AsyncMock(return_value=("pos", "neg"))
    )


@pytest.fixture(autouse=True)
async def settle_cover_tasks():
    """No cover task may leak from one test into the next."""
    yield
    for _ in range(20):
        if not generate._cover_tasks:
            break
        await asyncio.wait_for(
            asyncio.gather(*list(generate._cover_tasks), return_exceptions=True), 5
        )


def _fake_tts():
    """TTS double that writes audio/NNN.wav into the story folder."""
    pipeline = MagicMock()
    pipeline.pick_speaker.return_value = None

    async def synth(text, out_dir, index, speaker_id=None):
        audio_dir = out_dir / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        wav = audio_dir / f"{index:03d}.wav"
        with wave.open(str(wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(22050)
            wf.writeframes(b"\x00\x00" * 100)
        return {"index": index, "text": text, "audio": f"audio/{index:03d}.wav"}

    pipeline.synthesize_segment = synth
    return pipeline


def _request(story_generator, orchestrator=None, story_manager=None, animator=None):
    state = SimpleNamespace(
        ai_enabled=True,
        story_generator=story_generator,
        tts_pipeline=_fake_tts(),
        story_manager=story_manager,
        swap_orchestrator=orchestrator,
        led_animator=animator,
    )
    return SimpleNamespace(app=SimpleNamespace(state=state))


def _blocking_story():
    """One complete sentence (audio lands), then blocks on an await forever."""
    never = asyncio.Event()

    async def gen(_params):
        yield {"text": "Había una vez. ", "done": False}
        await never.wait()
        yield {"text": None, "done": True}

    sg = MagicMock()
    sg.generate_story = gen
    return sg


def _finite_story(text="Un cuento. "):
    async def gen(_params):
        yield {"text": text, "done": False}
        yield {"text": None, "done": True}

    sg = MagicMock()
    sg.generate_story = gen
    return sg


async def _run_asgi_cut(resp):
    """Drive the StreamingResponse as ASGI 2.3 (uvicorn) and cut the
    connection once the first audio_ready event has been sent.

    ASGI 2.3 makes Starlette cancel the streaming task on disconnect, so the
    generator receives asyncio.CancelledError — not GeneratorExit.
    """
    scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
    audio_sent = asyncio.Event()

    async def send(msg):
        body = msg.get("body")
        if body and b"audio_ready" in body:
            audio_sent.set()

    async def receive():
        await asyncio.wait_for(audio_sent.wait(), 5)
        return {"type": "http.disconnect"}

    await asyncio.wait_for(resp(scope, receive, send), 5)


def _events(chunks):
    return [
        json.loads(chunk[len("data: ") :])
        for chunk in chunks
        if chunk.startswith("data: ")
    ]


async def _settle_cover_tasks():
    tasks = list(generate._cover_tasks)
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)


# ---------------------------------------------------------------------------
# 1-4: the real ASGI 2.3 cut (CancelledError, not GeneratorExit)
# ---------------------------------------------------------------------------


async def test_asgi23_cut_resets_leds_to_idle(dirs):
    """(*) uvicorn cancels the task: the generator gets CancelledError and
    the engine must still settle back to IDLE (it was left in THINKING)."""
    animator = MagicMock()
    resp = await generate_story(BODY, _request(_blocking_story(), animator=animator))
    await _run_asgi_cut(resp)
    assert any(
        c.args == (Mode.IDLE,) for c in animator.set_mode.call_args_list
    ), f"expected set_mode(Mode.IDLE) on cancel; got {animator.set_mode.call_args_list}"


async def test_asgi23_cut_with_orchestrator_discards_folder_after_cover(dirs):
    """(*) Same cut with an orchestrator: the background cover still draws
    into the story folder, LAST_COVER gets the image, and only THEN the
    unsaved folder is discarded."""
    generated, last_cover = dirs
    cover_started = asyncio.Event()
    cover_release = asyncio.Event()

    async def slow_cover(story_id, positive, negative, seed):
        d = generated / story_id
        d.mkdir(parents=True, exist_ok=True)
        (d / "cover-preview.png").write_bytes(b"PREVIEW")
        (d / "cover-print.png").write_bytes(b"PRINT")
        cover_started.set()
        await cover_release.wait()
        return (d / "cover-preview.png", d / "cover-print.png", 1.0)

    orch = AsyncMock()
    orch.generate_cover_for_story.side_effect = slow_cover
    resp = await generate_story(BODY, _request(_blocking_story(), orchestrator=orch))
    await _run_asgi_cut(resp)

    # The cover job is drawing into the story folder right now.
    await asyncio.wait_for(cover_started.wait(), 5)
    (story_dir,) = list(generated.iterdir())
    assert (story_dir / "cover-preview.png").exists()

    cover_release.set()
    await _settle_cover_tasks()

    assert last_cover.read_bytes() == b"PRINT"
    assert list(generated.iterdir()) == []


@pytest.mark.parametrize("outcome", ["raise", "none", "cancel"])
async def test_asgi23_cut_cover_outcomes_discard_folder(dirs, outcome):
    """(*) Same cut, but the cover fails / returns (None, None, None) / its
    task is cancelled — the unsaved folder must be gone either way."""
    generated, _ = dirs
    cover_started = asyncio.Event()

    async def cover(*_a):
        cover_started.set()
        if outcome == "raise":
            raise RuntimeError("sd worker died")
        if outcome == "none":
            return (None, None, None)
        await asyncio.Event().wait()  # the test cancels this task
        return (None, None, None)

    orch = AsyncMock()
    orch.generate_cover_for_story.side_effect = cover
    resp = await generate_story(BODY, _request(_blocking_story(), orchestrator=orch))
    await _run_asgi_cut(resp)
    await asyncio.wait_for(cover_started.wait(), 5)

    if outcome == "cancel":
        (task,) = list(generate._cover_tasks)
        task.cancel()
    await _settle_cover_tasks()

    assert list(generated.iterdir()) == []


async def test_asgi23_cut_without_orchestrator_discards_folder(dirs):
    """(*) Same cut without an orchestrator: no cover is coming, so the
    unsaved folder is discarded right away."""
    generated, _ = dirs
    resp = await generate_story(BODY, _request(_blocking_story()))
    await _run_asgi_cut(resp)
    assert list(generated.iterdir()) == []


# ---------------------------------------------------------------------------
# 5-6: playback exception and saved stories
# ---------------------------------------------------------------------------


async def test_cut_during_playback_leaves_engine_alone(dirs):
    """The kiosk may have started another story: with the engine in PLAYBACK
    the cut must NOT reset it to IDLE."""
    animator = MagicMock()
    animator._mode = Mode.PLAYBACK
    resp = await generate_story(BODY, _request(_blocking_story(), animator=animator))
    await _run_asgi_cut(resp)
    assert not any(c.args == (Mode.IDLE,) for c in animator.set_mode.call_args_list), (
        "set_mode(Mode.IDLE) must not fire during playback; "
        f"got {animator.set_mode.call_args_list}"
    )


async def test_cut_during_cover_of_saved_story_keeps_files(dirs):
    """A cut while the cover of an ALREADY SAVED story is being drawn keeps
    story.json and the audio files."""
    generated, _ = dirs
    cover_started = asyncio.Event()
    cover_release = asyncio.Event()

    async def slow_cover(*_a):
        cover_started.set()
        await cover_release.wait()
        return (None, None, None)

    orch = AsyncMock()
    orch.generate_cover_for_story.side_effect = slow_cover
    resp = await generate_story(
        BODY,
        _request(_finite_story(), orchestrator=orch, story_manager=MagicMock()),
    )

    async def consume():
        async for _ in resp.body_iterator:
            pass

    consumer = asyncio.create_task(consume())
    await asyncio.wait_for(cover_started.wait(), 5)
    consumer.cancel()  # kiosk aborts mid-cover
    await asyncio.gather(consumer, return_exceptions=True)
    cover_release.set()
    await _settle_cover_tasks()

    saved = list(generated.glob("*/story.json"))
    assert len(saved) == 1
    assert (saved[0].parent / "audio" / "000.wav").exists()


# ---------------------------------------------------------------------------
# 7-8: failures mid-generation
# ---------------------------------------------------------------------------


async def test_midstream_exception_with_audio_discards_folder(dirs):
    """(*) An exception halfway with audio already written ends the stream
    with an error event and leaves no folder behind."""
    generated, _ = dirs

    async def exploding_story(_params):
        yield {"text": "Frase completa. ", "done": False}
        raise RuntimeError("tts exploded")

    sg = MagicMock()
    sg.generate_story = exploding_story
    resp = await generate_story(BODY, _request(sg))

    chunks = [c async for c in resp.body_iterator]
    events = _events(chunks)
    assert events[-1].get("error") == "RuntimeError"
    assert events[-1].get("done") is True
    assert list(generated.iterdir()) == []


async def test_terminal_error_event_stops_generation(dirs):
    """(*) {"error": ..., "done": True} after a complete sentence: no
    story.json, no folder, no cover and no audio_complete."""
    generated, _ = dirs
    orch = AsyncMock()

    async def failing_story(_params):
        yield {"text": "Frase completa. ", "done": False}
        yield {"error": "llama-server no disponible", "done": True}

    sg = MagicMock()
    sg.generate_story = failing_story
    resp = await generate_story(BODY, _request(sg, orchestrator=orch))

    chunks = [c async for c in resp.body_iterator]
    events = _events(chunks)

    error_events = [e for e in events if e.get("error")]
    assert len(error_events) == 1
    assert error_events[0].get("done") is True
    assert not any(e.get("audio_complete") for e in events)
    assert not any("cover_ready" in c or "cover_failed" in c for c in chunks)
    orch.generate_cover_for_story.assert_not_awaited()
    assert list(generated.glob("*/story.json")) == []
    assert list(generated.iterdir()) == []


# ---------------------------------------------------------------------------
# 9-11: the cap must never cost a saved story
# ---------------------------------------------------------------------------


def _seed_saved(generated: Path, story_id: str, created_at: str) -> None:
    d = generated / story_id
    d.mkdir()
    (d / "story.json").write_text(
        json.dumps(
            {
                "id": story_id,
                "text": f"cuento {story_id}",
                "parameters": [],
                "created_at": created_at,
            }
        )
    )


def _seed_five(generated: Path, created_at_fmt: str) -> None:
    for i in range(5):
        _seed_saved(generated, f"story-{i}", created_at_fmt.format(i=i + 1))


async def test_failed_generations_never_lose_saved_stories(dirs):
    """(*) With 5 saved stories: a failed and an interrupted generation keep
    the 5; a correct generation leaves 5 — oldest gone, new one in."""
    generated, _ = dirs
    sm = StoryManager()
    sm.GENERATED_DIR = generated
    sm.CONTENT_DIR = generated.parent / "stories"
    sm.INDEX_FILE = sm.CONTENT_DIR / "stories.json"
    _seed_five(generated, "2020-01-0{i}T00:00:00+00:00")

    # Failed generation (terminal error event).
    async def failing_story(_params):
        yield {"error": "llama cae", "done": True}

    sg = MagicMock()
    sg.generate_story = failing_story
    resp = await generate_story(BODY, _request(sg, story_manager=sm))
    [c async for c in resp.body_iterator]
    assert len(list(generated.glob("*/story.json"))) == 5

    # Interrupted generation (ASGI 2.3 cut).
    resp = await generate_story(BODY, _request(_blocking_story(), story_manager=sm))
    await _run_asgi_cut(resp)
    assert len(list(generated.glob("*/story.json"))) == 5

    # Correct generation: pruned to 4 before saving, so the oldest seeded
    # story goes and the new one lands — 5 in total.
    resp = await generate_story(
        BODY, _request(_finite_story("Un cuento nuevo. "), story_manager=sm)
    )
    [c async for c in resp.body_iterator]

    saved = list(generated.glob("*/story.json"))
    assert len(saved) == 5
    texts = {json.loads(s.read_text())["text"].strip() for s in saved}
    assert "Un cuento nuevo." in texts
    assert "cuento story-0" not in texts  # the oldest seeded story


async def test_new_story_survives_when_clock_is_skewed(dirs):
    """(*) The 5 saved stories have created_at in the future: the new story
    (created_at = now) must survive the prune — it is pruned BEFORE saving,
    so it cannot look like the oldest."""
    generated, _ = dirs
    sm = StoryManager()
    sm.GENERATED_DIR = generated
    sm.CONTENT_DIR = generated.parent / "stories"
    sm.INDEX_FILE = sm.CONTENT_DIR / "stories.json"
    _seed_five(generated, "2999-01-0{i}T00:00:00+00:00")

    resp = await generate_story(
        BODY, _request(_finite_story("Un cuento nuevo. "), story_manager=sm)
    )
    [c async for c in resp.body_iterator]

    saved = list(generated.glob("*/story.json"))
    assert len(saved) == 5
    texts = {json.loads(s.read_text())["text"].strip() for s in saved}
    assert "Un cuento nuevo." in texts


async def test_prune_failure_does_not_block_save(dirs, capsys):
    """(*) prune_generated raising OSError is logged as a prune_failed event
    and the story is saved anyway."""
    generated, _ = dirs
    sm = MagicMock()
    sm.prune_generated.side_effect = OSError("disk gone")

    resp = await generate_story(BODY, _request(_finite_story(), story_manager=sm))
    [c async for c in resp.body_iterator]

    saved = list(generated.glob("*/story.json"))
    assert len(saved) == 1
    events = [
        json.loads(line)
        for line in capsys.readouterr().err.strip().split("\n")
        if line.strip().startswith("{")
    ]
    assert any(e.get("event") == "prune_failed" for e in events)
