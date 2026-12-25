"""Swap orchestrator — manages llama↔SD lifecycle for cover generation."""

import asyncio
import json
import sys
import time
from pathlib import Path

import httpx

# Constants
SD_VENV_PYTHON = Path.home() / "sd-cover/.venv/bin/python"
SD_WORKER = (
    Path(__file__).resolve().parent.parent.parent / "scripts" / "sd_cover_worker.py"
)
MEM_SETTLE_S = 3
LLAMA_TIMEOUT_S = 30
# Upper bound on `sudo systemctl` stop/start. An unbounded await on a hung
# systemctl would block the coroutine while holding SwapOrchestrator._lock, so
# every later cover drops on busy and ensure_llama_running() returns False
# forever — the device is wedged until a reboot.
SYSTEMCTL_TIMEOUT_S = 30
# Upper bound on the SD cover worker. Enforced INSIDE the orchestrator so the
# llama-server restart (in a finally) always runs — unlike the old external
# asyncio.wait_for() in generate.py, which cancelled the swap mid-cycle and
# left llama dead. Measured cold run on-device 2026-07-12 (fused checkpoint +
# per-model offload + 25W Super clocks): 23 s — 60 s is ~2.6x that
# (IMPROVEMENTS.md 3.6).
WORKER_TIMEOUT_S = 60
# Upper bound on the wait() after a kill(). A killed process that never exits
# (or a `sudo` child we lack permission to kill) would otherwise hang the
# recovery forever while holding SwapOrchestrator._lock.
REAP_TIMEOUT_S = 10
LLAMA_HEALTH_URL = "http://127.0.0.1:8080/v1/models"


class LlamaRelaunchError(Exception):
    """Raised when llama-server cannot be relaunched after cover generation."""


async def _kill_and_reap(proc: asyncio.subprocess.Process) -> None:
    """Kill *proc* and wait for it to exit, bounded by REAP_TIMEOUT_S.

    kill() may raise OSError subclasses that must never escape: on the
    Jetson the app is not root but `sudo` is, so killing a `sudo systemctl`
    child raises PermissionError; ProcessLookupError means it already exited.
    After the kill attempt we ALWAYS wait, bounded: with PermissionError the
    process (systemctl) finishes on its own. If the wait times out we log a
    process_reap_timeout event and move on — a hung reap must never block
    the llama-server restart. Cancellation propagates.
    """
    try:
        proc.kill()
    except OSError:
        pass
    try:
        await asyncio.wait_for(proc.wait(), REAP_TIMEOUT_S)
    except asyncio.TimeoutError:
        print(
            json.dumps(
                {
                    "event": "process_reap_timeout",
                    "pid": getattr(proc, "pid", None),
                }
            ),
            file=sys.stderr,
        )


async def _llama_is_healthy() -> bool:
    """Single quick probe of llama-server's /v1/models endpoint."""
    async with httpx.AsyncClient() as client:
        try:
            resp = await client.get(LLAMA_HEALTH_URL, timeout=2.0)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False


async def _wait_for_llama_health(timeout_s: float) -> bool:
    """Poll /v1/models until 200 or timeout."""
    deadline = time.monotonic() + timeout_s
    async with httpx.AsyncClient() as client:
        while time.monotonic() < deadline:
            try:
                resp = await client.get(LLAMA_HEALTH_URL, timeout=5.0)
                if resp.status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            await asyncio.sleep(1.0)
    return False


