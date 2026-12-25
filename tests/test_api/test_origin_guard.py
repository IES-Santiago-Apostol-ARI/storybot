"""Origin guard: another website on the robot's network cannot command it.

A page from any other web, opened by someone connected to the robot's LAN,
must not be able to issue orders (e.g. ``POST /api/system/poweroff``). The
kiosk and the admin panel users notice nothing: same-origin requests, curl
and scripts (no ``Origin`` header) pass untouched.

Poweroff is ALWAYS simulated — ``app.services.system_control.poweroff`` is
patched with an ``AsyncMock``; the real poweroff/WiFi/Bluetooth/update paths
are never touched.
"""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.origin_guard import OriginGuardMiddleware, same_host

REJECT_DETAIL = "Petición rechazada: viene de otra web"


@pytest.fixture
def poweroff_mock(monkeypatch):
    """Simulated poweroff — the real one must never run in tests."""
    mock = AsyncMock()
    monkeypatch.setattr("app.services.system_control.poweroff", mock)
    return mock


@pytest.fixture
def client():
    yield TestClient(app)


# --- 1. Foreign Origin → 403, poweroff never called -------------------------

FOREIGN_ORIGINS = [
    "http://otra-web.example",
    "https://otra-web.example:8443",
    "null",
    "",
    "http://",
    "no-es-una-url",
    "http://[mal",
    "http://storybot.local.otra.example",
    "http://mi-storybot.local",
]


@pytest.mark.parametrize("origin", FOREIGN_ORIGINS)
def test_foreign_origin_is_rejected(client, poweroff_mock, origin):
    response = client.post(
        "/api/system/poweroff", headers={"Origin": origin, "Host": "storybot.local"}
    )
    assert response.status_code == 403
    poweroff_mock.assert_not_called()
    assert response.json() == {"detail": REJECT_DETAIL}
    # The guard sits inside NoStoreApiMiddleware, so even the 403 is no-store.
    assert "no-store" in response.headers.get("cache-control", "")


# --- 2. Legitimate accesses pass --------------------------------------------

LEGIT_REQUESTS = [
    ("http://storybot.local", "storybot.local"),
    ("http://localhost", "localhost"),
    ("http://192.168.0.101", "192.168.0.101"),
    ("http://[::1]", "[::1]"),
    # nginx forwards ``Host $host`` (no port): a tunnel to localhost:8080
    # sends Origin WITH the port and Host WITHOUT it.
    ("http://localhost:8080", "localhost"),
    ("http://localhost:8000", "localhost:8000"),
    ("https://storybot.local", "storybot.local"),
    ("http://StoryBot.local", "storybot.local"),
    ("http://storybot.local.", "storybot.local"),
]


@pytest.mark.parametrize("origin,host", LEGIT_REQUESTS)
def test_legit_origin_passes(client, poweroff_mock, origin, host):
    response = client.post(
        "/api/system/poweroff", headers={"Origin": origin, "Host": host}
    )
    assert response.status_code == 200
    poweroff_mock.assert_called_once()


# --- 3. No Origin header (curl, scripts) passes ------------------------------


def test_missing_origin_passes(client, poweroff_mock):
    response = client.post("/api/system/poweroff", headers={"Host": "storybot.local"})
    assert response.status_code == 200
    poweroff_mock.assert_called_once()


# --- Minimal ASGI app for the direct middleware tests ------------------------


def _make_recording_app():
    """A tiny ASGI app that records calls and answers 200 'ok'."""
    calls = []

    async def mini_app(scope, receive, send):
        calls.append(scope)
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"ok"})

    return mini_app, calls


def _run_asgi(asgi_app, scope):
    """Drive an ASGI app synchronously; returns the sent messages."""
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    asyncio.run(asgi_app(scope, receive, send))
    return messages


def _http_scope(method="POST", path="/api/system/poweroff", headers=None):
    return {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers or [],
    }


# --- 4. Foreign PUT and DELETE → 403, app never called -----------------------


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_foreign_put_delete_rejected_without_calling_app(method):
    mini_app, calls = _make_recording_app()
    guarded = OriginGuardMiddleware(mini_app)
    scope = _http_scope(
        method=method,
        headers=[
            (b"origin", b"http://otra-web.example"),
            (b"host", b"storybot.local"),
        ],
    )
    messages = _run_asgi(guarded, scope)
    assert calls == []
    start = messages[0]
    assert start["status"] == 403
    body = b"".join(m.get("body", b"") for m in messages[1:])
    assert json.loads(body) == {"detail": REJECT_DETAIL}


