"""Story CRUD API endpoints."""

import asyncio
import json
import os
import re
import shutil
import sys
import uuid
from pathlib import Path

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
    status,
)
from fastapi.requests import Request

from app.config import get_settings
from app.dependencies import get_story_manager
from app.models.story import NFCAssignRequest, Story, StoryList
from app.services import transcriber
from app.services.story_manager import CardConflictError, StoryManager

router = APIRouter()

# Valid content types
VALID_AUDIO_TYPES = {"audio/mpeg", "audio/wav", "audio/x-wav"}
VALID_COVER_TYPES = {"image/png", "image/jpeg", "image/webp"}

# Extension derived from validated content-type (not client-supplied filename).
_EXT_BY_TYPE: dict[str, str] = {
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}

_CHUNK_SIZE = 1024 * 1024  # 1 MiB

# Exactly #RRGGBB (upper or lower case hex digits), nothing else.
_LED_COLOR_RE = re.compile(r"#[0-9a-fA-F]{6}")


def _validate_led_color(led_color: str) -> None:
    """Validate led_color is exactly #RRGGBB; raise 422 otherwise.

    The detail is a plain Spanish string: the admin panel shows it as-is.
    """
    if not re.fullmatch(_LED_COLOR_RE, led_color):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="El color LED debe tener el formato #RRGGBB, por ejemplo #FF5733.",
        )


def _save_upload(upload: UploadFile, dest: Path, max_bytes: int) -> None:
    """Copy upload to dest in chunks; abort with 413 if size exceeded.

    Deletes any partial file on failure so the story directory stays clean.
    """
    written = 0
    with dest.open("wb") as f:
        while True:
            chunk = upload.file.read(_CHUNK_SIZE)
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                f.close()
                dest.unlink(missing_ok=True)
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail=f"Upload exceeds {max_bytes // (1024 * 1024)} MB limit",
                )
            f.write(chunk)


async def _transcribe_story_audio(
    story_manager: StoryManager, story_id: str, audio_path: Path
) -> None:
    """Background task: transcribe uploaded audio and store the transcript.

    Any failure is logged and swallowed — the upload must never break.
    """
    try:
        text = await transcriber.transcribe(audio_path)
    except Exception as exc:  # noqa: BLE001 — background task must not raise
        print(
            json.dumps({"event": "transcribe_task_failed", "error": str(exc)}),
            file=sys.stderr,
        )
        return
    if text:
        await asyncio.to_thread(
            story_manager.update_story, story_id=story_id, transcript=text
        )


# NFC lookup endpoint MUST be defined before /{story_id} to avoid path conflicts
@router.get("/api/stories/nfc/{nfc_uid}", response_model=Story)
def get_story_by_nfc(
    nfc_uid: str,
    story_manager: StoryManager = Depends(get_story_manager),
) -> Story:
    """Get a story by NFC card UID.

    Args:
        nfc_uid: NFC card UID
        story_manager: StoryManager instance

    Returns:
        Story object

    Raises:
        HTTPException: If no story mapped to this NFC card
    """
    story = story_manager.get_story_by_nfc(nfc_uid)
    if not story:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No story mapped to this NFC card",
        )
    return story


@router.post("/api/stories/{story_id}/nfc", response_model=Story)
def assign_nfc_to_story(
    story_id: str,
    request: NFCAssignRequest,
    story_manager: StoryManager = Depends(get_story_manager),
) -> Story:
    """Assign an NFC card UID to a story.

    Args:
        story_id: Story ID
        request: NFC assignment request with nfc_uid
        story_manager: StoryManager instance

    Returns:
        Updated Story object

    Raises:
        HTTPException: If story not found or the card is a parameter/go card
    """
    try:
        story = story_manager.assign_nfc(story_id, request.nfc_uid)
    except CardConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e
    if not story:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Story '{story_id}' not found",
        )
    return story


