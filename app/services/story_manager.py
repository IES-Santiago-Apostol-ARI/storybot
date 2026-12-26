"""Story manager service for CRUD operations and NFC mapping."""

import json
import re
import shutil
import sys
import threading
import uuid
import wave
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from app.models.story import Story
from app.services.atomic_io import write_json_atomic

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


class StoryIndexError(RuntimeError):
    """Raised when the story index is damaged and cannot be read.

    Deliberately NOT a ValueError: cards.py converts ValueError into a 409,
    while a damaged library is a server-side condition (503) that must not
    look like a client conflict.
    """


_STORY_INDEX_ERROR_MESSAGE = (
    "La biblioteca de cuentos está dañada y no se puede leer. "
    "No se ha cambiado nada. Avisa a quien mantiene el robot."
)


class CardConflictError(ValueError):
    """Raised when an NFC card is a parameter or go card.

    The message is shown to the teaching staff in Spanish and tells them
    what to do: delete that card in the panel first.
    """


_CARD_CONFLICT_MESSAGE = (
    "Esa tarjeta ya está registrada como tarjeta de parámetro o de inicio. "
    "Bórrala primero en el panel de tarjetas y vuelve a intentarlo."
)


def _is_valid_generated_id(story_id: str) -> bool:
    """Defense-in-depth: a generated id must be a single folder name.

    The router layer enforces canonical UUID format for HTTP requests.
    This service-level guard prevents misuse from any call site: it rejects
    the empty string, ``.``, ``..``, anything with a path separator or a
    NUL byte, so no id can ever address more than one generated-story
    folder. UUID format is NOT required: old ids and tests use other names.
    """
    if not story_id or "\x00" in story_id:
        return False
    return Path(story_id).name == story_id


