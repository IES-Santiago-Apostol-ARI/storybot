"""Tests for upload safety in story create/update (T02).

A rejected upload must never damage or alter what already existed:
oversized files, contradictory flags, invalid colors and disappearing
stories must all leave the previous state (files + index) untouched.
"""

import json
import os
import shutil
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.story_manager import StoryManager

# Over the configured limits (50 MB audio / 5 MB cover).
LARGE_AUDIO = b"x" * (60 * 1024 * 1024)
LARGE_COVER = b"x" * (10 * 1024 * 1024)

INVALID_COLORS = ["red", "#FFF", "#GGGGGG", "#FF5733\n", ""]


@pytest.fixture
def temp_story_manager(tmp_path):
    """Create a StoryManager with temporary directory."""
    stories_dir = tmp_path / "content" / "stories"
    stories_dir.mkdir(parents=True)

    # Create empty stories index
    index_file = stories_dir / "stories.json"
    index_file.write_text(json.dumps({"version": 1, "stories": {}, "nfc_to_story": {}}))

    # Create StoryManager with temp directory
    manager = StoryManager()
    manager.CONTENT_DIR = stories_dir
    manager.INDEX_FILE = index_file

    return manager, stories_dir


@pytest.fixture
def client(temp_story_manager, monkeypatch):
    """Create test client with temporary stories directory."""
    story_manager, stories_dir = temp_story_manager

    # Patch StoryManager class attributes before app loads
    monkeypatch.setattr(StoryManager, "CONTENT_DIR", stories_dir)
    monkeypatch.setattr(StoryManager, "INDEX_FILE", stories_dir / "stories.json")

    # Override the app dependency to use our temp story manager
    app.dependency_overrides = {}
    from app.dependencies import get_story_manager

    async def override_get_story_manager():
        return story_manager

    app.dependency_overrides[get_story_manager] = override_get_story_manager

    # Also need to patch the hardcoded Path("content/stories") in the router
    # by replacing the Path function temporarily in the stories router module
    import app.routers.stories as stories_router_module

    original_path = stories_router_module.Path

    def mock_path(path_str):
        if path_str == "content/stories":
            return stories_dir
        return original_path(path_str)

    stories_router_module.Path = mock_path

    # Also patch Path in main.py for the lifespan and static file mounting
    import app.main as main_module

    original_main_path = main_module.Path

    def mock_main_path(path_str):
        if path_str == "content/stories":
            return stories_dir
        return original_main_path(path_str)

    main_module.Path = mock_main_path

    try:
        with TestClient(app) as c:
            yield c
    finally:
        # Clean up
        app.dependency_overrides = {}
        stories_router_module.Path = original_path
        main_module.Path = original_main_path


def _create_story(client, *, audio=b"original audio", cover=None, title="Test"):
    """Create a story via POST and return the created Story JSON."""
    files = {"audio": ("audio.mp3", BytesIO(audio), "audio/mpeg")}
    if cover is not None:
        files["cover"] = ("cover.jpg", BytesIO(cover), "image/jpeg")
    data = {"title": title, "emoji": "📚", "led_color": "#FF5733"}
    response = client.post("/api/stories", files=files, data=data)
    assert response.status_code == 201
    return response.json()


def _assert_no_temp_files(story_dir: Path):
    """No staging/temp file may be left behind in the story folder."""
    leftovers = [p for p in story_dir.iterdir() if p.name.startswith(".tmp-")]
    assert not leftovers, f"temp files left behind: {leftovers}"


