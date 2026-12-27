"""`behive serve` and the edges of the key check: settings files, address hand-over, start messages, other scopes."""

import asyncio
import json
import os

import pytest

KEY = "serve-test-key"
KEY_NAMES = ("BEHIVE_API_KEY", "BEHIVE_AUTH_TOKEN")


@pytest.fixture(autouse=True)
def _no_key(monkeypatch):
    for name in KEY_NAMES + ("BEHIVE_API_HOST", "BEHIVE_API_PORT"):
        monkeypatch.setenv(name, "")            # restored afterwards, also when the code under test sets it
        monkeypatch.delenv(name)


def _apps():
    from behive import mcp_server, server
    return {"api": server.app, "mcp": mcp_server.app}


def _call(app, scope, body=b""):
    """The messages an ASGI app sends for one request or websocket handshake."""
    sent, inbox = [], [{"type": "http.request", "body": body}, {"type": "http.disconnect"}]
    if scope["type"] == "websocket":
        inbox = [{"type": "websocket.connect"}, {"type": "websocket.disconnect", "code": 1000}]

    async def receive():
        return inbox.pop(0) if inbox else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    base = {"asgi": {"version": "3.0"}, "headers": [], "query_string": b"", "client": ("192.0.2.7", 1), "server": ("t", 80),
            "scheme": "http", "http_version": "1.1", "root_path": "", "method": "GET"}
    path = scope["path"]
    asyncio.run(app({**base, "raw_path": path.encode(), **scope}, receive, send))
    return sent


# ─── the key reaches the server from the runtime file ─────────────────────────

@pytest.mark.parametrize("line", ["BEHIVE_API_KEY=%s", "export BEHIVE_API_KEY=%s", 'export  BEHIVE_API_KEY="%s"',
                                  "export\tBEHIVE_API_KEY='%s'", "BEHIVE_AUTH_TOKEN=%s   # my key"])
def test_the_runtime_file_sets_the_key(monkeypatch, tmp_path, line):
    from behive import auth, cli
    (tmp_path / "env").write_text(line % KEY + "\n")
    monkeypatch.setenv("BEHIVE_ENV_FILE", str(tmp_path / "env"))
    cli._load_runtime_env()
    assert auth.configured_key() == KEY


@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_key_in_the_environment_does_not_hide_the_key_in_the_file(monkeypatch, tmp_path, blank):
    from behive import auth, cli
    (tmp_path / "env").write_text(f"BEHIVE_API_KEY={KEY}\nBEHIVE_MODEL=from-file\n")
    monkeypatch.setenv("BEHIVE_ENV_FILE", str(tmp_path / "env"))
    monkeypatch.setenv("BEHIVE_API_KEY", blank)
    monkeypatch.setenv("BEHIVE_MODEL", "")
    cli._load_runtime_env()
    assert auth.configured_key() == KEY
    assert os.environ["BEHIVE_MODEL"] == "", "every other explicit value still wins, also an empty one"


@pytest.mark.parametrize("name", KEY_NAMES)
def test_an_explicit_key_wins_over_the_file(monkeypatch, tmp_path, name):
    from behive import auth, cli
    (tmp_path / "env").write_text("BEHIVE_API_KEY=from-file\nBEHIVE_AUTH_TOKEN=from-file\n")
    monkeypatch.setenv("BEHIVE_ENV_FILE", str(tmp_path / "env"))
    monkeypatch.setenv(name, KEY)
    cli._load_runtime_env()
    assert auth.configured_key() == KEY


