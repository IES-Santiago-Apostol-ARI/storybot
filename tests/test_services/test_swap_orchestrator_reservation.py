"""Tests for the llama reservation (T08): while a story is being written, no
cover or sticker may stop llama-server — it is rejected as busy and the story
finishes. The story's own cover is still created.

The reservation is a COUNTER of stories in progress (not the lock): two
concurrent stories do not block each other. A real SwapOrchestrator is used
with ``_run_swap`` and ``_llama_is_healthy`` doubled; ``create_subprocess_exec``
is replaced by a double that fails the test if called, so no sudo/systemctl or
real image process can ever run. ``generate.build_cover_prompt`` and
``GENERATED_DIR`` point at doubles / tmp_path.

This file's name exempts it from the tests/conftest.py method stubs (the
exemption matches the substring "test_swap_orchestrator"), so the REAL
generate_cover_for_story / ensure_llama_running run here.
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
from app.services.swap_orchestrator import SwapOrchestrator

BODY = StoryGenerateRequest(parameters=[{"category": "personaje", "value": "robot"}])


def _forbid_subprocess(*args, **kwargs):
    raise AssertionError("create_subprocess_exec must not run in these tests")


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    """No real subprocess, no real prompt translation, no writes to content/."""
    monkeypatch.setattr(
        "app.services.swap_orchestrator.asyncio.create_subprocess_exec",
        _forbid_subprocess,
    )
    monkeypatch.setattr(generate, "GENERATED_DIR", tmp_path / "generated")
    monkeypatch.setattr(printer_handler, "LAST_COVER", tmp_path / "last-cover")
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


@pytest.fixture
def make_orchestrator(monkeypatch):
    """Real SwapOrchestrator; _run_swap records calls, _llama_is_healthy is True.

    ``run_swap`` may be a callable(story_id, positive, negative, seed) returning
    the orchestrator tuple; the default returns a path triple. ``healthy`` may be
    a bool or an async callable used as the _llama_is_healthy double.
    """

    def _make(run_swap=None, healthy=True):
        orch = SwapOrchestrator()
        calls = []

        async def fake_run_swap(story_id, positive, negative, seed):
            calls.append(story_id)
            if run_swap is not None:
                return await run_swap(story_id, positive, negative, seed)
            return (
                Path(f"/tmp/{story_id}-preview.png"),
                Path(f"/tmp/{story_id}-print.png"),
                1.0,
            )

        orch._run_swap = fake_run_swap
        orch.run_swap_calls = calls

        async def fake_healthy():
            return healthy() if callable(healthy) else healthy

        monkeypatch.setattr(
            "app.services.swap_orchestrator._llama_is_healthy", fake_healthy
        )
        return orch

    return _make


# ---------------------------------------------------------------------------
# helpers (patterns copied from tests/test_api/test_generate_interrupted_cleanup.py)
# ---------------------------------------------------------------------------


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
    connection once the first audio_ready event has been sent."""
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