class StoryManager:
    """Manager for story CRUD operations with JSON index persistence."""

    CONTENT_DIR = Path("content/stories")
    INDEX_FILE = CONTENT_DIR / "stories.json"
    GENERATED_DIR = Path("content/generated")

    def __init__(self) -> None:
        """Initialize StoryManager."""
        self._lock = threading.RLock()
        # Stories already warned about as incomplete: one warning per story
        # and instance, not one per read.
        self._warned_incomplete: set[str] = set()

    def _build_story(self, story_id: str, story_data: dict) -> Story | None:
        """Build a Story from index data; None if pydantic rejects it.

        An incomplete story (missing required field, wrong type) must not
        break reads: it is skipped and warned about once per story and
        instance. Only field NAMES are logged, never values. The index is
        never modified: the story stays in the file.
        """
        try:
            return Story(**story_data)
        except (ValidationError, TypeError) as exc:
            if story_id not in self._warned_incomplete:
                self._warned_incomplete.add(story_id)
                if isinstance(exc, ValidationError):
                    fields = sorted(
                        {str(err["loc"][0]) for err in exc.errors() if err.get("loc")}
                    )
                else:
                    fields = []
                print(
                    json.dumps(
                        {
                            "event": "story_incomplete",
                            "story_id": story_id,
                            "fields": fields,
                        }
                    ),
                    file=sys.stderr,
                )
            return None

    def _backup_file(self) -> Path:
        """Path of the index backup copy.

        Computed on every use: tests repoint INDEX_FILE at a tmp tree.
        """
        return self.INDEX_FILE.with_name(self.INDEX_FILE.name + ".bak")

    @staticmethod
    def _validate_index_data(data: object) -> dict | None:
        """Validate a decoded index. Returns the dict, or None if damaged.

        Valid: a dict whose ``stories`` is a dict of dicts; ``nfc_to_story``
        and ``cards``, when present, are dicts (of dicts for ``cards``);
        ``version``, when present, is an int. A missing ``nfc_to_story`` is
        filled with ``{}`` — such a library lists fine today and must not
        become "damaged".
        """
        if not isinstance(data, dict):
            return None
        stories = data.get("stories")
        if not isinstance(stories, dict):
            return None
        if not all(isinstance(v, dict) for v in stories.values()):
            return None
        # A null value counts as present, hence as damaged: callers index into it.
        if not isinstance(data.get("nfc_to_story", {}), dict):
            return None
        cards = data.get("cards", {})
        if not isinstance(cards, dict):
            return None
        if not all(isinstance(v, dict) for v in cards.values()):
            return None
        if not isinstance(data.get("version", 1), int):
            return None
        data.setdefault("nfc_to_story", {})
        return data

    def _read_index_file(self, path: Path) -> dict | None:
        """Read and validate a JSON index file.

        Returns None when the file is damaged: unreadable JSON, non-UTF-8
        bytes, or a structure that fails validation. An OSError (permissions,
        disk) is NOT damage and propagates: it may be transient.
        """
        try:
            raw = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return self._validate_index_data(data)

    def _write_backup(self, index: dict) -> None:
        """Write the backup copy of ``index``. Failures are logged, never raised:
        the index itself is already saved, so a failed copy must not break the
        operation that saved it.
        """
        try:
            write_json_atomic(self._backup_file(), index, indent=2)
        except OSError:
            print(
                json.dumps({"event": "story_index_backup_failed"}),
                file=sys.stderr,
            )

    def _quarantine_damaged_index(self) -> str:
        """COPY the damaged index aside as ``stories.json.damaged-<AAAAMMDD-HHMMSS>``.

        Copy, not move: a power cut between the two recovery steps must never
        leave the index without a file. Never overwrites an earlier
        ``damaged-`` file — the robot boots without a clock, so the timestamp
        can repeat: a numeric suffix is added when one exists. Returns the
        new file's name.
        """
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = f"{self.INDEX_FILE.name}.damaged-{stamp}"
        name = base
        n = 0
        while (self.INDEX_FILE.parent / name).exists():
            n += 1
            name = f"{base}-{n}"
        target = self.INDEX_FILE.parent / name
        try:
            shutil.copy2(self.INDEX_FILE, target)
        except OSError:
            # A full disk must not gather one partial copy per read.
            target.unlink(missing_ok=True)
            raise
        return name

    def _load_index(self) -> dict:
        """Load story index from JSON file, recovering from the backup copy.

        Recovery rules (all under ``self._lock``, an RLock — the sweeper
        calls this without holding it):

        - Damaged index + valid backup: the damaged file is COPIED to
          ``stories.json.damaged-<AAAAMMDD-HHMMSS>`` and the good backup is
          written over INDEX_FILE. Logs ``story_index_recovered``.
        - Damaged index + no valid backup: logs ``story_index_damaged`` and
          raises StoryIndexError. The damaged file keeps its bytes in place
          and no other file is created.
        - INDEX_FILE missing + valid backup: restored from it. Backup present
          but damaged: StoryIndexError. Both missing: empty index.

        Returns:
            dict with keys: version, stories, nfc_to_story, cards

        Raises:
            StoryIndexError: damaged index that cannot be recovered, or the
                index could not be read at all (permissions, disk — may be
                transient). Nothing is changed in either case.
        """
        with self._lock:
            backup = self._backup_file()
            index: dict | None = None

            if self.INDEX_FILE.exists():
                try:
                    index = self._read_index_file(self.INDEX_FILE)
                except OSError:
                    # Not damage: a read failure may be transient. Raise
                    # without touching anything.
                    raise StoryIndexError(_STORY_INDEX_ERROR_MESSAGE)
                if index is None:
                    if backup.exists():
                        try:
                            backup_index = self._read_index_file(backup)
                        except OSError:
                            raise StoryIndexError(_STORY_INDEX_ERROR_MESSAGE)
                    else:
                        backup_index = None
                    if backup_index is None:
                        print(
                            json.dumps({"event": "story_index_damaged"}),
                            file=sys.stderr,
                        )
                        raise StoryIndexError(_STORY_INDEX_ERROR_MESSAGE)
                    # Set aside first, write after: a power cut between the
                    # two steps must not leave the index without a file.
                    try:
                        quarantined = self._quarantine_damaged_index()
                        try:
                            write_json_atomic(self.INDEX_FILE, backup_index, indent=2)
                        except OSError:
                            # INDEX_FILE still holds the damaged bytes.
                            (self.INDEX_FILE.parent / quarantined).unlink()
                            raise
                    except OSError:
                        raise StoryIndexError(_STORY_INDEX_ERROR_MESSAGE)
                    print(
                        json.dumps(
                            {
                                "event": "story_index_recovered",
                                "quarantined": quarantined,
                            }
                        ),
                        file=sys.stderr,
                    )
                    index = backup_index
            elif backup.exists():
                try:
                    index = self._read_index_file(backup)
                except OSError:
                    raise StoryIndexError(_STORY_INDEX_ERROR_MESSAGE)
                if index is None:
                    print(
                        json.dumps({"event": "story_index_damaged"}),
                        file=sys.stderr,
                    )
                    raise StoryIndexError(_STORY_INDEX_ERROR_MESSAGE)
                try:
                    write_json_atomic(self.INDEX_FILE, index, indent=2)
                except OSError:
                    raise StoryIndexError(_STORY_INDEX_ERROR_MESSAGE)

            if index is None:
                return {"version": 2, "stories": {}, "nfc_to_story": {}, "cards": {}}

            if index.get("version", 1) < 2:
                self._migrate_v1_to_v2(index)
            elif not backup.exists():
                # Existing library without a backup yet: create it now.
                self._write_backup(index)
            return index

    def _migrate_v1_to_v2(self, index: dict) -> None:
        """Migrate v1 index to v2 by building cards dict from nfc_to_story."""
        cards = {}
        for uid, story_id in index.get("nfc_to_story", {}).items():
            cards[uid] = {"uid": uid, "type": "story", "story_id": story_id}
        index["cards"] = cards
        index["version"] = 2
        self._save_index(index)

    def _save_index(self, index: dict) -> None:
        """Save story index to JSON file, then the backup copy.

        Both writes are atomic. If the copy fails it is logged
        (``story_index_backup_failed``) but nothing is raised: the index is
        already saved.

        Args:
            index: dict with keys: version, stories, nfc_to_story
        """
        write_json_atomic(self.INDEX_FILE, index, indent=2)
        self._write_backup(index)

    def _claim_card(self, index: dict, nfc_uid: str, story_id: str) -> None:
        """Claim an NFC card for a story. Modifies ``index`` in memory.

        The caller must hold the lock; this method does not save.

        Args:
            index: Story index dict (stories, nfc_to_story, cards)
            nfc_uid: NFC card UID to claim
            story_id: Story that will own the card

        Raises:
            CardConflictError: If the card is a parameter or go card. In
                that case nothing in ``index`` is modified.
        """
        card = index.get("cards", {}).get(nfc_uid)
        if card is not None and card.get("type") in ("parameter", "go"):
            raise CardConflictError(_CARD_CONFLICT_MESSAGE)

        # Clear the uid from every other story: old data may repeat it.
        for sid, story_data in index["stories"].items():
            if sid != story_id and story_data.get("nfc_uid") == nfc_uid:
                story_data["nfc_uid"] = None

        index["stories"][story_id]["nfc_uid"] = nfc_uid
        index["nfc_to_story"][nfc_uid] = story_id
        index.setdefault("cards", {})[nfc_uid] = {
            "uid": nfc_uid,
            "type": "story",
            "story_id": story_id,
        }

    def _release_card(self, index: dict, nfc_uid: str, story_id: str) -> None:
        """Release an NFC card from a story. Modifies ``index`` in memory.

        The caller must hold the lock; this method does not save. The
        mapping is only removed when it actually points at ``story_id``,
        so a story can never damage a card that is not its own.

        Args:
            index: Story index dict (stories, nfc_to_story, cards)
            nfc_uid: NFC card UID to release
            story_id: Story that owned the card
        """
        if index.get("nfc_to_story", {}).get(nfc_uid) == story_id:
            del index["nfc_to_story"][nfc_uid]
        card = index.get("cards", {}).get(nfc_uid)
        if (
            card is not None
            and card.get("type") == "story"
            and card.get("story_id") == story_id
        ):
            del index["cards"][nfc_uid]

    def create_story(
        self,
        id: str,
        title: str,
        emoji: str,
        led_color: str,
        audio_file: str,
        nfc_uid: str | None = None,
        cover_image: str | None = None,
        transcript: str | None = None,
        parameters: list[dict] | None = None,
    ) -> Story:
        """Create a new story.

        Args:
            id: Story ID (UUID)
            title: Story title
            emoji: Story emoji icon
            led_color: LED color in hex format
            audio_file: Audio file name
            nfc_uid: Optional NFC card UID
            cover_image: Optional cover image file name
            transcript: Optional story text (AI stories)
            parameters: Optional AI story ideas (category/value cards)

        Returns:
            Created Story object
        """
        with self._lock:
            index = self._load_index()

            story_data: dict[str, Any] = {
                "id": id,
                "title": title,
                "emoji": emoji,
                "led_color": led_color,
                "audio_file": audio_file,
                "cover_image": cover_image,
                "nfc_uid": nfc_uid,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            # Only AI stories carry these: a hand-made story is saved exactly
            # as before, without the keys.
            if transcript is not None:
                story_data["transcript"] = transcript
            if parameters is not None:
                story_data["parameters"] = parameters

            index["stories"][id] = story_data

            # Also map NFC UID if provided. A conflict (parameter/go card)
            # raises before anything is saved, so no story is created.
            if nfc_uid:
                self._claim_card(index, nfc_uid, id)

            self._save_index(index)

            return Story(**story_data)

    def list_stories(self) -> list[Story]:
        """List all stories.

        Returns:
            List of Story objects
        """
        with self._lock:
            index = self._load_index()
            stories = []
            for story_id, story_data in index["stories"].items():
                story = self._build_story(story_id, story_data)
                if story is not None:
                    stories.append(story)
            return stories

    def get_story(self, story_id: str) -> Story | None:
        """Get a single story by ID.

        Args:
            story_id: Story ID

        Returns:
            Story object or None if not found
        """
        with self._lock:
            index = self._load_index()
            story_data = index["stories"].get(story_id)
            if story_data:
                return self._build_story(story_id, story_data)
            return None

    def delete_story(self, story_id: str) -> bool:
        """Delete a story by ID.

        Args:
            story_id: Story ID

        Returns:
            True if deleted, False if not found
        """
        with self._lock:
            index = self._load_index()

            if story_id not in index["stories"]:
                return False

            # Remove NFC mapping if exists, but only if it is really ours.
            story_data = index["stories"][story_id]
            if story_data.get("nfc_uid"):
                self._release_card(index, story_data["nfc_uid"], story_id)

            # Remove story
            del index["stories"][story_id]
            self._save_index(index)

            return True

    def assign_nfc(self, story_id: str, nfc_uid: str) -> Story | None:
        """Assign an NFC card UID to a story.

        Args:
            story_id: Story ID
            nfc_uid: NFC card UID

        Returns:
            Updated Story if assigned, None if story not found
        """
        with self._lock:
            index = self._load_index()

            if story_id not in index["stories"]:
                return None

            # Release the old card first. If the new one conflicts, nothing
            # is saved and the story keeps its previous card.
            old_nfc_uid = index["stories"][story_id].get("nfc_uid")
            if old_nfc_uid:
                self._release_card(index, old_nfc_uid, story_id)

            # Claim the new card (raises CardConflictError for parameter/go).
            self._claim_card(index, nfc_uid, story_id)

            self._save_index(index)
            return Story(**index["stories"][story_id])

    def get_story_by_nfc(self, nfc_uid: str) -> Story | None:
        """Get a story by NFC card UID.

        Args:
            nfc_uid: NFC card UID

        Returns:
            Story object or None if not found
        """
        with self._lock:
            index = self._load_index()
            story_id = index["nfc_to_story"].get(nfc_uid)
            if story_id and story_id in index["stories"]:
                return self._build_story(story_id, index["stories"][story_id])
            return None

    def update_story(
        self,
        story_id: str,
        title: str | None = None,
        emoji: str | None = None,
        led_color: str | None = None,
        audio_file: str | None = None,
        cover_image: str | None = None,
        remove_cover: bool = False,
        transcript: str | None = None,
    ) -> Story | None:
        """Update a story's metadata and/or files.

        Args:
            story_id: Story ID to update
            title: New title (optional)
            emoji: New emoji (optional)
            led_color: New LED color (optional)
            audio_file: New audio filename (optional)
            cover_image: New cover filename (optional)
            remove_cover: If True, clear cover_image field
            transcript: New speech-to-text transcript (optional)

        Returns:
            Updated Story or None if story_id not found
        """
        with self._lock:
            index = self._load_index()

            # Check story exists
            if story_id not in index["stories"]:
                return None

            story_data = index["stories"][story_id]

            # Update only provided fields (if not None)
            if title is not None:
                story_data["title"] = title
            if emoji is not None:
                story_data["emoji"] = emoji
            if led_color is not None:
                story_data["led_color"] = led_color
            if audio_file is not None:
                story_data["audio_file"] = audio_file
            if cover_image is not None:
                story_data["cover_image"] = cover_image
            if transcript is not None:
                story_data["transcript"] = transcript

            # Handle remove_cover flag
            if remove_cover:
                story_data["cover_image"] = None

            # Preserve nfc_uid and created_at (do not modify)
            # nfc_uid is already in story_data, created_at is already there

            self._save_index(index)
            return Story(**story_data)

    def get_card(self, uid: str) -> dict | None:
        """Get a card by NFC UID.

        Args:
            uid: NFC card UID

        Returns:
            Card dict or None if not found
        """
        with self._lock:
            index = self._load_index()
            return index.get("cards", {}).get(uid)

    def list_cards(self, type: str | None = None) -> list[dict]:
        """List registered cards, optionally filtered by type.

        Args:
            type: Card type to filter by (e.g. "parameter", "go", "story"),
                or None for all cards.

        Returns:
            List of card dicts.
        """
        with self._lock:
            index = self._load_index()
            cards = list(index.get("cards", {}).values())
        if type:
            cards = [c for c in cards if c.get("type") == type]
        return cards

    def create_card(self, card_data: dict) -> dict:
        """Register a new card (parameter or go type).

        Args:
            card_data: Card data with uid, type, and type-specific fields

        Returns:
            Created card dict

        Raises:
            ValueError: If uid is already registered
        """
        uid = card_data["uid"]
        with self._lock:
            index = self._load_index()

            if uid in index.get("nfc_to_story", {}):
                raise ValueError(f"UID {uid} already registered as story card")
            if uid in index.get("cards", {}):
                raise ValueError(f"UID {uid} already registered")

            index.setdefault("cards", {})[uid] = card_data
            self._save_index(index)
            return card_data

    def delete_card(self, uid: str) -> bool:
        """Delete a card by UID.

        Story-type cards can only be deleted when orphaned: no story_id,
        the story no longer exists, or the story does not claim this uid.
        Deleting an orphaned card also removes any stale nfc_to_story entry.

        Args:
            uid: NFC card UID

        Returns:
            True if deleted, False if not found

        Raises:
            ValueError: If card is a story-type card owned by a live story
                (use delete_story instead)
        """
        with self._lock:
            index = self._load_index()

            card = index.get("cards", {}).get(uid)
            if card is None:
                return False
            if card.get("type") == "story":
                story_id = card.get("story_id")
                story = index["stories"].get(story_id) if story_id else None
                if story is not None and story.get("nfc_uid") == uid:
                    raise ValueError(
                        "Cannot delete story-type card via delete_card. "
                        "Use delete_story."
                    )
                # Orphaned story card: drop any stale mapping too.
                index.get("nfc_to_story", {}).pop(uid, None)

            del index["cards"][uid]
            self._save_index(index)
            return True

    def attach_cover(self, story_id: str, preview_path: str, print_path: str) -> None:
        """Add cover metadata to a generated story's story.json.

        Args:
            story_id: Story directory name under content/generated/.
            preview_path: Absolute path to cover-preview.png.
            print_path: Absolute path to cover-print.png.
        """
        generated_dir = self.GENERATED_DIR
        story_file = generated_dir / story_id / "story.json"

        if not story_file.exists():
            print(
                json.dumps(
                    {
                        "event": "cover_attach_orphan",
                        "story_id": story_id,
                    }
                ),
                file=sys.stderr,
            )
            return

        story_data = json.loads(story_file.read_text())
        story_data["cover"] = {
            "preview": "cover-preview.png",
            "print": "cover-print.png",
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

        write_json_atomic(story_file, story_data, indent=2, ensure_ascii=False)

    def list_generated(self) -> list[dict]:
        """Return lightweight summaries for each generated story dir.

        Each summary has keys: id, text_preview (≤120 chars), parameters,
        created_at, cover (or None).  Directories without story.json are skipped.
        """
        out: list[dict] = []
        if not self.GENERATED_DIR.exists():
            return out
        for d in sorted(self.GENERATED_DIR.iterdir()):
            if not d.is_dir():
                continue
            sj = d / "story.json"
            if not sj.exists():
                continue
            try:
                data = json.loads(sj.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            out.append(
                {
                    # Always the folder name: a story.json "id" can disagree
                    # with the folder (or be empty), and prune/delete must
                    # only ever address the folder itself.
                    "id": d.name,
                    "text_preview": (data.get("text", "") or "")[:120],
                    "parameters": data.get("parameters", []),
                    "created_at": data.get("created_at"),
                    "cover": data.get("cover"),
                }
            )
        return out

    def prune_generated(self, max_count: int) -> None:
        """Delete the oldest generated stories until at most max_count remain.

        Uses :meth:`list_generated` to discover directories, sorts by
        ``created_at`` (oldest first), and calls :meth:`delete_generated` on
        each until the count is ``<= max_count``.  A no-op when the current
        count is already at or below the limit.
        """
        stories = self.list_generated()
        remaining = len(stories)
        # Sort by created_at ascending (oldest first); entries without a
        # created_at timestamp sort to the front so they are deleted first.
        for story in sorted(stories, key=lambda s: s.get("created_at") or ""):
            if remaining <= max_count:
                break
            if self.delete_generated(story["id"]):
                remaining -= 1

    def delete_generated(self, story_id: str) -> bool:
        """Recursively remove content/generated/<story_id>/.

        Returns True if removed, False if not found or id is unsafe.
        """
        if not _is_valid_generated_id(story_id):
            print(
                json.dumps({"event": "discard_invalid_id", "story_id": story_id}),
                file=sys.stderr,
            )
            return False
        target = self.GENERATED_DIR / story_id
        # Defense-in-depth: the resolved path must be a DIRECT child of the
        # resolved GENERATED_DIR — never the folder itself, never deeper.
        try:
            resolved = target.resolve()
            gdir_resolved = self.GENERATED_DIR.resolve()
            if resolved.parent != gdir_resolved:
                return False
        except (OSError, ValueError):
            return False
        if not target.exists():
            return False
        shutil.rmtree(target)
        print(
            json.dumps({"event": "discard_complete", "story_id": story_id}),
            file=sys.stderr,
        )
        return True

    @staticmethod
    def _read_generated_meta(src_dir: Path) -> tuple[str | None, list[dict] | None]:
        """Read text and ideas from a generated story's story.json.

        Returns ``(transcript, parameters)``, either of which may be None.
        An unreadable story.json, one that is not a dict, or malformed
        fields never block the promotion: they yield (None, None). Only
        parameters that are dicts with a non-empty text ``value`` are kept —
        an invalid entry in the index would make ``Story(...)`` fail and take
        the whole story list down with it.
        """
        try:
            data = json.loads((src_dir / "story.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None, None
        if not isinstance(data, dict):
            return None, None
        text = data.get("text")
        transcript = text.strip() if isinstance(text, str) and text.strip() else None
        raw_params = data.get("parameters")
        parameters: list[dict] | None = None
        if isinstance(raw_params, list):
            valid = [
                p
                for p in raw_params
                if isinstance(p, dict)
                and isinstance(p.get("value"), str)
                and p["value"].strip()
            ]
            parameters = valid or None
        return transcript, parameters

    def promote_generated(
        self,
        generated_id: str,
        title: str,
        emoji: str,
        led_color: str,
    ) -> Story:
        """Promote a generated story into the curated library.

        Concatenates segment WAVs into a single mono 22050Hz 16-bit file,
        copies the cover (if present), registers via create_story, and
        deletes the generated directory on success.
        """
        with self._lock:
            if not _is_valid_generated_id(generated_id):
                raise ValueError(f"invalid generated id: {generated_id!r}")

            # Load the index BEFORE creating anything: a damaged index must
            # not leave an orphan curated folder behind, nor let the later
            # create_story/delete_generated wipe the generated story.
            self._load_index()

            src_dir = self.GENERATED_DIR / generated_id
            if not src_dir.exists() or not (src_dir / "story.json").exists():
                raise FileNotFoundError(f"generated story {generated_id} not found")

            # Read the ideas and the text BEFORE creating anything: a damaged
            # story.json must not leave an orphan curated folder behind.
            transcript, parameters = self._read_generated_meta(src_dir)

            audio_dir = src_dir / "audio"
            segments = sorted(audio_dir.glob("*.wav")) if audio_dir.exists() else []
            if not segments:
                raise FileNotFoundError(f"no audio segments under {audio_dir}")

            # Verify all segments share params.
            params_ref = None
            with wave.open(str(segments[0]), "rb") as wf0:
                params_ref = (
                    wf0.getnchannels(),
                    wf0.getsampwidth(),
                    wf0.getframerate(),
                )
            for seg in segments[1:]:
                with wave.open(str(seg), "rb") as wf:
                    seg_params = (
                        wf.getnchannels(),
                        wf.getsampwidth(),
                        wf.getframerate(),
                    )
                    if seg_params != params_ref:
                        print(
                            json.dumps(
                                {
                                    "event": "promote_segment_format_mismatch",
                                    "story_id": generated_id,
                                    "segment": seg.name,
                                }
                            ),
                            file=sys.stderr,
                        )
                        raise ValueError(
                            f"segment {seg.name} has incompatible WAV params"
                        )

            # Reserve the new curated id so we can write audio before create_story.
            new_id = str(uuid.uuid4())
            curated_dir = self.CONTENT_DIR / new_id
            curated_dir.mkdir(parents=True, exist_ok=True)

            audio_out = curated_dir / "narration.wav"
            with wave.open(str(audio_out), "wb") as out:
                out.setnchannels(params_ref[0])
                out.setsampwidth(params_ref[1])
                out.setframerate(params_ref[2])
                for seg in segments:
                    with wave.open(str(seg), "rb") as wf:
                        out.writeframes(wf.readframes(wf.getnframes()))

            # Copy cover if present.
            cover_src = src_dir / "cover-preview.png"
            cover_image_field: str | None = None
            if cover_src.exists():
                cover_dst = curated_dir / "cover-preview.png"
                shutil.copy2(cover_src, cover_dst)
                cover_image_field = "cover-preview.png"

            print(
                json.dumps(
                    {"event": "promote_started", "src": generated_id, "new_id": new_id}
                ),
                file=sys.stderr,
            )

            # Register in stories.json — create_story accepts explicit id.
            story = self.create_story(
                id=new_id,
                title=title,
                emoji=emoji,
                led_color=led_color,
                audio_file="narration.wav",
                cover_image=cover_image_field,
                transcript=transcript,
                parameters=parameters,
            )

            # Delete-on-promote.
            shutil.rmtree(src_dir)
            print(
                json.dumps(
                    {
                        "event": "promote_complete",
                        "src": generated_id,
                        "new_id": story.id,
                    }
                ),
                file=sys.stderr,
            )
            return story
