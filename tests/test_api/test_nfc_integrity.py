"""Tests for NFC card integrity: a card belongs to at most one story.

Covers the T03 requirements: reassigning a card must not break the story
that received it last, parameter/go cards cannot be overwritten, story-type
cards cannot be created via POST /api/cards, and orphaned story cards can
be deleted.
"""

import json
from io import BytesIO

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.story_manager import CardConflictError, StoryManager


@pytest.fixture
def temp_story_manager(tmp_path):
    """Create a StoryManager with temporary directory."""
    stories_dir = tmp_path / "content" / "stories"
    stories_dir.mkdir(parents=True)

    index_file = stories_dir / "stories.json"
    index_file.write_text(
        json.dumps({"version": 2, "stories": {}, "nfc_to_story": {}, "cards": {}})
    )

    manager = StoryManager()
    manager.CONTENT_DIR = stories_dir
    manager.INDEX_FILE = index_file

    return manager, stories_dir


@pytest.fixture
def client(temp_story_manager, monkeypatch):
    """Create test client with temporary stories directory."""
    story_manager, stories_dir = temp_story_manager

    monkeypatch.setattr(StoryManager, "CONTENT_DIR", stories_dir)
    monkeypatch.setattr(StoryManager, "INDEX_FILE", stories_dir / "stories.json")

    app.dependency_overrides = {}
    from app.dependencies import get_story_manager

    async def override_get_story_manager():
        return story_manager

    app.dependency_overrides[get_story_manager] = override_get_story_manager

    import app.routers.stories as stories_router_module

    original_path = stories_router_module.Path

    def mock_path(path_str):
        if path_str == "content/stories":
            return stories_dir
        return original_path(path_str)

    stories_router_module.Path = mock_path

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
        app.dependency_overrides = {}
        stories_router_module.Path = original_path
        main_module.Path = original_main_path


def _create_story(client: TestClient, title: str = "Test") -> str:
    """Create a story through the API and return its id."""
    files = {"audio": ("audio.mp3", BytesIO(b"fake audio"), "audio/mpeg")}
    data = {"title": title, "emoji": "📖", "led_color": "#FF0000"}
    resp = client.post("/api/stories", files=files, data=data)
    assert resp.status_code == 201
    return resp.json()["id"]


def _write_index(manager: StoryManager, index: dict) -> None:
    """Overwrite the on-disk index with the given dict."""
    manager.INDEX_FILE.write_text(json.dumps(index))


def _story_entry(story_id: str, nfc_uid: str | None) -> dict:
    """Minimal story dict valid for the Story model."""
    return {
        "id": story_id,
        "title": f"Story {story_id}",
        "emoji": "📖",
        "led_color": "#FF0000",
        "audio_file": "audio.mp3",
        "cover_image": None,
        "nfc_uid": nfc_uid,
        "created_at": "2026-01-01T00:00:00Z",
    }


