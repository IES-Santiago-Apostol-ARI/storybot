"""Resilience tests for RealUpdateManager — T04.

An OTA update must survive a closed browser, a hung process or a power cut,
and must never lose the local settings in ``content/config.json``.

Every test here uses a REAL git repository inside ``tmp_path`` (its own
``origin`` and its own clone) and replaces ``_run_uv``, ``_run_ruff`` and
``_trigger_restart`` with doubles, so no destructive command ever touches the
working repository and no real restart is fired. ``mgr._repo_dir`` is always
pointed at the tmp clone.
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.services import update_manager as um
from app.services.update_manager import RealUpdateManager

# ---------------------------------------------------------------------------
# Real-git repository helpers
# ---------------------------------------------------------------------------

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    """Run a git command in ``cwd`` and return stripped stdout."""
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **_GIT_ENV},
    )
    return result.stdout.strip()


@pytest.fixture(autouse=True)
def _hang_guard():
    """Fail a stuck test after 20 s instead of blocking the whole suite."""

    def _abort(*_args):
        raise RuntimeError("test hung for 20 s")

    previous = signal.signal(signal.SIGALRM, _abort)
    signal.alarm(20)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, previous)


@pytest.fixture
def repo(tmp_path):
    """Create origin (bare), a seed clone with content and a work clone.

    The work clone is what ``RealUpdateManager`` operates on; the seed clone
    is used to push "new versions" to origin.
    """
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    work = tmp_path / "work"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(origin)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "clone", str(origin), str(seed)], check=True, capture_output=True
    )
    (seed / "content").mkdir()
    (seed / "content" / "config.json").write_text('{"v": 1}\n')
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "branch", "-M", "main")
    _git(seed, "push", "origin", "main")
    subprocess.run(
        ["git", "clone", str(origin), str(work)], check=True, capture_output=True
    )
    return origin, seed, work


def _push_update(seed: Path, text: str = '{"v": 2}\n', message: str = "update") -> None:
    """Commit a new version in the seed clone and push it to origin."""
    (seed / "content" / "config.json").write_text(text)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", message)
    _git(seed, "push", "origin", "main")


def _make_mgr(
    work: Path, monkeypatch, uv=None, ruff=None, restart=None
) -> RealUpdateManager:
    """Build a RealUpdateManager on the tmp clone with safe doubles.

    ``_run_uv``/``_run_ruff``/``_trigger_restart`` never touch the real system;
    the git calls run for real inside ``work``.
    """
    mgr = RealUpdateManager()
    mgr._repo_dir = work

    async def _ok_uv(*args, cwd=None):
        return 0

    async def _ok_ruff(cwd=None):
        return 0

    async def _ok_restart():
        return None

    monkeypatch.setattr(um, "_run_uv", uv or _ok_uv)
    monkeypatch.setattr(um, "_run_ruff", ruff or _ok_ruff)
    monkeypatch.setattr(mgr, "_trigger_restart", restart or _ok_restart)
    return mgr


async def _consume_until(gen, stage: str):
    """Pull events from ``gen`` until ``stage`` arrives; return all events."""
    events = []
    async for event in gen:
        events.append(event)
        if event["stage"] == stage:
            return events
    raise AssertionError(f"generator ended before reaching stage {stage!r}: {events}")


def _pid_alive(pid: int) -> bool:
    """True if ``pid`` exists and is not a zombie (i.e. actually running)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    state = stat.rsplit(")", 1)[1].split()[0]
    return state != "Z"


