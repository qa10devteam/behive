"""API key check and CORS settings shared by the BeHive API and the MCP server.

One key protects both apps. It is read on every request from BEHIVE_API_KEY, else
BEHIVE_AUTH_TOKEN; an empty or whitespace-only value counts as not set, and then nothing
is checked (local use). A caller presents the key as ``Authorization: Bearer <key>`` or
``X-API-Key: <key>``.

Each app uses two layers built on the same check:

* ``FastAPI(dependencies=[Depends(verify_auth)])``: every route, also one added later or
  included from a router, asks for the key unless its path is in ``OPEN_PATHS``.
* ``ApiKeyMiddleware``: the refusal happens before routing and before the body is read, so
  an unknown path, another HTTP method or a malformed body gets the same 401.
"""

import hmac
import ipaddress
import os
from typing import Optional

from fastapi import HTTPException
from fastapi.middleware.cors import CORSMiddleware
from starlette.datastructures import Headers
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse

KEY_ENV_VARS = ("BEHIVE_API_KEY", "BEHIVE_AUTH_TOKEN")
CORS_ENV_VAR = "BEHIVE_CORS_ORIGINS"

# Paths that answer without the key. /health is the liveness probe; the other four are the
# interactive documentation and the OpenAPI schema FastAPI serves (schema only, no stored data).
OPEN_PATHS = frozenset({"/health", "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"})

DETAIL = "Invalid or missing API key"
_REFUSAL_HEADERS = {"WWW-Authenticate": "Bearer"}


def configured_key() -> str:
    """The key callers must present; "" when none is configured."""
    for name in KEY_ENV_VARS:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def _as_bytes(value: str) -> bytes:
    # Header values reach us decoded as latin-1: encode back to the bytes that were sent.
    try:
        return value.encode("latin-1")
    except UnicodeEncodeError:
        return value.encode("utf-8")


def key_accepted(headers) -> bool:
    """True when no key is configured, or the request headers carry the configured key."""
    key = configured_key()
    if not key:
        return True
    expected = key.encode("utf-8")
    presented = []
    scheme, _, token = (headers.get("authorization") or "").partition(" ")
    if scheme.lower() == "bearer":
        presented.append(token.strip())
    presented.append((headers.get("x-api-key") or "").strip())
    accepted = False
    for value in presented:
        if value and hmac.compare_digest(_as_bytes(value), expected):
            accepted = True
    return accepted


def route_path(scope) -> str:
    """The path the router matches: the request path without the ASGI root_path."""
    path = scope.get("path") or ""
    root = scope.get("root_path") or ""
    if root and path.startswith(root) and path[len(root):].startswith("/"):
        return path[len(root):]
    return path


def is_open_path(scope) -> bool:
    return route_path(scope) in OPEN_PATHS


def verify_auth(request: HTTPConnection) -> None:
    """FastAPI dependency: 401 unless the path is open, no key is configured, or the key is sent."""
    if is_open_path(request.scope) or key_accepted(request.headers):
        return
    raise HTTPException(401, DETAIL, headers=_REFUSAL_HEADERS)


class ApiKeyMiddleware:
    """ASGI middleware: answers 401 before routing when the key is required and missing."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        guarded = scope["type"] in ("http", "websocket") and not is_open_path(scope)
        if guarded and not key_accepted(Headers(scope=scope)):
            if scope["type"] == "websocket":
                await receive()                                          # websocket.connect
                await send({"type": "websocket.close", "code": 1008})    # refused before it is accepted
                return
            response = JSONResponse({"detail": DETAIL}, status_code=401, headers=_REFUSAL_HEADERS)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def outbound_headers() -> dict:
    """Headers for a BeHive process that calls the BeHive API itself (MCP research_topic)."""
    key = configured_key()
    return {"Authorization": b"Bearer " + key.encode("utf-8")} if key else {}


# ─── CORS ─────────────────────────────────────────────────────────────────────

def cors_origins() -> list:
    """Origins from BEHIVE_CORS_ORIGINS (comma list, spaces trimmed). Default: none."""
    raw = os.environ.get(CORS_ENV_VAR) or ""
    origins = [item.strip().rstrip("/") for item in raw.split(",")]
    origins = [item for item in origins if item]
    return ["*"] if "*" in origins else origins


class _ListedOriginsCORS(CORSMiddleware):
    """CORSMiddleware that adds nothing at all for an origin that is not allowed."""

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            origin = Headers(scope=scope).get("origin")
            if origin is not None and not self.is_allowed_origin(origin=origin):
                await self.app(scope, receive, send)
                return
        await super().__call__(scope, receive, send)


def add_cors(app) -> None:
    """Add the CORS layer to ``app``. Call it after every other middleware is added: the
    last one added is the outermost, so preflights are answered without the key and 401
    and 429 answers carry the CORS headers of an allowed origin.

    No origin configured: no layer, no cross-origin grant. ``*`` (only when set explicitly)
    allows any origin without credentials; listed origins are allowed with credentials.
    """
    origins = cors_origins()
    if not origins:
        return
    app.add_middleware(
        _ListedOriginsCORS,
        allow_origins=origins,
        allow_credentials=origins != ["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )


# ─── Bind address ─────────────────────────────────────────────────────────────

def local_api_host(bind_host: str) -> str:
    """The address, ready for a URL, at which a process on this machine reaches a server bound
    to ``bind_host``. The key is sent there, so it is never a guess: only the wildcard
    addresses are replaced, by the loopback address of the same family."""
    host = (bind_host or "").strip().strip("[]") or "0.0.0.0"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host         # a host name
    if address.is_unspecified:
        host = "127.0.0.1" if address.version == 4 else "::1"
    return f"[{host}]" if address.version == 6 else host


def is_loopback_host(host: str) -> bool:
    host = (host or "").strip()
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def start_message() -> str:
    """One line for the start of the API: whether callers need a key. A server on 127.0.0.1
    behind a reverse proxy is public too, and nothing else would say that it is open."""
    if configured_key():
        return "🔒 API key required for the API and MCP"
    return ("🔓 BEHIVE_API_KEY is not set: every route is open. Fine for local use only; "
            "set it before you put this server behind a reverse proxy.")


def open_bind_warning(host: str) -> Optional[str]:
    """Warning text for a server reachable from other machines without a key, else None."""
    if is_loopback_host(host) or configured_key():
        return None
    return (
        f"WARNING: BeHive is listening on {host or 'all interfaces'} and BEHIVE_API_KEY is not set: "
        "anyone who can reach the API and MCP ports can read stored research and start missions. "
        "Set BEHIVE_API_KEY, or listen on 127.0.0.1 (the default)."
    )