async def _start_llama_server() -> None:
    """Start llama-server via systemctl, bounded by SYSTEMCTL_TIMEOUT_S.

    The callers hold SwapOrchestrator._lock, so a hung systemctl must be
    killed instead of blocking forever. On timeout the process is killed and
    control falls through to the caller's existing health check, which fails
    and produces LlamaRelaunchError / healthy=False exactly as today.
    """
    proc = await asyncio.create_subprocess_exec(
        "sudo",
        "systemctl",
        "start",
        "llama-server",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(proc.wait(), SYSTEMCTL_TIMEOUT_S)
    except asyncio.TimeoutError:
        await _kill_and_reap(proc)


class SwapOrchestrator:
    """Orchestrates the llama↔SD swap cycle for cover generation."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        # Counter of stories currently being written. A story reserves llama
        # from the moment ensure_llama_running() returns until its own cover
        # swap starts (or the stream ends without a cover), so no cover or
        # sticker swap can stop llama-server mid-writing. A COUNTER, not the
        # lock: two concurrent stories must not block each other.
        self._stories_writing: int = 0
        # Strong references to in-flight cover tasks. Without them the event
        # loop could garbage-collect a task nobody awaits (the caller may have
        # disconnected), silently dropping the swap mid-cycle.
        self._cover_tasks: set[asyncio.Task] = set()

    def story_writing_started(self) -> None:
        """Reserve llama for a story that is about to start writing."""
        self._stories_writing += 1

    def story_writing_finished(self) -> None:
        """Release a story's llama reservation. Never goes below zero."""
        if self._stories_writing > 0:
            self._stories_writing -= 1

    def is_busy(self) -> bool:
        """True when a swap is running or a story is being written."""
        return self._lock.locked() or self._stories_writing > 0

    async def ensure_llama_running(self) -> bool:
        """Bring llama-server back up if a prior swap (or crash) left it dead.

        Self-heal for the generation path: a cover swap that is cancelled or
        times out can leave llama-server stopped, which otherwise wedges every
        later story generation. Returns True when llama is healthy.

        When a cover swap is in progress, wait for it to finish instead of
        failing fast: the swap holds llama down to give the GPU to Stable
        Diffusion and restarts it in its finally, so generating mid-swap hits a
        dead llama-server and the kiosk drops straight back to the home screen.
        Holding the lock across the health-check + restart also keeps a new
        swap from starting concurrently and fighting us for VRAM.
        """
        await self._lock.acquire()
        try:
            if await _llama_is_healthy():
                return True
            await _start_llama_server()
            healthy = await _wait_for_llama_health(LLAMA_TIMEOUT_S)
            print(
                json.dumps({"event": "llama_restarted_on_demand", "healthy": healthy}),
                file=sys.stderr,
            )
            return healthy
        finally:
            self._lock.release()

    async def generate_cover_for_story(
        self, story_id: str, positive: str, negative: str, seed: int
    ) -> tuple[Path | None, Path | None, float | None]:
        """Run the full swap cycle: stop llama, generate cover, restart llama.

        Returns (preview_path, print_path, gen_seconds) on success,
        (None, None, None) on failure or busy-lock.
        """
        if self.is_busy():
            print(
                json.dumps({"event": "cover_dropped_busy", "story_id": story_id}),
                file=sys.stderr,
            )
            return (None, None, None)

        # Take the lock BEFORE creating the task so two simultaneous callers
        # cannot both enqueue a swap: the loser sees the lock held above and
        # drops on busy.
        await self._lock.acquire()
        # Re-check the counter: the await above may have waited behind a
        # story's ensure_llama_running that has since started writing. If a
        # story is writing now, drop instead of stopping llama mid-story.
        if self._stories_writing > 0:
            self._lock.release()
            print(
                json.dumps({"event": "cover_dropped_busy", "story_id": story_id}),
                file=sys.stderr,
            )
            return (None, None, None)
        try:
            task = asyncio.create_task(
                self._cover_task(story_id, positive, negative, seed)
            )
        except BaseException:
            # No task means no done-callback to release the lock for us.
            self._lock.release()
            raise
        self._cover_tasks.add(task)

        def _on_done(t: asyncio.Task) -> None:
            # The ONLY place the lock is released, so it is also released when
            # the task is cancelled before its first step.
            self._cover_tasks.discard(t)
            self._lock.release()
            if t.cancelled():
                return
            # Retrieve the exception so asyncio does not log "Task exception
            # was never retrieved" once the caller has disconnected.
            exc = t.exception()
            if exc is not None:
                print(
                    json.dumps(
                        {
                            "event": "cover_task_exception",
                            "story_id": story_id,
                            "reason": type(exc).__name__,
                            "detail": str(exc),
                        }
                    ),
                    file=sys.stderr,
                )

        task.add_done_callback(_on_done)
        # shield: cancelling the caller (e.g. the kiosk closing the SSE stream)
        # must NOT cancel the swap — it runs to completion and restarts llama.
        return await asyncio.shield(task)

    async def shutdown(self) -> None:
        """Cancel an unfinished swap and wait for its recovery.

        uvicorn exits without cancelling pending tasks, so the lifespan calls this.
        """
        tasks = list(self._cover_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _cover_task(
        self, story_id: str, positive: str, negative: str, seed: int
    ) -> tuple[Path | None, Path | None, float | None]:
        """Swap work run as its own task; keeps the public return contract."""
        try:
            return await self._run_swap(story_id, positive, negative, seed)
        except LlamaRelaunchError:
            raise
        except Exception as e:
            print(
                json.dumps(
                    {
                        "event": "cover_failed",
                        "story_id": story_id,
                        "reason": type(e).__name__,
                        "detail": str(e),
                    }
                ),
                file=sys.stderr,
            )
            return (None, None, None)

    async def _run_swap(
        self, story_id: str, positive: str, negative: str, seed: int
    ) -> tuple[Path | None, Path | None, float | None]:
        # 1. Stop llama-server and let the kernel settle
        stop_proc = await asyncio.create_subprocess_exec(
            "sudo",
            "systemctl",
            "stop",
            "llama-server",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        # The whole span from launching `systemctl stop` to the end of the
        # image process lives inside ONE try/finally so that cancellation or a
        # worker timeout can never leave llama-server stopped. `worker` stays
        # None until the SD process is actually spawned; `relaunch` is cleared
        # only when llama never stopped (nothing to restart).
        worker = None
        relaunch = True
        try:
            stop_timed_out = False
            try:
                _, stop_stderr = await asyncio.wait_for(
                    stop_proc.communicate(), SYSTEMCTL_TIMEOUT_S
                )
            except asyncio.TimeoutError:
                stop_timed_out = True
                # Kill the hung systemctl so it cannot wedge self._lock forever;
                # the health probe below decides whether the stop happened anyway.
                await _kill_and_reap(stop_proc)
                stop_stderr = b""

            if stop_timed_out or stop_proc.returncode != 0:
                # The stop failed (hung or non-zero exit) — log it (stderr used
                # to go to DEVNULL, making this invisible) and probe whether
                # llama-server is actually down.
                still_healthy = await _llama_is_healthy()
                if stop_timed_out:
                    reason = (
                        "stop_timeout_still_healthy"
                        if still_healthy
                        else "stop_timeout_unhealthy"
                    )
                    detail = f"systemctl stop exceeded {SYSTEMCTL_TIMEOUT_S}s"
                else:
                    reason = "nonzero_exit"
                    detail = stop_stderr.decode(errors="replace").strip()
                print(
                    json.dumps(
                        {
                            "event": "llama_stop_failed",
                            "reason": reason,
                            "detail": detail,
                        }
                    ),
                    file=sys.stderr,
                )
                if still_healthy:
                    # llama-server never stopped: aborting before the SD worker
                    # spawns so it cannot race a live llama-server for VRAM. No
                    # relaunch needed — it was never stopped.
                    relaunch = False
                    return (None, None, None)

            # 2. Brief settle delay — swap-in pressure makes MemAvailable
            # unreliable as a gate, so we trust sequential CPU offload.
            await asyncio.sleep(MEM_SETTLE_S)

            # 3. Spawn SD worker, bounded by an internal timeout.
            payload = json.dumps(
                {
                    "positive_prompt": positive,
                    "negative_prompt": negative,
                    "seed": seed,
                    "out_dir": str(Path("content/generated") / story_id),
                }
            )
            worker_timed_out = False
            stdout_data = b""
            stderr_data = b""
            worker = await asyncio.create_subprocess_exec(
                str(SD_VENV_PYTHON),
                str(SD_WORKER),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout_data, stderr_data = await asyncio.wait_for(
                    worker.communicate(input=payload.encode()),
                    timeout=WORKER_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                worker_timed_out = True
                # Kill the orphaned worker so it stops holding VRAM.
                await _kill_and_reap(worker)
        finally:
            # 4. Recovery, in order: reap a still-running `systemctl stop`,
            # then a still-running image process, and ONLY THEN restart
            # llama-server. A failure while reaping must never block the
            # restart. On cancellation the CancelledError keeps propagating
            # after this finally — we deliberately do not wait for llama
            # health here.
            if stop_proc.returncode is None:
                await _kill_and_reap(stop_proc)
            if worker is not None and worker.returncode is None:
                await _kill_and_reap(worker)
            if relaunch:
                await _start_llama_server()

        # 5. Verify llama is back
        healthy = await _wait_for_llama_health(LLAMA_TIMEOUT_S)
        if not healthy:
            msg = json.dumps(
                {
                    "event": "llama_relaunch_failed",
                    "story_id": story_id,
                    "reason": "health_check_timeout",
                    "detail": (f"/v1/models not 200 within {LLAMA_TIMEOUT_S}s"),
                }
            )
            print(msg, file=sys.stderr)
            raise LlamaRelaunchError(
                f"llama-server health check failed after {LLAMA_TIMEOUT_S}s"
            )

        # 6. Process worker result
        if worker_timed_out:
            print(
                json.dumps(
                    {
                        "event": "cover_failed",
                        "story_id": story_id,
                        "reason": "worker_timeout",
                        "detail": f"SD worker exceeded {WORKER_TIMEOUT_S}s",
                    }
                ),
                file=sys.stderr,
            )
            return (None, None, None)

        if worker.returncode != 0:
            reason = stderr_data.decode().strip() if stderr_data else "unknown"
            print(
                json.dumps(
                    {
                        "event": "cover_failed",
                        "story_id": story_id,
                        "reason": "worker_nonzero_exit",
                        "detail": reason,
                    }
                ),
                file=sys.stderr,
            )
            return (None, None, None)

        try:
            result = json.loads(stdout_data.decode())
            return (
                Path(result["preview"]),
                Path(result["print"]),
                result["gen_seconds"],
            )
        except (json.JSONDecodeError, KeyError) as e:
            print(
                json.dumps(
                    {
                        "event": "cover_failed",
                        "story_id": story_id,
                        "reason": "bad_worker_output",
                        "detail": str(e),
                    }
                ),
                file=sys.stderr,
            )
            return (None, None, None)