class TestOversizedUploadsKeepExistingFiles:
    """A 413 must not touch what already existed."""

    def test_put_oversized_audio_same_extension_keeps_original(
        self, client: TestClient, temp_story_manager
    ):
        """PUT oversized audio (same ext) -> 413; original audio bytes intact."""
        story_manager, stories_dir = temp_story_manager
        original_audio = b"original audio bytes"
        story = _create_story(client, audio=original_audio)
        story_id = story["id"]
        story_dir = stories_dir / story_id

        response = client.put(
            f"/api/stories/{story_id}",
            files={"audio": ("audio.mp3", BytesIO(LARGE_AUDIO), "audio/mpeg")},
            data={"title": "Test", "emoji": "📚", "led_color": "#FF5733"},
        )

        assert response.status_code == 413
        assert (story_dir / "audio.mp3").read_bytes() == original_audio
        got = client.get(f"/api/stories/{story_id}").json()
        assert got["audio_file"] == "audio.mp3"
        _assert_no_temp_files(story_dir)

    def test_put_oversized_cover_same_extension_keeps_original(
        self, client: TestClient, temp_story_manager
    ):
        """PUT oversized cover (same ext) -> 413; original cover bytes intact."""
        story_manager, stories_dir = temp_story_manager
        original_cover = b"original cover bytes"
        story = _create_story(client, cover=original_cover)
        story_id = story["id"]
        story_dir = stories_dir / story_id

        response = client.put(
            f"/api/stories/{story_id}",
            files={"cover": ("cover.jpg", BytesIO(LARGE_COVER), "image/jpeg")},
            data={"title": "Test", "emoji": "📚", "led_color": "#FF5733"},
        )

        assert response.status_code == 413
        assert (story_dir / "cover.jpg").read_bytes() == original_cover
        got = client.get(f"/api/stories/{story_id}").json()
        assert got["cover_image"] == "cover.jpg"
        _assert_no_temp_files(story_dir)

    def test_put_valid_audio_and_oversized_cover_changes_nothing(
        self, client: TestClient, temp_story_manager
    ):
        """Valid audio + oversized cover -> 413; audio, cover and index unchanged."""
        story_manager, stories_dir = temp_story_manager
        original_audio = b"original audio bytes"
        original_cover = b"original cover bytes"
        story = _create_story(client, audio=original_audio, cover=original_cover)
        story_id = story["id"]
        story_dir = stories_dir / story_id

        response = client.put(
            f"/api/stories/{story_id}",
            files={
                "audio": ("audio.mp3", BytesIO(b"new audio bytes"), "audio/mpeg"),
                "cover": ("cover.jpg", BytesIO(LARGE_COVER), "image/jpeg"),
            },
            data={"title": "Renamed", "emoji": "🎉", "led_color": "#00FF00"},
        )

        assert response.status_code == 413
        assert (story_dir / "audio.mp3").read_bytes() == original_audio
        assert (story_dir / "cover.jpg").read_bytes() == original_cover
        got = client.get(f"/api/stories/{story_id}").json()
        assert got["title"] == "Test"
        assert got["emoji"] == "📚"
        assert got["led_color"] == "#FF5733"
        assert got["audio_file"] == "audio.mp3"
        assert got["cover_image"] == "cover.jpg"
        _assert_no_temp_files(story_dir)


class TestUnexpectedUploadFailures:
    """A non-413 failure must also clean up every staged temp file."""

    def test_put_disk_error_during_upload_cleans_temp_files(
        self, client: TestClient, temp_story_manager, monkeypatch
    ):
        """OSError mid-write -> temps cleaned; audio, cover and index intact."""
        import app.routers.stories as stories_router_module

        story_manager, stories_dir = temp_story_manager
        original_audio = b"original audio bytes"
        original_cover = b"original cover bytes"
        story = _create_story(client, audio=original_audio, cover=original_cover)
        story_id = story["id"]
        story_dir = stories_dir / story_id

        def fake_save_upload(upload, dest, max_bytes):
            # Write a few bytes, then fail like a full disk. The cover upload
            # is the one that fails, so the already-staged audio temp must be
            # cleaned up as well.
            dest.write_bytes(b"partial")
            if dest.suffix == ".jpg":
                raise OSError(28, "No space left on device")

        monkeypatch.setattr(stories_router_module, "_save_upload", fake_save_upload)

        with pytest.raises(OSError):
            client.put(
                f"/api/stories/{story_id}",
                files={
                    "audio": ("audio.mp3", BytesIO(b"new audio bytes"), "audio/mpeg"),
                    "cover": ("cover.jpg", BytesIO(b"new cover bytes"), "image/jpeg"),
                },
                data={"title": "Renamed", "emoji": "🎉", "led_color": "#00FF00"},
            )

        # Originals and index untouched.
        assert (story_dir / "audio.mp3").read_bytes() == original_audio
        assert (story_dir / "cover.jpg").read_bytes() == original_cover
        got = client.get(f"/api/stories/{story_id}").json()
        assert got["title"] == "Test"
        assert got["emoji"] == "📚"
        assert got["led_color"] == "#FF5733"
        assert got["audio_file"] == "audio.mp3"
        assert got["cover_image"] == "cover.jpg"
        _assert_no_temp_files(story_dir)

    def test_put_os_replace_error_cleans_temp_files(
        self, client: TestClient, temp_story_manager, monkeypatch
    ):
        """os.replace OSError -> temps cleaned; originals intact."""
        story_manager, stories_dir = temp_story_manager
        original_audio = b"original audio bytes"
        story = _create_story(client, audio=original_audio)
        story_id = story["id"]
        story_dir = stories_dir / story_id

        def fake_replace(src, dst):
            raise OSError(5, "Input/output error")

        monkeypatch.setattr(os, "replace", fake_replace)

        with pytest.raises(OSError):
            client.put(
                f"/api/stories/{story_id}",
                files={
                    "audio": ("audio.mp3", BytesIO(b"new audio bytes"), "audio/mpeg")
                },
                data={"title": "Test", "emoji": "📚", "led_color": "#FF5733"},
            )

        assert (story_dir / "audio.mp3").read_bytes() == original_audio
        got = client.get(f"/api/stories/{story_id}").json()
        assert got["audio_file"] == "audio.mp3"
        _assert_no_temp_files(story_dir)


