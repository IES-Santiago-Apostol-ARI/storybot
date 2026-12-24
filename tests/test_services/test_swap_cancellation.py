"""Tests for swap cancellation (T06): an interrupted cover must never leave
llama-server dead, and a caller that leaves must not cancel the swap.

PELIGRO: no test may run sudo/systemctl or a real image process. Every test
replaces ``app.services.swap_orchestrator.asyncio.create_subprocess_exec`` and
the llama health helpers with doubles that record the order of kill/wait/launch.
"""

import asyncio
import gc
import json
import weakref
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services.swap_orchestrator import SwapOrchestrator

# tests/conftest.py stubs SwapOrchestrator.generate_cover_for_story and
# ensure_llama_running for every suite EXCEPT test_swap_orchestrator. This file
# exercises the REAL methods, so capture them at import time (before the
# function-scoped stub runs) and restore them around each test below.
_REAL_GENERATE_COVER = SwapOrchestrator.generate_cover_for_story
_REAL_ENSURE_LLAMA = SwapOrchestrator.ensure_llama_running

GOOD_OUTPUT = json.dumps(
    {
        "status": "ok",
        "preview": "/tmp/cover-preview.png",
        "print": "/tmp/cover-print.png",
        "gen_seconds": 1.0,
    }
).encode()


class FakeProc:
    """Subprocess double recording kill/wait/communicate order into *log*.

    ``gate`` blocks communicate() until set so a test can cancel at a precise
    point. ``returncode`` stays None until the process is reaped, mirroring
    asyncio.Process. ``kill_error`` makes kill() raise (e.g. ProcessLookupError).
    """

    def __init__(
        self,
        name,
        log,
        gate=None,
        wait_gate=None,
        returncode=0,
        stdout=b"",
        stderr=b"",
    ):
        self.name = name
        self.log = log
        self._gate = gate
        self._wait_gate = wait_gate
        self._returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = None
        self.kill_error = None
        self.comm_started = asyncio.Event()
        self.done = asyncio.Event()
        self.wait_started = asyncio.Event()

    def _reap(self):
        if self.returncode is None:
            self.returncode = self._returncode

    def kill(self):
        self.log.append((self.name, "kill"))
        if self.kill_error is not None:
            raise self.kill_error

    async def wait(self):
        self.log.append((self.name, "wait"))
        self.wait_started.set()
        if self._wait_gate is not None:
            await self._wait_gate.wait()
        self._reap()

    async def communicate(self, input=None):
        self.log.append((self.name, "communicate"))
        self.comm_started.set()
        if self._gate is not None:
            await self._gate.wait()
        self._reap()
        self.done.set()
        return (self._stdout, self._stderr)


class KillReleasesWaitProc(FakeProc):
    """wait() blocks until kill() has been called.

    Models a process that only exits once signalled, so the
    SYSTEMCTL_TIMEOUT_S path in _start_llama_server is actually hit: the
    first wait() times out, then _kill_and_reap's kill() releases the
    second wait().
    """

    def __init__(self, name, log, **kwargs):
        super().__init__(name, log, **kwargs)
        self._killed = asyncio.Event()

    def kill(self):
        # Set BEFORE super().kill() so a kill_error (e.g. PermissionError)
        # still lets the bounded reap wait finish.
        self._killed.set()
        super().kill()

    async def wait(self):
        self.log.append((self.name, "wait"))
        self.wait_started.set()
        await self._killed.wait()
        self._reap()


class ExecFactory:
    """Stands in for asyncio.create_subprocess_exec; hands out procs by kind.

    Records every launch (kind + command) in ``launches`` and appends a
    ``(kind, "launch")`` entry to the shared ``log`` so ordering assertions can
    interleave launches with kill/wait actions.
    """

    def __init__(self, log, *, stop=None, worker=None, start=None):
        self.log = log
        self._procs = {"stop": stop, "worker": worker, "start": start}
        self.launches = []

    async def __call__(self, *cmd, **kwargs):
        if "stop" in cmd:
            kind = "stop"
        elif "start" in cmd:
            kind = "start"
        else:
            kind = "worker"
        self.launches.append(kind)
        self.log.append((kind, "launch"))
        proc = self._procs[kind]
        if proc is None:
            raise AssertionError(f"unexpected {kind} launch: {cmd}")
        return proc