async def _wait_until(predicate, timeout: float = 2.0) -> None:
    """Poll ``predicate`` until true, with a deadline. Fails the test on timeout."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met within deadline")
        await asyncio.sleep(0.01)


async def _wait_until_pidfile(pidfile) -> int:
    """Wait until the pidfile exists AND has content, then return the pid.

    The shell creates the file before writing the pid, so waiting only for
    ``exists`` can race an empty read (``int("")`` raises ValueError).
    """
    await _wait_until(lambda: pidfile.exists() and pidfile.read_text().strip())
    return int(pidfile.read_text().strip())


async def _wait_event(event: asyncio.Event, timeout: float = 2.0) -> None:
    """Wait for ``event`` with a deadline, so a broken implementation fails
    fast instead of hanging the suite."""
    await asyncio.wait_for(event.wait(), timeout)


async def _drain(gen):
    """Consume the whole generator and return all events."""
    events = []
    async for event in gen:
        events.append(event)
    return events


def _spy_rollback(monkeypatch, mgr):
    """Record calls to ``mgr._rollback`` without changing its behavior."""
    calls = []
    real_rollback = mgr._rollback

    async def spy(*args, **kwargs):
        calls.append(args)
        return await real_rollback(*args, **kwargs)

    monkeypatch.setattr(mgr, "_rollback", spy)
    return calls


# ---------------------------------------------------------------------------
# 1-2: closing the generator must not cancel the update task
# ---------------------------------------------------------------------------


async def test_close_generator_during_sync_task_reaches_restart(repo, monkeypatch):
    """1. aclose() during uv sync: the task keeps running and reaches restart."""
    _origin, seed, work = repo
    _push_update(seed)
    sync_started = asyncio.Event()
    release_sync = asyncio.Event()
    restarted = asyncio.Event()

    async def slow_uv(*args, cwd=None):
        sync_started.set()
        await release_sync.wait()
        return 0

    async def restart():
        restarted.set()

    mgr = _make_mgr(work, monkeypatch, uv=slow_uv, restart=restart)
    gen = mgr.apply_update()
    await _consume_until(gen, "syncing")
    await _wait_event(sync_started)
    await gen.aclose()  # browser closed: generator dies, task must not

    release_sync.set()
    await mgr._update_task  # task runs to completion on its own
    assert not mgr._update_task.cancelled()
    assert restarted.is_set()
    # Committed update: the flag stays for the boot script.
    assert (work / ".update-state").exists()


async def test_close_generator_sync_fails_rolls_back(repo, monkeypatch):
    """2. Same, but uv sync fails afterwards: rollback, no flag left."""
    _origin, seed, work = repo
    _push_update(seed)
    prev_hash = _git(work, "rev-parse", "HEAD")
    sync_started = asyncio.Event()
    release_sync = asyncio.Event()
    calls = 0

    async def failing_uv(*args, cwd=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            sync_started.set()
            await release_sync.wait()
            return 1  # forward sync fails
        return 0  # rollback sync succeeds

    mgr = _make_mgr(work, monkeypatch, uv=failing_uv)
    gen = mgr.apply_update()
    await _consume_until(gen, "syncing")
    await _wait_event(sync_started)
    await gen.aclose()

    release_sync.set()
    await mgr._update_task
    assert _git(work, "rev-parse", "HEAD") == prev_hash
    assert not (work / ".update-state").exists()


# ---------------------------------------------------------------------------
# 3: the journal and the flag exist BEFORE git reset, with the right prev_hash
# ---------------------------------------------------------------------------


async def test_flag_written_before_reset(repo, monkeypatch):
    """3. At the moment of git reset the journal and the mark already exist.

    T16 design: during the update the mark holds "attempted" (a power cut
    makes the old boot script roll back immediately); "pending" is only
    written right before the restart.
    """
    _origin, seed, work = repo
    _push_update(seed)
    prev_hash = _git(work, "rev-parse", "HEAD")
    observed = {}
    real_run_git = um._run_git

    async def spy_run_git(*args, cwd=None, **kwargs):
        if args[0] == "reset" and "flag" not in observed:
            flag_path = work / ".update-state"
            observed["flag"] = (
                json.loads(flag_path.read_text()) if flag_path.exists() else None
            )
            observed["journal"] = (work / ".update-journal").exists()
        return await real_run_git(*args, cwd=cwd, **kwargs)

    monkeypatch.setattr(um, "_run_git", spy_run_git)
    mgr = _make_mgr(work, monkeypatch)
    events = [event async for event in mgr.apply_update()]
    assert events[-1]["stage"] == "restarting"
    assert observed["flag"] == {"state": "attempted", "prev_hash": prev_hash}
    assert observed["journal"] is True


# ---------------------------------------------------------------------------
# 4: fetch failure
# ---------------------------------------------------------------------------


async def test_fetch_failure_error_without_flag_or_changes(repo, tmp_path, monkeypatch):
    """4. fetch fails: error event, no flag, nothing changed."""
    _origin, _seed, work = repo
    prev_hash = _git(work, "rev-parse", "HEAD")
    _git(work, "remote", "set-url", "origin", str(tmp_path / "nonexistent.git"))
    mgr = _make_mgr(work, monkeypatch)
    events = [event async for event in mgr.apply_update()]
    errors = [e for e in events if e["stage"] == "error"]
    assert len(errors) == 1
    assert "fetch" in errors[0]["error"]
    assert not (work / ".update-state").exists()
    assert _git(work, "rev-parse", "HEAD") == prev_hash
    assert (work / "content" / "config.json").read_text() == '{"v": 1}\n'


# ---------------------------------------------------------------------------
# 5-6: rollback outcomes
# ---------------------------------------------------------------------------


async def test_sync_failure_restores_commit_and_clears_flag(repo, monkeypatch):
    """5. uv sync fails: previous commit restored, flag deleted."""
    _origin, seed, work = repo
    _push_update(seed)
    prev_hash = _git(work, "rev-parse", "HEAD")
    calls = 0

    async def failing_uv(*args, cwd=None):
        nonlocal calls
        calls += 1
        return 1 if calls == 1 else 0  # forward fails, rollback sync ok

    mgr = _make_mgr(work, monkeypatch, uv=failing_uv)
    events = [event async for event in mgr.apply_update()]
    errors = [e for e in events if e["stage"] == "error"]
    assert len(errors) == 1
    assert "sync" in errors[0]["error"]
    assert _git(work, "rev-parse", "HEAD") == prev_hash
    assert not (work / ".update-state").exists()


async def test_incomplete_rollback_keeps_flag_and_says_so(repo, monkeypatch):
    """6. uv sync fails both ways: flag stays, error says rollback incomplete."""
    _origin, seed, work = repo
    _push_update(seed)
    prev_hash = _git(work, "rev-parse", "HEAD")

    async def always_failing_uv(*args, cwd=None):
        return 1

    mgr = _make_mgr(work, monkeypatch, uv=always_failing_uv)
    events = [event async for event in mgr.apply_update()]
    errors = [e for e in events if e["stage"] == "error"]
    assert len(errors) == 1
    assert "rollback" in errors[0]["error"].lower()
    # The reset itself worked, but the flag must stay for the boot script.
    assert _git(work, "rev-parse", "HEAD") == prev_hash
    assert (work / ".update-state").exists()


# ---------------------------------------------------------------------------
# 7: unexpected exception during sync
# ---------------------------------------------------------------------------


async def test_unexpected_exception_during_sync_errors_and_rolls_back(
    repo, monkeypatch
):
    """7. A raised exception becomes an error event, never an SSE cut."""
    _origin, seed, work = repo
    _push_update(seed)
    prev_hash = _git(work, "rev-parse", "HEAD")
    calls = 0

    async def boom_uv(*args, cwd=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        return 0  # rollback sync ok

    mgr = _make_mgr(work, monkeypatch, uv=boom_uv)
    events = [event async for event in mgr.apply_update()]
    errors = [e for e in events if e["stage"] == "error"]
    assert len(errors) == 1
    # Unexpected exceptions keep the class name (R2-5).
    assert errors[0]["error"] == "RuntimeError: boom"
    assert _git(work, "rev-parse", "HEAD") == prev_hash
    assert not (work / ".update-state").exists()


# ---------------------------------------------------------------------------
# 8: cancelling the update task during sync
# ---------------------------------------------------------------------------


async def test_cancel_task_during_sync_rolls_back_and_ends_generator(repo, monkeypatch):
    """8. Cancel _update_task during sync: rollback, task cancelled, generator
    still terminates with an error event."""
    _origin, seed, work = repo
    _push_update(seed)
    prev_hash = _git(work, "rev-parse", "HEAD")
    sync_started = asyncio.Event()
    calls = 0

    async def hanging_uv(*args, cwd=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            sync_started.set()
            await asyncio.Event().wait()  # hang until cancelled
        return 0  # rollback sync ok

    mgr = _make_mgr(work, monkeypatch, uv=hanging_uv)
    gen = mgr.apply_update()
    await _consume_until(gen, "syncing")
    await _wait_event(sync_started)

    mgr._update_task.cancel()
    rest = [event async for event in gen]  # generator must not hang
    assert mgr._update_task.cancelled()
    errors = [e for e in rest if e["stage"] == "error"]
    assert len(errors) == 1
    assert _git(work, "rev-parse", "HEAD") == prev_hash
    assert not (work / ".update-state").exists()


# ---------------------------------------------------------------------------
# 9: cancellation after the restart was triggered
# ---------------------------------------------------------------------------


async def test_cancel_after_trigger_restart_keeps_commit_and_flag(repo, monkeypatch):
    """9. Once _trigger_restart returned, the update is committed: a later
    cancellation does not roll back and the flag stays."""
    _origin, seed, work = repo
    _push_update(seed)
    restart_returned = asyncio.Event()

    async def restart():
        restart_returned.set()

    mgr = _make_mgr(work, monkeypatch, restart=restart)
    gen = mgr.apply_update()
    events = await _consume_until(gen, "restarting")
    assert events[-1]["done"] is True
    await _wait_event(restart_returned)
    await mgr._update_task  # task completes right after the restart returns
    new_hash = _git(work, "rev-parse", "HEAD")
    assert new_hash != _git(work, "rev-parse", "HEAD~1")

    # Any cancellation after the commit point must be a no-op.
    mgr._update_task.cancel()
    assert not mgr._update_task.cancelled()
    assert _git(work, "rev-parse", "HEAD") == new_hash
    assert (work / ".update-state").exists()


# ---------------------------------------------------------------------------
# 10-11: local settings in content/config.json
# ---------------------------------------------------------------------------


async def test_local_config_preserved_byte_for_byte_after_update(repo, monkeypatch):
    """10a. Locally modified config.json survives the update byte for byte."""
    _origin, seed, work = repo
    _push_update(seed, text='{"v": 2}\n')
    local = b'{"v": 1, "local": true}\n\xff\xfe'  # non-UTF-8: byte-exactness
    (work / "content" / "config.json").write_bytes(local)
    mgr = _make_mgr(work, monkeypatch)
    events = [event async for event in mgr.apply_update()]
    assert events[-1]["stage"] == "restarting"
    assert (work / "content" / "config.json").read_bytes() == local


async def test_local_config_preserved_after_rollback(repo, monkeypatch):
    """10b. Locally modified config.json survives a rollback byte for byte."""
    _origin, seed, work = repo
    _push_update(seed, text='{"v": 2}\n')
    local = b'{"v": 1, "local": true}\n'
    (work / "content" / "config.json").write_bytes(local)
    calls = 0

    async def failing_uv(*args, cwd=None):
        nonlocal calls
        calls += 1
        return 1 if calls == 1 else 0

    mgr = _make_mgr(work, monkeypatch, uv=failing_uv)
    events = [event async for event in mgr.apply_update()]
    assert events[-1]["stage"] == "error"
    assert (work / "content" / "config.json").read_bytes() == local


async def test_config_without_local_changes_takes_update_version(repo, monkeypatch):
    """11. No local changes: the version shipped by the update stays."""
    _origin, seed, work = repo
    _push_update(seed, text='{"v": 2}\n')
    mgr = _make_mgr(work, monkeypatch)
    events = [event async for event in mgr.apply_update()]
    assert events[-1]["stage"] == "restarting"
    assert (work / "content" / "config.json").read_text() == '{"v": 2}\n'


# ---------------------------------------------------------------------------
# 12-13: _communicate kills hung process groups
# ---------------------------------------------------------------------------


async def test_communicate_timeout_kills_process_and_child(tmp_path):
    """12a. A hung sh + sleep child: timeout returns fast, group is dead."""
    pidfile = tmp_path / "child.pid"
    proc = await asyncio.create_subprocess_exec(
        "sh",
        "-c",
        f"sleep 30 & echo $! > {pidfile}; wait",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    child_pid = await _wait_until_pidfile(pidfile)

    started = time.monotonic()
    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        await um._communicate(proc, 0.1)
    elapsed = time.monotonic() - started
    assert elapsed < 2.0
    assert proc.returncode is not None
    await _wait_until(lambda: not _pid_alive(child_pid))
    assert not _pid_alive(child_pid)


async def test_communicate_cancel_kills_process_and_child(tmp_path):
    """12b. Same, but the wait is cancelled instead of timing out."""
    pidfile = tmp_path / "child.pid"
    proc = await asyncio.create_subprocess_exec(
        "sh",
        "-c",
        f"sleep 30 & echo $! > {pidfile}; wait",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    task = asyncio.create_task(um._communicate(proc, 30))
    # Let the task start and suspend inside the wait: cancelling a task that
    # has not started yet would skip the coroutine entirely (and leak the
    # process). The pidfile then confirms the child is really running.
    await asyncio.sleep(0)
    child_pid = await _wait_until_pidfile(pidfile)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proc.returncode is not None
    await _wait_until(lambda: not _pid_alive(child_pid))
    assert not _pid_alive(child_pid)


async def test_communicate_sigkill_when_sigterm_ignored(tmp_path, monkeypatch):
    """13. A process ignoring SIGTERM gets SIGKILL after the grace period."""
    monkeypatch.setattr(um, "KILL_GRACE_S", 0.2)
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "time.sleep(30)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    started = time.monotonic()
    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        await um._communicate(proc, 0.1)
    elapsed = time.monotonic() - started
    # It must have waited out the grace period before SIGKILL.
    assert 0.1 < elapsed < 2.0
    assert proc.returncode == -signal.SIGKILL


# ---------------------------------------------------------------------------
# 14: timeouts in _run_git / _run_uv / _run_ruff
# ---------------------------------------------------------------------------


@pytest.fixture
def hanging_bin(tmp_path, monkeypatch):
    """Put hanging git/uv/ruff stand-ins first on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("git", "uv", "ruff"):
        script = bin_dir / name
        script.write_text("#!/bin/sh\nsleep 30\n")
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")


