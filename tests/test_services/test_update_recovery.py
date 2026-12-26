"""T16: recovery of interrupted OTA updates — the program finishes the job.

Robots updated via GitHub never get ``storybot-rollback.sh`` or
``storybot.service`` updated, so every guarantee must live in the program and
work with the OLD boot script. These tests build REAL git repositories in
``tmp_path`` (two commits: old/new, tracked ``content/config.json`` with local
changes) and run the boot script FOR REAL with bash (substituting
``__INSTALL_DIR__``), parameterized with both scripts: the old one (frozen
fixture) and the current ``deploy/`` one.

A "boot" = boot script (optional timeout) + ``recover_interrupted_update``;
if the recovery raises SystemExit(1), the code on disk changed and systemd
restarts: another boot.
"""

import base64
import json
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from app.services import update_manager as um
from app.services.atomic_io import write_json_atomic
from app.services.update_manager import RealUpdateManager
from app.services.update_recovery import (
    clear_update_marks,
    recover_interrupted_update,
)

OLD_SCRIPT = Path("tests/fixtures/storybot-rollback-installed.sh")
CURRENT_SCRIPT = Path("deploy/storybot-rollback.sh")

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}

LOCAL_CONFIG = b'{"v": 1, "local": true}\n'


@pytest.fixture(autouse=True)
def _hang_guard():
    """Fail a stuck test after 30 s instead of blocking the whole suite."""

    def _abort(*_args):
        raise RuntimeError("test hung for 30 s")

    previous = signal.signal(signal.SIGALRM, _abort)
    signal.alarm(30)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, previous)


@pytest.fixture(params=["old", "current"], ids=["old-script", "current-script"])
def script(request) -> Path:
    """The boot script under test: the frozen old one or the current one."""
    return OLD_SCRIPT if request.param == "old" else CURRENT_SCRIPT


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


@pytest.fixture
def repo(tmp_path):
    """origin (bare) with two commits (old/new) + a work clone at the old one.

    The work clone carries local (uncommitted) changes to the tracked
    ``content/config.json`` — the settings that must survive every scenario.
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
    (seed / "version.txt").write_text("old\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "old")
    _git(seed, "branch", "-M", "main")
    _git(seed, "push", "origin", "main")
    (seed / "content" / "config.json").write_text('{"v": 2}\n')
    (seed / "version.txt").write_text("new\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "new")
    _git(seed, "push", "origin", "main")
    subprocess.run(
        ["git", "clone", str(origin), str(work)], check=True, capture_output=True
    )
    old_hash = _git(seed, "rev-parse", "HEAD~1")
    new_hash = _git(seed, "rev-parse", "HEAD")
    _git(work, "reset", "--hard", old_hash)
    (work / "content" / "config.json").write_bytes(LOCAL_CONFIG)
    return origin, seed, work, old_hash, new_hash


@pytest.fixture
def fake_uv(tmp_path, monkeypatch) -> Path:
    """A fake ``uv`` on PATH: logs every call, can fail or hang on demand.

    ``FAKE_UV_MODE=ok`` (default) exits 0 and logs a completion line;
    ``fail`` exits 1; ``hang`` sleeps forever (killed by the test to simulate
    a power cut mid-sync). Returns the uv binary path; the log lives at
    ``tmp_path / "uv.log"``.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "uv.log"
    uv = bin_dir / "uv"
    uv.write_text(
        "#!/bin/bash\n"
        f'echo "uv sync" >> "{log}"\n'
        'mode="${FAKE_UV_MODE:-ok}"\n'
        'if [[ "$mode" == "fail" ]]; then exit 1; fi\n'
        'if [[ "$mode" == "hang" ]]; then sleep 300; fi\n'
        f'echo "uv sync done" >> "{log}"\n'
        "exit 0\n"
    )
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    return uv


def _uv_log(tmp_path: Path) -> str:
    """The fake uv's log content ("" when it never ran)."""
    log = tmp_path / "uv.log"
    return log.read_text() if log.exists() else ""


def _write_journal(
    repo_dir: Path, prev_hash: str, config: bytes | None, tries: int = 0
):
    """Write the .update-journal exactly as the program does."""
    config_b64 = (
        base64.b64encode(config).decode("ascii") if config is not None else None
    )
    write_json_atomic(
        repo_dir / ".update-journal",
        {"prev_hash": prev_hash, "config_b64": config_b64, "tries": tries},
    )