def test_a_public_comment_never_becomes_the_key(monkeypatch, tmp_path):
    """Every setting of .env.example uncommented, without a value: no key, not a key everybody can read."""
    import pathlib
    import re
    from behive import auth, cli
    example = (pathlib.Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    lines = [m.group(0) for m in re.finditer(r"(?:BEHIVE_API_KEY|BEHIVE_AUTH_TOKEN)=.*", example)]
    assert len(lines) >= 2
    monkeypatch.setenv("BEHIVE_ENV_FILE", str(tmp_path / "env"))
    for text in lines + ["BEHIVE_API_KEY=  # set me", "BEHIVE_AUTH_TOKEN=# set me"]:
        for name in KEY_NAMES:
            monkeypatch.delenv(name, raising=False)
        (tmp_path / "env").write_text(text + "\n")
        cli._load_runtime_env()
        assert auth.configured_key() == "", text


def test_the_cli_and_the_check_use_the_same_names():
    from behive import auth, cli
    assert tuple(cli._KEY_ENV_VARS) == tuple(auth.KEY_ENV_VARS) == KEY_NAMES


# ─── the API always says whether it asks for a key ────────────────────────────

def _start_output(monkeypatch, capsys):
    from behive import server
    monkeypatch.setattr(server, "get_db", lambda: (_ for _ in ()).throw(RuntimeError("no database in this test")))
    monkeypatch.setattr(server, "_resume_queued_missions", lambda: [])

    async def start():
        async with server.lifespan(server.app):
            pass
    asyncio.run(start())
    return capsys.readouterr().out


def test_the_start_message_says_that_no_key_is_set(monkeypatch, capsys):
    out = _start_output(monkeypatch, capsys)
    assert "BEHIVE_API_KEY is not set" in out and "reverse proxy" in out


def test_the_start_message_says_that_a_key_is_required(monkeypatch, capsys):
    monkeypatch.setenv("BEHIVE_AUTH_TOKEN", KEY)
    out = _start_output(monkeypatch, capsys)
    assert "API key required" in out and "not set" not in out and KEY not in out


# ─── research_topic calls the API where it really listens ─────────────────────

@pytest.mark.parametrize("bind,expected", [
    ("127.0.0.1", "http://127.0.0.1:18091/research"), ("0.0.0.0", "http://127.0.0.1:18091/research"),
    ("", "http://127.0.0.1:18091/research"), ("::", "http://[::1]:18091/research"),
    ("::0", "http://[::1]:18091/research"), ("0:0:0:0:0:0:0:0", "http://[::1]:18091/research"),
    ("::1", "http://[::1]:18091/research"), ("192.0.2.10", "http://192.0.2.10:18091/research"),
    ("behive.internal", "http://behive.internal:18091/research")])
def test_research_topic_calls_the_address_and_port_of_its_own_serve(monkeypatch, bind, expected):
    import httpx
    import uvicorn
    from behive import cli, mcp_server

    urls = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, **kwargs):
            urls.append(url)
            return httpx.Response(200, json={"job_id": "x"})

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    monkeypatch.setenv("BEHIVE_API_PORT", "9999")          # a stale value must not send the key to another process
    monkeypatch.setenv("BEHIVE_API_HOST", "stale.example")
    cli._run_mcp_server(bind, 18090, 18091)
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    asyncio.run(mcp_server._tool_research(1, {"query": "q"}))
    assert urls == [expected]


# ─── the check covers every scope and nothing answers in front of it ──────────

@pytest.mark.parametrize("which", ["api", "mcp"])
def test_a_websocket_needs_the_key(monkeypatch, which):
    from behive.auth import ApiKeyMiddleware
    reached = []

    async def inner(scope, receive, send):
        reached.append(scope["type"])

    guarded = ApiKeyMiddleware(inner)
    monkeypatch.setenv("BEHIVE_API_KEY", KEY)
    sent = _call(guarded, {"type": "websocket", "path": "/ws"})
    assert reached == [] and [m["type"] for m in sent] == ["websocket.close"]
    _call(guarded, {"type": "websocket", "path": "/ws", "headers": [(b"x-api-key", KEY.encode())]})
    assert reached == ["websocket"]
    assert ApiKeyMiddleware in [m.cls for m in _apps()[which].user_middleware]