class TestCoverAndRemoveCover:
    """A supplied cover wins over remove_cover."""

    @pytest.mark.parametrize(
        "new_ext,content_type",
        [(".jpg", "image/jpeg"), (".png", "image/png")],
    )
    def test_put_new_cover_with_remove_cover_true(
        self, client: TestClient, temp_story_manager, new_ext, content_type
    ):
        """New cover + remove_cover=true -> 200; new cover wins, file exists."""
        story_manager, stories_dir = temp_story_manager
        story = _create_story(client, cover=b"original cover bytes")
        story_id = story["id"]
        story_dir = stories_dir / story_id

        new_cover = b"brand new cover"
        response = client.put(
            f"/api/stories/{story_id}",
            files={
                "cover": (f"cover{new_ext}", BytesIO(new_cover), content_type),
            },
            data={
                "title": "Test",
                "emoji": "📚",
                "led_color": "#FF5733",
                "remove_cover": "true",
            },
        )

        assert response.status_code == 200
        updated = response.json()
        assert updated["cover_image"] == f"cover{new_ext}"
        assert (story_dir / f"cover{new_ext}").read_bytes() == new_cover
        # A superseded cover with another extension is retired.
        if new_ext != ".jpg":
            assert not (story_dir / "cover.jpg").exists()
        _assert_no_temp_files(story_dir)

    def test_put_remove_cover_only_clears_cover(
        self, client: TestClient, temp_story_manager
    ):
        """remove_cover=true without a new cover -> no cover, no file."""
        story_manager, stories_dir = temp_story_manager
        story = _create_story(client, cover=b"original cover bytes")
        story_id = story["id"]
        story_dir = stories_dir / story_id

        response = client.put(
            f"/api/stories/{story_id}",
            data={
                "title": "Test",
                "emoji": "📚",
                "led_color": "#FF5733",
                "remove_cover": "true",
            },
        )

        assert response.status_code == 200
        assert response.json()["cover_image"] is None
        assert not (story_dir / "cover.jpg").exists()
        _assert_no_temp_files(story_dir)


class TestLedColorValidation:
    """led_color must be exactly #RRGGBB, validated before any disk write."""

    @pytest.mark.parametrize("color", INVALID_COLORS)
    def test_post_invalid_led_color_returns_422(
        self, client: TestClient, temp_story_manager, color
    ):
        """POST with invalid color -> 422 with string detail; nothing on disk."""
        story_manager, stories_dir = temp_story_manager

        response = client.post(
            "/api/stories",
            files={"audio": ("audio.mp3", BytesIO(b"audio"), "audio/mpeg")},
            data={"title": "Test", "emoji": "📚", "led_color": color},
        )

        assert response.status_code == 422
        detail = response.json()["detail"]
        if color:
            # Only non-empty values reach the route; FastAPI itself rejects
            # an empty form field with a list detail before that.
            assert isinstance(detail, str), "detail must be a plain string, not a list"
        non_index = [d for d in stories_dir.iterdir() if d.name != "stories.json"]
        assert non_index == [], "invalid color must not create anything on disk"

    @pytest.mark.parametrize("color", INVALID_COLORS)
    def test_put_invalid_led_color_returns_422(
        self, client: TestClient, temp_story_manager, color
    ):
        """PUT with invalid color -> 422 with string detail; nothing changes."""
        story_manager, stories_dir = temp_story_manager
        original_audio = b"original audio bytes"
        story = _create_story(client, audio=original_audio)
        story_id = story["id"]
        story_dir = stories_dir / story_id

        response = client.put(
            f"/api/stories/{story_id}",
            files={"audio": ("audio.mp3", BytesIO(b"new audio"), "audio/mpeg")},
            data={"title": "Renamed", "emoji": "🎉", "led_color": color},
        )

        assert response.status_code == 422
        detail = response.json()["detail"]
        if color:
            # Only non-empty values reach the route; FastAPI itself rejects
            # an empty form field with a list detail before that.
            assert isinstance(detail, str), "detail must be a plain string, not a list"
        assert (story_dir / "audio.mp3").read_bytes() == original_audio
        got = client.get(f"/api/stories/{story_id}").json()
        assert got["title"] == "Test"
        assert got["led_color"] == "#FF5733"
        _assert_no_temp_files(story_dir)

    def test_put_missing_story_with_invalid_color_returns_404(self, client):
        """A nonexistent story gives 404 before the color 422."""
        response = client.put(
            "/api/stories/non-existent-id",
            data={"title": "Test", "emoji": "📚", "led_color": "red"},
        )

        assert response.status_code == 404

    def test_put_invalid_color_does_not_emit_deprecated_status_warning(
        self, client: TestClient, temp_story_manager
    ):
        """The 422 path must use HTTP_422_UNPROCESSABLE_CONTENT (no deprecation)."""
        import warnings

        story_manager, stories_dir = temp_story_manager
        story = _create_story(client)
        story_id = story["id"]

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            response = client.put(
                f"/api/stories/{story_id}",
                data={"title": "Test", "emoji": "📚", "led_color": "red"},
            )

        assert response.status_code == 422
        deprecated = [
            w for w in caught if "HTTP_422_UNPROCESSABLE_ENTITY" in str(w.message)
        ]
        assert not deprecated, (
            "deprecated 422 status name still used: "
            f"{[str(w.message) for w in deprecated]}"
        )


