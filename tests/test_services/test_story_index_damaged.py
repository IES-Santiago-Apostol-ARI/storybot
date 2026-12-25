"""T17: damaged story index recovery + generated-id containment.

A damaged stories.json recovers only from its backup copy; without a valid
copy nothing is written. No generated-story id may delete more than one
generated-story folder.
"""

import json
import os
import threading
import wave
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.services.story_manager import StoryIndexError, StoryManager

MESSAGE = (
    "La biblioteca de cuentos está dañada y no se puede leer. "
    "No se ha cambiado nada. Avisa a quien mantiene el robot."
)


def _valid_index() -> dict:
    return {
        "version": 2,
        "stories": {
            "s1": {
                "id": "s1",
                "title": "Uno",
                "emoji": "📚",
                "led_color": "#FF5733",
                "audio_file": "a.wav",
                "cover_image": None,
                "nfc_uid": "AA",
                "created_at": "2026-01-01T00:00:00+00:00",
            }
        },
        "nfc_to_story": {"AA": "s1"},
        "cards": {"AA": {"uid": "AA", "type": "story", "story_id": "s1"}},
    }


def _valid_index_bytes() -> bytes:
    return json.dumps(_valid_index()).encode("utf-8")


@pytest.fixture
def sm(tmp_path):
    """StoryManager pointed entirely at a tmp tree — never repo content/."""
    content = tmp_path / "content" / "stories"
    content.mkdir(parents=True)
    generated = tmp_path / "content" / "generated"
    generated.mkdir(parents=True)
    m = StoryManager()
    m.CONTENT_DIR = content
    m.INDEX_FILE = content / "stories.json"
    m.GENERATED_DIR = generated
    return m


def _damaged_files(sm: StoryManager) -> list[Path]:
    return sorted(p for p in sm.CONTENT_DIR.iterdir() if ".damaged-" in p.name)


def _write_silent_wav(path: Path, frames: int = 10) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(22050)
        wf.writeframes(b"\x00\x00" * frames)


DAMAGED_PAYLOADS = [
    pytest.param(b"", id="empty"),
    pytest.param(b'{"version": 2, "st', id="truncated"),
    pytest.param(b"[]", id="json-list"),
    pytest.param(b"null", id="json-null"),
    pytest.param(b"{}", id="empty-dict"),
    pytest.param(b'{"stories": []}', id="stories-is-list"),
    pytest.param(b'{"stories": {"a": 1}}', id="stories-value-not-dict"),
    pytest.param(b"\xff\xfe\x00\x01bad", id="non-utf8-bytes"),
    pytest.param(b'{"stories": {}, "cards": []}', id="cards-is-list"),
    pytest.param(b'{"stories": {}, "cards": null}', id="cards-is-null"),
    pytest.param(b'{"stories": {}, "nfc_to_story": null}', id="nfc-is-null"),
]


class TestRecoveryFromBackup:
    """1. Damaged index + valid backup → same stories and cards as before."""

    @pytest.mark.parametrize("damaged", DAMAGED_PAYLOADS)
    def test_damaged_index_recovers_from_backup(self, sm, damaged):
        good = _valid_index_bytes()
        sm.INDEX_FILE.write_bytes(good)
        sm._backup_file().write_bytes(good)

        before_stories = sm.list_stories()
        before_cards = sm.list_cards()
        assert [s.id for s in before_stories] == ["s1"]

        sm.INDEX_FILE.write_bytes(damaged)

        after_stories = sm.list_stories()
        assert after_stories == before_stories
        assert sm.list_cards() == before_cards
        assert sm.get_card("AA") == {"uid": "AA", "type": "story", "story_id": "s1"}

        # The damaged file was set aside with its exact bytes.
        apart = _damaged_files(sm)
        assert len(apart) == 1
        assert apart[0].read_bytes() == damaged
        # The index is valid again (same content; the recovery writes it
        # indented, so compare parsed JSON, not bytes).
        assert json.loads(sm.INDEX_FILE.read_text()) == _valid_index()