async def _wait_until(cond, timeout=5.0):
    """Poll *cond* until true (bounded). Used only where no natural event exists."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        if loop.time() > deadline:
            raise AssertionError("condition not met within timeout")
        await asyncio.sleep(0.005)


# ---------------------------------------------------------------------------
# 1. a cover during a story is dropped; after the story it works
# ---------------------------------------------------------------------------


async def test_cover_dropped_while_story_writing(make_orchestrator):
    """(*) A cover arriving while a story is writing is rejected and never
    reaches _run_swap; once the story finishes, another cover works."""
    orch = make_orchestrator()
    orch.story_writing_started()

    result = await asyncio.wait_for(orch.generate_cover_for_story("s1", "p", "n", 1), 5)
    assert result == (None, None, None)
    assert orch.run_swap_calls == []

    orch.story_writing_finished()
    result = await asyncio.wait_for(orch.generate_cover_for_story("s1", "p", "n", 1), 5)
    assert result[0] is not None
    assert orch.run_swap_calls == ["s1"]


# ---------------------------------------------------------------------------
# 2. the counter: two stories do not block each other; never below zero
# ---------------------------------------------------------------------------


async def test_counter_two_stories(make_orchestrator):
    orch = make_orchestrator()
    orch.story_writing_started()
    orch.story_writing_started()
    assert orch.is_busy()

    orch.story_writing_finished()
    assert orch.is_busy()  # one story still writing

    orch.story_writing_finished()
    assert not orch.is_busy()

    orch.story_writing_finished()  # over-decrement must not go below zero
    assert orch._stories_writing == 0


# ---------------------------------------------------------------------------
# 3. the race: a cover that waits behind a story's ensure_llama_running
# ---------------------------------------------------------------------------


async def test_race_cover_waits_behind_ensure_then_dropped(
    make_orchestrator, monkeypatch
):
    """(*) ensure_llama_running of a story waits for the lock; a cover arrives,
    passes the first check and waits behind it; the story starts writing, so the
    cover is dropped at the re-check and the lock is left free."""
    orch = make_orchestrator()
    health_in = asyncio.Event()
    health_release = asyncio.Event()

    async def gated_healthy():
        health_in.set()
        await health_release.wait()
        return True

    monkeypatch.setattr(
        "app.services.swap_orchestrator._llama_is_healthy", gated_healthy
    )

    # A previous cover holds the lock; the story's ensure waits for it.
    await orch._lock.acquire()
    ensure_task = asyncio.create_task(orch.ensure_llama_running())
    await asyncio.sleep(0)  # ensure queues as a lock waiter

    # The cover arrives BEFORE the release wakes ensure: it is created first,
    # so it runs its first check (lock free, counter 0) and queues behind
    # ensure instead of grabbing the lock.
    cover_task = asyncio.create_task(orch.generate_cover_for_story("s", "p", "n", 1))
    orch._lock.release()  # previous cover done; wakes ensure (after cover_task)

    # ensure resumes, grabs the lock and is gated in the health check; the
    # cover is still waiting behind it (NOT dropped on the first check).
    await asyncio.wait_for(health_in.wait(), 5)
    assert not cover_task.done(), "cover must be waiting on the lock, not dropped"

    # The story starts writing while the cover waits.
    orch.story_writing_started()
    health_release.set()

    result = await asyncio.wait_for(cover_task, 5)
    await asyncio.wait_for(ensure_task, 5)
    assert result == (None, None, None)
    assert orch.run_swap_calls == []
    assert not orch._lock.locked()


# ---------------------------------------------------------------------------
# 4. real generate_story mid-story + another cover -> rejected, story saved
# ---------------------------------------------------------------------------


async def test_sticker_rejected_mid_story_real_generate(make_orchestrator):
    """(*) A real generate_story mid-writing plus another generate_cover_for_story:
    the cover is rejected, the story finishes and is saved, and its own cover is
    created."""
    orch = make_orchestrator()
    gate = asyncio.Event()

    async def gen(_params):
        yield {"text": "Había una vez. ", "done": False}
        await gate.wait()
        yield {"text": None, "done": True}

    sg = MagicMock()
    sg.generate_story = gen
    resp = await generate_story(
        BODY, _request(sg, orchestrator=orch, story_manager=MagicMock())
    )

    chunks = []

    async def consume():
        async for c in resp.body_iterator:
            chunks.append(c)

    consumer = asyncio.create_task(consume())
    # wait until the story is mid-writing (reservation taken)
    await _wait_until(lambda: orch._stories_writing == 1)

    # a sticker arrives mid-story -> rejected
    result = await asyncio.wait_for(
        orch.generate_cover_for_story("sticker", "p", "n", 1), 5
    )
    assert result == (None, None, None)
    assert orch.run_swap_calls == []

    gate.set()
    await asyncio.wait_for(consumer, 5)
    await _settle_cover_tasks()

    events = _events(chunks)
    assert any("cover_ready" in e for e in events)
    assert len(orch.run_swap_calls) == 1  # only the story's own cover
    assert len(list(generate.GENERATED_DIR.glob("*/story.json"))) == 1
    assert not orch.is_busy()


# ---------------------------------------------------------------------------
# 5. a normal story creates its own cover and ends free
# ---------------------------------------------------------------------------


async def test_normal_story_creates_own_cover(make_orchestrator):
    orch = make_orchestrator()
    resp = await generate_story(
        BODY, _request(_finite_story(), orchestrator=orch, story_manager=MagicMock())
    )
    chunks = [c async for c in resp.body_iterator]
    events = _events(chunks)
    assert any("cover_ready" in e for e in events)
    assert len(orch.run_swap_calls) == 1
    assert not orch.is_busy()


# ---------------------------------------------------------------------------
# 6. a sticker is rejected while the story's own cover prompt is translated
# ---------------------------------------------------------------------------


async def test_sticker_rejected_during_own_cover_translation(
    make_orchestrator, monkeypatch
):
    """(*) While the story's own cover prompt is being translated, a sticker is
    rejected and the story's own cover is still created."""
    orch = make_orchestrator()
    translate_started = asyncio.Event()
    translate_release = asyncio.Event()

    async def slow_translate(params):
        translate_started.set()
        await translate_release.wait()
        return ("pos", "neg")

    monkeypatch.setattr(generate, "build_cover_prompt", slow_translate)
    resp = await generate_story(
        BODY, _request(_finite_story(), orchestrator=orch, story_manager=MagicMock())
    )
    chunks = []

    async def consume():
        async for c in resp.body_iterator:
            chunks.append(c)

    consumer = asyncio.create_task(consume())
    await asyncio.wait_for(translate_started.wait(), 5)

    # a sticker arrives during the story's own cover translation -> rejected
    result = await asyncio.wait_for(
        orch.generate_cover_for_story("sticker", "p", "n", 1), 5
    )
    assert result == (None, None, None)
    assert orch.run_swap_calls == []

    translate_release.set()
    await asyncio.wait_for(consumer, 5)
    await _settle_cover_tasks()

    events = _events(chunks)
    assert any("cover_ready" in e for e in events)
    assert len(orch.run_swap_calls) == 1
    assert not orch.is_busy()


