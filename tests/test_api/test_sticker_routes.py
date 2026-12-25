"""Tests for AI sticker endpoints on uploaded (curated) stories."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.story_manager import StoryManager
from app.services.swap_orchestrator import LlamaRelaunchError, SwapOrchestrator

STORY_ID = "123e4567-e89b-12d3-a456-426614174000"


@pytest.fixture
def mock_story_manager():
    sm = MagicMock(spec=StoryManager)
    sm.get_story.return_value = SimpleNamespace(
        title="El dragón verde", cover_image="cover-orig.png"
    )
    app.state.story_manager = sm
    yield sm
    delattr(app.state, "story_manager")


@pytest.fixture
def mock_orchestrator():
    orch = AsyncMock(spec=SwapOrchestrator)
    orch.generate_cover_for_story.return_value = (
        Path("/tmp/cover-preview.png"),
        Path("/tmp/cover-print.png"),
        12.3,
    )
    orch.is_busy.return_value = False
    app.state.swap_orchestrator = orch
    yield orch
    delattr(app.state, "swap_orchestrator")


@pytest.fixture
def ai_enabled():
    app.state.ai_enabled = True
    yield
    delattr(app.state, "ai_enabled")


def _setup_generated_dir(tmp_path):
    from app.routers import stickers

    generated_dir = tmp_path / "generated"
    generated_dir.mkdir(parents=True)
    original = getattr(stickers, "GENERATED_DIR", None)
    stickers.GENERATED_DIR = generated_dir
    return generated_dir, original


def _restore_generated_dir(original):
    from app.routers import stickers

    if original is not None:
        stickers.GENERATED_DIR = original
    else:
        delattr(stickers, "GENERATED_DIR")


def _make_cover_files(generated_dir, story_id=STORY_ID, mtime=None):
    story_dir = generated_dir / story_id
    story_dir.mkdir(parents=True, exist_ok=True)
    (story_dir / "cover-preview.png").write_bytes(b"png")
    print_png = story_dir / "cover-print.png"
    print_png.write_bytes(b"png")
    if mtime is not None:
        os.utime(print_png, (mtime, mtime))
    return story_dir


def _events(text):
    return [
        json.loads(line[6:]) for line in text.split("\n") if line.startswith("data: ")
    ]


def _failed_reason(text):
    for e in _events(text):
        if "sticker_failed" in e:
            return e["sticker_failed"]["reason"]
    return None


class TestGetSticker:
    """GET /api/stories/{story_id}/sticker."""

    def test_invalid_uuid_400(self, mock_story_manager):
        client = TestClient(app)
        resp = client.get("/api/stories/not-a-uuid/sticker")
        assert resp.status_code == 400

    def test_missing_story_404(self, mock_story_manager, tmp_path):
        mock_story_manager.get_story.return_value = None
        generated_dir, original = _setup_generated_dir(tmp_path)
        try:
            client = TestClient(app)
            resp = client.get(f"/api/stories/{STORY_ID}/sticker")
        finally:
            _restore_generated_dir(original)
        assert resp.status_code == 404

    def test_missing_print_png_404(self, mock_story_manager, tmp_path):
        generated_dir, original = _setup_generated_dir(tmp_path)
        try:
            story_dir = generated_dir / STORY_ID
            story_dir.mkdir()
            (story_dir / "cover-preview.png").write_bytes(b"png")
            client = TestClient(app)
            resp = client.get(f"/api/stories/{STORY_ID}/sticker")
        finally:
            _restore_generated_dir(original)
        assert resp.status_code == 404

    def test_happy_path_200(self, mock_story_manager, tmp_path):
        mtime = 1750000000.0
        generated_dir, original = _setup_generated_dir(tmp_path)
        try:
            _make_cover_files(generated_dir, mtime=mtime)
            client = TestClient(app)
            resp = client.get(f"/api/stories/{STORY_ID}/sticker")
        finally:
            _restore_generated_dir(original)
        assert resp.status_code == 200
        expected_at = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
        assert resp.json() == {
            "preview_url": f"/static/generated/{STORY_ID}/cover-preview.png",
            "print_url": f"/static/generated/{STORY_ID}/cover-print.png",
            "generated_at": expected_at,
        }


class TestPostSticker:
    """POST /api/stories/{story_id}/sticker (SSE)."""

    def test_ai_disabled_503(self, mock_story_manager, mock_orchestrator):
        app.state.ai_enabled = False
        try:
            client = TestClient(app)
            resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        finally:
            delattr(app.state, "ai_enabled")
        assert resp.status_code == 503
        assert resp.json() == {"error": "AI not available on this device"}

    def test_no_orchestrator_503(self, mock_story_manager, ai_enabled):
        if hasattr(app.state, "swap_orchestrator"):
            delattr(app.state, "swap_orchestrator")
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        assert resp.status_code == 503
        assert resp.json() == {"error": "cover generation unavailable"}

    def test_invalid_uuid_400(self, mock_story_manager, mock_orchestrator, ai_enabled):
        client = TestClient(app)
        resp = client.post("/api/stories/bad-id/sticker", json={})
        assert resp.status_code == 400

    def test_missing_story_404(self, mock_story_manager, mock_orchestrator, ai_enabled):
        mock_story_manager.get_story.return_value = None
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        assert resp.status_code == 404

    def test_happy_path_sse(self, mock_story_manager, mock_orchestrator, ai_enabled):
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        events = _events(resp.text)
        names = [next(iter(e)) for e in events]
        assert "sticker_started" in names
        assert "sticker_ready" in names
        assert names.index("sticker_started") < names.index("sticker_ready")
        ready = next(e["sticker_ready"] for e in events if "sticker_ready" in e)
        assert ready["preview_url"] == (
            f"/static/generated/{STORY_ID}/cover-preview.png"
        )
        assert ready["print_url"] == f"/static/generated/{STORY_ID}/cover-print.png"
        assert ready["gen_seconds"] == 12.3

    def test_orchestrator_none_failed(
        self, mock_story_manager, mock_orchestrator, ai_enabled
    ):
        mock_orchestrator.generate_cover_for_story.return_value = (None, None, None)
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        assert resp.status_code == 200
        assert _failed_reason(resp.text) == "orchestrator returned None"

    def test_llama_relaunch_failed(
        self, mock_story_manager, mock_orchestrator, ai_enabled
    ):
        mock_orchestrator.generate_cover_for_story.side_effect = LlamaRelaunchError(
            "boom"
        )
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        assert resp.status_code == 200
        assert _failed_reason(resp.text) == "llama_relaunch_failed"

    def test_generic_exception_failed(
        self, mock_story_manager, mock_orchestrator, ai_enabled
    ):
        mock_orchestrator.generate_cover_for_story.side_effect = RuntimeError("boom")
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        assert resp.status_code == 200
        assert _failed_reason(resp.text) == "RuntimeError"

    def test_hint_used_in_prompt(
        self, mock_story_manager, mock_orchestrator, ai_enabled
    ):
        client = TestClient(app)
        resp = client.post(
            f"/api/stories/{STORY_ID}/sticker", json={"hint": "un dragón azul"}
        )
        assert resp.status_code == 200
        args = mock_orchestrator.generate_cover_for_story.call_args[0]
        assert args[0] == STORY_ID
        # Card values are translated ES->EN for the English-only CLIP encoder
        assert "blue dragon" in args[1]

    def test_title_used_without_hint(
        self, mock_story_manager, mock_orchestrator, ai_enabled
    ):
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        assert resp.status_code == 200
        args = mock_orchestrator.generate_cover_for_story.call_args[0]
        assert "green dragon" in args[1]

    def test_no_cover_image_side_effects(
        self, mock_story_manager, mock_orchestrator, ai_enabled
    ):
        """CRITICAL REGRESSION: the sticker never touches the story's own cover."""
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        assert resp.status_code == 200
        assert "sticker_ready" in resp.text
        mock_story_manager.update_story.assert_not_called()
        mock_story_manager.attach_cover.assert_not_called()
        story = mock_story_manager.get_story.return_value
        assert story.cover_image == "cover-orig.png"

    # --- T08: a busy robot rejects the sticker instead of stopping llama ---

    def test_busy_on_arrival_rejected(
        self, mock_story_manager, mock_orchestrator, ai_enabled, monkeypatch
    ):
        """(*) Occupied on arrival: sticker_started + sticker_failed with
        BUSY_REASON; neither build_cover_prompt nor generate_cover_for_story
        is called."""
        from app.routers import stickers

        mock_orchestrator.is_busy.return_value = True
        prompt_mock = AsyncMock()
        monkeypatch.setattr(stickers, "build_cover_prompt", prompt_mock)
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        assert resp.status_code == 200
        names = [next(iter(e)) for e in _events(resp.text)]
        assert "sticker_started" in names
        assert "sticker_failed" in names
        assert _failed_reason(resp.text) == stickers.BUSY_REASON
        prompt_mock.assert_not_awaited()
        mock_orchestrator.generate_cover_for_story.assert_not_awaited()

    def test_busy_during_translation_rejected(
        self, mock_story_manager, mock_orchestrator, ai_enabled
    ):
        """(*) Becomes busy while the prompt is being translated: same event and
        generate_cover_for_story is never called."""
        from app.routers import stickers

        # first is_busy (before translation) False, second (in stream) True
        mock_orchestrator.is_busy.side_effect = [False, True]
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        assert resp.status_code == 200
        assert _failed_reason(resp.text) == stickers.BUSY_REASON
        mock_orchestrator.generate_cover_for_story.assert_not_awaited()


