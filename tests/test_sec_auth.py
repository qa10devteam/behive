"""The API key protects every data route of the API and every call to the MCP server.

No database is needed: refused requests never reach a handler, and the accepted ones used
here either need no database or get a stand-in. Three kinds of checks:

* in-process, on the real ASGI apps (`behive.server.app`, `behive.mcp_server.app`);
* real child processes (uvicorn) for what only a real server shows: CORS headers on the wire,
  the rate limit and X-Forwarded-For, a server without a key;
* the shipped Compose file and Dockerfile.

`behive.auth` is imported inside the tests, so on a tree without it the tests fail one by one.
"""
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.real_subprocess

KEY = "sec-auth-test-key-0123456789"
OTHER = "sec-auth-other-token-9876543210"
REPO = Path(__file__).resolve().parents[1]
# Paths that answer without the key (documented in SECURITY.md).
OPEN_PATHS = {"/health", "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}
DEAD_DB = "postgresql://nobody@127.0.0.1:9/behive_none?connect_timeout=2"
ALLOWED, SECOND, EVIL = "https://app.example", "https://second.example", "https://evil.example"


# ─── helpers ──────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def clean_auth_env(monkeypatch):
    """Every test starts without a key; the module-level rate limiters start empty."""
    for name in ("BEHIVE_API_KEY", "BEHIVE_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    server = sys.modules.get("behive.server")
    for name in ("_rate_limiter", "_research_limiter"):
        bucket = getattr(server, name, None)
        if bucket is not None:
            bucket.buckets.clear()
    yield


def _apps():
    from behive import mcp_server, server
    return {"api": server.app, "mcp": mcp_server.app}


def _client(app, **kw):
    from fastapi.testclient import TestClient
    return TestClient(app, **kw)


_counter = [0]


def _asgi(app, method, path, headers=None, body=None):
    """(status, headers) of the response start, straight from the ASGI app.

    The app task is cancelled as soon as the response starts: an event stream never ends,
    and no handler has to run to completion for a status check. Every call comes from its
    own client address, so the walk over all routes is not rate limited.
    """
    if body is None:
        body = b"" if method in ("GET", "HEAD", "OPTIONS", "DELETE") else b"{}"
    _counter[0] += 1
    client = "198.51.%d.%d" % (100 + _counter[0] // 250, 1 + _counter[0] % 250)

    async def run():
        started = asyncio.get_running_loop().create_future()
        state = {"sent": False}

        async def receive():
            if not state["sent"]:
                state["sent"] = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.sleep(3600)

        async def send(message):
            if message["type"] == "http.response.start" and not started.done():
                started.set_result((message["status"], {
                    k.decode("latin-1").lower(): v.decode("latin-1") for k, v in message.get("headers", [])}))

        raw = [(b"host", b"testserver"), (b"content-type", b"application/json"),
               (b"content-length", str(len(body)).encode())]
        for name, value in (headers or {}).items():
            raw.append((name.lower().encode("latin-1"), value if isinstance(value, bytes) else value.encode("latin-1")))
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
                 "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
                 "headers": raw, "client": (client, 40000), "server": ("testserver", 80)}
        task = asyncio.ensure_future(app(scope, receive, send))
        try:
            await asyncio.wait({task, started}, timeout=60, return_when=asyncio.FIRST_COMPLETED)
            if started.done():
                return started.result()
            if task.done() and task.exception() is not None:
                return 500, {"x-exception": repr(task.exception())}
            raise AssertionError("no response to %s %s" % (method, path))
        finally:
            task.cancel()
            try:
                await task
            except BaseException:
                pass

    return asyncio.run(run())


_ALL_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD")


def _walk(routes, prefix=""):
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:                       # newer FastAPI keeps an included router as one entry
            inner = getattr(getattr(route, "include_context", None), "prefix", "") or ""
            for item in _walk(included.routes, prefix + inner):
                yield item
            continue
        path = getattr(route, "path", None)
        if path is None:
            continue
        nested = getattr(route, "routes", None)
        if nested and getattr(route, "methods", None) is None:          # a mounted sub-application
            for item in _walk(nested, prefix + path):
                yield item
        for method in getattr(route, "methods", None) or _ALL_METHODS:
            yield method, prefix + path


def _route_requests(app):
    """Sorted (method, path) for every route of the app: the route table (included routers
    and mounts too) plus everything the OpenAPI schema lists. Path parameters are filled in."""
    found = set(_walk(app.routes))
    cached = app.openapi_schema
    try:
        for path, operations in app.openapi()["paths"].items():
            for method in operations:
                if method.upper() in _ALL_METHODS:
                    found.add((method.upper(), path))
    finally:
        app.openapi_schema = cached
    return sorted((method, re.sub(r"\{[^}]+\}", "x", path)) for method, path in found)


class _dependency_layer_only:
    """The app without ApiKeyMiddleware: what Depends(verify_auth) on the app does by itself."""

    def __init__(self, app):
        self.app = app

    def __enter__(self):
        from behive import auth
        self.saved = (list(self.app.user_middleware), self.app.middleware_stack)
        kept = [m for m in self.app.user_middleware if m.cls is not auth.ApiKeyMiddleware]
        assert len(kept) == len(self.saved[0]) - 1, "ApiKeyMiddleware is not installed on the app"
        self.app.user_middleware = kept
        self.app.middleware_stack = None               # rebuilt on the next request
        return self.app

    def __exit__(self, *exc):
        self.app.user_middleware, self.app.middleware_stack = self.saved
        return False


def _mcp_call(method, params=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return body


# ─── every route asks for the key ─────────────────────────────────────────────

_REFUSED_WITHOUT = (("no key", {}), ("wrong key", {"Authorization": "Bearer " + KEY + "x"}),
                    ("wrong X-API-Key", {"X-API-Key": "x" + KEY}))


def _unprotected(name, app):
    """(routes seen, routes that answer without the key, open paths that ask for it)."""
    answered, refused_open = [], []
    requests = _route_requests(app)
    for method, path in requests:
        for label, headers in _REFUSED_WITHOUT:
            status, _ = _asgi(app, method, path, headers)
            if path in OPEN_PATHS:
                if status == 401:
                    refused_open.append("%s %s %s (%s)" % (name, method, path, label))
            elif status != 401:
                answered.append("%s %s %s -> %s (%s)" % (name, method, path, status, label))
    return requests, answered, refused_open


def _assert_route_tables(seen):
    paths = {path for _, path in seen["api"]}
    assert {"/missions", "/research", "/research/x/report", "/claims/search", "/intelligence/stats", "/brand-check",
            "/api/public/brand-check", "/federation/search", "/health", "/openapi.json"} <= paths, sorted(paths)
    assert ("POST", "/mcp") in seen["mcp"]


def test_every_route_of_both_apps_needs_the_key(monkeypatch):
    """Walks the routes of the API and of the MCP server: a route that answers without the
    key and is not on the open list fails this test, so a new unprotected route breaks CI."""
    monkeypatch.setenv("BEHIVE_API_KEY", KEY)
    seen, answered, refused_open = {}, [], []
    for name, app in _apps().items():
        seen[name], bad, shut = _unprotected(name, app)
        answered += bad
        refused_open += shut
    _assert_route_tables(seen)
    assert not answered, "routes that answer without the key:\n" + "\n".join(answered)
    assert not refused_open, "open paths that ask for the key:\n" + "\n".join(refused_open)


def test_the_app_level_dependency_alone_protects_every_route(monkeypatch):
    """Same walk with the early-refusal middleware taken out: Depends(verify_auth) on the app
    covers every route by itself, the ones included from routers as well."""
    from behive import auth, server

    assert server.verify_auth is auth.verify_auth          # the old import path still works
    monkeypatch.setenv("BEHIVE_API_KEY", KEY)
    seen, answered, refused_open = {}, [], []
    for name, app in _apps().items():
        with _dependency_layer_only(app):
            seen[name], bad, shut = _unprotected(name, app)
        answered += bad
        refused_open += shut
    _assert_route_tables(seen)
    assert not answered, "routes without Depends(verify_auth):\n" + "\n".join(answered)
    assert not refused_open, "open paths that ask for the key:\n" + "\n".join(refused_open)


@pytest.mark.parametrize("layers", ["both layers", "dependency only"])
@pytest.mark.parametrize("which", ["api", "mcp"])
def test_a_route_added_later_is_protected_by_default(monkeypatch, which, layers):
    monkeypatch.setenv("BEHIVE_API_KEY", KEY)
    app = _apps()[which]
    calls = []

    async def later():
        calls.append(1)
        return {"stored": "data"}

    before = list(app.router.routes)
    app.get("/sec-auth-added-later")(later)
    try:
        if layers == "dependency only":
            with _dependency_layer_only(app):
                refused = _asgi(app, "GET", "/sec-auth-added-later")[0]
        else:
            refused = _asgi(app, "GET", "/sec-auth-added-later")[0]
        assert refused == 401
        assert calls == []
        assert _asgi(app, "GET", "/sec-auth-added-later", {"X-API-Key": KEY})[0] == 200
        assert calls == [1]
    finally:
        app.router.routes[:] = before


@pytest.mark.parametrize("which", ["api", "mcp"])
def test_refusal_comes_before_routing_and_before_the_body_is_read(monkeypatch, which):
    monkeypatch.setenv("BEHIVE_API_KEY", KEY)
    app = _apps()[which]
    path = "/mcp" if which == "mcp" else "/research"
    assert _asgi(app, "POST", path, body=b"{not json")[0] == 401         # not a 422
    assert _asgi(app, "GET", path)[0] == 401                             # not a 405
    assert _asgi(app, "DELETE", path)[0] == 401
    assert _asgi(app, "GET", "/no-such-path")[0] == 401                  # not a 404
    assert _asgi(app, "GET", "/health/")[0] == 401                       # only the exact path is open


def test_mcp_is_closed_for_every_json_rpc_method(monkeypatch):
    from behive import mcp_server

    monkeypatch.setenv("BEHIVE_API_KEY", KEY)
    monkeypatch.setattr(mcp_server, "get_db", MagicMock(side_effect=AssertionError("database touched without the key")))
    client = _client(mcp_server.app)
    bodies = [_mcp_call("initialize"), _mcp_call("tools/list"), _mcp_call("no/such/method")]
    for tool, args in (("list_missions", {}), ("get_report", {"mission_id": "m"}), ("mission_status", {"job_id": "m"}),
                       ("search_knowledge", {"query": "q"}), ("research_topic", {"query": "q"})):
        bodies.append(_mcp_call("tools/call", {"name": tool, "arguments": args}))
    for body in bodies:
        response = client.post("/mcp", json=body)
        assert response.status_code == 401, (body, response.text)
        assert response.json() == {"detail": "Invalid or missing API key"}
        assert "result" not in response.text
    for headers in ({"Authorization": "Bearer " + KEY}, {"X-API-Key": KEY}):
        response = client.post("/mcp", json=_mcp_call("initialize"), headers=headers)
        assert response.status_code == 200 and response.json()["result"]["serverInfo"]["name"] == "behive"
        tools = client.post("/mcp", json=_mcp_call("tools/list"), headers=headers).json()["result"]["tools"]
        assert {t["name"] for t in tools} == {"research_topic", "search_knowledge", "get_report",
                                              "mission_status", "list_missions"}


# ─── which key, which header ──────────────────────────────────────────────────

def _initialize(headers=None, **kw):
    from behive import mcp_server
    return _client(mcp_server.app, **kw).post("/mcp", json=_mcp_call("initialize"), headers=headers or {}).status_code


def _byok(headers=None):
    from behive import server
    return _client(server.app).get("/byok", headers=headers or {}).status_code


def test_without_a_key_everything_works_as_before():
    assert _initialize() == 200
    assert _byok() == 200
    assert _byok({"Authorization": "Bearer whatever"}) == 200


@pytest.mark.parametrize("value", ["", " ", "\t  "])
def test_an_empty_or_blank_key_counts_as_not_set(monkeypatch, value):
    monkeypatch.setenv("BEHIVE_API_KEY", value)           # Compose passes "" when the variable is missing
    monkeypatch.setenv("BEHIVE_AUTH_TOKEN", value)
    assert _initialize() == 200
    assert _byok() == 200


def test_bearer_and_x_api_key_are_accepted_and_nothing_else(monkeypatch):
    monkeypatch.setenv("BEHIVE_API_KEY", KEY)
    for check in (_initialize, _byok):
        assert check({"Authorization": "Bearer " + KEY}) == 200
        assert check({"authorization": "bearer " + KEY}) == 200
        assert check({"X-API-Key": KEY}) == 200
        assert check({"Authorization": "Bearer wrong", "X-API-Key": KEY}) == 200
        for bad in ({}, {"Authorization": KEY}, {"Authorization": "Basic " + KEY}, {"Authorization": "Bearer"},
                    {"Authorization": "Bearer "}, {"Authorization": "Bearer " + KEY[:-1]},
                    {"Authorization": "Bearer " + KEY + "0"}, {"Authorization": "Bearer " + KEY.upper()},
                    {"X-API-Key": ""}, {"X-API-Key": KEY[1:]}, {"X-API-Key": "Bearer " + KEY},
                    {"X-Api-Token": KEY}, {"Cookie": "BEHIVE_API_KEY=" + KEY}):
            assert check(bad) == 401, bad


def test_the_key_is_not_accepted_in_the_url(monkeypatch):
    from behive import server

    monkeypatch.setenv("BEHIVE_API_KEY", KEY)
    client = _client(server.app)
    for query in ("api_key", "key", "token", "access_token", "BEHIVE_API_KEY"):
        assert client.get("/byok", params={query: KEY}).status_code == 401


def test_auth_token_is_the_fallback_name(monkeypatch):
    monkeypatch.setenv("BEHIVE_AUTH_TOKEN", OTHER)
    for check in (_initialize, _byok):
        assert check() == 401
        assert check({"Authorization": "Bearer " + OTHER}) == 200
        assert check({"X-API-Key": OTHER}) == 200
    monkeypatch.setenv("BEHIVE_API_KEY", "   ")            # blank: the fallback still applies
    assert _initialize() == 401 and _initialize({"X-API-Key": OTHER}) == 200
    monkeypatch.setenv("BEHIVE_API_KEY", KEY)              # set: BEHIVE_API_KEY is the key
    for check in (_initialize, _byok):
        assert check({"Authorization": "Bearer " + KEY}) == 200
        assert check({"Authorization": "Bearer " + OTHER}) == 401


def test_a_non_ascii_header_is_a_401_never_a_500(monkeypatch):
    monkeypatch.setenv("BEHIVE_API_KEY", KEY)
    for check in (_initialize, _byok):                     # TestClient re-raises a server exception
        for bad in ({"Authorization": "Bearer zażółć gęślą jaźń".encode("utf-8")},
                    {"Authorization": b"Bearer \xff\xfe\x00\x80"}, {"X-API-Key": "klucz-ąę".encode("utf-8")},
                    {"X-API-Key": b"\xe9\xe8"}, {"Authorization": ("Bearer " + KEY + "é").encode("latin-1")}):
            assert check(bad) == 401, bad


def test_a_non_ascii_key_works(monkeypatch):
    key = "klucz-zażółć-0123456789"
    monkeypatch.setenv("BEHIVE_API_KEY", key)
    assert _initialize() == 401
    assert _initialize({"Authorization": ("Bearer " + key).encode("utf-8")}) == 200
    assert _initialize({"X-API-Key": key.encode("utf-8")}) == 200
    assert _initialize({"X-API-Key": key.encode("utf-8")[:-1]}) == 401


def test_the_refusal_is_the_same_401_as_before(monkeypatch):
    from behive import server

    monkeypatch.setenv("BEHIVE_API_KEY", KEY)
    response = _client(server.app).get("/missions")
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or missing API key"}
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["x-content-type-options"] == "nosniff"      # security headers also on a refusal


def test_health_and_the_schema_stay_open(monkeypatch):
    from behive import mcp_server, server

    monkeypatch.setenv("BEHIVE_API_KEY", KEY)
    monkeypatch.setattr(server, "get_db", MagicMock(side_effect=RuntimeError("no database in this test")))
    client = _client(server.app)
    health = client.get("/health")
    assert health.status_code == 200 and health.json()["status"] == "degraded"
    assert client.get("/openapi.json").status_code == 200
    assert client.get("/docs").status_code == 200
    assert client.get("/redoc").status_code == 200
    assert _client(mcp_server.app).get("/openapi.json").status_code == 200
    # ... and only those: the documented open list is the one the code uses.
    from behive import auth
    assert set(auth.OPEN_PATHS) == OPEN_PATHS


def test_the_python_client_sends_the_configured_key(monkeypatch):
    from behive.client import BeHiveClient

    monkeypatch.setenv("BEHIVE_AUTH_TOKEN", OTHER)
    assert BeHiveClient(api_url="http://127.0.0.1:9").api_key == OTHER
    monkeypatch.setenv("BEHIVE_API_KEY", KEY)
    assert BeHiveClient(api_url="http://127.0.0.1:9").api_key == KEY
    assert BeHiveClient(api_url="http://127.0.0.1:9", api_key="explicit").api_key == "explicit"


# ─── MCP research_topic reaches the API with the key ──────────────────────────

@pytest.fixture
def mcp_to_api(monkeypatch):
    """research_topic's HTTP call lands in the real API app (in-process transport); the
    database and the pipeline are stand-ins, so nothing is stored and nothing starts."""
    import httpx
    from behive import mcp_server, server

    started, seen, state = [], [], {"drop_key": False}

    async def fake_pipeline(mission_id, topic, depth, scale=30):
        started.append((mission_id, topic, depth))

    real_client = httpx.AsyncClient

    class Recorder(httpx.ASGITransport):
        async def handle_async_request(self, request):
            seen.append(dict(request.headers))
            assert request.url.host == "127.0.0.1" and request.url.path == "/research"
            if state["drop_key"]:                       # the API and the MCP server disagree about the key
                for name in ("authorization", "x-api-key"):
                    if name in request.headers:
                        del request.headers[name]
            return await super().handle_async_request(request)

    def client(*args, **kwargs):
        kwargs["transport"] = Recorder(app=server.app)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr(server, "get_db", lambda: MagicMock())
    monkeypatch.setattr(server, "_run_pipeline", fake_pipeline)
    return mcp_server, started, seen, state


def _research(mcp_server, **arguments):
    async def go():
        result = await mcp_server._tool_research(7, arguments)
        for _ in range(5):
            await asyncio.sleep(0)
        return result
    return asyncio.run(go())["result"]


def test_research_topic_passes_the_configured_key_to_the_api(monkeypatch, mcp_to_api):
    mcp_server, started, seen, _ = mcp_to_api
    monkeypatch.setenv("BEHIVE_API_KEY", KEY)
    result = _research(mcp_server, query="tidal energy storage", depth=2)
    assert result["isError"] is False, result
    assert "job_id" in result["content"][0]["text"] and "Invalid or missing API key" not in result["content"][0]["text"]
    assert [(topic, depth) for _, topic, depth in started] == [("tidal energy storage", 2)]
    assert seen[0]["authorization"] == "Bearer " + KEY


def test_research_topic_works_without_a_key_as_before(mcp_to_api):
    mcp_server, started, seen, _ = mcp_to_api
    result = _research(mcp_server, query="tidal energy storage")
    assert result["isError"] is False and "job_id" in result["content"][0]["text"]
    assert len(started) == 1
    assert "authorization" not in seen[0] and "x-api-key" not in seen[0]


def test_an_api_refusal_is_an_error_result(monkeypatch, mcp_to_api):
    mcp_server, started, seen, state = mcp_to_api
    monkeypatch.setenv("BEHIVE_API_KEY", KEY)
    result = _research(mcp_server, query="tidal energy storage", depth=99)       # the API answers 422
    assert result["isError"] is True, result
    state["drop_key"] = True                                                     # the API answers 401
    result = _research(mcp_server, query="tidal energy storage")
    assert result["isError"] is True and "Invalid or missing API key" in result["content"][0]["text"]
    assert started == []


# ─── CORS settings (one variable, both servers) ───────────────────────────────

def _cors_app(monkeypatch, value):
    from fastapi import FastAPI
    from behive import auth

    if value is None:
        monkeypatch.delenv("BEHIVE_CORS_ORIGINS", raising=False)
    else:
        monkeypatch.setenv("BEHIVE_CORS_ORIGINS", value)
    app = FastAPI()

    @app.get("/x")
    async def x():
        return {"ok": True}

    auth.add_cors(app)
    return _client(app)


def _acl(response):
    return {k.lower(): v for k, v in response.headers.items() if k.lower().startswith("access-control")}


@pytest.mark.parametrize("value", [None, "", "  ", " , ,"])
def test_cors_default_is_no_cross_origin_grant(monkeypatch, value):
    from behive import auth

    client = _cors_app(monkeypatch, value)
    assert auth.cors_origins() == []
    assert _acl(client.get("/x", headers={"Origin": EVIL})) == {}
    preflight = client.options("/x", headers={"Origin": EVIL, "Access-Control-Request-Method": "GET"})
    assert _acl(preflight) == {}


def test_cors_listed_origins_are_trimmed_and_others_get_nothing(monkeypatch):
    from behive import auth

    client = _cors_app(monkeypatch, " %s ,%s/ ,," % (ALLOWED, SECOND))
    assert auth.cors_origins() == [ALLOWED, SECOND]
    for origin in (ALLOWED, SECOND):
        granted = _acl(client.get("/x", headers={"Origin": origin}))
        assert granted["access-control-allow-origin"] == origin
    for origin in (EVIL, ALLOWED + ".evil.example", "null", ALLOWED.replace("https", "http")):
        assert _acl(client.get("/x", headers={"Origin": origin})) == {}, origin
        preflight = client.options("/x", headers={"Origin": origin, "Access-Control-Request-Method": "GET"})
        assert _acl(preflight) == {}, origin


@pytest.mark.parametrize("value", ["*", "https://app.example, *"])
def test_cors_wildcard_only_when_set_and_never_with_credentials(monkeypatch, value):
    client = _cors_app(monkeypatch, value)
    granted = _acl(client.get("/x", headers={"Origin": EVIL}))
    assert granted.get("access-control-allow-origin") == "*"
    assert "access-control-allow-credentials" not in granted
    preflight = _acl(client.options("/x", headers={"Origin": EVIL, "Access-Control-Request-Method": "GET"}))
    assert preflight.get("access-control-allow-origin") == "*"
    assert "access-control-allow-credentials" not in preflight


# ─── real servers ─────────────────────────────────────────────────────────────

def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http(url, body=None, headers=None, method=None):
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    request = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with _OPENER.open(request, timeout=30) as response:
            return response.status, response.read().decode(), {k.lower(): v for k, v in response.headers.items()}
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(), {k.lower(): v for k, v in error.headers.items()}


class _Servers:
    """uvicorn children for the API and/or the MCP server, with a clean environment and no
    reachable database (the API then serves /health as degraded and resumes nothing)."""

    def __init__(self, tmp, apps=("api", "mcp"), **env):
        import behive
        src = os.path.dirname(os.path.dirname(os.path.abspath(behive.__file__)))
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": src, "HOME": str(tmp),
                    "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
                    "BEHIVE_ENV_FILE": str(tmp / "no-such-env-file"),
                    "DATABASE_URL": DEAD_DB, "BEHIVE_DB_URL": DEAD_DB, **env}
        self.procs, self.url, self.logs = [], {}, []
        modules = {"api": "behive.server:app", "mcp": "behive.mcp_server:app"}
        try:
            for name in apps:
                port = _free_port()
                log = open(str(tmp / (name + ".log")), "w")
                self.logs.append(log)
                self.procs.append(subprocess.Popen(
                    [sys.executable, "-m", "uvicorn", modules[name], "--host", "127.0.0.1", "--port", str(port),
                     "--log-level", "warning"], env=self.env, stdout=log, stderr=subprocess.STDOUT, cwd=str(tmp)))
                self.url[name] = "http://127.0.0.1:%d" % port
            for name, proc in zip(apps, self.procs):
                self._wait(name, proc, tmp)
        except BaseException:
            self.stop()
            raise

    def _wait(self, name, proc, tmp):
        port = int(self.url[name].rsplit(":", 1)[1])
        deadline = time.time() + 60
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return
            except OSError:
                time.sleep(0.2)
        raise AssertionError("%s did not start: %s" % (name, (tmp / (name + ".log")).read_text()[-2000:]))

    def stop(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.terminate()
        for proc in self.procs:
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(15)
        for log in self.logs:
            log.close()


@pytest.fixture(scope="module")
def secured(tmp_path_factory):
    servers = _Servers(tmp_path_factory.mktemp("secured"), BEHIVE_API_KEY=KEY,
                       BEHIVE_CORS_ORIGINS="%s , %s" % (ALLOWED, SECOND))
    yield servers
    servers.stop()


@pytest.fixture(scope="module")
def unconfigured(tmp_path_factory):
    servers = _Servers(tmp_path_factory.mktemp("unconfigured"))
    yield servers
    servers.stop()


def _acl_wire(headers):
    return {k: v for k, v in headers.items() if k.startswith("access-control")}


def test_real_servers_refuse_without_the_key_and_answer_with_it(secured):
    api, mcp = secured.url["api"], secured.url["mcp"]
    for path in ("/missions", "/search?q=x", "/claims/search?q=x", "/research/m1", "/research/m1/report",
                 "/research/m1/status", "/research/m1/events", "/intelligence/stats", "/byok", "/federation/stats"):
        status, body, _ = _http(api + path)
        assert status == 401 and json.loads(body) == {"detail": "Invalid or missing API key"}, path
    assert _http(api + "/research", {"query": "x"})[0] == 401
    assert _http(api + "/health")[0] == 200
    assert _http(api + "/byok", headers={"Authorization": "Bearer " + KEY})[0] == 200
    assert _http(api + "/byok", headers={"X-API-Key": KEY})[0] == 200

    for body in (_mcp_call("initialize"), _mcp_call("tools/list"),
                 _mcp_call("tools/call", {"name": "list_missions", "arguments": {}})):
        assert _http(mcp + "/mcp", body)[0] == 401, body
        assert _http(mcp + "/mcp", body, {"X-API-Key": "wrong"})[0] == 401
    status, body, _ = _http(mcp + "/mcp", _mcp_call("tools/list"), {"Authorization": "Bearer " + KEY})
    assert status == 200 and len(json.loads(body)["result"]["tools"]) == 5
    assert _http(mcp + "/mcp", _mcp_call("initialize"), {"X-API-Key": KEY})[0] == 200
    assert _http(mcp + "/mcp", b"{not json")[0] == 401
    assert _http(mcp + "/mcp")[0] == 401                                  # GET


def test_real_servers_cors_one_variable_for_both(secured):
    api, mcp = secured.url["api"], secured.url["mcp"]
    targets = ((api + "/missions", None), (mcp + "/mcp", _mcp_call("tools/list")))
    for url, body in targets:
        # an allowed origin sees the 401 (the browser can read it) ...
        for origin in (ALLOWED, SECOND):
            status, _, headers = _http(url, body, {"Origin": origin})
            assert status == 401 and headers.get("access-control-allow-origin") == origin, (url, origin, headers)
        # ... another origin gets no grant at all, with or without the key
        for extra in ({}, {"Authorization": "Bearer " + KEY}):
            status, _, headers = _http(url, body, {"Origin": EVIL, **extra})
            assert _acl_wire(headers) == {}, (url, headers)
        # a preflight needs no key
        status, _, headers = _http(url, None, {"Origin": ALLOWED, "Access-Control-Request-Method": "POST",
                                               "Access-Control-Request-Headers": "authorization,content-type"}, "OPTIONS")
        assert status == 200 and headers.get("access-control-allow-origin") == ALLOWED, (url, status, headers)
        assert "authorization" in headers.get("access-control-allow-headers", "").lower()
        status, _, headers = _http(url, None, {"Origin": EVIL, "Access-Control-Request-Method": "POST"}, "OPTIONS")
        assert status == 401 and _acl_wire(headers) == {}, (url, status, headers)
    status, _, headers = _http(mcp + "/mcp", _mcp_call("initialize"), {"Origin": ALLOWED, "X-API-Key": KEY})
    assert status == 200 and headers.get("access-control-allow-origin") == ALLOWED


def test_real_api_429_carries_cors_and_proxy_clients_are_counted_separately(secured):
    """The peer is loopback, uvicorn's default trusted proxy (FORWARDED_ALLOW_IPS=127.0.0.1):
    clients behind our own proxy keep separate rate-limit buckets."""
    api = secured.url["api"]
    first = {"X-Forwarded-For": "203.0.113.50", "Origin": ALLOWED}
    results = [_http(api + "/health", headers=first) for _ in range(70)]
    statuses = [status for status, _, _ in results]
    assert statuses.count(200) == 60 and statuses.count(429) == 10, statuses
    limited = results[-1][2]
    assert limited.get("access-control-allow-origin") == ALLOWED and limited.get("retry-after") == "60"
    assert _http(api + "/health", headers={"X-Forwarded-For": "203.0.113.51"})[0] == 200
    # a preflight is answered by the CORS layer: no key, no rate limit
    status, _, headers = _http(api + "/missions", None, {**first, "Access-Control-Request-Method": "GET"}, "OPTIONS")
    assert status == 200 and headers.get("access-control-allow-origin") == ALLOWED


def test_real_api_rate_limit_ignores_x_forwarded_for_from_a_stranger(tmp_path):
    """The peer (loopback) is not a configured proxy here, so its X-Forwarded-For is not
    believed: changing the header does not buy a new rate-limit bucket."""
    servers = _Servers(tmp_path, apps=("api",), FORWARDED_ALLOW_IPS="192.0.2.1")
    try:
        api = servers.url["api"]
        statuses = [_http(api + "/health", headers={"X-Forwarded-For": "198.51.100.%d" % (i + 1)})[0]
                    for i in range(80)]
        assert statuses.count(200) == 60 and statuses.count(429) == 20, statuses
        assert statuses[:60] == [200] * 60
    finally:
        servers.stop()


def test_real_servers_without_a_key_work_as_before_and_grant_no_origin(unconfigured):
    api, mcp = unconfigured.url["api"], unconfigured.url["mcp"]
    assert _http(api + "/health")[0] == 200
    status, body, headers = _http(api + "/byok", headers={"Origin": EVIL})
    assert status == 200 and "byok" in json.loads(body) and _acl_wire(headers) == {}
    assert _http(api + "/missions")[0] != 401                             # reaches the handler (no database here)
    status, body, headers = _http(mcp + "/mcp", _mcp_call("tools/list"), {"Origin": EVIL})
    assert status == 200 and len(json.loads(body)["result"]["tools"]) == 5 and _acl_wire(headers) == {}
    assert _http(mcp + "/mcp", _mcp_call("initialize"))[0] == 200
    for url in (api + "/byok", mcp + "/mcp"):
        _, _, headers = _http(url, None, {"Origin": EVIL, "Access-Control-Request-Method": "POST",
                                          "Access-Control-Request-Headers": "content-type"}, "OPTIONS")
        assert _acl_wire(headers) == {}, (url, headers)


# ─── behive serve: default address and the warning ────────────────────────────

def _serve(monkeypatch, capsys, tmp_path, *argv):
    """Runs `behive serve ...` up to the point where the servers would start."""
    import multiprocessing
    import uvicorn
    from behive import cli

    monkeypatch.setenv("BEHIVE_ENV_FILE", str(tmp_path / "no-such-env-file"))
    monkeypatch.setattr(cli, "_check_env", lambda: None)
    run, process = MagicMock(), MagicMock()
    monkeypatch.setattr(uvicorn, "run", run)
    monkeypatch.setattr(multiprocessing, "Process", process)
    monkeypatch.setattr(sys, "argv", ["behive", "serve", *argv])
    cli.main()
    captured = capsys.readouterr()
    assert run.call_count == 1 and process.call_count == 1                # it starts in every case
    return run.call_args.kwargs["host"], process.call_args.kwargs["args"][0], captured.out + captured.err


def test_serve_listens_on_loopback_by_default(monkeypatch, capsys, tmp_path):
    api_host, mcp_host, output = _serve(monkeypatch, capsys, tmp_path)
    assert api_host == "127.0.0.1" and mcp_host == "127.0.0.1"
    assert "http://127.0.0.1:8091" in output and "0.0.0.0" not in output
    assert "WARNING" not in output


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.0.2.10", "behive.internal"])
def test_serve_on_another_address_without_a_key_warns_once_and_starts(monkeypatch, capsys, tmp_path, host):
    api_host, mcp_host, output = _serve(monkeypatch, capsys, tmp_path, "--host", host)
    assert api_host == host and mcp_host == host
    warnings = [line for line in output.splitlines() if "WARNING" in line]
    assert len(warnings) == 1, output
    assert "BEHIVE_API_KEY" in warnings[0] and host in warnings[0]


@pytest.mark.parametrize("host,key_env", [("0.0.0.0", "BEHIVE_API_KEY"), ("0.0.0.0", "BEHIVE_AUTH_TOKEN"),
                                          ("127.0.0.1", None), ("localhost", None), ("::1", None)])
def test_serve_does_not_warn_with_a_key_or_on_loopback(monkeypatch, capsys, tmp_path, host, key_env):
    if key_env:
        monkeypatch.setenv(key_env, KEY)
    api_host, _, output = _serve(monkeypatch, capsys, tmp_path, "--host", host)
    assert api_host == host and "WARNING" not in output
    assert KEY not in output                                              # the key is never printed


def test_serve_tells_the_mcp_process_the_api_port(monkeypatch, capsys, tmp_path):
    import multiprocessing
    import uvicorn
    from behive import cli

    monkeypatch.setenv("BEHIVE_ENV_FILE", str(tmp_path / "no-such-env-file"))
    monkeypatch.setattr(cli, "_check_env", lambda: None)
    process = MagicMock()
    monkeypatch.setattr(uvicorn, "run", MagicMock())
    monkeypatch.setattr(multiprocessing, "Process", process)
    monkeypatch.setattr(sys, "argv", ["behive", "serve", "--port", "18091", "--mcp-port", "18090"])
    cli.main()
    assert process.call_args.kwargs["args"] == ("127.0.0.1", 18090, 18091)
    monkeypatch.setenv("BEHIVE_API_PORT", "placeholder")                  # restored by monkeypatch afterwards
    del os.environ["BEHIVE_API_PORT"]
    cli._run_mcp_server("127.0.0.1", 18090, 18091)                        # uvicorn.run is the stand-in
    assert os.environ["BEHIVE_API_PORT"] == "18091"


def test_serve_stopped_by_sigterm_stops_its_mcp_process(monkeypatch, capsys, tmp_path):
    """uvicorn shuts down on SIGTERM and then delivers the signal again; `behive serve` must
    still reach the point where it stops the MCP subprocess (the real processes are checked
    in test_sec_auth_pg.py)."""
    import multiprocessing
    import signal
    import uvicorn
    from behive import cli

    delivered = []
    outer = signal.signal(signal.SIGTERM, lambda signum, frame: delivered.append(signum))   # keeps pytest alive
    try:
        monkeypatch.setenv("BEHIVE_ENV_FILE", str(tmp_path / "no-such-env-file"))
        monkeypatch.setattr(cli, "_check_env", lambda: None)
        process = MagicMock()
        monkeypatch.setattr(multiprocessing, "Process", process)
        monkeypatch.setattr(uvicorn, "run", lambda *a, **k: signal.raise_signal(signal.SIGTERM))
        monkeypatch.setattr(sys, "argv", ["behive", "serve"])
        try:
            cli.main()
            exited = None
        except SystemExit as stop:
            exited = stop.code
        assert delivered == [], "SIGTERM was not handled by behive serve"
        assert exited == 0
        process.return_value.terminate.assert_called_once_with()
        signal.raise_signal(signal.SIGTERM)                                # the handler in place before is back
        assert delivered == [signal.SIGTERM]
    finally:
        signal.signal(signal.SIGTERM, outer)


# ─── Compose and the image ────────────────────────────────────────────────────

def _compose_services():
    """{service: {"ports": [...], "environment": [...]}} from docker-compose.yml (list items only)."""
    services, service, section = {}, None, None
    in_services = False
    for line in (REPO / "docker-compose.yml").read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        text = line.strip()
        if indent == 0:
            in_services = text == "services:"
            continue
        if not in_services:
            continue
        if indent == 2 and text.endswith(":"):
            service, section = text[:-1], None
            services[service] = {"ports": [], "environment": []}
        elif indent == 4 and service:
            section = text[:-1] if text.endswith(":") else None
        elif indent >= 6 and service and section in ("ports", "environment") and text.startswith("- "):
            services[service][section].append(text[2:].strip().strip('"').strip("'"))
    return services


def test_compose_publishes_every_port_on_loopback_only():
    services = _compose_services()
    assert set(services) >= {"behive", "postgres", "neo4j", "qdrant"}
    published = {name: spec["ports"] for name, spec in services.items()}
    assert sum(len(ports) for ports in published.values()) >= 6, published
    for name, ports in published.items():
        for port in ports:
            if name == "behive":
                # opened on purpose with one variable; the default is loopback
                assert port.startswith("${BEHIVE_BIND:-127.0.0.1}:"), (name, port)
            else:
                assert port.startswith("127.0.0.1:"), (name, port)       # the databases have no switch
            assert port.count(":") >= 2 + port.count(":-"), (name, port)  # address:host port:container port


def test_compose_passes_the_key_and_the_cors_origins_to_the_container():
    environment = _compose_services()["behive"]["environment"]
    for name in ("BEHIVE_API_KEY", "BEHIVE_AUTH_TOKEN", "BEHIVE_CORS_ORIGINS"):
        assert "%s=${%s:-}" % (name, name) in environment, environment


def test_the_image_listens_on_all_interfaces_inside_the_container():
    dockerfile = (REPO / "Dockerfile").read_text()
    assert '"serve", "--host", "0.0.0.0"' in dockerfile


def test_env_example_documents_the_variables_the_code_reads():
    from behive import auth

    example = (REPO / ".env.example").read_text()
    assert auth.KEY_ENV_VARS == ("BEHIVE_API_KEY", "BEHIVE_AUTH_TOKEN")
    for name in auth.KEY_ENV_VARS + (auth.CORS_ENV_VAR, "BEHIVE_BIND", "FORWARDED_ALLOW_IPS"):
        assert name in example, name
    assert "BEHIVE_HOST" not in example                                   # nothing reads it