# --- 5. Safe methods and non-http scopes pass untouched ----------------------


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
def test_safe_methods_pass(method):
    mini_app, calls = _make_recording_app()
    guarded = OriginGuardMiddleware(mini_app)
    scope = _http_scope(
        method=method,
        headers=[
            (b"origin", b"http://otra-web.example"),
            (b"host", b"storybot.local"),
        ],
    )
    messages = _run_asgi(guarded, scope)
    assert len(calls) == 1
    assert messages[0]["status"] == 200


@pytest.mark.parametrize("scope_type", ["websocket", "lifespan"])
def test_non_http_scopes_pass(scope_type):
    mini_app, calls = _make_recording_app()
    guarded = OriginGuardMiddleware(mini_app)

    async def run():
        async def receive():
            return {"type": scope_type + ".connect"}

        async def send(message):
            return None

        await guarded({"type": scope_type, "path": "/"}, receive, send)

    asyncio.run(run())
    assert len(calls) == 1
    assert calls[0]["type"] == scope_type


# --- 6. Multiple Origin headers; missing Host --------------------------------


def test_two_origins_one_foreign_is_rejected(client, poweroff_mock):
    response = client.post(
        "/api/system/poweroff",
        headers=[
            ("Origin", "http://storybot.local"),
            ("Origin", "http://otra-web.example"),
            ("Host", "storybot.local"),
        ],
    )
    assert response.status_code == 403
    poweroff_mock.assert_not_called()


def test_origin_without_host_is_rejected():
    mini_app, calls = _make_recording_app()
    guarded = OriginGuardMiddleware(mini_app)
    scope = _http_scope(headers=[(b"origin", b"http://storybot.local")])
    messages = _run_asgi(guarded, scope)
    assert calls == []
    assert messages[0]["status"] == 403


# --- 7. Streaming responses are not buffered ---------------------------------


def test_streaming_post_passes_through_in_chunks():
    chunks = [b"chunk-0\n", b"chunk-1\n", b"chunk-2\n"]

    async def stream_app(scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        for chunk in chunks:
            await send({"type": "http.response.body", "body": chunk})
            await asyncio.sleep(0)

    guarded = OriginGuardMiddleware(stream_app)
    scope = _http_scope(
        headers=[
            (b"origin", b"http://storybot.local"),
            (b"host", b"storybot.local"),
        ]
    )
    messages = _run_asgi(guarded, scope)
    bodies = [m["body"] for m in messages if m["type"] == "http.response.body"]
    # Each chunk arrives as its own message — nothing accumulated.
    assert bodies == chunks


# --- 8. Rejection logs one JSON line to stderr, origin truncated -------------


def test_rejection_logs_event_to_stderr(capsys):
    mini_app, _ = _make_recording_app()
    guarded = OriginGuardMiddleware(mini_app)
    long_origin = "http://" + "x" * 300
    scope = _http_scope(
        path="/api/system/poweroff",
        headers=[
            (b"origin", long_origin.encode("latin-1")),
            (b"host", b"storybot.local"),
        ],
    )
    _run_asgi(guarded, scope)
    logged = capsys.readouterr().err.strip()
    event = json.loads(logged)
    assert event["event"] == "origin_rejected"
    assert event["path"] == "/api/system/poweroff"
    assert event["origin"] == long_origin[:200]
    assert len(event["origin"]) == 200


# --- 9. /admin/script.js keeps its no-cache policy ---------------------------


def test_admin_script_keeps_no_cache(client):
    response = client.get("/admin/script.js")
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-cache, must-revalidate"


# --- same_host unit checks ----------------------------------------------------


@pytest.mark.parametrize(
    "origin,host,expected",
    [
        ("http://storybot.local", "storybot.local", True),
        ("http://storybot.local:8080", "storybot.local", True),
        ("http://storybot.local.", "storybot.local", True),
        ("http://STORYBOT.LOCAL", "storybot.local", True),
        ("http://[::1]", "[::1]", True),
        ("http://storybot.local.otra.example", "storybot.local", False),
        ("http://mi-storybot.local", "storybot.local", False),
        ("http://otra-web.example", "storybot.local", False),
        ("null", "storybot.local", False),
        ("", "storybot.local", False),
        ("http://", "storybot.local", False),
        ("no-es-una-url", "storybot.local", False),
        ("http://[mal", "storybot.local", False),
        ("http://storybot.local", "", False),
        ("http://storybot.local", "storybot.local", True),
    ],
)
def test_same_host(origin, host, expected):
    assert same_host(origin, host) is expected