async def test_run_git_timeout_returns_error_tuple(hanging_bin, tmp_path, monkeypatch):
    """14a. _run_git timeout: ("", "timed out after Ns", -1)."""
    monkeypatch.setattr(um, "GIT_TIMEOUT_S", 0.1)
    stdout, stderr, rc = await um._run_git("status", cwd=tmp_path)
    assert stdout == ""
    assert stderr == "timed out after 0.1s"
    assert rc == -1


async def test_run_uv_timeout_returns_minus_one(hanging_bin, tmp_path, monkeypatch):
    """14b. _run_uv timeout: -1."""
    monkeypatch.setattr(um, "UV_TIMEOUT_S", 0.1)
    rc = await um._run_uv("sync", cwd=tmp_path)
    assert rc == -1


async def test_run_ruff_timeout_returns_minus_one(hanging_bin, tmp_path, monkeypatch):
    """14c. _run_ruff timeout: -1."""
    monkeypatch.setattr(um, "RUFF_TIMEOUT_S", 0.1)
    rc = await um._run_ruff(cwd=tmp_path)
    assert rc == -1


# ---------------------------------------------------------------------------
# 15: concurrent applies
# ---------------------------------------------------------------------------


async def test_second_concurrent_apply_gets_in_progress(repo, monkeypatch):
    """15. Two simultaneous apply_update: one works, the other errors."""
    _origin, seed, work = repo
    _push_update(seed)
    sync_started = asyncio.Event()
    release_sync = asyncio.Event()

    async def slow_uv(*args, cwd=None):
        sync_started.set()
        await release_sync.wait()
        return 0

    mgr = _make_mgr(work, monkeypatch, uv=slow_uv)
    gen1 = mgr.apply_update()
    first = await gen1.__anext__()
    assert first["stage"] == "fetching"
    # First update is mid-flight, lock held.
    await _wait_event(sync_started)

    events2 = [event async for event in mgr.apply_update()]
    assert events2 == [{"stage": "error", "error": "update_in_progress"}]

    release_sync.set()
    rest = [event async for event in gen1]
    assert rest[-1]["stage"] == "restarting"
    await mgr._update_task


