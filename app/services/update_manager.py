"""Update manager service — wraps git/uv/ruff subprocess calls for OTA updates."""

import asyncio
import base64
import json
import os
import platform
import shutil
import signal
import sys
from pathlib import Path

from app.services.atomic_io import write_json_atomic

# Where the Jetson's system apt packages live (python3-jetson-gpio). Module
# level so tests can point it at a fixture directory.
_SYSTEM_DIST_PACKAGES = Path("/usr/lib/python3/dist-packages")

# Subprocess time limits (module level so tests can lower them).
GIT_TIMEOUT_S = 120
UV_TIMEOUT_S = 900
RUFF_TIMEOUT_S = 60
# Grace period between SIGTERM and SIGKILL when killing a process group.
KILL_GRACE_S = 5


class _UpdateError(Exception):
    """Expected update failure (reset, uv sync).

    The error event shows ``str(e)`` — the historical text without a class
    name — while unexpected exceptions keep ``type(e).__name__`` in the event.
    """


async def _kill_process_group(proc) -> None:
    """SIGTERM the process group, SIGKILL after KILL_GRACE_S, then reap.

    SIGTERM first is required: it lets git remove its ``index.lock`` — with a
    direct SIGKILL a stale lock would make the subsequent rollback fail.
    Once the main process is gone the group is always SIGKILLed: a child that
    ignored SIGTERM would otherwise outlive it.
    """
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    try:
        await asyncio.wait_for(proc.wait(), KILL_GRACE_S)
    except (asyncio.TimeoutError, TimeoutError):
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    await proc.wait()


async def _communicate(proc, timeout_s: float) -> tuple[bytes, bytes]:
    """Wait for ``proc.communicate()`` with a timeout, killing the group on
    timeout or cancellation. The exception is always re-raised.

    Processes are spawned with ``start_new_session=True`` so the whole group
    (the command and any children it forked) can be signalled here.
    """
    try:
        return await asyncio.wait_for(proc.communicate(), timeout_s)
    except (asyncio.TimeoutError, TimeoutError, asyncio.CancelledError):
        await _kill_process_group(proc)
        raise


async def _run_git(
    *args: str, cwd: Path | None = None, timeout_s: float | None = None
) -> tuple[str, str, int]:
    """Run git command and return (stdout, stderr, returncode).

    ``cwd`` defaults to None (current directory). When set, git runs in that
    directory — critical for safety since ``git reset --hard`` in the wrong
    directory would be destructive. On timeout returns
    ("", "timed out after Ns", -1); cancellation always propagates.
    """
    if timeout_s is None:
        timeout_s = GIT_TIMEOUT_S
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        start_new_session=True,
    )
    try:
        stdout, stderr = await _communicate(proc, timeout_s)
    except (asyncio.TimeoutError, TimeoutError):
        _log_event("git_timeout", args=list(args), timeout_s=timeout_s)
        return ("", f"timed out after {timeout_s}s", -1)
    return (
        stdout.decode().strip(),
        stderr.decode().strip(),
        proc.returncode if proc.returncode is not None else -1,
    )