class TestPostStickerUsesStoryIdeas:
    """T18: without a hint the sticker is drawn from the story's ideas
    (parameters), not from its title."""

    IDEAS = [
        {"category": "personaje", "value": "dragón"},
        {"category": "lugar", "value": "castillo"},
    ]

    def _story_with_ideas(self, mock_story_manager, parameters):
        mock_story_manager.get_story.return_value = SimpleNamespace(
            title="La gran aventura",
            cover_image="cover-orig.png",
            parameters=parameters,
        )

    def test_ideas_used_without_hint(
        self, mock_story_manager, mock_orchestrator, ai_enabled, monkeypatch
    ):
        """(*) build_cover_prompt receives the story's ideas and the
        sticker_started subject names them."""
        from app.routers import stickers

        self._story_with_ideas(mock_story_manager, self.IDEAS)
        prompt_mock = AsyncMock(return_value=("pos", "neg"))
        monkeypatch.setattr(stickers, "build_cover_prompt", prompt_mock)
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        assert resp.status_code == 200
        prompt_mock.assert_awaited_once_with(self.IDEAS)
        started = next(
            e["sticker_started"] for e in _events(resp.text) if "sticker_started" in e
        )
        assert started["subject"] == "dragón, castillo"

    def test_hint_wins_over_ideas(
        self, mock_story_manager, mock_orchestrator, ai_enabled, monkeypatch
    ):
        from app.routers import stickers

        self._story_with_ideas(mock_story_manager, self.IDEAS)
        prompt_mock = AsyncMock(return_value=("pos", "neg"))
        monkeypatch.setattr(stickers, "build_cover_prompt", prompt_mock)
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={"hint": "un gato"})
        assert resp.status_code == 200
        prompt_mock.assert_awaited_once_with(
            [{"category": "personaje", "value": "un gato"}]
        )
        started = next(
            e["sticker_started"] for e in _events(resp.text) if "sticker_started" in e
        )
        assert started["subject"] == "un gato"

    def test_blank_hint_falls_back_to_ideas(
        self, mock_story_manager, mock_orchestrator, ai_enabled, monkeypatch
    ):
        from app.routers import stickers

        self._story_with_ideas(mock_story_manager, self.IDEAS)
        prompt_mock = AsyncMock(return_value=("pos", "neg"))
        monkeypatch.setattr(stickers, "build_cover_prompt", prompt_mock)
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={"hint": "   "})
        assert resp.status_code == 200
        prompt_mock.assert_awaited_once_with(self.IDEAS)

    def test_title_used_without_ideas(
        self, mock_story_manager, mock_orchestrator, ai_enabled, monkeypatch
    ):
        from app.routers import stickers

        self._story_with_ideas(mock_story_manager, None)
        prompt_mock = AsyncMock(return_value=("pos", "neg"))
        monkeypatch.setattr(stickers, "build_cover_prompt", prompt_mock)
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        assert resp.status_code == 200
        prompt_mock.assert_awaited_once_with(
            [{"category": "personaje", "value": "La gran aventura"}]
        )

    def test_empty_ideas_list_uses_title(
        self, mock_story_manager, mock_orchestrator, ai_enabled, monkeypatch
    ):
        from app.routers import stickers

        self._story_with_ideas(mock_story_manager, [])
        prompt_mock = AsyncMock(return_value=("pos", "neg"))
        monkeypatch.setattr(stickers, "build_cover_prompt", prompt_mock)
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        assert resp.status_code == 200
        prompt_mock.assert_awaited_once_with(
            [{"category": "personaje", "value": "La gran aventura"}]
        )

    def test_busy_with_ideas_does_not_translate(
        self, mock_story_manager, mock_orchestrator, ai_enabled, monkeypatch
    ):
        """(*) Occupied robot: build_cover_prompt is never called, even with
        ideas to translate."""
        from app.routers import stickers

        self._story_with_ideas(mock_story_manager, self.IDEAS)
        mock_orchestrator.is_busy.return_value = True
        prompt_mock = AsyncMock()
        monkeypatch.setattr(stickers, "build_cover_prompt", prompt_mock)
        client = TestClient(app)
        resp = client.post(f"/api/stories/{STORY_ID}/sticker", json={})
        assert resp.status_code == 200
        assert _failed_reason(resp.text) == stickers.BUSY_REASON
        prompt_mock.assert_not_awaited()