def test_only_known_layers_run_in_front_of_the_key_check():
    """A middleware added after ApiKeyMiddleware runs before it and could answer without the key."""
    from behive import server
    from behive.auth import ApiKeyMiddleware

    for name, app in _apps().items():
        layers = [m.cls for m in app.user_middleware]                       # outermost first
        assert layers.count(ApiKeyMiddleware) == 1, name
        in_front = app.user_middleware[:layers.index(ApiKeyMiddleware)]
        names = [getattr(m.kwargs.get("dispatch"), "__name__", m.cls.__name__) for m in in_front]
        assert set(names) <= {"_ListedOriginsCORS", server.security_middleware.__name__}, (name, names)


def test_the_research_limit_holds_under_a_root_path(monkeypatch):
    from behive import server
    limits = []
    monkeypatch.setattr(server._rate_limiter, "is_allowed", lambda key: True)
    monkeypatch.setattr(server._research_limiter, "is_allowed", lambda key: limits.append(key) or False)
    for root, path in (("", "/research"), ("/api", "/api/research")):
        sent = _call(server.app, {"type": "http", "method": "POST", "path": path, "root_path": root})
        assert sent[0]["status"] == 429, (root, path)
    assert limits == ["192.0.2.7", "192.0.2.7"]


# ─── what the public schema and the answers say ───────────────────────────────

def test_the_public_schema_promises_no_open_route():
    text = json.dumps([app.openapi() for app in _apps().values()]).lower()
    for claim in ("no auth", "auth not required", "no api key", "zero-auth", "without auth"):
        assert claim not in text, claim


def test_the_brand_check_limit_says_when_to_come_back(monkeypatch):
    from fastapi import HTTPException
    from behive import brand_check
    monkeypatch.setattr(brand_check, "_rate_check", lambda key: False)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(brand_check.check_brand_visibility(brand_check.BrandCheckRequest(brand_name="Example")))
    assert refused.value.status_code == 429 and refused.value.headers == {"Retry-After": "3600"}


def test_a_hanging_mcp_process_is_killed(monkeypatch, tmp_path):
    import multiprocessing
    import sys
    from unittest.mock import MagicMock
    import uvicorn
    from behive import cli

    process = MagicMock()
    process.return_value.is_alive.return_value = True
    monkeypatch.setenv("BEHIVE_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setattr(cli, "_check_env", lambda: None)
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    monkeypatch.setattr(multiprocessing, "Process", process)
    monkeypatch.setattr(sys, "argv", ["behive", "serve"])
    cli.main()
    names = [c[0] for c in process.return_value.method_calls]
    assert names == ["start", "terminate", "join", "is_alive", "kill", "join"]
    assert all(c.kwargs["timeout"] <= 10 for c in process.return_value.join.call_args_list)


def test_a_second_signal_during_the_stop_still_kills_the_mcp_process(monkeypatch, tmp_path):
    import multiprocessing
    import signal
    import sys
    from unittest.mock import MagicMock
    import uvicorn
    from behive import cli

    process, before = MagicMock(), signal.getsignal(signal.SIGTERM)
    process.return_value.is_alive.return_value = True
    process.return_value.join.side_effect = [KeyboardInterrupt, None]
    monkeypatch.setenv("BEHIVE_ENV_FILE", str(tmp_path / "none"))
    monkeypatch.setattr(cli, "_check_env", lambda: None)
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    monkeypatch.setattr(multiprocessing, "Process", process)
    monkeypatch.setattr(sys, "argv", ["behive", "serve"])
    with pytest.raises(KeyboardInterrupt):
        cli.main()
    process.return_value.kill.assert_called_once_with()
    assert signal.getsignal(signal.SIGTERM) is before


@pytest.mark.parametrize("value,url", [("::1", "http://[::1]:8091/research"), ("0.0.0.0", "http://127.0.0.1:8091/research")])
def test_a_standalone_mcp_server_accepts_a_plain_address(monkeypatch, value, url):
    import httpx
    from behive import mcp_server
    seen = []

    async def post(self, target, **kwargs):
        seen.append(target)
        return httpx.Response(200, json={})
    monkeypatch.setenv("BEHIVE_API_HOST", value)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    asyncio.run(mcp_server._tool_research(1, {"query": "q"}))
    assert seen == [url]