# ---------------------------------------------------------------------------
# 7. after every ending, is_busy() is False (the reservation is always released)
# ---------------------------------------------------------------------------


async def test_cut_without_cover_releases_reservation():
    """ASGI 2.3 cut, no orchestrator: no reservation was taken; free."""
    resp = await generate_story(BODY, _request(_blocking_story()))
    await _run_asgi_cut(resp)
    await _settle_cover_tasks()
    # no orchestrator here; nothing to check on it, but no task may leak
    assert not generate._cover_tasks


async def test_cut_with_background_cover_releases_reservation(make_orchestrator):
    """ASGI 2.3 cut with an orchestrator: the background cover runs and the
    reservation is released once it is done."""
    orch = make_orchestrator()
    resp = await generate_story(
        BODY, _request(_blocking_story(), orchestrator=orch, story_manager=None)
    )
    await _run_asgi_cut(resp)
    await _settle_cover_tasks()
    assert not orch.is_busy()
    assert len(orch.run_swap_calls) == 1


async def test_cut_during_cover_releases_reservation(make_orchestrator, monkeypatch):
    """ASGI 2.3 cut while the story's own cover is being drawn (cover_started):
    the cover task owns the reservation and releases it when done."""
    orch = make_orchestrator()
    cover_started = asyncio.Event()
    cover_release = asyncio.Event()

    async def slow_cover(story_id, positive, negative, seed):
        cover_started.set()
        await cover_release.wait()
        return (
            Path(f"/tmp/{story_id}-preview.png"),
            Path(f"/tmp/{story_id}-print.png"),
            1.0,
        )

    orch._run_swap = slow_cover
    # a story that finishes writing so the cover step is reached, then the cut
    # lands while the cover is drawing.
    resp = await generate_story(
        BODY,
        _request(_finite_story(), orchestrator=orch, story_manager=MagicMock()),
    )
    chunks = []

    async def consume():
        async for c in resp.body_iterator:
            chunks.append(c)

    consumer = asyncio.create_task(consume())
    await asyncio.wait_for(cover_started.wait(), 5)
    consumer.cancel()  # kiosk aborts mid-cover
    await asyncio.gather(consumer, return_exceptions=True)
    cover_release.set()
    await _settle_cover_tasks()
    assert not orch.is_busy()


