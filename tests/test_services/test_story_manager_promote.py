"""Wave 0 RED stubs for StoryManager promote/list/delete generated (D-11).

Plan 16-02 turns these GREEN.
"""

import json
import threading
import wave
from pathlib import Path

import pytest

from app.models.story import Story
from app.services.story_manager import StoryManager


@pytest.fixture
def story_manager(tmp_path):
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
    return sm


def _write_silent_wav(path: Path, frames: int = 22050) -> None:
    """Write a minimal mono 22050 Hz 16-bit WAV with `frames` samples of silence."""
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(22050)
        wf.writeframes(b"\x00\x00" * frames)


def _seed_generated(sm: StoryManager, story_id: str, n_segments: int = 2) -> Path:
    d = sm.GENERATED_DIR / story_id
    audio = d / "audio"
    audio.mkdir(parents=True)
    for i in range(n_segments):
        _write_silent_wav(audio / f"{i:03d}.wav", frames=22050)
    (d / "story.json").write_text(
        json.dumps(
            {
                "id": story_id,
                "text": "Había una vez",
                "parameters": [{"category": "personaje", "value": "dragón"}],
                "created_at": "2026-04-27T00:00:00Z",
                "cover": {"preview": "cover-preview.png", "print": "cover-print.png"},
            }
        )
    )
    (d / "cover-preview.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (d / "cover-print.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return d


class TestStoryManagerListGenerated:
    def test_list_returns_summaries(self, story_manager):
        if not hasattr(story_manager, "list_generated"):
            pytest.fail("RED: StoryManager.list_generated not implemented (Plan 16-02)")
        _seed_generated(story_manager, "uuid-a")
        _seed_generated(story_manager, "uuid-b")
        rows = story_manager.list_generated()
        assert len(rows) == 2
        ids = {r["id"] for r in rows}
        assert ids == {"uuid-a", "uuid-b"}
        for r in rows:
            assert "text_preview" in r
            assert "parameters" in r
            assert "created_at" in r

    def test_list_empty(self, story_manager):
        if not hasattr(story_manager, "list_generated"):
            pytest.fail("RED: StoryManager.list_generated not implemented (Plan 16-02)")
        assert story_manager.list_generated() == []


class TestStoryManagerDeleteGenerated:
    def test_delete_removes_dir(self, story_manager):
        if not hasattr(story_manager, "delete_generated"):
            pytest.fail(
                "RED: StoryManager.delete_generated not implemented (Plan 16-02)"
            )
        d = _seed_generated(story_manager, "uuid-a")
        assert story_manager.delete_generated("uuid-a") is True
        assert not d.exists()

    def test_delete_missing_returns_false(self, story_manager):
        if not hasattr(story_manager, "delete_generated"):
            pytest.fail(
                "RED: StoryManager.delete_generated not implemented (Plan 16-02)"
            )
        assert story_manager.delete_generated("uuid-missing") is False


class TestStoryManagerPromoteGenerated:
    def test_promote_creates_curated_story_with_concatenated_audio(self, story_manager):
        if not hasattr(story_manager, "promote_generated"):
            pytest.fail(
                "RED: StoryManager.promote_generated not implemented (Plan 16-02)"
            )
        _seed_generated(story_manager, "uuid-a", n_segments=3)
        new_story = story_manager.promote_generated(
            generated_id="uuid-a",
            title="Mi cuento",
            emoji="🐉",
            led_color="#FF5733",
        )
        # New curated story exists in index
        assert new_story.title == "Mi cuento"
        assert new_story.emoji == "🐉"
        # Generated dir is gone (delete-on-promote per RESEARCH §3)
        assert not (story_manager.GENERATED_DIR / "uuid-a").exists()
        # Audio file is a single concatenated WAV
        curated_dir = story_manager.CONTENT_DIR / new_story.id
        audio_file = curated_dir / new_story.audio_file
        assert audio_file.exists()
        with wave.open(str(audio_file), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getframerate() == 22050
            # 3 segments × 22050 frames each
            assert wf.getnframes() == 3 * 22050

    def test_promote_copies_cover(self, story_manager):
        if not hasattr(story_manager, "promote_generated"):
            pytest.fail(
                "RED: StoryManager.promote_generated not implemented (Plan 16-02)"
            )
        _seed_generated(story_manager, "uuid-a")
        new_story = story_manager.promote_generated(
            generated_id="uuid-a", title="T", emoji="🐉", led_color="#FF5733"
        )
        curated_dir = story_manager.CONTENT_DIR / new_story.id
        # cover-preview.png copied into curated dir
        assert (
            curated_dir / "cover-preview.png"
        ).exists() or new_story.cover_image is not None

    def test_promote_missing_id_raises(self, story_manager):
        if not hasattr(story_manager, "promote_generated"):
            pytest.fail(
                "RED: StoryManager.promote_generated not implemented (Plan 16-02)"
            )
        with pytest.raises((FileNotFoundError, ValueError)):
            story_manager.promote_generated(
                generated_id="nope", title="T", emoji="🐉", led_color="#FF5733"
            )


class TestPromoteKeepsIdeasAndText:
    """T18: promoting an AI story keeps its ideas (parameters) and text."""

    def test_promote_keeps_parameters_and_transcript(self, story_manager):
        """(*) The returned Story and the index entry carry the full ideas
        and the stripped text of the generated story."""
        _seed_generated(story_manager, "uuid-a")
        new_story = story_manager.promote_generated(
            generated_id="uuid-a",
            title="La gran aventura",
            emoji="🐉",
            led_color="#FF5733",
        )
        assert new_story.transcript == "Había una vez"
        assert new_story.parameters == [{"category": "personaje", "value": "dragón"}]
        index = json.loads(story_manager.INDEX_FILE.read_text())
        entry = index["stories"][new_story.id]
        assert entry["transcript"] == "Había una vez"
        assert entry["parameters"] == [{"category": "personaje", "value": "dragón"}]
        listed = story_manager.list_stories()
        assert listed[0].transcript == "Había una vez"
        assert listed[0].parameters == [{"category": "personaje", "value": "dragón"}]

    def test_promote_strips_text_around(self, story_manager):
        d = _seed_generated(story_manager, "uuid-a")
        sj = json.loads((d / "story.json").read_text())
        sj["text"] = "  Había una vez un dragón.  "
        (d / "story.json").write_text(json.dumps(sj))
        new_story = story_manager.promote_generated(
            generated_id="uuid-a", title="T", emoji="🐉", led_color="#FF5733"
        )
        assert new_story.transcript == "Había una vez un dragón."

    def test_promote_keeps_full_parameter_dicts(self, story_manager):
        """Extra keys (emoji, label...) of each parameter survive."""
        d = _seed_generated(story_manager, "uuid-a")
        sj = json.loads((d / "story.json").read_text())
        sj["parameters"] = [
            {
                "category": "personaje",
                "value": "dragón",
                "emoji": "🐉",
                "label": "Personaje",
            }
        ]
        (d / "story.json").write_text(json.dumps(sj))
        new_story = story_manager.promote_generated(
            generated_id="uuid-a", title="T", emoji="🐉", led_color="#FF5733"
        )
        assert new_story.parameters == [
            {
                "category": "personaje",
                "value": "dragón",
                "emoji": "🐉",
                "label": "Personaje",
            }
        ]

    def test_promote_filters_invalid_parameters(self, story_manager):
        """(*) Only dicts with a non-empty text value are kept; the story is
        still saved and list_stories() still works afterwards."""
        d = _seed_generated(story_manager, "uuid-a")
        sj = json.loads((d / "story.json").read_text())
        sj["parameters"] = [
            {"category": "personaje", "value": "dragón"},
            "no es un dict",
            {"category": "lugar"},  # sin value
            {"category": "objeto", "value": ""},  # value vacío
            {"category": "objeto", "value": "   "},  # solo espacios
            {"category": "objeto", "value": 42},  # no textual
            None,
        ]
        (d / "story.json").write_text(json.dumps(sj))
        new_story = story_manager.promote_generated(
            generated_id="uuid-a", title="T", emoji="🐉", led_color="#FF5733"
        )
        assert new_story.parameters == [{"category": "personaje", "value": "dragón"}]
        assert story_manager.list_stories()[0].id == new_story.id

    def test_promote_all_invalid_parameters_saves_without_them(self, story_manager):
        d = _seed_generated(story_manager, "uuid-a")
        sj = json.loads((d / "story.json").read_text())
        sj["parameters"] = ["basura", 7, {"value": ""}]
        (d / "story.json").write_text(json.dumps(sj))
        new_story = story_manager.promote_generated(
            generated_id="uuid-a", title="T", emoji="🐉", led_color="#FF5733"
        )
        assert new_story.parameters is None
        index = json.loads(story_manager.INDEX_FILE.read_text())
        assert "parameters" not in index["stories"][new_story.id]
        assert story_manager.list_stories()[0].id == new_story.id

    def test_promote_parameters_not_a_list(self, story_manager):
        d = _seed_generated(story_manager, "uuid-a")
        sj = json.loads((d / "story.json").read_text())
        sj["parameters"] = {"category": "personaje", "value": "dragón"}
        (d / "story.json").write_text(json.dumps(sj))
        new_story = story_manager.promote_generated(
            generated_id="uuid-a", title="T", emoji="🐉", led_color="#FF5733"
        )
        assert new_story.parameters is None
        assert story_manager.list_stories()[0].id == new_story.id

    def test_promote_empty_parameters_list_saves_none(self, story_manager):
        d = _seed_generated(story_manager, "uuid-a")
        sj = json.loads((d / "story.json").read_text())
        sj["parameters"] = []
        (d / "story.json").write_text(json.dumps(sj))
        new_story = story_manager.promote_generated(
            generated_id="uuid-a", title="T", emoji="🐉", led_color="#FF5733"
        )
        assert new_story.parameters is None
        index = json.loads(story_manager.INDEX_FILE.read_text())
        assert "parameters" not in index["stories"][new_story.id]

    def test_promote_unreadable_story_json_still_saves(self, story_manager):
        """A story.json that is not JSON does not block the promotion."""
        d = _seed_generated(story_manager, "uuid-a")
        (d / "story.json").write_text("{esto no es json")
        new_story = story_manager.promote_generated(
            generated_id="uuid-a", title="T", emoji="🐉", led_color="#FF5733"
        )
        assert new_story.transcript is None
        assert new_story.parameters is None
        assert story_manager.list_stories()[0].id == new_story.id

    def test_promote_story_json_not_a_dict_still_saves(self, story_manager):
        d = _seed_generated(story_manager, "uuid-a")
        (d / "story.json").write_text(json.dumps([1, 2, 3]))
        new_story = story_manager.promote_generated(
            generated_id="uuid-a", title="T", emoji="🐉", led_color="#FF5733"
        )
        assert new_story.transcript is None
        assert new_story.parameters is None
        assert story_manager.list_stories()[0].id == new_story.id

    def test_promote_story_json_without_text_still_saves(self, story_manager):
        d = _seed_generated(story_manager, "uuid-a")
        sj = json.loads((d / "story.json").read_text())
        del sj["text"]
        (d / "story.json").write_text(json.dumps(sj))
        new_story = story_manager.promote_generated(
            generated_id="uuid-a", title="T", emoji="🐉", led_color="#FF5733"
        )
        assert new_story.transcript is None
        assert new_story.parameters == [{"category": "personaje", "value": "dragón"}]

    def test_promote_blank_text_saves_no_transcript(self, story_manager):
        d = _seed_generated(story_manager, "uuid-a")
        sj = json.loads((d / "story.json").read_text())
        sj["text"] = "   "
        (d / "story.json").write_text(json.dumps(sj))
        new_story = story_manager.promote_generated(
            generated_id="uuid-a", title="T", emoji="🐉", led_color="#FF5733"
        )
        assert new_story.transcript is None
        index = json.loads(story_manager.INDEX_FILE.read_text())
        assert "transcript" not in index["stories"][new_story.id]


class TestCreateStoryOptionalIdeas:
    """T18: create_story gains transcript/parameters; hand-made stories are
    saved exactly as before when they are not given."""

    def test_create_story_without_new_params_has_no_keys(self, story_manager):
        story = story_manager.create_story(
            id="s1",
            title="T",
            emoji="🐉",
            led_color="#FF5733",
            audio_file="audio.mp3",
        )
        assert story.transcript is None
        assert story.parameters is None
        index = json.loads(story_manager.INDEX_FILE.read_text())
        entry = index["stories"]["s1"]
        assert "transcript" not in entry
        assert "parameters" not in entry

    def test_create_story_with_transcript_and_parameters(self, story_manager):
        params = [{"category": "personaje", "value": "dragón"}]
        story = story_manager.create_story(
            id="s1",
            title="T",
            emoji="🐉",
            led_color="#FF5733",
            audio_file="audio.mp3",
            transcript="Había una vez",
            parameters=params,
        )
        assert story.transcript == "Había una vez"
        assert story.parameters == params
        index = json.loads(story_manager.INDEX_FILE.read_text())
        entry = index["stories"]["s1"]
        assert entry["transcript"] == "Había una vez"
        assert entry["parameters"] == params


class TestStoryManagerPromoteGeneratedConcurrent:
    def test_concurrent_promote_same_id_only_one_wins(self, story_manager):
        _seed_generated(story_manager, "uuid-a", n_segments=2)
        barrier = threading.Barrier(2)
        results: dict[str, object] = {}

        def worker(name: str) -> None:
            try:
                barrier.wait()
                results[name] = story_manager.promote_generated(
                    generated_id="uuid-a",
                    title="Mi cuento",
                    emoji="🐉",
                    led_color="#FF5733",
                )
            except FileNotFoundError as exc:
                results[name] = exc

        threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        outcomes = list(results.values())
        winners = [o for o in outcomes if isinstance(o, Story)]
        losers = [o for o in outcomes if isinstance(o, FileNotFoundError)]
        assert len(winners) == 1, f"expected exactly one winner, got {len(winners)}"
        assert (
            len(losers) == 1
        ), f"expected exactly one FileNotFoundError, got {len(losers)}"

        stories = story_manager.list_stories()
        assert len(stories) == 1
        assert stories[0].id == winners[0].id

        audio_file = story_manager.CONTENT_DIR / winners[0].id / winners[0].audio_file
        with wave.open(str(audio_file), "rb") as wf:
            assert wf.getnframes() == 2 * 22050

        assert not (story_manager.GENERATED_DIR / "uuid-a").exists()
