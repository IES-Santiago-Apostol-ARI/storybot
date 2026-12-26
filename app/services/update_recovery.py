"""Recovery from an interrupted OTA update — runs before the app imports.

The boot script (storybot-rollback.sh) only knows the two-state ``.update-state``
mark. Robots updated via GitHub never get the script updated, so every guarantee
must live in the program and work with the OLD script. This module adds a
``.update-journal`` (repo root, atomic JSON) that the old script neither knows
nor touches::

    {"prev_hash": str, "config_b64": str | null, "tries": 0}

``config_b64`` holds the exact bytes of ``content/config.json`` (base64), or
null when it had no local changes.

Decision table for ``recover_interrupted_update``:

- No journal → normal boot, do nothing (cost: one ``exists``).
- Journal AND mark → normal first boot of the new version, do nothing.
- Journal WITHOUT mark → the boot script tried to roll back and nobody
  confirmed it finished; this program finishes the job (bounded retries).

Nothing here may ever prevent the boot: unexpected exceptions are logged and
the boot continues.
"""

import base64
import json
import re
import subprocess
from pathlib import Path

from app.services import update_manager as _um
from app.services.atomic_io import write_json_atomic
from app.services.update_manager import (
    _find_uv,
    _log_event,
    _relink_jetson_gpio,
    _write_bytes_atomic,
)

JOURNAL_NAME = ".update-journal"
FLAG_NAME = ".update-state"

# Hard cap on recovery attempts: after this the robot boots anyway (broken
# code but alive) instead of looping forever on a failing rollback.
MAX_TRIES = 3

# A git hash is 40 lowercase hex chars (SHA-1). Anything else is not a
# rollback target we are willing to reset to.
_HEX40 = re.compile(r"^[0-9a-f]{40}$")


def _default_repo_dir() -> Path:
    """Repo root computed from this file, same as RealUpdateManager."""
    return Path(__file__).resolve().parent.parent.parent


def _journal_path(repo_dir: Path) -> Path:
    return repo_dir / JOURNAL_NAME


def _flag_path(repo_dir: Path) -> Path:
    return repo_dir / FLAG_NAME