def _write_mark(repo_dir: Path, state: str, prev_hash: str):
    """Write the .update-state mark exactly as the program does."""
    write_json_atomic(
        repo_dir / ".update-state", {"state": state, "prev_hash": prev_hash}
    )


def _read_mark(repo_dir: Path) -> dict | None:
    path = repo_dir / ".update-state"
    if not path.exists():
        return None
    return json.loads(path.read_text())


def _run_script(
    script_src: Path,
    repo_dir: Path,
    tmp_path: Path,
    timeout: float | None = None,
) -> int | None:
    """Run the boot script for real with __INSTALL_DIR__ substituted.

    Returns the exit code, or None when the script had to be killed after
    ``timeout`` seconds (simulating systemd's TimeoutStartSec). The script
    runs in its own process group so the kill reaches the uv it spawned.
    """
    text = script_src.read_text().replace("__INSTALL_DIR__", str(repo_dir))
    runner = tmp_path / "rollback-run.sh"
    runner.write_text(text)
    proc = subprocess.Popen(
        ["bash", str(runner)],
        cwd=repo_dir,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        return None


def _boot(
    script_src: Path,
    repo_dir: Path,
    tmp_path: Path,
    max_boots: int = 6,
    timeout: float | None = 15,
) -> int:
    """One boot = script + recover_interrupted_update; SystemExit → next boot.

    Returns the number of boots performed. Raises if the robot never settles
    (that would be an infinite recovery loop).
    """
    boots = 0
    for _ in range(max_boots):
        boots += 1
        _run_script(script_src, repo_dir, tmp_path, timeout=timeout)
        try:
            recover_interrupted_update(repo_dir)
        except SystemExit:
            continue
        return boots
    raise AssertionError(f"robot never settled after {max_boots} boots")


def _cut_uv_mid_sync(work: Path, fake_uv: Path, tmp_path: Path, monkeypatch) -> None:
    """Start a fake uv sync and kill it: the power cut mid-sync."""
    monkeypatch.setenv("FAKE_UV_MODE", "hang")
    proc = subprocess.Popen(
        [str(fake_uv), "sync"],
        cwd=work,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    log = tmp_path / "uv.log"
    deadline = time.monotonic() + 5
    while not log.exists() or "uv sync" not in log.read_text():
        if time.monotonic() > deadline:
            raise AssertionError("fake uv never started")
        time.sleep(0.01)
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    monkeypatch.setenv("FAKE_UV_MODE", "ok")


def _simulate_cut_after_reset(work: Path, old_hash: str) -> None:
    """The update got as far as the reset: new code on disk, config restored."""
    _git(work, "reset", "--hard", "origin/main")
    (work / "content" / "config.json").write_bytes(LOCAL_CONFIG)


def _assert_settled(work: Path, tmp_path: Path) -> None:
    """Old code, local config intact, a completed uv sync, no marks left."""
    assert (work / "version.txt").read_text() == "old\n"
    assert (work / "content" / "config.json").read_bytes() == LOCAL_CONFIG
    assert "uv sync done" in _uv_log(tmp_path)
    assert not (work / ".update-state").exists()
    assert not (work / ".update-journal").exists()


# ---------------------------------------------------------------------------
# 1-3: power cut between the reset and the end of uv sync
# ---------------------------------------------------------------------------


def test_cut_between_reset_and_sync_end(repo, fake_uv, script, tmp_path, monkeypatch):
    """1. Cut after the reset: the robot boots old code with its config."""
    _origin, _seed, work, old_hash, _new = repo
    _write_journal(work, old_hash, LOCAL_CONFIG)
    _write_mark(work, "attempted", old_hash)
    _simulate_cut_after_reset(work, old_hash)
    _cut_uv_mid_sync(work, fake_uv, tmp_path, monkeypatch)

    boots = _boot(script, work, tmp_path)
    assert boots == 2  # first boot recovers (SystemExit), second settles
    _assert_settled(work, tmp_path)


def test_cut_with_orphan_index_lock(repo, fake_uv, script, tmp_path, monkeypatch):
    """2. Same cut, plus a stale .git/index.lock blocking the reset."""
    _origin, _seed, work, old_hash, _new = repo
    _write_journal(work, old_hash, LOCAL_CONFIG)
    _write_mark(work, "attempted", old_hash)
    _simulate_cut_after_reset(work, old_hash)
    _cut_uv_mid_sync(work, fake_uv, tmp_path, monkeypatch)
    (work / ".git" / "index.lock").write_text("")

    _boot(script, work, tmp_path)
    _assert_settled(work, tmp_path)
    assert not (work / ".git" / "index.lock").exists()


def test_cut_with_corrupt_index(repo, fake_uv, script, tmp_path, monkeypatch):
    """3. Same cut, plus a .git/index corrupted by the power cut."""
    _origin, _seed, work, old_hash, _new = repo
    _write_journal(work, old_hash, LOCAL_CONFIG)
    _write_mark(work, "attempted", old_hash)
    _simulate_cut_after_reset(work, old_hash)
    _cut_uv_mid_sync(work, fake_uv, tmp_path, monkeypatch)
    (work / ".git" / "index").write_text("garbage not an index")

    _boot(script, work, tmp_path)
    _assert_settled(work, tmp_path)


# ---------------------------------------------------------------------------
# 4: the boot script is killed mid uv sync — the program finishes the job
# ---------------------------------------------------------------------------


def test_script_killed_mid_sync_program_finishes(
    repo, fake_uv, script, tmp_path, monkeypatch
):
    """4. systemd kills the script during its uv sync; recovery completes it."""
    _origin, _seed, work, old_hash, _new = repo
    _write_journal(work, old_hash, LOCAL_CONFIG)
    _write_mark(work, "attempted", old_hash)
    _simulate_cut_after_reset(work, old_hash)

    # Boot 1: the script hangs in uv sync and gets killed (old TimeoutStartSec).
    monkeypatch.setenv("FAKE_UV_MODE", "hang")
    assert _run_script(script, work, tmp_path, timeout=2) is None
    # The flag is already gone and the reset done, but the sync never ended.
    assert not (work / ".update-state").exists()
    assert "uv sync done" not in _uv_log(tmp_path)

    # The program finishes the job, then SystemExit restarts the process.
    monkeypatch.setenv("FAKE_UV_MODE", "ok")
    with pytest.raises(SystemExit):
        recover_interrupted_update(work)

    # Boot 2: nothing left to do.
    _run_script(script, work, tmp_path, timeout=15)
    recover_interrupted_update(work)
    _assert_settled(work, tmp_path)


# ---------------------------------------------------------------------------
# 5: a good update — first boot, clear marks, second boot does nothing
# ---------------------------------------------------------------------------


def test_good_update_first_boot_then_clear(
    repo, fake_uv, script, tmp_path, monkeypatch
):
    """5. Successful update: new code + local config; after clear_update_marks
    nothing remains and the next boot is a no-op."""
    _origin, _seed, work, old_hash, _new = repo
    _write_journal(work, old_hash, LOCAL_CONFIG)
    _write_mark(work, "pending", old_hash)
    _git(work, "reset", "--hard", "origin/main")
    (work / "content" / "config.json").write_bytes(LOCAL_CONFIG)

    boots = _boot(script, work, tmp_path)
    assert boots == 1  # journal + mark: normal first boot, nothing to recover
    assert (work / "version.txt").read_text() == "new\n"
    assert (work / "content" / "config.json").read_bytes() == LOCAL_CONFIG

    # The app confirms the boot and clears mark + journal (mark first).
    assert clear_update_marks(work) is True
    assert not (work / ".update-state").exists()
    assert not (work / ".update-journal").exists()

    # Next boot: no mark, no journal — the script and the program do nothing.
    boots = _boot(script, work, tmp_path)
    assert boots == 1
    assert (work / "version.txt").read_text() == "new\n"
    assert (work / "content" / "config.json").read_bytes() == LOCAL_CONFIG


# ---------------------------------------------------------------------------
# 6: the new version never boots — the robot ends up on the old code
# ---------------------------------------------------------------------------


def test_new_version_never_boots_rolls_back(
    repo, fake_uv, script, tmp_path, monkeypatch
):
    """6. Second boot without clear_update_marks: old code + local config."""
    _origin, _seed, work, old_hash, _new = repo
    _write_journal(work, old_hash, LOCAL_CONFIG)
    _write_mark(work, "pending", old_hash)
    _git(work, "reset", "--hard", "origin/main")
    (work / "content" / "config.json").write_bytes(LOCAL_CONFIG)

    # Boot 1: script flips pending -> attempted; program does nothing.
    _run_script(script, work, tmp_path, timeout=15)
    recover_interrupted_update(work)
    assert _read_mark(work) == {"state": "attempted", "prev_hash": old_hash}

    # The new version crashes at boot: the app never clears the marks.
    # Boot 2: script rolls back; the program finishes the job.
    boots = _boot(script, work, tmp_path)
    assert boots == 2
    _assert_settled(work, tmp_path)


# ---------------------------------------------------------------------------
# 7: uv sync always fails — at most 3 tries, then boot anyway
# ---------------------------------------------------------------------------


def test_uv_sync_always_fails_gives_up_after_3_tries(
    repo, fake_uv, script, tmp_path, monkeypatch
):
    """7. A failing uv sync is retried at most 3 times, then the robot boots."""
    _origin, _seed, work, old_hash, _new = repo
    _write_journal(work, old_hash, LOCAL_CONFIG)
    _simulate_cut_after_reset(work, old_hash)
    monkeypatch.setenv("FAKE_UV_MODE", "fail")

    boots = 0
    for _ in range(10):
        boots += 1
        _run_script(script, work, tmp_path, timeout=15)
        try:
            recover_interrupted_update(work)
        except SystemExit:
            continue
        break
    assert boots == 4  # 3 failed tries + the boot that gives up

    # At most 3 sync attempts, then it boots with the config restored and no
    # journal — never an infinite loop.
    assert _uv_log(tmp_path).count("uv sync\n") == 3
    assert (work / "content" / "config.json").read_bytes() == LOCAL_CONFIG
    assert not (work / ".update-journal").exists()
    assert not (work / ".update-state").exists()


# ---------------------------------------------------------------------------
# 8: cut between writing the journal and the mark
# ---------------------------------------------------------------------------


def test_cut_between_journal_and_mark(repo, fake_uv, script, tmp_path, monkeypatch):
    """8. Journal written, mark not yet: same outcome as case 1."""
    _origin, _seed, work, old_hash, _new = repo
    _write_journal(work, old_hash, LOCAL_CONFIG)
    # No mark: the reset never happened, the old code is still on disk.
    _cut_uv_mid_sync(work, fake_uv, tmp_path, monkeypatch)

    boots = _boot(script, work, tmp_path)
    assert boots == 2
    _assert_settled(work, tmp_path)


# ---------------------------------------------------------------------------
# Extras: cost, robustness, liveness, program/script agreement
# ---------------------------------------------------------------------------


def test_no_journal_no_subprocess(repo, tmp_path, monkeypatch):
    """The normal case costs one exists() — no subprocess is ever spawned."""
    _origin, _seed, work, _old, _new = repo

    def _boom(*args, **kwargs):
        raise AssertionError("recovery spawned a subprocess without a journal")

    import app.services.update_recovery as ur

    monkeypatch.setattr(ur.subprocess, "run", _boom)
    assert recover_interrupted_update(work) is None


def test_unreadable_journal_does_not_block_boot(repo, tmp_path):
    """A garbage journal is dropped and the boot continues."""
    _origin, _seed, work, _old, _new = repo
    (work / ".update-journal").write_text("not json at all {{{")

    assert recover_interrupted_update(work) is None
    assert not (work / ".update-journal").exists()


def test_live_git_process_keeps_index_lock(repo, tmp_path, monkeypatch):
    """A stale-looking index.lock is NOT removed while a git process lives."""
    import app.services.update_recovery as ur

    _origin, _seed, work, old_hash, _new = repo
    lock = work / ".git" / "index.lock"
    lock.write_text("")

    # Processes named "git" (the kernel names a script after its file) that
    # block on stdin until killed: one in the repo, one somewhere else.
    fake_git = tmp_path / "fakebin" / "git"
    fake_git.parent.mkdir()
    fake_git.write_text("#!/bin/sh\nread _\n")
    fake_git.chmod(0o755)
    proc, elsewhere = (
        subprocess.Popen([str(fake_git)], cwd=cwd, stdin=subprocess.PIPE)
        for cwd in (work, tmp_path)
    )
    deadline = time.monotonic() + 5
    for p in (proc, elsewhere):
        while Path(f"/proc/{p.pid}/comm").read_text().strip() != "git":
            assert time.monotonic() < deadline, "fake git never started"
            time.sleep(0.01)
    try:
        # The reset cannot run with the lock in place, and the lock stays.
        assert ur._reset_to_prev(work, old_hash) is False
        assert lock.exists()
    finally:
        proc.kill()
        proc.wait()

    # Once it is gone the lock is removed and the reset works, even with a
    # git process alive in some other directory.
    try:
        assert ur._reset_to_prev(work, old_hash) is True
        assert not lock.exists()
    finally:
        elsewhere.kill()
        elsewhere.wait()


def test_config_restored_even_if_reset_fails(repo, fake_uv, monkeypatch):
    """A failed reset must not leave the robot without its local settings."""
    import app.services.update_recovery as ur

    _origin, _seed, work, old_hash, _new = repo
    _write_journal(work, old_hash, LOCAL_CONFIG)
    _git(work, "reset", "--hard", "origin/main")  # config.json is factory now
    monkeypatch.setattr(ur, "_reset_to_prev", lambda *_: False)

    with pytest.raises(SystemExit):
        recover_interrupted_update(work)
    assert (work / "content" / "config.json").read_bytes() == LOCAL_CONFIG
    assert (work / ".update-journal").exists()  # retried on the next boot


async def test_run_update_mark_states_during_update(repo, monkeypatch):
    """_run_update leaves "attempted" during reset and sync, "pending" at the
    restart call."""
    _origin, _seed, work, old_hash, _new = repo
    observed: dict = {}
    real_run_git = um._run_git

    async def spy_git(*args, cwd=None, **kwargs):
        if args[0] == "reset" and "at_reset" not in observed:
            observed["at_reset"] = _read_mark(work)
        return await real_run_git(*args, cwd=cwd, **kwargs)

    async def spy_uv(*args, cwd=None):
        observed["at_sync"] = _read_mark(work)
        return 0

    async def restart():
        observed["at_restart"] = _read_mark(work)

    monkeypatch.setattr(um, "_run_git", spy_git)
    monkeypatch.setattr(um, "_run_uv", spy_uv)
    mgr = RealUpdateManager()
    mgr._repo_dir = work
    monkeypatch.setattr(mgr, "_trigger_restart", restart)
    events = [event async for event in mgr.apply_update()]
    assert events[-1]["stage"] == "restarting"
    # work sits at the old commit: prev_hash is the old hash.
    assert observed["at_reset"] == {"state": "attempted", "prev_hash": old_hash}
    assert observed["at_sync"] == {"state": "attempted", "prev_hash": old_hash}
    assert observed["at_restart"] == {"state": "pending", "prev_hash": old_hash}


async def test_existing_journal_prev_hash_is_kept(repo, monkeypatch):
    """A journal from a half-finished rollback wins over HEAD (which may be
    the broken version)."""
    _origin, _seed, work, old_hash, _new = repo
    _git(work, "reset", "--hard", "origin/main")  # HEAD is now the new version
    _write_journal(work, old_hash, LOCAL_CONFIG, tries=2)

    async def _ok_uv(*args, cwd=None):
        return 0

    async def _ok_restart():
        return None

    monkeypatch.setattr(um, "_run_uv", _ok_uv)
    mgr = RealUpdateManager()
    mgr._repo_dir = work
    monkeypatch.setattr(mgr, "_trigger_restart", _ok_restart)
    events = [event async for event in mgr.apply_update()]
    assert events[-1]["stage"] == "restarting"
    # The mark keeps the journal's prev_hash, not HEAD.
    assert _read_mark(work) == {"state": "pending", "prev_hash": old_hash}
    # The journal is rewritten fresh (tries back to 0).
    journal = json.loads((work / ".update-journal").read_text())
    assert journal["tries"] == 0
    assert journal["prev_hash"] == old_hash


async def test_old_script_understands_program_marks(repo, fake_uv, tmp_path):
    """Compatibility: a mark and a journal written by the program are
    understood by the OLD boot script (pending -> attempted -> rollback)."""
    _origin, _seed, work, old_hash, _new = repo

    async def _ok_uv(*args, cwd=None):
        return 0

    async def _ok_restart():
        return None

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(um, "_run_uv", _ok_uv)
        mgr = RealUpdateManager()
        mgr._repo_dir = work
        monkeypatch.setattr(mgr, "_trigger_restart", _ok_restart)
        events = [event async for event in mgr.apply_update()]
        assert events[-1]["stage"] == "restarting"
    finally:
        monkeypatch.undo()

    # The program left "pending" with the old hash: the old script flips it
    # to "attempted" on the first start...
    assert _read_mark(work) == {"state": "pending", "prev_hash": old_hash}
    _run_script(OLD_SCRIPT, work, tmp_path, timeout=15)
    assert _read_mark(work) == {"state": "attempted", "prev_hash": old_hash}

    # ...and rolls back on the next start if the new version never confirmed.
    _run_script(OLD_SCRIPT, work, tmp_path, timeout=15)
    assert not (work / ".update-state").exists()
    assert _git(work, "rev-parse", "HEAD") == old_hash
