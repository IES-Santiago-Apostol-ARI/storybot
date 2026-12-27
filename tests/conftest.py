"""Pytest configuration and fixtures."""

import os
import tempfile
from pathlib import Path

import pytest

# Set testing environment variable before app imports
# This prevents the app lifespan from creating real content/stories directories
os.environ["TESTING"] = "1"


@pytest.fixture
def temp_config_file():
    """Create a temporary config file for testing."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        f.write('{"gpio_debounce_ms": 50, "audio_volume": 1.0}')
        temp_path = f.name
    yield Path(temp_path)
    # Cleanup
    Path(temp_path).unlink(missing_ok=True)


# --- Phase 28 (boot-reconnect-resilience) shared Wave-0 fixtures ---
# Hardware-free infrastructure: a mutable monotonic clock, an await-able fake
# sleep that records its delays, a pre-seeded MockBtManager, and a stubbed
# audio route. Together these let the boot-reconnect / health-monitor / fallback
# behaviors (Plans 01-04) be asserted deterministically with no dbus, no pactl,
# and no wall-clock waits (TEST-BT-04).


class _FakeClock:
    """Mutable monotonic-time source.

    ``now`` advances ONLY when ``fake_sleep`` is awaited — never on its own —
    so backoff schedules and the ≤5-min budget clamp (BOOT-03/D-11) are exact.
    Also callable so it can be injected directly as a ``now=`` seam.
    """

    def __init__(self) -> None:
        self.now: float = 0.0

    def __call__(self) -> float:
        return self.now


class _FakeSleep:
    """Await-able fake ``asyncio.sleep`` bound to a ``_FakeClock``.

    Awaiting ``fake_sleep(delay)`` records ``delay`` in ``.delays`` and advances
    the bound clock by ``delay`` — with no real wait. Exposes ``.delays`` so
    tests assert the backoff schedule (1, 2, 4, 8, …) and the total-budget
    clamp (sum ≤ 300, BOOT-03/D-11, Pitfall 6).
    """

    def __init__(self, clock: _FakeClock) -> None:
        self._clock = clock
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        self._clock.now += delay


@pytest.fixture
def fake_clock() -> _FakeClock:
    """A mutable monotonic clock starting at 0.0 that only moves on fake_sleep."""
    return _FakeClock()


@pytest.fixture
def fake_sleep(fake_clock: _FakeClock) -> _FakeSleep:
    """An await-able fake sleep recording delays into ``.delays``.

    Bound to the per-test ``fake_clock``: awaiting it advances
    ``fake_clock.now`` by the awaited delay, with no real sleeping.
    """
    return _FakeSleep(fake_clock)


@pytest.fixture
def mock_bt_manager():
    """A fresh ``MockBtManager`` pre-seeded with one paired "Mock JBL" speaker.

    Gives the reconnect target with no pairing step (TEST-BT-04). Imported
    lazily so the fixture is robust to import-order differences across suites.
    """
    from app.services.bt_manager import MockBtManager

    return MockBtManager()


class _StubRoute:
    """Stubbed audio router recording calls; per-method configurable success.

    Exposes await-able ``route_to_bt(mac)`` and ``route_to_wired()`` that
    record their calls in ``.bt_calls`` / ``.wired_calls`` and return a
    configurable ``bool`` (default True). Lets tests assert AUDIO-05 fallback
    ("route_to_wired called") and re-route-back without invoking pactl.
    """

    def __init__(self) -> None:
        self.bt_calls: list[str] = []
        self.wired_calls: list[None] = []
        self.bt_ok: bool = True
        self.wired_ok: bool = True

    async def route_to_bt(self, mac: str) -> bool:
        self.bt_calls.append(mac)
        return self.bt_ok

    async def route_to_wired(self) -> bool:
        self.wired_calls.append(None)
        return self.wired_ok


@pytest.fixture
def stub_route() -> _StubRoute:
    """A stubbed audio router (no pactl) recording bt/wired route calls."""
    return _StubRoute()


# --- T10 PELIGRO: hard block on the real pactl subprocess -------------------
# This machine has Bluetooth and audio in use. No test may ever spawn a real
# ``pactl``. ``forget`` now calls ``route_to_wired``, so tests that do not
# substitute the routing would hit real audio hardware. This autouse fixture
# replaces ``bt_audio._run_pactl`` with a blocked stub for EVERY test, except
# test_bt_audio (which exercises the real method with the subprocess seam
# substituted). Tests elsewhere that need the real ``_run_pactl`` (e.g. the
# T10 timeout test) save a reference at module import time, before fixtures.


@pytest.fixture(autouse=True)
def _block_real_pactl(request, monkeypatch):
    """Never let a test reach a real pactl subprocess."""
    if "test_bt_audio" in request.node.nodeid:
        return
    from app.services import bt_audio

    async def _blocked_run_pactl(*args, **kwargs):
        return ("", "blocked in tests", 1)

    monkeypatch.setattr(bt_audio, "_run_pactl", _blocked_run_pactl)


# --- T21b: hard block on the real system D-Bus ------------------------------
# ``RealBtManager`` opens the REAL system bus (``MessageBus(...).connect()``)
# before reaching its patched seams, so on a machine without a system bus
# (clean CI) 15 tests fail with FileNotFoundError. This autouse fixture
# replaces ``bt_manager.MessageBus`` with a harmless double for EVERY test.
# Tests that need their own bus double patch it afterwards (their
# monkeypatch runs later and wins).


@pytest.fixture(autouse=True)
def _block_real_dbus(monkeypatch):
    """Never let a test reach the real system D-Bus."""
    from app.services import bt_manager

    class _FakeCall:
        """Callable + awaitable no-op: absorbs any dbus call chain
        (``export``/``introspect``/``get_proxy_object``/``call_*``) so a test
        that forgets to patch one still never touches real Bluetooth."""

        def __call__(self, *args, **kwargs):
            return _FakeCall()

        def __await__(self):
            async def _none():
                return None

            return _none().__await__()

        def __getattr__(self, name):
            return _FakeCall()

    class _FakeConnection:
        def disconnect(self):
            pass

        def __getattr__(self, name):
            return _FakeCall()

    class _FakeMessageBus:
        def __init__(self, bus_type=None):
            pass

        async def connect(self):
            return _FakeConnection()

    monkeypatch.setattr(bt_manager, "MessageBus", _FakeMessageBus)


# --- no test may run git against THIS repository ----------------------------
# The full-lifespan tests used to trigger a real ``git fetch origin`` against
# GitHub through the boot-time update check. This autouse fixture wraps
# ``asyncio.create_subprocess_exec`` and blocks any ``git`` invocation whose
# working directory is this repository or a subfolder of it. Temporary git
# repositories (test_update_resilience.py) keep using real git. Tests that
# substitute the function themselves patch it afterwards and win. Note that
# callers may swallow exceptions, so every blocked attempt is also recorded
# and the test fails at the end if the list is not empty.


@pytest.fixture(autouse=True)
def _block_git_on_this_repo(monkeypatch):
    """Block git subprocesses whose cwd is this repository; yield the attempts."""
    import asyncio

    repo_root = Path(__file__).resolve().parent.parent
    attempts: list[str] = []
    real_exec = asyncio.create_subprocess_exec

    async def _guarded_exec(program, *args, **kwargs):
        if Path(str(program)).name == "git":
            cwd = Path(kwargs.get("cwd") or os.getcwd()).resolve()
            try:
                cwd.relative_to(repo_root)
                inside_repo = True
            except ValueError:
                inside_repo = False
            if inside_repo:
                attempts.append(f"git {' '.join(str(a) for a in args)} (cwd={cwd})")
                raise AssertionError(
                    "tests must not run git against this repository: "
                    f"git {' '.join(str(a) for a in args)} (cwd={cwd})"
                )
        return await real_exec(program, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _guarded_exec)
    yield attempts
    assert not attempts, (
        "tests must not run git against this repository; blocked attempts: "
        + "; ".join(attempts)
    )


# --- IMPROVEMENTS.md §6: filesystem + hardware isolation for every test ---
# Root cause found on-device 2026-07-12: lifespan tests run with the device's
# .env (STORYBOT_AI=1), which installs a REAL SwapOrchestrator on the
# module-level `app`; app.state is never wiped between tests, so later tests
# that post /api/generate/story (mock LLM/TTS, unmocked orchestrator) drove
# the real `sudo systemctl stop llama-server` + SD worker cycle — 22 llama
# restarts and 11 real covers in one partial suite run — and wrote real story
# dirs under content/generated.


@pytest.fixture(autouse=True)
def _isolate_generated_dir_and_swap(request, monkeypatch, tmp_path):
    """Point StoryManager dirs / GENERATED_DIR / LAST_COVER at tmp and neuter
    the real swap cycle.

    The tmp folders are NOT created — tests that need them create them.
    test_swap_orchestrator.py is exempt from the method stubs — it tests the
    real methods (with subprocess/httpx mocked at a lower level).
    """
    gen = tmp_path / "generated"
    monkeypatch.setattr("app.routers.generate.GENERATED_DIR", gen)
    monkeypatch.setattr(
        "app.services.printer_handler.LAST_COVER", tmp_path / "last-cover"
    )

    # StoryManager's dirs at tmp too: the full-lifespan tests bootstrap
    # content/stories/stories.json there instead of the real tree.
    from app.services.story_manager import StoryManager

    stories = tmp_path / "stories"
    monkeypatch.setattr(StoryManager, "CONTENT_DIR", stories)
    monkeypatch.setattr(StoryManager, "INDEX_FILE", stories / "stories.json")
    monkeypatch.setattr(StoryManager, "GENERATED_DIR", gen)

    if "test_swap_orchestrator" not in request.node.nodeid:
        from app.services.swap_orchestrator import SwapOrchestrator

        async def _no_swap(self, *args, **kwargs):
            return (None, None, None)

        async def _already_healthy(self):
            return True

        monkeypatch.setattr(SwapOrchestrator, "generate_cover_for_story", _no_swap)
        monkeypatch.setattr(SwapOrchestrator, "ensure_llama_running", _already_healthy)