@router.post("/api/stories", response_model=Story, status_code=status.HTTP_201_CREATED)
def create_story(
    request: Request,
    background_tasks: BackgroundTasks,
    title: str = Form(...),
    emoji: str = Form(...),
    led_color: str = Form(...),
    audio: UploadFile = File(...),
    cover: UploadFile | None = File(None),
    story_manager: StoryManager = Depends(get_story_manager),
) -> Story:
    """Create a new story with audio file and optional cover image.

    Args:
        request: FastAPI request
        title: Story title
        emoji: Story emoji icon
        led_color: LED color in hex format
        audio: Audio file upload
        cover: Optional cover image upload
        story_manager: StoryManager instance

    Returns:
        Created Story object

    Raises:
        HTTPException: If audio file is invalid or missing
    """
    settings = get_settings()

    # Validate the LED color before creating anything on disk.
    _validate_led_color(led_color)

    # Validate audio content type
    if audio.content_type not in VALID_AUDIO_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid audio type. Must be one of: {VALID_AUDIO_TYPES}",
        )

    # Validate audio filename is present
    if not audio.filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Audio file name is required",
        )

    # Validate cover content type before creating anything on disk, so a
    # rejected cover cannot leave an orphaned story directory behind.
    if cover and cover.content_type not in VALID_COVER_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid cover type. Must be one of: {VALID_COVER_TYPES}",
        )

    # Generate UUID for story
    story_id = str(uuid.uuid4())

    # Create story directory
    story_dir = Path("content/stories") / story_id
    story_dir.mkdir(parents=True, exist_ok=True)

    try:
        # Save audio file (extension from content-type, not filename)
        audio_ext = _EXT_BY_TYPE[audio.content_type]
        audio_path = story_dir / f"audio{audio_ext}"
        _save_upload(audio, audio_path, settings.max_audio_upload_mb * 1024 * 1024)

        # Save cover image if provided
        cover_filename = None
        if cover:
            # content_type was validated against VALID_COVER_TYPES above.
            cover_ext = _EXT_BY_TYPE[cover.content_type or ""]
            cover_path = story_dir / f"cover{cover_ext}"
            _save_upload(cover, cover_path, settings.max_cover_upload_mb * 1024 * 1024)
            cover_filename = f"cover{cover_ext}"

        # Create story in manager
        story = story_manager.create_story(
            id=story_id,
            title=title,
            emoji=emoji,
            led_color=led_color,
            audio_file=f"audio{audio_ext}",
            cover_image=cover_filename,
        )
    except Exception:
        # Any failure (413, disk error, StoryIndexError on a damaged index,
        # ...): drop the half-populated directory and re-raise unchanged.
        shutil.rmtree(story_dir, ignore_errors=True)
        raise

    background_tasks.add_task(
        _transcribe_story_audio, story_manager, story_id, audio_path
    )

    return story