class TestCardReassignment:
    """A card reassigned from A to B must keep working for B."""

    def test_reassign_then_delete_original_still_opens_new_story(
        self, client: TestClient, temp_story_manager
    ):
        """X: A -> B and delete A: X still opens B."""
        manager, _ = temp_story_manager
        a = _create_story(client, "A")
        b = _create_story(client, "B")
        client.post(f"/api/stories/{a}/nfc", json={"nfc_uid": "X"})
        client.post(f"/api/stories/{b}/nfc", json={"nfc_uid": "X"})

        client.delete(f"/api/stories/{a}")

        resp = client.get("/api/stories/nfc/X")
        assert resp.status_code == 200
        assert resp.json()["id"] == b

        card = manager.get_card("X")
        assert card is not None
        assert card["story_id"] == b

    def test_reassign_then_assign_another_card_to_original(
        self, client: TestClient, temp_story_manager
    ):
        """X: A -> B and assign Y to A: X still opens B, Y opens A."""
        manager, _ = temp_story_manager
        a = _create_story(client, "A")
        b = _create_story(client, "B")
        client.post(f"/api/stories/{a}/nfc", json={"nfc_uid": "X"})
        client.post(f"/api/stories/{b}/nfc", json={"nfc_uid": "X"})
        client.post(f"/api/stories/{a}/nfc", json={"nfc_uid": "Y"})

        resp = client.get("/api/stories/nfc/X")
        assert resp.status_code == 200
        assert resp.json()["id"] == b

        resp = client.get("/api/stories/nfc/Y")
        assert resp.status_code == 200
        assert resp.json()["id"] == a

        assert manager.get_card("X")["story_id"] == b
        assert manager.get_card("Y")["story_id"] == a

    def test_original_story_loses_card_after_reassignment(self, client: TestClient):
        """After A -> B, GET /api/stories/A returns a null nfc_uid."""
        a = _create_story(client, "A")
        b = _create_story(client, "B")
        client.post(f"/api/stories/{a}/nfc", json={"nfc_uid": "X"})
        client.post(f"/api/stories/{b}/nfc", json={"nfc_uid": "X"})

        resp = client.get(f"/api/stories/{a}")
        assert resp.status_code == 200
        assert resp.json()["nfc_uid"] is None

    def test_stale_incoherent_index_delete_a_keeps_b(
        self, client: TestClient, temp_story_manager
    ):
        """Old incoherent index (A and B both claim X, X points to B):
        deleting A must not break B."""
        manager, stories_dir = temp_story_manager
        _write_index(
            manager,
            {
                "version": 2,
                "stories": {
                    "A": _story_entry("A", "X"),
                    "B": _story_entry("B", "X"),
                },
                "nfc_to_story": {"X": "B"},
                "cards": {"X": {"uid": "X", "type": "story", "story_id": "B"}},
            },
        )

        manager.delete_story("A")

        story = manager.get_story_by_nfc("X")
        assert story is not None
        assert story.id == "B"

    def test_reassign_same_card_to_same_story_still_works(
        self, client: TestClient, temp_story_manager
    ):
        """Reassigning the same card to the same story keeps working."""
        manager, _ = temp_story_manager
        a = _create_story(client, "A")
        client.post(f"/api/stories/{a}/nfc", json={"nfc_uid": "X"})

        resp = client.post(f"/api/stories/{a}/nfc", json={"nfc_uid": "X"})
        assert resp.status_code == 200
        assert resp.json()["nfc_uid"] == "X"

        card = manager.get_card("X")
        assert card is not None
        assert card["story_id"] == a
        assert manager.get_story_by_nfc("X").id == a


class TestParameterGoCardConflict:
    """Assigning a story onto a parameter or go card must fail with 409."""

    def test_assign_over_parameter_card_returns_409(
        self, client: TestClient, temp_story_manager
    ):
        """Assigning onto a parameter card: 409, card untouched, story keeps
        its previous card."""
        manager, _ = temp_story_manager
        client.post(
            "/api/cards",
            json={
                "uid": "P",
                "type": "parameter",
                "category": "character",
                "value": "dragon",
                "emoji": "🐉",
                "label": "Dragón",
            },
        )
        card_before = manager.get_card("P")

        a = _create_story(client, "A")
        client.post(f"/api/stories/{a}/nfc", json={"nfc_uid": "X"})

        resp = client.post(f"/api/stories/{a}/nfc", json={"nfc_uid": "P"})
        assert resp.status_code == 409
        assert isinstance(resp.json()["detail"], str)

        assert manager.get_card("P") == card_before
        assert manager.get_story(a).nfc_uid == "X"

    def test_assign_over_go_card_returns_409(
        self, client: TestClient, temp_story_manager
    ):
        """Assigning onto a go card: 409, card untouched, story keeps its
        previous card."""
        manager, _ = temp_story_manager
        client.post("/api/cards", json={"uid": "G", "type": "go"})
        card_before = manager.get_card("G")

        a = _create_story(client, "A")
        client.post(f"/api/stories/{a}/nfc", json={"nfc_uid": "X"})

        resp = client.post(f"/api/stories/{a}/nfc", json={"nfc_uid": "G"})
        assert resp.status_code == 409
        assert isinstance(resp.json()["detail"], str)

        assert manager.get_card("G") == card_before
        assert manager.get_story(a).nfc_uid == "X"

    def test_create_story_claims_card_from_other_story(self, temp_story_manager):
        """create_story with another story's nfc_uid claims it; the previous
        story ends up without a card."""
        manager, _ = temp_story_manager
        manager.create_story(
            id="s1",
            title="S1",
            emoji="📖",
            led_color="#FF0000",
            audio_file="audio.mp3",
        )
        manager.assign_nfc("s1", "X")

        manager.create_story(
            id="s2",
            title="S2",
            emoji="📖",
            led_color="#FF0000",
            audio_file="audio.mp3",
            nfc_uid="X",
        )

        assert manager.get_story("s2").nfc_uid == "X"
        assert manager.get_story("s1").nfc_uid is None
        assert manager.get_card("X")["story_id"] == "s2"

    def test_create_story_with_parameter_card_raises_and_creates_nothing(
        self, temp_story_manager
    ):
        """create_story with a parameter card's uid raises CardConflictError
        and the story is not created."""
        manager, _ = temp_story_manager
        manager.create_card(
            {
                "uid": "P",
                "type": "parameter",
                "category": "character",
                "value": "dragon",
                "emoji": "🐉",
                "label": "Dragón",
            }
        )

        with pytest.raises(CardConflictError):
            manager.create_story(
                id="s3",
                title="S3",
                emoji="📖",
                led_color="#FF0000",
                audio_file="audio.mp3",
                nfc_uid="P",
            )

        assert manager.get_story("s3") is None
        assert manager.get_card("P")["type"] == "parameter"