async def test_terminal_error_releases_reservation(make_orchestrator):
    orch = make_orchestrator()

    async def failing_story(_params):
        yield {"error": "llama-server no disponible", "done": True}

    sg = MagicMock()
    sg.generate_story = failing_story
    resp = await generate_story(BODY, _request(sg, orchestrator=orch))
    [c async for c in resp.body_iterator]
    assert not orch.is_busy()
    assert orch.run_swap_calls == []


async def test_midstream_exception_releases_reservation(make_orchestrator):
    orch = make_orchestrator()

    async def exploding_story(_params):
        yield {"text": "Frase completa. ", "done": False}
        raise RuntimeError("tts exploded")

    sg = MagicMock()
    sg.generate_story = exploding_story
    resp = await generate_story(BODY, _request(sg, orchestrator=orch))
    [c async for c in resp.body_iterator]
    assert not orch.is_busy()
    assert orch.run_swap_calls == []


async def test_build_cover_prompt_raises_releases_reservation(
    make_orchestrator, monkeypatch
):
    """The story's own cover translation raises: the done callback releases the
    reservation so the robot can draw again."""
    orch = make_orchestrator()

    async def bad_translate(params):
        raise RuntimeError("translation failed")

    monkeypatch.setattr(generate, "build_cover_prompt", bad_translate)
    resp = await generate_story(
        BODY, _request(_finite_story(), orchestrator=orch, story_manager=MagicMock())
    )
    [c async for c in resp.body_iterator]
    await _settle_cover_tasks()
    assert not orch.is_busy()
    assert orch.run_swap_calls == []


async def test_cover_task_cancelled_before_first_step_releases(make_orchestrator):
    released = []
    task = generate._start_cover(
        "s", [], make_orchestrator(), None, release_llama=lambda: released.append(1)
    )
    task.cancel()  # no await since create_task: the job never ran
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
    assert released


async def test_cover_task_cancelled_mid_translation_releases_reservation(
    make_orchestrator, monkeypatch
):
    """The story's cover task is cancelled while the prompt translation is still
    running: the done callback still releases the reservation."""
    orch = make_orchestrator()
    translate_started = asyncio.Event()
    never = asyncio.Event()

    async def gated_translate(params):
        translate_started.set()
        await never.wait()  # blocks; the test cancels the cover task here
        return ("pos", "neg")

    monkeypatch.setattr(generate, "build_cover_prompt", gated_translate)
    resp = await generate_story(
        BODY, _request(_finite_story(), orchestrator=orch, story_manager=MagicMock())
    )
    consumer = asyncio.create_task(_drain(resp))
    await asyncio.wait_for(translate_started.wait(), 5)
    (task,) = list(generate._cover_tasks)
    task.cancel()
    consumer.cancel()
    await asyncio.gather(consumer, return_exceptions=True)
    await _settle_cover_tasks()
    assert not orch.is_busy()
    assert orch.run_swap_calls == []


async def _drain(resp):
    async for _ in resp.body_iterator:
        pass


async def test_story_without_text_releases_reservation(make_orchestrator):
    orch = make_orchestrator()

    async def empty_story(_params):
        yield {"text": None, "done": True}

    sg = MagicMock()
    sg.generate_story = empty_story
    resp = await generate_story(BODY, _request(sg, orchestrator=orch))
    [c async for c in resp.body_iterator]
    assert not orch.is_busy()
    assert orch.run_swap_calls == []