# ---------------------------------------------------------------------------
# 16: ruff is advisory
# ---------------------------------------------------------------------------


async def test_ruff_failure_does_not_block_update(repo, monkeypatch):
    """16. ruff failing (or timing out) never blocks the update."""
    _origin, seed, work = repo
    _push_update(seed)

    async def failing_ruff(cwd=None):
        return 1

    mgr = _make_mgr(work, monkeypatch, ruff=failing_ruff)
    events = [event async for event in mgr.apply_update()]
    stages = [e["stage"] for e in events]
    assert stages == ["fetching", "updating", "syncing", "checking", "restarting"]
    assert events[-1]["done"] is True


# ---------------------------------------------------------------------------
# R2-1: no rollback before the flag was written (step 4)
# ---------------------------------------------------------------------------


async def test_cancel_during_fetch_does_not_rollback(repo, monkeypatch):
    """R2-1. Cancelling during fetch must not roll back: nothing was touched
    yet and the local config.json changes were not saved, so a rollback would
    destroy them."""
    _origin, seed, work = repo
    _push_update(seed)
    prev_hash = _git(work, "rev-parse", "HEAD")
    local = b'{"v": 1, "local": true}\n'
    (work / "content" / "config.json").write_bytes(local)
    mgr = _make_mgr(work, monkeypatch)
    rollback_calls = _spy_rollback(monkeypatch, mgr)
    fetch_started = asyncio.Event()
    real_run_git = um._run_git

    async def hanging_fetch(*args, cwd=None, **kwargs):
        if args[0] == "fetch":
            fetch_started.set()
            await asyncio.Event().wait()  # hang until cancelled
        return await real_run_git(*args, cwd=cwd, **kwargs)

    monkeypatch.setattr(um, "_run_git", hanging_fetch)
    gen = mgr.apply_update()
    await _consume_until(gen, "fetching")
    await _wait_event(fetch_started)
    mgr._update_task.cancel()
    rest = await asyncio.wait_for(_drain(gen), 5)
    assert mgr._update_task.cancelled()
    errors = [e for e in rest if e["stage"] == "error"]
    assert len(errors) == 1
    assert rollback_calls == []
    assert _git(work, "rev-parse", "HEAD") == prev_hash
    assert (work / "content" / "config.json").read_bytes() == local
    assert not (work / ".update-state").exists()