def read_journal(repo_dir: Path) -> dict | None:
    """Return the parsed journal, or None when absent/unreadable/invalid.

    ``update_manager._run_update`` uses this to keep the prev_hash of a
    previous half-finished rollback instead of HEAD (which may be the broken
    version).
    """
    try:
        data = json.loads(_journal_path(repo_dir).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    prev_hash = data.get("prev_hash")
    if not isinstance(prev_hash, str) or not _HEX40.match(prev_hash):
        return None
    return data


def write_journal(repo_dir: Path, prev_hash: str, config_b64: str | None) -> None:
    """Write the journal atomically with ``tries`` reset to 0."""
    write_json_atomic(
        _journal_path(repo_dir),
        {"prev_hash": prev_hash, "config_b64": config_b64, "tries": 0},
    )


def clear_update_marks(repo_dir: Path) -> bool:
    """Delete the mark and THEN the journal; return whether a mark existed.

    Order matters: the mark goes first so that a power cut between the two
    leaves "journal without mark", which ``recover_interrupted_update``
    finishes on the next boot. The reverse order would leave the program
    believing the update was still in flight.
    """
    flag = _flag_path(repo_dir)
    had_flag = flag.exists()
    flag.unlink(missing_ok=True)
    _journal_path(repo_dir).unlink(missing_ok=True)
    return had_flag


def _git_process_alive(repo_dir: Path) -> bool:
    """True if a ``git`` process is working inside ``repo_dir`` (via /proc).

    A stale ``.git/index.lock`` is only safe to remove when no git process is
    actually running — deleting it under a live git would corrupt the index.
    """
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            comm = (entry / "comm").read_text().strip()
        except OSError:
            continue
        if comm != "git":
            continue
        try:
            cwd = (entry / "cwd").resolve(strict=True)
        except FileNotFoundError:
            continue  # it just exited
        except OSError:
            return True  # another user's git: assume it may be ours
        if cwd.is_relative_to(repo_dir.resolve()):
            return True
    return False


def _run_git_reset(repo_dir: Path, prev_hash: str) -> int:
    """``git reset --hard prev_hash`` with a timeout; -1 on spawn/timeout."""
    try:
        proc = subprocess.run(
            ["git", "reset", "--hard", prev_hash],
            cwd=repo_dir,
            capture_output=True,
            timeout=_um.GIT_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return -1
    return proc.returncode


def _reset_to_prev(repo_dir: Path, prev_hash: str) -> bool:
    """Reset to prev_hash, clearing a stale index.lock and a corrupt index.

    A power cut can leave ``.git/index.lock`` behind (removed only when no git
    process is alive) or corrupt ``.git/index`` itself (removed and the reset
    retried ONCE).
    """
    lock = repo_dir / ".git" / "index.lock"
    if lock.exists() and not _git_process_alive(repo_dir):
        try:
            lock.unlink()
        except OSError:
            pass
    if _run_git_reset(repo_dir, prev_hash) == 0:
        return True
    try:
        (repo_dir / ".git" / "index").unlink(missing_ok=True)
    except OSError:
        pass
    return _run_git_reset(repo_dir, prev_hash) == 0


def _restore_config(repo_dir: Path, config_b64: object) -> bool:
    """Restore content/config.json from the journal's base64 bytes."""
    if config_b64 is None:
        return True
    if not isinstance(config_b64, str):
        return False
    try:
        data = base64.b64decode(config_b64, validate=True)
    except (ValueError, TypeError):
        return False
    try:
        _write_bytes_atomic(repo_dir / "content" / "config.json", data)
    except OSError:
        return False
    return True


def _uv_sync(repo_dir: Path) -> bool:
    """``uv sync`` with a timeout; False on spawn/timeout/non-zero exit."""
    try:
        proc = subprocess.run(
            [_find_uv(), "sync"],
            cwd=repo_dir,
            capture_output=True,
            timeout=_um.UV_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0


def _finish_recovery(repo_dir: Path) -> None:
    """Journal exists WITHOUT mark: finish the rollback the script started.

    Raises SystemExit(1) in every case where the code on disk may have
    changed: systemd (Restart=always) then starts a clean process.
    """
    journal_path = _journal_path(repo_dir)
    raw: object = None
    try:
        raw = json.loads(journal_path.read_text())
    except (OSError, ValueError):
        pass
    data = raw if isinstance(raw, dict) else {}
    prev_hash = data.get("prev_hash")
    if not isinstance(prev_hash, str) or not _HEX40.match(prev_hash):
        # Unreadable journal or no valid target: nothing to roll back to.
        _log_event("update_recovery_invalid_journal")
        journal_path.unlink(missing_ok=True)
        return

    tries = data.get("tries")
    if not isinstance(tries, int) or isinstance(tries, bool) or tries < 0:
        tries = 0
    if tries >= MAX_TRIES:
        # Never loop: restore the config, drop the journal and boot anyway.
        config_ok = _restore_config(repo_dir, data.get("config_b64"))
        journal_path.unlink(missing_ok=True)
        _log_event(
            "update_recovery_gave_up", prev_hash=prev_hash, config_restored=config_ok
        )
        return

    # Count the attempt BEFORE touching anything: a cut mid-recovery must not
    # reset the counter and loop forever.
    data["tries"] = tries + 1
    write_json_atomic(journal_path, data)

    failed_step: str | None = None
    if not _reset_to_prev(repo_dir, prev_hash):
        failed_step = "reset"
    # Restore the config whether the reset went well or badly: the local
    # settings must survive the recovery either way.
    if not _restore_config(repo_dir, data.get("config_b64")):
        failed_step = failed_step or "config"
    if failed_step is None and not _uv_sync(repo_dir):
        failed_step = "sync"
    if failed_step is None:
        _relink_jetson_gpio(repo_dir)
        journal_path.unlink(missing_ok=True)
        _log_event("update_recovered", prev_hash=prev_hash, tries=tries + 1)
    else:
        # Keep the journal: the next boot retries (up to MAX_TRIES).
        _log_event("update_recovery_failed", step=failed_step, tries=tries + 1)
    # The code on disk has changed (or may have): let systemd restart us.
    raise SystemExit(1)


def recover_interrupted_update(repo_dir: Path | None = None) -> None:
    """Finish an interrupted rollback before the app imports anything.

    Never prevents the boot: unexpected exceptions are logged and the boot
    continues. SystemExit(1) is raised (and propagates) when the recovery
    changed the code on disk and systemd must restart the process.
    """
    try:
        repo = repo_dir if repo_dir is not None else _default_repo_dir()
        journal_path = _journal_path(repo)
        if not journal_path.exists():
            # Normal case: one exists() check and nothing else.
            return
        if _flag_path(repo).exists():
            # Journal + mark: normal first boot of the new version.
            return
        _finish_recovery(repo)
    except SystemExit:
        raise
    except Exception as e:
        _log_event("update_recovery_error", reason=type(e).__name__)