class TestStickerEndToEnd:
    """(*) T18: save an AI story, then ask for its sticker — the drawing
    receives the story's ideas."""

    def test_promoted_story_sticker_gets_ideas(
        self, tmp_path, mock_orchestrator, ai_enabled, monkeypatch
    ):
        import wave

        from app.routers import stickers
        from app.services.story_manager import StoryManager

        content = tmp_path / "content" / "stories"
        content.mkdir(parents=True)
        generated = tmp_path / "content" / "generated"
        generated.mkdir(parents=True)
        sm = StoryManager()
        sm.CONTENT_DIR = content
        sm.GENERATED_DIR = generated
        sm.INDEX_FILE = content / "stories.json"
        sm.INDEX_FILE.write_text(
            json.dumps({"version": 1, "stories": {}, "nfc_to_story": {}})
        )
        app.state.story_manager = sm
        try:
            # Seed a generated story about a dragon in a castle.
            d = generated / "uuid-a"
            audio = d / "audio"
            audio.mkdir(parents=True)
            with wave.open(str(audio / "000.wav"), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(22050)
                wf.writeframes(b"\x00\x00" * 100)
            (d / "story.json").write_text(
                json.dumps(
                    {
                        "id": "uuid-a",
                        "text": "Había una vez",
                        "parameters": [
                            {"category": "personaje", "value": "dragón"},
                            {"category": "lugar", "value": "castillo"},
                        ],
                    }
                )
            )
            story = sm.promote_generated(
                generated_id="uuid-a",
                title="La gran aventura",
                emoji="🐉",
                led_color="#FF5733",
            )

            prompt_mock = AsyncMock(return_value=("pos", "neg"))
            monkeypatch.setattr(stickers, "build_cover_prompt", prompt_mock)
            client = TestClient(app)
            resp = client.post(f"/api/stories/{story.id}/sticker", json={})
            assert resp.status_code == 200
            prompt_mock.assert_awaited_once_with(
                [
                    {"category": "personaje", "value": "dragón"},
                    {"category": "lugar", "value": "castillo"},
                ]
            )
            started = next(
                e["sticker_started"]
                for e in _events(resp.text)
                if "sticker_started" in e
            )
            assert started["subject"] == "dragón, castillo"
        finally:
            delattr(app.state, "story_manager")