class TestPostCardsStoryType:
    """POST /api/cards must reject type=story."""

    def test_post_story_type_card_returns_422(
        self, client: TestClient, temp_story_manager
    ):
        """POST /api/cards with type=story: 422, string detail, nothing saved."""
        manager, _ = temp_story_manager

        resp = client.post("/api/cards", json={"uid": "S", "type": "story"})
        assert resp.status_code == 422
        assert isinstance(resp.json()["detail"], str)

        assert manager.get_card("S") is None
        assert manager.list_cards() == []


class TestDeleteOrphanStoryCard:
    """Orphaned story-type cards can be deleted via the cards endpoint."""

    def test_delete_card_without_story_id(self, client: TestClient, temp_story_manager):
        """Story card without story_id: 204, gone from nfc_to_story, and the
        uid can then be registered as a parameter card."""
        manager, stories_dir = temp_story_manager
        _write_index(
            manager,
            {
                "version": 2,
                "stories": {},
                "nfc_to_story": {},
                "cards": {"X": {"uid": "X", "type": "story"}},
            },
        )

        resp = client.delete("/api/cards/X")
        assert resp.status_code == 204
        assert manager.get_card("X") is None

        resp = client.post(
            "/api/cards",
            json={
                "uid": "X",
                "type": "parameter",
                "category": "character",
                "value": "dragon",
                "emoji": "🐉",
                "label": "Dragón",
            },
        )
        assert resp.status_code == 201

    def test_delete_card_with_missing_story(
        self, client: TestClient, temp_story_manager
    ):
        """Story card whose story no longer exists: 204 and the stale
        nfc_to_story entry is removed too."""
        manager, _ = temp_story_manager
        _write_index(
            manager,
            {
                "version": 2,
                "stories": {},
                "nfc_to_story": {"X": "ghost"},
                "cards": {"X": {"uid": "X", "type": "story", "story_id": "ghost"}},
            },
        )

        resp = client.delete("/api/cards/X")
        assert resp.status_code == 204
        assert manager.get_card("X") is None
        assert "X" not in manager._load_index()["nfc_to_story"]

    def test_delete_card_not_claimed_by_its_story(
        self, client: TestClient, temp_story_manager
    ):
        """Story card whose story exists but does not claim this uid: 204."""
        manager, _ = temp_story_manager
        _write_index(
            manager,
            {
                "version": 2,
                "stories": {"A": _story_entry("A", None)},
                "nfc_to_story": {"X": "A"},
                "cards": {"X": {"uid": "X", "type": "story", "story_id": "A"}},
            },
        )

        resp = client.delete("/api/cards/X")
        assert resp.status_code == 204
        assert manager.get_card("X") is None
        assert "X" not in manager._load_index()["nfc_to_story"]

    def test_delete_real_story_card_returns_400(
        self, client: TestClient, temp_story_manager
    ):
        """Deleting the card of a live story through the API: 400 and the
        story keeps working."""
        manager, _ = temp_story_manager
        a = _create_story(client, "A")
        client.post(f"/api/stories/{a}/nfc", json={"nfc_uid": "X"})

        resp = client.delete("/api/cards/X")
        assert resp.status_code == 400

        assert manager.get_card("X") is not None
        assert manager.get_story_by_nfc("X").id == a

    def test_delete_story_removes_its_own_card(
        self, client: TestClient, temp_story_manager
    ):
        """Deleting a story with its own card: the card disappears."""
        manager, _ = temp_story_manager
        a = _create_story(client, "A")
        client.post(f"/api/stories/{a}/nfc", json={"nfc_uid": "X"})

        resp = client.delete(f"/api/stories/{a}")
        assert resp.status_code == 204

        assert manager.get_card("X") is None
        assert manager.get_story_by_nfc("X") is None