async def test_fetch_exception_does_not_rollback(repo, monkeypatch):
    """R2-1. An exception during fetch: error event only, no rollback."""
    _origin, seed, work = repo
    _push_update(seed)
    prev_hash = _git(work, "rev-parse", "HEAD")
    local = b'{"v": 1, "local": true}\n'
    (work / "content" / "config.json").write_bytes(local)
    mgr = _make_mgr(work, monkeypatch)
    rollback_calls = _spy_rollback(monkeypatch, mgr)
    real_run_git = um._run_git

    async def boom_fetch(*args, cwd=None, **kwargs):
        if args[0] == "fetch":
            raise RuntimeError("fetch boom")
        return await real_run_git(*args, cwd=cwd, **kwargs)

    monkeypatch.setattr(um, "_run_git", boom_fetch)
    events = await asyncio.wait_for(_drain(mgr.apply_update()), 5)
    errors = [e for e in events if e["stage"] == "error"]
    assert len(errors) == 1
    assert errors[0]["error"] == "RuntimeError: fetch boom"
    assert rollback_calls == []
    assert _git(work, "rev-parse", "HEAD") == prev_hash
    assert (work / "content" / "config.json").read_bytes() == local
    assert not (work / ".update-state").exists()


async def test_rev_parse_exception_does_not_rollback(repo, monkeypatch):
    """R2-1. An exception during rev-parse: error event only, no rollback."""
    _origin, seed, work = repo
    _push_update(seed)
    prev_hash = _git(work, "rev-parse", "HEAD")
    local = b'{"v": 1, "local": true}\n'
    (work / "content" / "config.json").write_bytes(local)
    mgr = _make_mgr(work, monkeypatch)
    rollback_calls = _spy_rollback(monkeypatch, mgr)
    real_run_git = um._run_git

    async def boom_rev_parse(*args, cwd=None, **kwargs):
        if args[0] == "rev-parse":
            raise RuntimeError("rev-parse boom")
        return await real_run_git(*args, cwd=cwd, **kwargs)

    monkeypatch.setattr(um, "_run_git", boom_rev_parse)
    events = await asyncio.wait_for(_drain(mgr.apply_update()), 5)
    errors = [e for e in events if e["stage"] == "error"]
    assert len(errors) == 1
    assert errors[0]["error"] == "RuntimeError: rev-parse boom"
    assert rollback_calls == []
    assert _git(work, "rev-parse", "HEAD") == prev_hash
    assert (work / "content" / "config.json").read_bytes() == local
    assert not (work / ".update-state").exists()


