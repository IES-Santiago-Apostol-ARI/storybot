"""Origin guard — reject state-changing requests that come from other websites.

A page from any other web, opened by someone connected to the robot's LAN,
must not be able to command the robot (e.g. ``POST /api/system/poweroff``).
The kiosk and admin panel users notice nothing: same-origin requests, curl
and scripts (no ``Origin`` header) pass untouched.

Pure ASGI middleware (not ``BaseHTTPMiddleware``) so SSE streams pass
through untouched.
"""

import json
import sys
from urllib.parse import urlsplit

# Methods that never change state: they pass without any Origin check.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Origin values longer than this are truncated in the stderr log line.
MAX_ORIGIN_LOG_LEN = 200


def _hostname(value: str):
    """Hostname of a URL or ``Host`` header value, or None if absent/invalid.

    ``urlsplit`` lowercases the hostname and understands IPv6 in brackets;
    it raises ``ValueError`` on malformed URLs (e.g. ``http://[mal``).
    """
    try:
        return urlsplit(value).hostname
    except ValueError:
        return None


def same_host(origin: str, host: str) -> bool:
    """True when ``Origin`` and ``Host`` name the same machine.

    Compares ONLY the hostname — no scheme, no port. The port is ignored
    because nginx forwards ``Host $host``, which strips it: a tunnel to
    ``localhost:8080`` sends ``Origin`` with the port and ``Host`` without.
    Case-insensitive and trailing-dot tolerant (``storybot.local.``).
    Whole names only: ``storybot.local.otra.example`` and ``mi-storybot.local``
    are foreign.
    """
    origin_host = _hostname(origin)
    host_host = _hostname("//" + host)
    if not origin_host or not host_host:
        return False
    return origin_host.rstrip(".") == host_host.rstrip(".")


class OriginGuardMiddleware:
    """403 non-safe requests whose ``Origin`` header names another host.

    Only ``http`` requests with a method outside ``SAFE_METHODS`` are
    checked, on any path. No ``Origin`` header → pass (curl, scripts).
    With ``Origin`` → pass only if every ``Origin`` header matches ``Host``;
    missing ``Host`` → reject. Rejections answer 403 with a JSON detail and
    log one JSON line to stderr, without calling the application.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") in SAFE_METHODS:
            await self.app(scope, receive, send)
            return

        # ASGI headers are bytes; latin-1 never fails to decode.
        origins = [
            value.decode("latin-1")
            for key, value in scope.get("headers", [])
            if key.lower() == b"origin"
        ]
        if not origins:
            await self.app(scope, receive, send)
            return

        hosts = [
            value.decode("latin-1")
            for key, value in scope.get("headers", [])
            if key.lower() == b"host"
        ]
        if not hosts or not all(same_host(origin, hosts[0]) for origin in origins):
            await self._reject(scope, origins[0], send)
            return

        await self.app(scope, receive, send)

    async def _reject(self, scope, origin, send):
        """Answer 403 with the rejection JSON and log one stderr line."""
        body = json.dumps(
            {"detail": "Petición rechazada: viene de otra web"}, ensure_ascii=False
        ).encode("utf-8")
        print(
            json.dumps(
                {
                    "event": "origin_rejected",
                    "path": scope.get("path", ""),
                    "origin": origin[:MAX_ORIGIN_LOG_LEN],
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