def _find_uv() -> str:
    """Locate the uv binary, accounting for systemd's restricted PATH.

    Under systemd (storybot.service) PATH does not include ~/.local/bin, where
    deploy/install.sh installs uv, so shutil.which("uv") returns None there.
    Fall back to the known install locations before giving up.
    """
    uv_bin = shutil.which("uv")
    if uv_bin:
        return uv_bin
    candidates = [
        Path.home() / ".local" / "bin" / "uv",  # install.sh location
        Path(sys.prefix) / "bin" / "uv",  # .venv/bin/uv, if installed there
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    # Nothing found: return the most likely path so the caller's spawn raises a
    # clear FileNotFoundError, which _run_uv turns into a non-zero return code.
    return str(candidates[0])


async def _run_uv(
    *args: str, cwd: Path | None = None, timeout_s: float | None = None
) -> int:
    """Run uv command and return returncode only.

    Returns a non-zero code (rather than raising) when the uv binary cannot be
    spawned, so apply_update can emit a clean error event instead of crashing
    the SSE stream mid-transfer. ``cwd`` pins where uv resolves pyproject.toml,
    so sync never targets the wrong project. On timeout returns -1;
    cancellation always propagates.
    """
    if timeout_s is None:
        timeout_s = UV_TIMEOUT_S
    uv_bin = _find_uv()
    try:
        proc = await asyncio.create_subprocess_exec(
            uv_bin,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            start_new_session=True,
        )
    except FileNotFoundError:
        _log_event("uv_not_found", uv_bin=uv_bin)
        return -1
    try:
        await _communicate(proc, timeout_s)
    except (asyncio.TimeoutError, TimeoutError):
        _log_event("uv_timeout", args=list(args), timeout_s=timeout_s)
        return -1
    return proc.returncode if proc.returncode is not None else -1


def _find_ruff() -> str:
    """Locate the ruff binary, accounting for systemd's restricted PATH.

    Under systemd (storybot.service) PATH does not include ~/.local/bin, where
    ruff is installed, so shutil.which("ruff") returns None there.
    Fall back to the known install locations before giving up.
    """
    ruff_bin = shutil.which("ruff")
    if ruff_bin:
        return ruff_bin
    candidates = [
        Path.home() / ".local" / "bin" / "ruff",  # install.sh location
        Path(sys.prefix) / "bin" / "ruff",  # .venv/bin/ruff, if installed there
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    # Nothing found: return the most likely path so the caller's spawn raises a
    # clear FileNotFoundError, which _run_ruff turns into a non-zero return code.
    return str(candidates[0])


async def _run_ruff(cwd: Path | None = None, timeout_s: float | None = None) -> int:
    """Run ruff check app/ (fatal errors only) and return returncode only.

    Returns a non-zero code (rather than raising) when the ruff binary cannot be
    spawned, so apply_update can emit a clean error event instead of crashing
    the SSE stream mid-transfer. On timeout returns -1; cancellation always
    propagates.
    """
    if timeout_s is None:
        timeout_s = RUFF_TIMEOUT_S
    ruff_bin = _find_ruff()
    try:
        proc = await asyncio.create_subprocess_exec(
            ruff_bin,
            "check",
            # Only errors that would stop the app from running (syntax errors,
            # undefined names); a style nit must never block an OTA update.
            "--select",
            "E9,F63,F7,F82",
            "app/",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            start_new_session=True,
        )
    except FileNotFoundError:
        _log_event("ruff_not_found", ruff_bin=ruff_bin)
        return -1
    try:
        await _communicate(proc, timeout_s)
    except (asyncio.TimeoutError, TimeoutError):
        _log_event("ruff_timeout", timeout_s=timeout_s)
        return -1
    return proc.returncode if proc.returncode is not None else -1


def _relink_jetson_gpio(repo_dir: Path) -> None:
    """Restore the system Jetson.GPIO symlink that ``uv sync`` prunes.

    On the Jetson, Jetson.GPIO ships as a system apt package and is symlinked
    into the venv by deploy/install.sh. It lives in the ``jetson`` extra, which
    aarch64 deliberately skips, so the plain ``uv sync`` an update runs
    uninstalls it — after which gpio_handler silently falls back to the Mock
    and the physical buttons stop working. Re-link after every sync.
    """
    if platform.machine() != "aarch64":
        return
    site_dirs = sorted((repo_dir / ".venv" / "lib").glob("python3*/site-packages"))
    if not site_dirs:
        return
    site_packages = site_dirs[0]
    system_pkg = _SYSTEM_DIST_PACKAGES / "Jetson"
    if not system_pkg.is_dir():
        _log_event("jetson_gpio_relink_skipped", reason="system_package_missing")
        return
    # Link the package only, never its egg-info: with the metadata present uv
    # treats it as an unlocked package and uninstalls it on every sync.
    link = site_packages / system_pkg.name
    try:
        for stale in site_packages.glob("Jetson.GPIO-*.egg-info"):
            if stale.is_symlink():
                stale.unlink()
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(system_pkg)
    except OSError as e:
        _log_event(
            "jetson_gpio_relink_failed",
            target=str(system_pkg),
            reason=type(e).__name__,
        )
        return
    _log_event("jetson_gpio_relinked", site_packages=str(site_packages))


def _log_event(event: str, **kwargs: object) -> None:
    """Structured JSON log to stderr (same pattern as wifi_manager)."""
    print(
        json.dumps({"event": event, **kwargs}),
        file=sys.stderr,
    )


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    """Write raw bytes so a power cut leaves either the old file or the new one.

    Same strategy as ``atomic_io.write_json_atomic`` but for byte-exact
    content: locally edited ``content/config.json`` must survive an update
    byte for byte, so it cannot round-trip through JSON.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(str(tmp), str(path))
        dir_fd = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class UpdateManager:
    """Base contract for update management operations."""

    is_mock: bool = False

    async def check_update(self) -> dict:
        raise NotImplementedError

    async def apply_update(self):
        raise NotImplementedError
        yield  # makes this an async generator

    async def get_version(self) -> dict:
        raise NotImplementedError


class RealUpdateManager(UpdateManager):
    """Real update manager wrapping git/uv/ruff subprocess calls."""

    is_mock: bool = False

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._repo_dir: Path = Path(__file__).resolve().parent.parent.parent
        # Strong reference to the in-flight update task: the SSE generator
        # only reads a queue, so closing it must not cancel the update.
        self._update_task: asyncio.Task | None = None

    async def check_update(self) -> dict:
        """Check if an update is available by comparing local and remote HEAD."""
        _, fetch_stderr, fetch_rc = await _run_git(
            "fetch", "origin", "--quiet", cwd=self._repo_dir
        )
        if fetch_rc != 0:
            return {
                "update_available": False,
                "local_commit": "",
                "remote_commit": "",
                "error": f"fetch failed: {fetch_stderr}",
            }
        local_stdout, _, _ = await _run_git("rev-parse", "HEAD", cwd=self._repo_dir)
        remote_stdout, _, _ = await _run_git(
            "rev-parse", "origin/main", cwd=self._repo_dir
        )
        # Differing hashes alone don't mean an update: after a manual
        # `git pull` (merge commit) or with unpushed local commits, HEAD is
        # ahead of origin/main. Only commits HEAD lacks count as an update.
        update_available = False
        if local_stdout != remote_stdout:
            behind_stdout, _, behind_rc = await _run_git(
                "rev-list", "--count", "HEAD..origin/main", cwd=self._repo_dir
            )
            update_available = behind_rc == 0 and behind_stdout not in ("", "0")
        return {
            "update_available": update_available,
            "local_commit": local_stdout,
            "remote_commit": remote_stdout,
        }

    async def apply_update(self):
        """Apply update by fetching, resetting, syncing, checking, restarting.

        Yields SSE progress events. The actual work runs in an independent
        task (``_run_update``); this generator only reads its event queue, so
        closing or cancelling it (browser closed, SSE disconnect) never
        cancels the update. The queue always receives a terminal event, even
        on exception or cancellation, so the generator never waits forever.
        """
        # Concurrent guard (T-23-02)
        if self._lock.locked() or (
            self._update_task is not None and not self._update_task.done()
        ):
            yield {"stage": "error", "error": "update_in_progress"}
            return

        events: asyncio.Queue = asyncio.Queue()
        self._update_task = asyncio.create_task(self._run_update(events))
        # Sentinel: if the task ends without putting a terminal event (e.g.
        # cancelled before its first step, or a second cancellation during
        # the rollback), the generator still terminates instead of waiting
        # forever. The sentinel itself is never emitted.
        self._update_task.add_done_callback(lambda task: events.put_nowait(None))
        while True:
            event = await events.get()
            if event is None:
                break
            yield event
            if event.get("done") or event.get("stage") == "error":
                break

    async def _run_update(self, events: asyncio.Queue) -> None:
        """Do the update, pushing SSE events onto ``events``.

        Always puts a terminal event (``done: true`` or ``stage: error``) on
        the queue. From the journal write until the restart is triggered, any
        failure, exception or cancellation rolls back; ``CancelledError`` is
        re-raised after the rollback. Before the journal write nothing was
        touched, so failures there only produce an error event — a rollback
        would destroy local changes that were not saved yet. Once
        ``_trigger_restart`` returns the update is committed: a later
        cancellation does not roll back.

        Order (T16): 1) journal, 2) mark ``attempted``, 3) reset + config +
        sync + ruff, 4) mark ``pending`` right before the restart. The mark
        holds ``attempted`` during the update so a power cut makes the OLD
        boot script roll back immediately; ``pending`` (which the old script
        flips to ``attempted`` and boots) is only written once the update is
        complete. The journal is what lets the program finish a half-done
        rollback when the old script's 30 s window killed its ``uv sync``.
        """
        prev_hash = ""
        saved_config: bytes | None = None
        committed = False
        # Set right before the journal write (step 1): only from there on does
        # a failure or cancellation roll back.
        rollback_armed = False
        try:
            async with self._lock:
                # A previous rollback left half-done (journal without mark)
                # means HEAD may be the broken version: keep the journal's
                # prev_hash instead of HEAD.
                from app.services.update_recovery import (
                    read_journal,
                    write_journal,
                )

                journal = read_journal(self._repo_dir)
                if journal is not None:
                    prev_hash = str(journal["prev_hash"])
                else:
                    # Save current HEAD for rollback (D-01)
                    head, head_err, head_rc = await _run_git(
                        "rev-parse", "HEAD", cwd=self._repo_dir
                    )
                    if head_rc != 0 or not head:
                        await events.put(
                            {
                                "stage": "error",
                                "error": f"rev-parse HEAD failed: "
                                f"{head_err or 'empty hash'}",
                            }
                        )
                        return
                    prev_hash = head

                # Stage 1: Fetching
                await events.put({"stage": "fetching", "done": False})
                _, fetch_stderr, fetch_rc = await _run_git(
                    "fetch", "origin", "--quiet", cwd=self._repo_dir
                )
                if fetch_rc != 0:
                    await events.put(
                        {
                            "stage": "error",
                            "error": f"fetch failed: {fetch_stderr}",
                        }
                    )
                    return

                # Keep local settings: if content/config.json has uncommitted
                # changes, remember the exact bytes and restore them after the
                # reset. Without changes, the update's version wins.
                config_path = self._repo_dir / "content" / "config.json"
                _, _, diff_rc = await _run_git(
                    "diff",
                    "--quiet",
                    "HEAD",
                    "--",
                    "content/config.json",
                    cwd=self._repo_dir,
                )
                if diff_rc not in (0, 1):
                    # Timeout or git error: we cannot know whether the file
                    # has local changes, so stop without touching anything.
                    await events.put(
                        {
                            "stage": "error",
                            "error": f"git diff failed (rc={diff_rc})",
                        }
                    )
                    return
                if diff_rc == 1 and config_path.exists():
                    saved_config = config_path.read_bytes()

                # Stage 2: Updating (git reset). The journal and the mark
                # (D-13) are written BEFORE the reset, atomically, so a power
                # cut between the two leaves the boot script (and this
                # program) able to recover. From here on a failure rolls
                # back: the reset may have touched the repo.
                await events.put({"stage": "updating", "done": False})
                rollback_armed = True
                config_b64 = (
                    base64.b64encode(saved_config).decode("ascii")
                    if saved_config is not None
                    else None
                )
                write_journal(self._repo_dir, prev_hash, config_b64)
                self._write_update_flag(prev_hash, "attempted")
                _, reset_stderr, reset_rc = await _run_git(
                    "reset", "--hard", "origin/main", cwd=self._repo_dir
                )
                if reset_rc != 0:
                    raise _UpdateError(f"reset failed: {reset_stderr}")
                if saved_config is not None:
                    _write_bytes_atomic(config_path, saved_config)

                # Stage 3: Syncing (uv sync)
                await events.put({"stage": "syncing", "done": False})
                sync_rc = await _run_uv("sync", cwd=self._repo_dir)
                if sync_rc != 0:
                    raise _UpdateError(f"uv sync failed (rc={sync_rc})")
                _relink_jetson_gpio(self._repo_dir)

                # Stage 4: Checking (ruff check)
                await events.put({"stage": "checking", "done": False})
                # Advisory only: a lint failure must never block an update. Code
                # that fails to boot is rolled back by storybot-rollback.sh.
                ruff_rc = await _run_ruff(cwd=self._repo_dir)
                if ruff_rc != 0:
                    _log_event("ruff_check_failed", rc=ruff_rc)

                # Stage 5: Restarting. The mark flips to "pending" — the
                # state the OLD boot script understands (flip to "attempted"
                # and boot) — right before the restart, so a cut before this
                # point leaves "attempted" and the script rolls back.
                self._write_update_flag(prev_hash, "pending")
                await events.put({"stage": "restarting", "done": True})

                # Fire-and-forget restart (D-08, D-09). When this returns the
                # update is committed: no rollback from here on.
                await self._trigger_restart()
                committed = True
        except asyncio.CancelledError:
            if rollback_armed and not committed:
                await self._rollback_and_report(
                    events, prev_hash, saved_config, "update cancelled"
                )
            else:
                # Nothing was touched yet (or the update is committed): a
                # rollback would only destroy unsaved local changes.
                events.put_nowait({"stage": "error", "error": "update cancelled"})
            raise
        except Exception as e:
            # An unexpected exception must produce an error event, never a
            # cut of the SSE stream. Expected failures (_UpdateError) keep
            # the historical text; unexpected ones keep the class name.
            if isinstance(e, _UpdateError):
                detail = str(e)
            else:
                detail = f"{type(e).__name__}: {e}"
            if rollback_armed and not committed:
                await self._rollback_and_report(events, prev_hash, saved_config, detail)
            else:
                events.put_nowait({"stage": "error", "error": detail})

    async def _rollback_and_report(
        self,
        events: asyncio.Queue,
        prev_hash: str,
        saved_config: bytes | None,
        detail: str,
    ) -> None:
        """Roll back and put the matching error event on the queue."""
        ok = await self._rollback(prev_hash, saved_config)
        if not ok:
            detail += "; rollback incomplete"
        events.put_nowait({"stage": "error", "error": detail})

    async def _rollback(
        self, prev_hash: str, saved_config: bytes | None = None
    ) -> bool:
        """Roll back to previous commit and sync dependencies (D-01, D-02).

        Returns True only when both the reset and the sync succeed. If the
        reset fails, the remaining steps are still attempted. On success the
        mark AND the journal are deleted (mark first); on failure both stay
        so the boot script and the program can recover.
        """
        from app.services.update_recovery import clear_update_marks

        reset_ok = False
        sync_ok = False
        try:
            _, _, reset_rc = await _run_git(
                "reset", "--hard", prev_hash, cwd=self._repo_dir
            )
            reset_ok = reset_rc == 0
        except Exception:
            _log_event("rollback_reset_failed", reason="exception")
        if saved_config is not None:
            try:
                _write_bytes_atomic(
                    self._repo_dir / "content" / "config.json", saved_config
                )
            except Exception:
                _log_event("rollback_config_restore_failed", reason="exception")
        try:
            sync_rc = await _run_uv("sync", cwd=self._repo_dir)
            sync_ok = sync_rc == 0
        except Exception:
            _log_event("rollback_sync_failed", reason="exception")
        _relink_jetson_gpio(self._repo_dir)
        ok = reset_ok and sync_ok
        if ok:
            clear_update_marks(self._repo_dir)
        _log_event(
            "update_rolled_back" if ok else "rollback_incomplete",
            prev_hash=prev_hash,
        )
        return ok

    def _write_update_flag(self, prev_hash: str, state: str) -> None:
        """Write .update-state atomically (D-13).

        Only "pending" and "attempted" are valid: with any other state the
        OLD boot script would delete the mark without rolling back.
        """
        write_json_atomic(
            self._repo_dir / ".update-state",
            {"state": state, "prev_hash": prev_hash},
        )

    async def _trigger_restart(self) -> None:
        """Fire-and-forget restart with start_new_session=True."""
        await asyncio.create_subprocess_exec(
            "bash",
            "-c",
            "sleep 2 && sudo systemctl restart storybot",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )

    async def get_version(self) -> dict:
        """Return current version info from git."""
        describe_stdout, _, _ = await _run_git(
            "describe", "--always", "--dirty", cwd=self._repo_dir
        )
        short_stdout, _, _ = await _run_git(
            "rev-parse", "--short", "HEAD", cwd=self._repo_dir
        )
        return {"version": describe_stdout, "commit": short_stdout}


class MockUpdateManager(UpdateManager):
    """Mock update manager for testing without git."""

    is_mock: bool = True

    async def check_update(self) -> dict:
        return {
            "update_available": False,
            "local_commit": "mock123",
            "remote_commit": "mock123",
        }

    async def apply_update(self):
        """Yield mock progress events."""
        for stage in ["fetching", "updating", "syncing", "checking", "restarting"]:
            yield {
                "stage": stage,
                "done": stage == "restarting",
            }

    async def get_version(self) -> dict:
        return {"version": "mock-v0.0.0", "commit": "mock123"}


# Module-level singleton for RealUpdateManager.
# The asyncio.Lock must be shared across all requests to actually guard
# concurrent POST /api/updates/apply. Each request getting its own lock
# (the old create_update_manager behavior) makes the guard a no-op.
_real_update_manager_instance: RealUpdateManager | None = None


def _get_real_update_manager() -> RealUpdateManager:
    """Return the shared RealUpdateManager singleton."""
    global _real_update_manager_instance
    if _real_update_manager_instance is None:
        _real_update_manager_instance = RealUpdateManager()
    return _real_update_manager_instance


def create_update_manager() -> UpdateManager:
    """Create appropriate update manager based on git availability.

    Returns:
        - MockUpdateManager when ``TESTING`` env is set (mirrors
          create_bt_manager) — prevents tests that exercise the real
          ``/api/updates/apply`` endpoint from running destructive
          ``git reset --hard`` against the working repo.
        - RealUpdateManager singleton if git is available (shared instance
          ensures the asyncio.Lock guards concurrent applies).
        - MockUpdateManager otherwise.
    """
    if os.environ.get("TESTING"):
        return MockUpdateManager()
    if shutil.which("git"):
        return _get_real_update_manager()
    return MockUpdateManager()