@router.put("/api/stories/{story_id}", response_model=Story)
def update_story(
    story_id: str,
    background_tasks: BackgroundTasks,
    title: str = Form(...),
    emoji: str = Form(...),
    led_color: str = Form(...),
    audio: UploadFile | None = File(None),
    cover: UploadFile | None = File(None),
    remove_cover: bool = Form(False),
    story_manager: StoryManager = Depends(get_story_manager),
) -> Story:
    """Update a story's metadata and/or files.

    Args:
        story_id: Story ID to update
        title: Story title
        emoji: Story emoji icon
        led_color: LED color in hex format
        audio: Optional new audio file upload
        cover: Optional new cover image upload
        remove_cover: If True, remove the cover image
        story_manager: StoryManager instance

    Returns:
        Updated Story object

    Raises:
        HTTPException: If story not found or audio file is invalid
    """
    settings = get_settings()

    # Verify story exists first
    existing_story = story_manager.get_story(story_id)
    if not existing_story:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Story '{story_id}' not found",
        )

    # Validate the LED color before touching disk (the 404 above wins).
    _validate_led_color(led_color)

    story_dir = Path("content/stories") / story_id

    # Validate every content-type BEFORE writing or deleting anything: a
    # rejection partway through used to delete the old audio and then abort
    # without updating the index, leaving the story pointing at a file that
    # no longer existed.
    audio_file = existing_story.audio_file
    if audio and audio.content_type not in VALID_AUDIO_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid audio type. Must be one of: {VALID_AUDIO_TYPES}",
        )

    cover_image = existing_story.cover_image
    if cover and cover.content_type not in VALID_COVER_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid cover type. Must be one of: {VALID_COVER_TYPES}",
        )

    new_audio_path: Path | None = None
    new_cover_path: Path | None = None

    if audio or cover:
        # The story may have been deleted while the edit was in flight: a
        # missing folder means 404, not a crash or an orphan directory.
        if not story_dir.exists():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Story '{story_id}' not found",
            )

        # Stage every upload in a uniquely-named temp file inside the story
        # folder; publish with os.replace only once ALL uploads are valid, so
        # a rejection can never truncate or replace what already existed.
        staged: list[tuple[Path, Path]] = []
        try:
            if audio:
                # content_type was validated against VALID_AUDIO_TYPES above.
                audio_ext = _EXT_BY_TYPE[audio.content_type or ""]
                tmp_path = story_dir / f".tmp-{uuid.uuid4().hex}{audio_ext}"
                # Register the temp BEFORE writing so a mid-write failure
                # (e.g. disk full) still gets cleaned up.
                staged.append((tmp_path, story_dir / f"audio{audio_ext}"))
                _save_upload(
                    audio, tmp_path, settings.max_audio_upload_mb * 1024 * 1024
                )
                audio_file = f"audio{audio_ext}"

            if cover:
                # content_type was validated against VALID_COVER_TYPES above.
                cover_ext = _EXT_BY_TYPE[cover.content_type or ""]
                tmp_path = story_dir / f".tmp-{uuid.uuid4().hex}{cover_ext}"
                staged.append((tmp_path, story_dir / f"cover{cover_ext}"))
                _save_upload(
                    cover, tmp_path, settings.max_cover_upload_mb * 1024 * 1024
                )
                # Keep the computed name in a str variable so the path
                # below never sees cover_image's None.
                cover_filename = f"cover{cover_ext}"
                cover_image = cover_filename

            # All uploads are valid — publish them atomically. Inside the same
            # try so a failed replace also cleans up the staged temp files.
            for tmp_path, final_path in staged:
                os.replace(tmp_path, final_path)
        except BaseException as exc:
            # Any failure (413, disk error, ...): remove the temp files and
            # nothing else — the previous state stays untouched. Published
            # files keep their final names, so they are never touched here.
            for tmp_path, _ in staged:
                tmp_path.unlink(missing_ok=True)
            # If the story folder vanished mid-edit, report 404, not 500.
            if isinstance(exc, FileNotFoundError) and not story_dir.exists():
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Story '{story_id}' not found",
                ) from exc
            raise

        if audio:
            new_audio_path = story_dir / audio_file
        if cover:
            new_cover_path = story_dir / cover_filename

    # A supplied cover wins over remove_cover: tell the manager not to clear
    # the freshly-set cover_image.
    if new_cover_path is None and remove_cover:
        cover_image = None

    # Update story in manager
    story = story_manager.update_story(
        story_id=story_id,
        title=title,
        emoji=emoji,
        led_color=led_color,
        audio_file=audio_file,
        cover_image=cover_image,
        remove_cover=remove_cover and new_cover_path is None,
    )

    if story is None:
        # The story was deleted while the edit was in flight — clean up the
        # folder so no orphan directory is left behind.
        shutil.rmtree(story_dir, ignore_errors=True)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Story '{story_id}' not found",
        )

    # The index is updated — only now retire the superseded files.
    if new_audio_path is not None:
        old_audio_path = story_dir / existing_story.audio_file
        if old_audio_path.exists() and old_audio_path != new_audio_path:
            old_audio_path.unlink(missing_ok=True)

    if new_cover_path is not None:
        if existing_story.cover_image:
            old_cover_path = story_dir / existing_story.cover_image
            if old_cover_path.exists() and old_cover_path != new_cover_path:
                old_cover_path.unlink(missing_ok=True)
    elif remove_cover:
        if existing_story.cover_image:
            old_cover_path = story_dir / existing_story.cover_image
            if old_cover_path.exists():
                old_cover_path.unlink(missing_ok=True)

    # Schedule background transcription only after the edit fully succeeded.
    if new_audio_path is not None:
        background_tasks.add_task(
            _transcribe_story_audio, story_manager, story_id, new_audio_path
        )

    return story


@router.get("/api/stories", response_model=StoryList)
def list_stories(
    story_manager: StoryManager = Depends(get_story_manager),
) -> StoryList:
    """List all stories.

    Args:
        story_manager: StoryManager instance

    Returns:
        StoryList with stories and total count
    """
    stories = story_manager.list_stories()
    return StoryList(stories=stories, total=len(stories))


@router.get("/api/stories/{story_id}", response_model=Story)
def get_story(
    story_id: str,
    story_manager: StoryManager = Depends(get_story_manager),
) -> Story:
    """Get a single story by ID.

    Args:
        story_id: Story ID
        story_manager: StoryManager instance

    Returns:
        Story object

    Raises:
        HTTPException: If story not found
    """
    story = story_manager.get_story(story_id)
    if not story:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Story '{story_id}' not found",
        )
    return story


@router.delete("/api/stories/{story_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_story(
    story_id: str,
    request: Request,
    story_manager: StoryManager = Depends(get_story_manager),
) -> None:
    """Delete a story by ID.

    Args:
        story_id: Story ID
        request: FastAPI request
        story_manager: StoryManager instance

    Raises:
        HTTPException: If story not found
    """
    # Delete from manager
    deleted = story_manager.delete_story(story_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Story '{story_id}' not found",
        )

    # Delete story directory
    story_dir = Path("content/stories") / story_id
    if story_dir.exists():
        shutil.rmtree(story_dir)

    # The GPIO cover button writes cover-preview.png / cover-print.png to
    # content/generated/<story_id>/ for curated stories too. Nothing else ever
    # cleans that up (sweep_generated and prune_generated both skip dirs
    # without story.json), so remove it with the story.
    story_manager.delete_generated(story_id)