async def test_story_without_manager_releases_reservation(make_orchestrator):
    orch = make_orchestrator()
    resp = await generate_story(
        BODY, _request(_finite_story(), orchestrator=orch, story_manager=None)
    )
    [c async for c in resp.body_iterator]
    assert not orch.is_busy()
    assert orch.run_swap_calls == []


async def test_cut_during_ensure_releases_reservation(make_orchestrator, monkeypatch):
    """Cut while ensure_llama_running is still waiting: the reservation is taken
    only after ensure returns, so a cut during it must not leak it."""
    orch = make_orchestrator()
    ensure_started = asyncio.Event()
    ensure_release = asyncio.Event()

    async def slow_healthy():
        ensure_started.set()
        await ensure_release.wait()
        return True

    monkeypatch.setattr(
        "app.services.swap_orchestrator._llama_is_healthy", slow_healthy
    )
    resp = await generate_story(
        BODY, _request(_blocking_story(), orchestrator=orch, story_manager=MagicMock())
    )
    consumer = asyncio.create_task(_drain(resp))
    await asyncio.wait_for(ensure_started.wait(), 5)
    # the story is still inside ensure_llama_running: no reservation yet
    assert orch._stories_writing == 0
    consumer.cancel()
    await asyncio.gather(consumer, return_exceptions=True)
    ensure_release.set()
    await _settle_cover_tasks()
    assert not orch.is_busy()


# ---------------------------------------------------------------------------
# 8. interrupted story A with its cover translating + story B started
# ---------------------------------------------------------------------------


async def test_interrupted_a_cover_discarded_when_b_writes(
    make_orchestrator, monkeypatch
):
    """(*) Story A is interrupted with its cover translation in progress and
    story B starts: A's cover is discarded (B is writing), B finishes and
    creates its own."""
    orch = make_orchestrator()
    translate_started = asyncio.Event()
    translate_release = asyncio.Event()
    translate_calls = {"n": 0}

    async def slow_translate(params):
        translate_calls["n"] += 1
        if translate_calls["n"] == 1:
            # only A's cover translation is gated; B's returns at once
            translate_started.set()
            await translate_release.wait()
        return ("pos", "neg")

    monkeypatch.setattr(generate, "build_cover_prompt", slow_translate)

    # Story A: interrupted (ASGI cut) with its cover translation in progress.
    resp_a = await generate_story(
        BODY, _request(_blocking_story(), orchestrator=orch, story_manager=MagicMock())
    )
    await _run_asgi_cut(resp_a)
    await asyncio.wait_for(translate_started.wait(), 5)
    (a_cover_task,) = list(generate._cover_tasks)

    # Story B starts and is mid-writing when A's cover resumes.
    b_gate = asyncio.Event()

    async def b_story(_params):
        yield {"text": "Había una vez. ", "done": False}
        await b_gate.wait()
        yield {"text": None, "done": True}

    sg_b = MagicMock()
    sg_b.generate_story = b_story
    resp_b = await generate_story(
        BODY, _request(sg_b, orchestrator=orch, story_manager=MagicMock())
    )
    chunks_b = []

    async def consume_b():
        async for c in resp_b.body_iterator:
            chunks_b.append(c)

    consumer_b = asyncio.create_task(consume_b())
    # wait until both A's cover and B's story hold the reservation
    await _wait_until(lambda: orch._stories_writing == 2)

    # Release A's cover translation: A's cover is rejected (B is writing).
    translate_release.set()
    await asyncio.wait_for(a_cover_task, 5)

    # Let B finish and create its own cover.
    b_gate.set()
    await asyncio.wait_for(consumer_b, 5)
    await _settle_cover_tasks()

    events_b = _events(chunks_b)
    assert any("cover_ready" in e for e in events_b)
    assert len(orch.run_swap_calls) == 1  # only B's cover ran the swap
    assert not orch.is_busy()