class TestNoValidBackup:
    """2. Same damages without a copy (or with a damaged copy): every read
    and every write raises StoryIndexError; bytes preserved, no new files."""

    @pytest.mark.parametrize("damaged", DAMAGED_PAYLOADS)
    @pytest.mark.parametrize("backup_state", ["none", "damaged"])
    def test_damaged_without_valid_backup_raises(self, sm, damaged, backup_state):
        sm.INDEX_FILE.write_bytes(damaged)
        if backup_state == "damaged":
            sm._backup_file().write_bytes(b"{broken")

        before = sorted(p.name for p in sm.CONTENT_DIR.iterdir())

        operations = [
            lambda: sm.list_stories(),
            lambda: sm.get_story("s1"),
            lambda: sm.get_card("AA"),
            lambda: sm.list_cards(),
            lambda: sm.get_story_by_nfc("AA"),
            lambda: sm.create_story(
                id="s2",
                title="Dos",
                emoji="📚",
                led_color="#FF5733",
                audio_file="a.wav",
            ),
            lambda: sm.update_story("s1", title="Cambio"),
            lambda: sm.delete_story("s1"),
            lambda: sm.assign_nfc("s1", "BB"),
            lambda: sm.create_card({"uid": "CC", "type": "go"}),
            lambda: sm.delete_card("AA"),
        ]
        for op in operations:
            with pytest.raises(StoryIndexError) as exc_info:
                op()
            assert str(exc_info.value) == MESSAGE

        # The damaged file keeps its bytes and no other file appeared.
        assert sm.INDEX_FILE.read_bytes() == damaged
        assert sorted(p.name for p in sm.CONTENT_DIR.iterdir()) == before


class TestBackupKeptInSync:
    """3. After every write the copy equals the index; the first read of a
    library without a copy creates it."""

    def test_first_read_creates_missing_backup(self, sm):
        sm.INDEX_FILE.write_text(json.dumps(_valid_index()))
        assert not sm._backup_file().exists()
        sm.list_stories()
        assert sm._backup_file().exists()
        assert json.loads(sm._backup_file().read_text()) == _valid_index()

    def test_backup_equals_index_after_every_write(self, sm):
        sm.INDEX_FILE.write_text(json.dumps(_valid_index()))
        sm.list_stories()  # creates the backup

        def check():
            assert json.loads(sm._backup_file().read_text()) == json.loads(
                sm.INDEX_FILE.read_text()
            )

        sm.create_story(
            id="s2", title="Dos", emoji="📚", led_color="#FF5733", audio_file="a.wav"
        )
        check()
        sm.update_story("s2", title="Dos bis")
        check()
        sm.assign_nfc("s2", "BB")
        check()
        sm.create_card({"uid": "CC", "type": "go"})
        check()
        sm.delete_card("CC")
        check()
        sm.delete_story("s2")
        check()


class TestBackupFailure:
    """4. Backup write fails → the story is saved and nothing is raised."""

    def test_backup_failure_does_not_break_save(self, sm, monkeypatch):
        from app.services.atomic_io import write_json_atomic

        sm.INDEX_FILE.write_text(json.dumps(_valid_index()))

        def failing_backup(path, data, **kwargs):
            if Path(path).name.endswith(".bak"):
                raise OSError("disk full")
            write_json_atomic(path, data, **kwargs)

        monkeypatch.setattr(
            "app.services.story_manager.write_json_atomic", failing_backup
        )

        story = sm.create_story(
            id="s2", title="Dos", emoji="📚", led_color="#FF5733", audio_file="a.wav"
        )
        assert story.id == "s2"
        assert "s2" in json.loads(sm.INDEX_FILE.read_text())["stories"]


class TestQuarantine:
    """5. Two recoveries in the same second → two distinct aparted files.
    If aparting fails → StoryIndexError and the damaged index stays intact."""

    def test_two_recoveries_same_second_get_distinct_files(self, sm, monkeypatch):
        import app.services.story_manager as sm_module

        good = _valid_index_bytes()
        sm.INDEX_FILE.write_bytes(good)
        sm._backup_file().write_bytes(good)

        class FrozenDatetime:
            @staticmethod
            def now(tz=None):
                return datetime(2026, 1, 1, 10, 30, 0, tzinfo=tz)

        monkeypatch.setattr(sm_module, "datetime", FrozenDatetime)

        sm.INDEX_FILE.write_bytes(b"broken-1")
        sm.list_stories()
        sm.INDEX_FILE.write_bytes(b"broken-2")
        sm.list_stories()

        apart = _damaged_files(sm)
        assert len(apart) == 2
        assert len({p.name for p in apart}) == 2
        assert {p.read_bytes() for p in apart} == {b"broken-1", b"broken-2"}

    def test_quarantine_failure_raises_and_keeps_damaged(self, sm, monkeypatch):
        good = _valid_index_bytes()
        sm.INDEX_FILE.write_bytes(good)
        sm._backup_file().write_bytes(good)
        damaged = b"broken"
        sm.INDEX_FILE.write_bytes(damaged)

        def fail_copy(src, dst):
            raise OSError("no space left")

        monkeypatch.setattr("app.services.story_manager.shutil.copy2", fail_copy)

        with pytest.raises(StoryIndexError) as exc_info:
            sm.list_stories()
        assert str(exc_info.value) == MESSAGE
        assert sm.INDEX_FILE.read_bytes() == damaged