def _idx(log, name, action):
    for i, (n, a) in enumerate(log):
        if n == name and a == action:
            return i
    return -1


async def _wait_until(cond, timeout=5.0):
    """Poll *cond* until true (bounded). Used only for lock-release waits,
    where no natural event exists."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        if loop.time() > deadline:
            raise AssertionError("condition not met within timeout")
        await asyncio.sleep(0.005)


@pytest.fixture(autouse=True)
def _fast_settle(monkeypatch):
    """Keep the memory-settle delay tiny so tests stay fast (<2 s each)."""
    monkeypatch.setattr("app.services.swap_orchestrator.MEM_SETTLE_S", 0.05)


@pytest.fixture(autouse=True)
def _use_real_swap_methods():
    """Undo the conftest method stubs so we test the real swap cycle.

    Runs after the conftest autouse stub (module fixtures are set up after
    conftest ones), restoring the real methods captured at import time. The
    conftest monkeypatch teardown also restores the real methods, so the end
    state is correct either way.
    """
    SwapOrchestrator.generate_cover_for_story = _REAL_GENERATE_COVER
    SwapOrchestrator.ensure_llama_running = _REAL_ENSURE_LLAMA
    yield


@pytest.fixture
def orchestrator():
    return SwapOrchestrator()


@pytest.fixture
def health():
    """Patch both llama health helpers; tests tune the return values."""
    healthy = AsyncMock(return_value=False)
    wait = AsyncMock(return_value=True)
    with (
        patch("app.services.swap_orchestrator._llama_is_healthy", new=healthy),
        patch("app.services.swap_orchestrator._wait_for_llama_health", new=wait),
    ):
        yield SimpleNamespace(healthy=healthy, wait=wait)


def _patch_exec(factory):
    return patch(
        "app.services.swap_orchestrator.asyncio.create_subprocess_exec", new=factory
    )


# --- 1. (*) Cancel the CALLER with the image process running: the swap task
# keeps going, nothing is killed, the result is produced, llama starts once.
async def test_cancel_caller_with_worker_running(orchestrator, health):
    log = []
    worker_gate = asyncio.Event()
    stop = FakeProc("stop", log)
    worker = FakeProc("worker", log, gate=worker_gate, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        caller = asyncio.create_task(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1)
        )
        await asyncio.wait_for(worker.comm_started.wait(), 5)
        inner = next(iter(orchestrator._cover_tasks))
        caller.cancel()
        worker_gate.set()
        result = await asyncio.wait_for(inner, 5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)

    # The swap completed on its own and produced the result.
    assert result[0] is not None and result[1] is not None
    # Nothing was killed.
    assert ("stop", "kill") not in log
    assert ("worker", "kill") not in log
    # llama-server started exactly once.
    assert factory.launches.count("start") == 1


# --- 2. (*) Same, cancelling during `systemctl stop` and during MEM_SETTLE_S.
async def test_cancel_caller_during_stop(orchestrator, health):
    log = []
    stop_gate = asyncio.Event()
    stop = FakeProc("stop", log, gate=stop_gate)
    worker = FakeProc("worker", log, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        caller = asyncio.create_task(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1)
        )
        await asyncio.wait_for(stop.comm_started.wait(), 5)
        inner = next(iter(orchestrator._cover_tasks))
        caller.cancel()
        stop_gate.set()
        result = await asyncio.wait_for(inner, 5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)

    assert result[0] is not None
    assert factory.launches.count("start") == 1
    # The stop finished on its own; it was not killed.
    assert ("stop", "kill") not in log


async def test_cancel_caller_during_settle(orchestrator, health, monkeypatch):
    monkeypatch.setattr("app.services.swap_orchestrator.MEM_SETTLE_S", 1.0)
    log = []
    stop = FakeProc("stop", log)
    worker = FakeProc("worker", log, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        caller = asyncio.create_task(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1)
        )
        # Stop finished -> the swap is now inside the MEM_SETTLE_S sleep.
        await asyncio.wait_for(stop.done.wait(), 5)
        inner = next(iter(orchestrator._cover_tasks))
        caller.cancel()
        result = await asyncio.wait_for(inner, 5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)

    assert result[0] is not None
    assert factory.launches.count("start") == 1


# --- 3. (*) Cancel the TASK during `systemctl stop`: kill+wait that process,
# then start llama once. The image process is never launched.
async def test_cancel_task_during_stop(orchestrator, health):
    log = []
    stop_gate = asyncio.Event()
    stop = FakeProc("stop", log, gate=stop_gate)
    worker = FakeProc("worker", log, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        caller = asyncio.create_task(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1)
        )
        await asyncio.wait_for(stop.comm_started.wait(), 5)
        inner = next(iter(orchestrator._cover_tasks))
        inner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(inner, 5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)

    # The hung stop was killed and waited, then llama started.
    assert _idx(log, "stop", "kill") >= 0
    assert _idx(log, "stop", "kill") < _idx(log, "stop", "wait")
    assert factory.launches.count("start") == 1
    # The image process was never launched.
    assert "worker" not in factory.launches


# --- 4. (*) Cancel the TASK during the settle wait: llama starts once, no
# image process.
async def test_cancel_task_during_settle(orchestrator, health, monkeypatch):
    monkeypatch.setattr("app.services.swap_orchestrator.MEM_SETTLE_S", 1.0)
    log = []
    stop = FakeProc("stop", log)
    worker = FakeProc("worker", log, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        caller = asyncio.create_task(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1)
        )
        await asyncio.wait_for(stop.done.wait(), 5)
        inner = next(iter(orchestrator._cover_tasks))
        inner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(inner, 5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)

    assert factory.launches.count("start") == 1
    assert "worker" not in factory.launches
    # The stop already finished; it was not killed.
    assert ("stop", "kill") not in log


# --- 5. (*) Cancel the TASK with the image process running: exact order
# kill -> wait -> start.
async def test_cancel_task_with_worker_running_order(orchestrator, health):
    log = []
    worker_gate = asyncio.Event()
    stop = FakeProc("stop", log)
    worker = FakeProc("worker", log, gate=worker_gate, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        caller = asyncio.create_task(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1)
        )
        await asyncio.wait_for(worker.comm_started.wait(), 5)
        inner = next(iter(orchestrator._cover_tasks))
        inner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(inner, 5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)

    kill_i = _idx(log, "worker", "kill")
    wait_i = _idx(log, "worker", "wait")
    start_i = _idx(log, "start", "launch")
    assert kill_i >= 0 and wait_i >= 0 and start_i >= 0
    assert kill_i < wait_i < start_i
    assert factory.launches.count("start") == 1


# --- 6. After each case the lock is free and a new swap works.
async def _assert_lock_free_and_new_swap_works(orchestrator):
    await _wait_until(lambda: not orchestrator._lock.locked())
    log = []
    stop = FakeProc("stop", log)
    worker = FakeProc("worker", log, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)
    with _patch_exec(factory):
        result = await asyncio.wait_for(
            orchestrator.generate_cover_for_story("new", "p", "n", 1), 5
        )
    assert result[0] is not None and result[1] is not None
    assert not orchestrator._lock.locked()


async def test_lock_free_and_new_swap_after_caller_cancel(orchestrator, health):
    log = []
    worker_gate = asyncio.Event()
    stop = FakeProc("stop", log)
    worker = FakeProc("worker", log, gate=worker_gate, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        caller = asyncio.create_task(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1)
        )
        await asyncio.wait_for(worker.comm_started.wait(), 5)
        caller.cancel()
        worker_gate.set()
        await asyncio.wait_for(next(iter(orchestrator._cover_tasks)), 5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)

    await _assert_lock_free_and_new_swap_works(orchestrator)


async def test_lock_free_and_new_swap_after_task_cancel(orchestrator, health):
    log = []
    worker_gate = asyncio.Event()
    stop = FakeProc("stop", log)
    worker = FakeProc("worker", log, gate=worker_gate, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        caller = asyncio.create_task(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1)
        )
        await asyncio.wait_for(worker.comm_started.wait(), 5)
        inner = next(iter(orchestrator._cover_tasks))
        inner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(inner, 5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)

    await _assert_lock_free_and_new_swap_works(orchestrator)


# --- 7. (*) During recovery the lock is still held: another cover is dropped
# and ensure_llama_running waits for the swap to finish.
async def test_lock_held_during_recovery(orchestrator, health):
    health.healthy.return_value = True  # ensure_llama_running just re-checks health
    log = []
    worker_gate = asyncio.Event()
    start_gate = asyncio.Event()
    stop = FakeProc("stop", log)
    worker = FakeProc("worker", log, gate=worker_gate, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log, wait_gate=start_gate)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        caller = asyncio.create_task(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1)
        )
        await asyncio.wait_for(worker.comm_started.wait(), 5)
        inner = next(iter(orchestrator._cover_tasks))
        # Cancel the task -> recovery (finally) starts; gate the llama start so
        # we can observe the lock while recovery is still running.
        inner.cancel()
        await asyncio.wait_for(start.wait_started.wait(), 5)

        # The lock is still held during recovery.
        assert orchestrator._lock.locked()

        # A second cover is dropped on busy.
        dropped = await asyncio.wait_for(
            orchestrator.generate_cover_for_story("s2", "p", "n", 2), 5
        )
        assert dropped == (None, None, None)

        # ensure_llama_running waits for the swap instead of racing it.
        ensure_task = asyncio.create_task(orchestrator.ensure_llama_running())
        await asyncio.sleep(0)
        assert not ensure_task.done()

        # Let recovery finish.
        start_gate.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(inner, 5)
        ok = await asyncio.wait_for(ensure_task, 5)
        assert ok is True
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)

    await _wait_until(lambda: not orchestrator._lock.locked())


# --- 8. Task cancelled before its first step -> lock free.
async def test_task_cancelled_before_first_step_releases_lock(orchestrator, health):
    log = []
    stop = FakeProc("stop", log)
    worker = FakeProc("worker", log, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        caller = asyncio.create_task(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1)
        )
        # Let the caller create the inner task but not run its first step.
        await asyncio.sleep(0)
        inner = next(iter(orchestrator._cover_tasks))
        inner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(inner, 5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)

    await _wait_until(lambda: not orchestrator._lock.locked())
    # Nothing was launched: the task never ran.
    assert factory.launches == []


# --- 9. Two simultaneous calls -> one swap; the other gets (None, None, None).
async def test_two_simultaneous_calls_one_swap(orchestrator, health, capsys):
    log = []
    stop = FakeProc("stop", log)
    worker = FakeProc("worker", log, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        r1, r2 = await asyncio.wait_for(
            asyncio.gather(
                orchestrator.generate_cover_for_story("s1", "p", "n", 1),
                orchestrator.generate_cover_for_story("s2", "p", "n", 2),
            ),
            5,
        )

    results = (r1, r2)
    successes = [r for r in results if r[0] is not None]
    drops = [r for r in results if r == (None, None, None)]
    assert len(successes) == 1
    assert len(drops) == 1
    # Exactly one swap ran.
    assert factory.launches.count("stop") == 1
    assert factory.launches.count("worker") == 1
    assert factory.launches.count("start") == 1
    assert "cover_dropped_busy" in capsys.readouterr().err


# --- 10. (*) The caller leaves and the swap ends in LlamaRelaunchError -> no
# "never retrieved" warning (loop exception handler silent after gc.collect()).
async def test_caller_gone_relaunch_error_no_never_retrieved(orchestrator, health):
    health.wait.return_value = False  # health check fails -> LlamaRelaunchError
    log = []
    worker_gate = asyncio.Event()
    stop = FakeProc("stop", log)
    worker = FakeProc("worker", log, gate=worker_gate, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    loop = asyncio.get_running_loop()
    reported = []
    old_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda lp, ctx: reported.append(ctx))
    try:
        with _patch_exec(factory):
            caller = asyncio.create_task(
                orchestrator.generate_cover_for_story("s1", "p", "n", 1)
            )
            await asyncio.wait_for(worker.comm_started.wait(), 5)
            inner = next(iter(orchestrator._cover_tasks))
            task_ref = weakref.ref(inner)
            caller.cancel()  # nobody will await the swap's outcome
            worker_gate.set()
            # Wait for the swap task to finish WITHOUT retrieving its exception.
            await asyncio.wait_for(asyncio.wait([inner], timeout=5), 6)
            # Let the done-callback run: it clears _cover_tasks and retrieves
            # the exception via task.exception().
            await _wait_until(lambda: not orchestrator._cover_tasks)
            # Reap the cancelled caller. Its CancelledError traceback pins the
            # generate_cover_for_story frame (and thus the swap task), so the
            # caller must be released before the swap task can be collected.
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(caller, 5)
            del inner
            del caller
            gc.collect()
            # The task must really be collected, else __del__ never gets a
            # chance to log "never retrieved" and this test is vacuous.
            assert task_ref() is None, "swap task was not garbage collected"
            await asyncio.sleep(0.01)
    finally:
        if old_handler is not None:
            loop.set_exception_handler(old_handler)
        else:
            loop.set_exception_handler(None)

    never_retrieved = [
        ctx for ctx in reported if "never retrieved" in str(ctx.get("message", ""))
    ]
    assert never_retrieved == []
    assert factory.launches.count("start") == 1


# --- 11. kill raises ProcessLookupError -> llama starts anyway.
async def test_kill_process_lookup_error_still_starts_llama(orchestrator, health):
    log = []
    worker_gate = asyncio.Event()
    stop = FakeProc("stop", log)
    worker = FakeProc("worker", log, gate=worker_gate, stdout=GOOD_OUTPUT)
    worker.kill_error = ProcessLookupError()
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        caller = asyncio.create_task(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1)
        )
        await asyncio.wait_for(worker.comm_started.wait(), 5)
        inner = next(iter(orchestrator._cover_tasks))
        inner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(inner, 5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)

    assert ("worker", "kill") in log
    assert factory.launches.count("start") == 1


# --- 12. Llama still healthy after a failed stop -> nothing is started.
async def test_healthy_after_failed_stop_starts_nothing(orchestrator, health, capsys):
    health.healthy.return_value = True  # llama never actually stopped
    log = []
    stop = FakeProc("stop", log, returncode=1, stderr=b"sudo: a password is required\n")
    worker = FakeProc("worker", log, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        result = await asyncio.wait_for(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1), 5
        )

    assert result == (None, None, None)
    assert "start" not in factory.launches
    assert "worker" not in factory.launches
    captured = capsys.readouterr()
    log_line = json.loads(captured.err.strip().split("\n")[-1])
    assert log_line["event"] == "llama_stop_failed"
    assert log_line["reason"] == "nonzero_exit"


# --- R2: kill() on `sudo` raises PermissionError (the app is not root, sudo
# is). _kill_and_reap must swallow it, still reap, and restart llama.


@pytest.mark.parametrize("kill_error", [None, PermissionError()])
async def test_stop_timeout_kill_error_same_result(
    orchestrator, health, monkeypatch, kill_error
):
    """PermissionError from kill() at the stop timeout must not propagate:
    the swap finishes exactly as it does when kill() works."""
    monkeypatch.setattr("app.services.swap_orchestrator.SYSTEMCTL_TIMEOUT_S", 0.05)
    log = []
    # gate never set -> communicate() hangs -> SYSTEMCTL_TIMEOUT_S fires.
    stop_gate = asyncio.Event()
    stop = FakeProc("stop", log, gate=stop_gate)
    stop.kill_error = kill_error
    worker = FakeProc("worker", log, stdout=GOOD_OUTPUT)
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        result = await asyncio.wait_for(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1), 5
        )

    assert result[0] is not None and result[1] is not None
    assert ("stop", "kill") in log
    assert ("stop", "wait") in log
    assert factory.launches.count("start") == 1


@pytest.mark.parametrize("kill_error", [None, PermissionError()])
async def test_start_timeout_kill_error_not_propagated(monkeypatch, kill_error):
    """PermissionError from kill() at the start timeout must not propagate
    out of _start_llama_server; the process is still reaped."""
    from app.services.swap_orchestrator import _start_llama_server

    monkeypatch.setattr("app.services.swap_orchestrator.SYSTEMCTL_TIMEOUT_S", 0.05)
    log = []
    start = KillReleasesWaitProc("start", log)
    start.kill_error = kill_error
    factory = ExecFactory(log, start=start)

    with _patch_exec(factory):
        await asyncio.wait_for(_start_llama_server(), 5)

    assert ("start", "kill") in log
    assert ("start", "wait") in log
    assert factory.launches.count("start") == 1


async def test_worker_reap_timeout_still_starts_llama(
    orchestrator, health, monkeypatch, capsys
):
    """An image process that never exits after kill() must not wedge the
    recovery: the bounded reap logs process_reap_timeout, llama starts and
    the lock is released."""
    monkeypatch.setattr("app.services.swap_orchestrator.REAP_TIMEOUT_S", 0.05)
    log = []
    worker_gate = asyncio.Event()
    stop = FakeProc("stop", log)
    worker = FakeProc("worker", log, gate=worker_gate, stdout=GOOD_OUTPUT)
    # wait() blocks forever: the process never exits.
    worker._wait_gate = asyncio.Event()
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        caller = asyncio.create_task(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1)
        )
        await asyncio.wait_for(worker.comm_started.wait(), 5)
        inner = next(iter(orchestrator._cover_tasks))
        inner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(inner, 5)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)

    assert ("worker", "kill") in log
    assert ("worker", "wait") in log
    assert factory.launches.count("start") == 1
    events = [
        json.loads(line)
        for line in capsys.readouterr().err.strip().split("\n")
        if line.strip()
    ]
    assert any(e.get("event") == "process_reap_timeout" for e in events)
    await _wait_until(lambda: not orchestrator._lock.locked())


async def test_cancel_task_during_stop_with_unkillable_sudo(orchestrator, health):
    """Cancelled while `systemctl stop` runs and sudo cannot be killed: wait
    for it, then start llama exactly once."""
    log = []
    stop = FakeProc("stop", log, gate=asyncio.Event())
    stop.kill_error = PermissionError()
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, start=start)

    with _patch_exec(factory):
        caller = asyncio.create_task(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1)
        )
        await asyncio.wait_for(stop.comm_started.wait(), 5)
        next(iter(orchestrator._cover_tasks)).cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)

    assert _idx(log, "stop", "wait") >= 0
    assert _idx(log, "stop", "wait") < _idx(log, "start", "launch")
    assert factory.launches == ["stop", "start"]


async def test_shutdown_kills_the_image_and_restarts_llama(orchestrator, health):
    """uvicorn exits without cancelling pending tasks: the lifespan calls
    shutdown(), which only returns once the recovery is over."""
    log = []
    stop = FakeProc("stop", log)
    worker = FakeProc("worker", log, gate=asyncio.Event())
    start = FakeProc("start", log)
    factory = ExecFactory(log, stop=stop, worker=worker, start=start)

    with _patch_exec(factory):
        caller = asyncio.create_task(
            orchestrator.generate_cover_for_story("s1", "p", "n", 1)
        )
        await asyncio.wait_for(worker.comm_started.wait(), 5)
        await asyncio.wait_for(orchestrator.shutdown(), 5)

        assert log[-3:] == [("worker", "wait"), ("start", "launch"), ("start", "wait")]
        assert ("worker", "kill") in log
        assert not orchestrator._cover_tasks
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 5)

        await asyncio.wait_for(orchestrator.shutdown(), 5)  # nothing left: no-op
    assert factory.launches.count("start") == 1