class TestDisappearingStory:
    """If the story vanishes mid-edit: 404, no orphan folder, no temp files."""

    def test_put_manager_returns_none_gives_404_no_orphan_dir(
        self, client: TestClient, temp_story_manager, monkeypatch
    ):
        """Manager returning None on update -> 404 and no orphan folder."""
        story_manager, stories_dir = temp_story_manager
        story = _create_story(client)
        story_id = story["id"]
        story_dir = stories_dir / story_id

        monkeypatch.setattr(story_manager, "update_story", lambda **kwargs: None)

        response = client.put(
            f"/api/stories/{story_id}",
            files={"audio": ("audio.mp3", BytesIO(b"new audio"), "audio/mpeg")},
            data={"title": "Test", "emoji": "📚", "led_color": "#FF5733"},
        )

        assert response.status_code == 404
        assert not story_dir.exists(), "orphan story folder left behind"

    def test_put_missing_folder_returns_404(
        self, client: TestClient, temp_story_manager
    ):
        """Story folder already gone at write time -> 404."""
        story_manager, stories_dir = temp_story_manager
        story = _create_story(client)
        story_id = story["id"]
        shutil.rmtree(stories_dir / story_id)

        response = client.put(
            f"/api/stories/{story_id}",
            files={"audio": ("audio.mp3", BytesIO(b"new audio"), "audio/mpeg")},
            data={"title": "Test", "emoji": "📚", "led_color": "#FF5733"},
        )

        assert response.status_code == 404

    def test_put_folder_deleted_mid_write_returns_404(
        self, client: TestClient, temp_story_manager, monkeypatch
    ):
        """Folder vanishes between the check and the write -> 404, not 500."""
        import app.routers.stories as stories_router_module

        story_manager, stories_dir = temp_story_manager
        story = _create_story(client)
        story_id = story["id"]
        story_dir = stories_dir / story_id

        def fake_save_upload(upload, dest, max_bytes):
            # The story folder is deleted while the edit is in flight.
            shutil.rmtree(story_dir)
            raise FileNotFoundError(2, "No such file or directory")

        monkeypatch.setattr(stories_router_module, "_save_upload", fake_save_upload)

        response = client.put(
            f"/api/stories/{story_id}",
            files={"audio": ("audio.mp3", BytesIO(b"new audio"), "audio/mpeg")},
            data={"title": "Test", "emoji": "📚", "led_color": "#FF5733"},
        )

        assert response.status_code == 404
        assert response.json()["detail"] == f"Story '{story_id}' not found"


class TestHappyPathStillWorks:
    """The staged-upload flow must not break normal updates."""

    def test_put_valid_new_audio_replaces_file(
        self, client: TestClient, temp_story_manager
    ):
        """Valid PUT with new audio (other ext) -> 200, old file retired."""
        story_manager, stories_dir = temp_story_manager
        story = _create_story(client)
        story_id = story["id"]
        story_dir = stories_dir / story_id

        response = client.put(
            f"/api/stories/{story_id}",
            files={"audio": ("audio.wav", BytesIO(b"new wav audio"), "audio/wav")},
            data={"title": "Test", "emoji": "📚", "led_color": "#FF5733"},
        )

        assert response.status_code == 200
        assert response.json()["audio_file"] == "audio.wav"
        assert (story_dir / "audio.wav").read_bytes() == b"new wav audio"
        assert not (story_dir / "audio.mp3").exists()
        _assert_no_temp_files(story_dir)