class TestRestoreWriteFailure:
    """The disk rejects the restored index: StoryIndexError, nothing left over."""

    @pytest.mark.parametrize("index_present", [True, False])
    def test_failed_restore_raises_and_leaves_no_copies(
        self, sm, monkeypatch, index_present
    ):
        sm._backup_file().write_bytes(_valid_index_bytes())
        if index_present:
            sm.INDEX_FILE.write_bytes(b"broken")
        before = {p.name: p.read_bytes() for p in sm.CONTENT_DIR.iterdir()}

        def fail_write(path, data, **kwargs):
            raise OSError("no space left")

        monkeypatch.setattr("app.services.story_manager.write_json_atomic", fail_write)

        for _ in range(3):
            with pytest.raises(StoryIndexError):
                sm.list_stories()
        after = {p.name: p.read_bytes() for p in sm.CONTENT_DIR.iterdir()}
        assert after == before


class TestMissingIndex:
    """6. Index missing + valid backup → restored. Both missing → empty."""

    def test_missing_index_restored_from_backup(self, sm):
        good = _valid_index_bytes()
        sm._backup_file().write_bytes(good)
        stories = sm.list_stories()
        assert [s.id for s in stories] == ["s1"]
        assert json.loads(sm.INDEX_FILE.read_text()) == _valid_index()

    def test_missing_index_with_damaged_backup_raises(self, sm):
        sm._backup_file().write_bytes(b"broken")
        with pytest.raises(StoryIndexError) as exc_info:
            sm.list_stories()
        assert str(exc_info.value) == MESSAGE
        assert not sm.INDEX_FILE.exists()

    def test_missing_index_and_backup_gives_empty(self, sm):
        assert sm.list_stories() == []
        assert not sm.INDEX_FILE.exists()
        assert not sm._backup_file().exists()


class TestOSErrorOnRead:
    """7. OSError reading the index, with a valid backup → StoryIndexError,
    and neither the index nor the backup change."""

    def test_oserror_reading_index_raises(self, sm, monkeypatch):
        good = _valid_index_bytes()
        sm.INDEX_FILE.write_bytes(good)
        sm._backup_file().write_bytes(good)

        real_read_text = Path.read_text

        def fake_read_text(self, *args, **kwargs):
            if self == sm.INDEX_FILE:
                raise OSError("permission denied")
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fake_read_text)

        with pytest.raises(StoryIndexError) as exc_info:
            sm.list_stories()
        assert str(exc_info.value) == MESSAGE
        assert sm.INDEX_FILE.read_bytes() == good
        assert sm._backup_file().read_bytes() == good


class TestBackupMigration:
    """8. A version-1 backup is recovered AND migrated. An index without
    nfc_to_story still lists."""

    def test_v1_backup_recovered_and_migrated(self, sm):
        v1 = {
            "version": 1,
            "stories": {
                "s1": {
                    "id": "s1",
                    "title": "Uno",
                    "emoji": "📚",
                    "led_color": "#FF5733",
                    "audio_file": "a.wav",
                    "created_at": "2026-01-01T00:00:00+00:00",
                }
            },
            "nfc_to_story": {"AA": "s1"},
        }
        sm.INDEX_FILE.write_bytes(b"broken")
        sm._backup_file().write_text(json.dumps(v1))

        index = sm._load_index()
        assert index["version"] == 2
        assert index["cards"]["AA"] == {
            "uid": "AA",
            "type": "story",
            "story_id": "s1",
        }
        assert json.loads(sm.INDEX_FILE.read_text())["version"] == 2

    def test_index_without_nfc_to_story_lists(self, sm):
        idx = {
            "version": 2,
            "stories": {k: v for k, v in _valid_index()["stories"].items()},
        }
        sm.INDEX_FILE.write_text(json.dumps(idx))
        stories = sm.list_stories()
        assert [s.id for s in stories] == ["s1"]