# ---------------------------------------------------------------------------
# R2-2: git diff with an unexpected return code
# ---------------------------------------------------------------------------


async def test_diff_unexpected_rc_errors_without_touching(repo, monkeypatch):
    """R2-2. A git diff result other than 0/1 (timeout, error) must not be
    treated as "no local changes": error out without touching anything."""
    _origin, seed, work = repo
    _push_update(seed)
    prev_hash = _git(work, "rev-parse", "HEAD")
    local = b'{"v": 1, "local": true}\n'
    (work / "content" / "config.json").write_bytes(local)
    mgr = _make_mgr(work, monkeypatch)
    rollback_calls = _spy_rollback(monkeypatch, mgr)
    real_run_git = um._run_git

    async def broken_diff(*args, cwd=None, **kwargs):
        if args[0] == "diff":
            return ("", "diff exploded", 128)
        return await real_run_git(*args, cwd=cwd, **kwargs)

    monkeypatch.setattr(um, "_run_git", broken_diff)
    events = await asyncio.wait_for(_drain(mgr.apply_update()), 5)
    errors = [e for e in events if e["stage"] == "error"]
    assert len(errors) == 1
    assert "diff" in errors[0]["error"]
    assert rollback_calls == []
    assert _git(work, "rev-parse", "HEAD") == prev_hash
    assert (work / "content" / "config.json").read_bytes() == local
    assert not (work / ".update-state").exists()