class TestDeleteGeneratedIds:
    """9. delete_generated rejects ids that are not a single folder name."""

    @pytest.mark.parametrize(
        "bad_id", ["", ".", "..", "./", "a/b", "a/..", "/", "a\x00b"]
    )
    def test_unsafe_ids_rejected(self, sm, bad_id):
        keep = sm.GENERATED_DIR / "keep-me"
        keep.mkdir()
        (keep / "story.json").write_text("{}")

        assert sm.delete_generated(bad_id) is False
        assert keep.exists()
        assert sm.GENERATED_DIR.exists()

    def test_non_uuid_id_removes_only_its_folder(self, sm):
        target = sm.GENERATED_DIR / "not-a-uuid"
        target.mkdir()
        (target / "story.json").write_text("{}")
        other = sm.GENERATED_DIR / "other"
        other.mkdir()

        assert sm.delete_generated("not-a-uuid") is True
        assert not target.exists()
        assert other.exists()


class TestPruneGeneratedBadIds:
    """10. prune_generated with empty/"."/foreign ids or a list story.json:
    only the oldest folders it touches are deleted, never GENERATED_DIR."""

    def _seed(self, sm, name: str, payload, created_at: str) -> None:
        d = sm.GENERATED_DIR / name
        d.mkdir()
        if isinstance(payload, str):
            (d / "story.json").write_text(payload)
        elif isinstance(payload, list):
            (d / "story.json").write_text(json.dumps(payload))
        else:
            payload = dict(payload)
            payload["created_at"] = created_at
            (d / "story.json").write_text(json.dumps(payload))

    def test_prune_uses_folder_names_and_never_touches_generated_dir(self, sm):
        self._seed(sm, "aaa", {"id": "", "text": ""}, "2026-01-01T00:00:00Z")
        self._seed(sm, "bbb", {"id": ".", "text": ""}, "2026-01-02T00:00:00Z")
        self._seed(
            sm, "ccc", {"id": "someone-else", "text": ""}, "2026-01-03T00:00:00Z"
        )
        self._seed(sm, "ddd", [1, 2, 3], "2026-01-04T00:00:00Z")  # list: skipped
        self._seed(sm, "eee", {"id": "eee", "text": ""}, "2026-05-01T00:00:00Z")

        rows = sm.list_generated()
        assert {r["id"] for r in rows} == {"aaa", "bbb", "ccc", "eee"}

        sm.prune_generated(1)

        remaining = {p.name for p in sm.GENERATED_DIR.iterdir()}
        assert remaining == {"ddd", "eee"}
        assert sm.GENERATED_DIR.exists()


class TestPromoteWithDamagedIndex:
    """11. promote_generated with a damaged index and no backup →
    StoryIndexError; the generated story stays and no new folders appear."""

    def test_promote_raises_and_leaves_everything(self, sm):
        d = sm.GENERATED_DIR / "gen-1"
        audio = d / "audio"
        audio.mkdir(parents=True)
        _write_silent_wav(audio / "000.wav")
        (d / "story.json").write_text(json.dumps({"id": "gen-1", "text": "x"}))
        sm.INDEX_FILE.write_bytes(b"broken")

        with pytest.raises(StoryIndexError) as exc_info:
            sm.promote_generated("gen-1", "T", "📚", "#FF5733")
        assert str(exc_info.value) == MESSAGE

        assert d.exists()
        assert sorted(p.name for p in sm.CONTENT_DIR.iterdir()) == ["stories.json"]


class TestApiDamagedIndex:
    """12. Through the API: damaged index without backup → 503 with the
    message on GET /api/stories and POST /api/cards."""

    @pytest.fixture
    def client(self, sm):
        from app.dependencies import get_story_manager
        from app.main import app

        async def override_get_story_manager():
            return sm

        app.dependency_overrides[get_story_manager] = override_get_story_manager
        try:
            yield TestClient(app)
        finally:
            app.dependency_overrides = {}

    def test_get_stories_returns_503(self, client, sm):
        sm.INDEX_FILE.write_bytes(b"broken")
        resp = client.get("/api/stories")
        assert resp.status_code == 503
        assert resp.json() == {"detail": MESSAGE}

    def test_post_cards_returns_503(self, client, sm):
        sm.INDEX_FILE.write_bytes(b"broken")
        resp = client.post("/api/cards", json={"uid": "AA", "type": "go"})
        assert resp.status_code == 503
        assert resp.json() == {"detail": MESSAGE}