# ---------------------------------------------------------------------------
# R2-3: the queue always gets a terminal sentinel
# ---------------------------------------------------------------------------


async def test_cancel_task_before_first_step_terminates_generator(repo, monkeypatch):
    """R2-3a. Cancelling the task before it ever runs must not leave the
    generator waiting forever: a done-callback sentinel ends it."""
    _origin, seed, work = repo
    _push_update(seed)
    mgr = _make_mgr(work, monkeypatch)
    real_create_task = asyncio.create_task

    def create_and_cancel(coro, **kwargs):
        task = real_create_task(coro, **kwargs)
        task.cancel()  # before the event loop ever runs the coroutine
        return task

    monkeypatch.setattr(um.asyncio, "create_task", create_and_cancel)
    gen = mgr.apply_update()
    drain = real_create_task(_drain(gen))
    events = await asyncio.wait_for(drain, 5)
    assert events == []
    assert mgr._update_task.cancelled()


async def test_second_cancel_during_rollback_terminates_generator(repo, monkeypatch):
    """R2-3b. A second cancellation during the rollback interrupts it; the
    generator must still terminate instead of waiting forever."""
    _origin, seed, work = repo
    _push_update(seed)
    forward_started = asyncio.Event()
    rollback_started = asyncio.Event()
    calls = 0

    async def hanging_uv(*args, cwd=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            forward_started.set()
            await asyncio.Event().wait()  # hang until cancelled
        rollback_started.set()
        await asyncio.Event().wait()  # hang until cancelled again

    mgr = _make_mgr(work, monkeypatch, uv=hanging_uv)
    gen = mgr.apply_update()
    await _consume_until(gen, "syncing")
    await _wait_event(forward_started)
    mgr._update_task.cancel()  # first cancel: rollback starts
    await _wait_event(rollback_started)
    mgr._update_task.cancel()  # second cancel: interrupts the rollback
    rest = await asyncio.wait_for(_drain(gen), 5)
    assert mgr._update_task.cancelled()
    assert rest == []  # the sentinel ended the generator without an event


# ---------------------------------------------------------------------------
# R2-4: children that ignore SIGTERM
# ---------------------------------------------------------------------------


async def test_sigkill_kills_child_ignoring_sigterm(tmp_path, monkeypatch):
    """R2-4. When the main process dies from SIGTERM but a child ignores it,
    the group is always SIGKILLed after the main process is gone."""
    monkeypatch.setattr(um, "KILL_GRACE_S", 2.0)
    pidfile = tmp_path / "child.pid"
    child_code = (
        "import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "time.sleep(30)"
    )
    script = f'{sys.executable} -c "{child_code}" & echo $! > {pidfile}; wait'
    proc = await asyncio.create_subprocess_exec(
        "sh",
        "-c",
        script,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    child_pid = await _wait_until_pidfile(pidfile)
    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        await um._communicate(proc, 0.1)
    # The main sh died from SIGTERM; the child ignored it and must have been
    # SIGKILLed anyway.
    await _wait_until(lambda: not _pid_alive(child_pid))
    assert not _pid_alive(child_pid)


# ---------------------------------------------------------------------------
# R2-5: error text of expected failures
# ---------------------------------------------------------------------------


async def test_uv_sync_failure_error_text_has_no_class_name(repo, monkeypatch):
    """R2-5. Expected failures show the historical text, without class name."""
    _origin, seed, work = repo
    _push_update(seed)
    calls = 0

    async def failing_uv(*args, cwd=None):
        nonlocal calls
        calls += 1
        return 1 if calls == 1 else 0  # forward fails, rollback sync ok

    mgr = _make_mgr(work, monkeypatch, uv=failing_uv)
    events = [event async for event in mgr.apply_update()]
    errors = [e for e in events if e["stage"] == "error"]
    assert len(errors) == 1
    assert errors[0]["error"] == "uv sync failed (rc=1)"


async def test_reset_failure_error_text_has_no_class_name(repo, monkeypatch):
    """R2-5. A failing reset shows the historical text, without class name."""
    _origin, seed, work = repo
    _push_update(seed)
    real_run_git = um._run_git

    async def failing_reset(*args, cwd=None, **kwargs):
        # Only the forward reset (to origin/main) fails; the rollback reset
        # (to the saved hash) runs for real and succeeds.
        if args[0] == "reset" and len(args) > 2 and args[2] == "origin/main":
            return ("", "reset exploded", 1)
        return await real_run_git(*args, cwd=cwd, **kwargs)

    monkeypatch.setattr(um, "_run_git", failing_reset)
    mgr = _make_mgr(work, monkeypatch)
    events = [event async for event in mgr.apply_update()]
    errors = [e for e in events if e["stage"] == "error"]
    assert len(errors) == 1
    assert errors[0]["error"] == "reset failed: reset exploded"
    # Rollback succeeded, so the flag is gone.
    assert not (work / ".update-state").exists()