class TestStartupSweepsWithDamagedIndex:
    """13. Boot cleanup with a damaged index and no backup: neither
    sweep_orphan_story_dirs nor the cover-only part of sweep_generated
    deletes anything and neither raises."""

    def test_sweeps_delete_nothing(self, sm):
        from app.services.generated_sweeper import (
            sweep_generated,
            sweep_orphan_story_dirs,
        )

        sm.INDEX_FILE.write_bytes(b"broken")

        now = 2_000_000_000.0
        old = now - 30 * 86400

        cover = sm.GENERATED_DIR / "cover-dir"
        cover.mkdir()
        (cover / "cover-preview.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        os.utime(cover, (old, old))

        story_dir = sm.CONTENT_DIR / "old-story"
        story_dir.mkdir()
        (story_dir / "narration.wav").write_bytes(b"RIFF")
        os.utime(story_dir, (old, old))

        assert sweep_generated(sm, now_seconds=now) == 0
        assert sweep_orphan_story_dirs(sm, now_seconds=now) == 0

        assert cover.exists()
        assert story_dir.exists()


class TestConcurrentReads:
    """14. Several threads reading a damaged index with a backup at the same
    time → all get the stories and there is only one aparted file."""

    def test_concurrent_reads_recover_once(self, sm):
        good = _valid_index_bytes()
        sm.INDEX_FILE.write_bytes(good)
        sm._backup_file().write_bytes(good)
        sm.INDEX_FILE.write_bytes(b"broken")

        results: list[list] = []
        barrier = threading.Barrier(8)

        def worker():
            barrier.wait()
            results.append(sm.list_stories())

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(results) == 8
        assert all(len(r) == 1 and r[0].id == "s1" for r in results)
        assert len(_damaged_files(sm)) == 1


class TestIncompleteStory:
    """T20a: a story missing a required field (or with a bad type) must not
    break the library: it is skipped on reads, warned once per instance, and
    the index file is never modified."""

    def _index_with_bad_story(self, bad_story: dict) -> dict:
        idx = _valid_index()
        idx["stories"]["bad"] = bad_story
        idx["nfc_to_story"]["BB"] = "bad"
        idx["cards"]["BB"] = {"uid": "BB", "type": "story", "story_id": "bad"}
        return idx

    def _bad_story_no_title(self) -> dict:
        return {
            "id": "bad",
            "emoji": "📚",
            "led_color": "#FF5733",
            "audio_file": "a.wav",
            "created_at": "2026-01-01T00:00:00+00:00",
        }

    def _incomplete_events(self, capsys) -> list[dict]:
        err = capsys.readouterr().err
        return [
            json.loads(line)
            for line in err.splitlines()
            if line.strip() and json.loads(line).get("event") == "story_incomplete"
        ]

    def test_incomplete_story_skipped_and_warned_once(self, sm, capsys):
        idx = self._index_with_bad_story(self._bad_story_no_title())
        sm.INDEX_FILE.write_text(json.dumps(idx))
        before = sm.INDEX_FILE.read_text()

        # Reads: only the good story; the bad one yields None.
        assert [s.id for s in sm.list_stories()] == ["s1"]
        assert sm.get_story("bad") is None
        assert sm.get_story_by_nfc("BB") is None

        # The index file is untouched: the story stays in it.
        assert sm.INDEX_FILE.read_text() == before
        assert "bad" in json.loads(sm.INDEX_FILE.read_text())["stories"]

        # A second read warns again? No: one warning per story and instance.
        sm.list_stories()
        sm.get_story("bad")
        events = self._incomplete_events(capsys)
        assert len(events) == 1
        assert events[0]["story_id"] == "bad"
        assert events[0]["fields"] == ["title"]
        # Field NAMES only, never values.
        assert "#FF5733" not in json.dumps(events[0])

    def test_incomplete_story_bad_type_skipped(self, sm, capsys):
        bad = self._bad_story_no_title()
        bad["title"] = 123  # wrong type
        sm.INDEX_FILE.write_text(json.dumps(self._index_with_bad_story(bad)))

        assert [s.id for s in sm.list_stories()] == ["s1"]
        assert sm.get_story("bad") is None
        events = self._incomplete_events(capsys)
        assert len(events) == 1
        assert events[0]["fields"] == ["title"]

    def test_api_lists_only_good_story(self, sm):
        from app.dependencies import get_story_manager
        from app.main import app

        sm.INDEX_FILE.write_text(
            json.dumps(self._index_with_bad_story(self._bad_story_no_title()))
        )

        async def override_get_story_manager():
            return sm

        app.dependency_overrides[get_story_manager] = override_get_story_manager
        try:
            client = TestClient(app)
            resp = client.get("/api/stories")
        finally:
            app.dependency_overrides = {}

        assert resp.status_code == 200
        body = resp.json()
        assert [s["id"] for s in body["stories"]] == ["s1"]
        assert body["total"] == 1
