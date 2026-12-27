"""`behive serve` with a key, as real processes on a private PostgreSQL (live-shaped DDL).

The child is the real CLI entry point (`behive.cli.main`, no --host: the default address is
part of the check) with its MCP subprocess; only `_run_pipeline` is replaced in the child, so
a mission accepted by POST /research is stored but no engine process and no model call starts.
Stored data carries a marker: it must not leave either server without the key, and must come
back with it. research_topic must reach the API with the key the MCP server was given.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

from test_repair1022_support import live_db  # noqa: F401  (fixture)

pytestmark = [pytest.mark.pg_harness, pytest.mark.real_subprocess]

KEY = "sec-auth-pg-key-0123456789"
MARK = "SECAUTH-MARKER-5d1c"
MISSION = "m_secauth"

LAUNCHER = """
import sys
import uvicorn

_uvicorn_run = uvicorn.run


async def _no_pipeline(mission_id, topic, depth, scale=30):
    print("PIPELINE-STAND-IN", mission_id, flush=True)


def _run(app, **kwargs):
    if app == "behive.server:app":            # the API process, after the MCP subprocess was started
        import behive.server as server
        server._run_pipeline = _no_pipeline
    return _uvicorn_run(app, **kwargs)


uvicorn.run = _run
from behive.cli import main
sys.argv = ["behive", "serve"] + sys.argv[1:]
main()
"""

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http(url, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with _OPENER.open(request, timeout=30) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _listen_addresses(port):
    """Local addresses (hex, as in /proc/net/tcp*) of the listening sockets on ``port``."""
    found = []
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name, encoding="ascii") as handle:
                lines = handle.read().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            address, _, hex_port = parts[1].rpartition(":")
            if parts[3] == "0A" and int(hex_port, 16) == port:
                found.append(address)
    return found


class _Served:
    def __init__(self, live_db, tmp_path):
        import behive
        src = os.path.dirname(os.path.dirname(os.path.abspath(behive.__file__)))
        self.db = live_db
        self.api_port, self.mcp_port = _free_port(), _free_port()
        self.api = "http://127.0.0.1:%d" % self.api_port
        self.mcp = "http://127.0.0.1:%d/mcp" % self.mcp_port
        self.log_path = tmp_path / "serve.log"
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": src, "HOME": str(tmp_path),
               "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
               "BEHIVE_ENV_FILE": str(tmp_path / "no-such-env-file"),
               "DATABASE_URL": live_db.dsn, "BEHIVE_DB_URL": live_db.dsn, "BEHIVE_BACKEND": "postgres",
               "BEHIVE_MODEL": "openai/behive-test-double", "BEHIVE_API_KEY": KEY}
        self.log = open(str(self.log_path), "w")
        self.proc = subprocess.Popen(
            [sys.executable, "-c", LAUNCHER, "--port", str(self.api_port), "--mcp-port", str(self.mcp_port)],
            env=env, stdout=self.log, stderr=subprocess.STDOUT, cwd=str(tmp_path), start_new_session=True)
        try:
            for port in (self.api_port, self.mcp_port):
                self._wait(port)
        except BaseException:
            self.stop()
            raise

    def _wait(self, port):
        deadline = time.time() + 60
        while time.time() < deadline and self.proc.poll() is None:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return
            except OSError:
                time.sleep(0.2)
        raise AssertionError("behive serve did not start: " + self.output()[-2000:])

    def output(self):
        self.log.flush()
        return self.log_path.read_text(errors="replace")

    def stop(self):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(self.proc.pid, sig)
            except ProcessLookupError:
                break
            try:
                self.proc.wait(15)
                break
            except subprocess.TimeoutExpired:
                continue
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)      # the MCP subprocess, if it outlived its parent
        except ProcessLookupError:
            pass
        self.log.close()

    def tool(self, name, arguments, headers=None):
        return _http(self.mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": name, "arguments": arguments}}, headers)

    def missions(self):
        self.db.conn.rollback()
        with self.db.conn.cursor() as cur:
            cur.execute("SELECT id, topic, status FROM hive_missions ORDER BY id")
            rows = cur.fetchall()
        self.db.conn.rollback()
        return rows


@pytest.fixture
def served(live_db, tmp_path):
    with live_db.conn, live_db.conn.cursor() as cur:
        cur.execute("CREATE SEQUENCE IF NOT EXISTS hive_claims_id_seq")
        cur.execute("INSERT INTO hive_missions (id, topic, status, phase, synthesis, created_at) "
                    "VALUES (%s, %s, 'done', 'done', %s, NOW())",
                    (MISSION, "topic " + MARK, "# Report %s\n" % MARK + "Body of the report. " * 40))
        cur.execute("INSERT INTO hive_claims (id, mission_id, claim, quality_score, source_url, claim_type, "
                    "source_operation, is_garbage) "
                    "VALUES (nextval('hive_claims_id_seq'), %s, %s, 0.9, 'https://example.org/a', 'fact', 'extract', false)",
                    (MISSION, "The %s programme was approved in 2026 with a budget of 12 million euro." % MARK))
        cur.execute("INSERT INTO hive_sources (id, mission_id, url, title) "
                    "VALUES (nextval('hive_sources_id_seq'), %s, 'https://example.org/a', 'source')", (MISSION,))
    server = _Served(live_db, tmp_path)
    yield server
    server.stop()


TOOLS = (("list_missions", {}), ("get_report", {"mission_id": MISSION}),
         ("mission_status", {"job_id": MISSION}), ("search_knowledge", {"query": MARK}))
REST = ("/missions", "/research/" + MISSION, "/research/%s/report" % MISSION, "/claims/search?q=" + MARK,
        "/search?query=" + MARK)


def test_serve_listens_on_loopback_and_stored_data_needs_the_key(served):
    assert _listen_addresses(served.api_port) == ["0100007F"]            # 127.0.0.1, not 0.0.0.0 or ::
    assert _listen_addresses(served.mcp_port) == ["0100007F"]
    assert "WARNING" not in served.output()

    # without the key: nothing stored leaves either server
    for name, arguments in TOOLS:
        for headers in (None, {"Authorization": "Bearer wrong-key"}, {"X-API-Key": KEY + "x"}):
            status, body = served.tool(name, arguments, headers)
            assert status == 401 and MARK not in body, (name, headers, status, body[:200])
    for method in ("initialize", "tools/list"):
        assert _http(served.mcp, {"jsonrpc": "2.0", "id": 1, "method": method})[0] == 401
    for path in REST + ("/research/%s/status" % MISSION, "/intelligence/stats", "/intelligence/entity/" + MARK):
        status, body = _http(served.api + path)
        assert status == 401 and MARK not in body, (path, status, body[:200])
    assert _http(served.api + "/health")[0] == 200

    # with the key: as before
    for name, arguments in TOOLS:
        status, body = served.tool(name, arguments, {"Authorization": "Bearer " + KEY})
        result = json.loads(body)["result"]
        assert status == 200 and result["isError"] is False and MARK in result["content"][0]["text"], (name, body[:300])
    for path in REST:
        status, body = _http(served.api + path, headers={"X-API-Key": KEY})
        assert status == 200 and MARK in body, (path, status, body[:300])
    status, body = _http(served.mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, {"X-API-Key": KEY})
    assert status == 200 and len(json.loads(body)["result"]["tools"]) == 5


def test_research_topic_reaches_the_api_only_with_the_key(served):
    before = served.missions()
    assert [row[0] for row in before] == [MISSION]

    # without the key the MCP server refuses and the API is never asked
    status, body = served.tool("research_topic", {"query": "coastal erosion 2026"})
    assert status == 401
    status, body = _http(served.api + "/research", {"query": "coastal erosion 2026"})
    assert status == 401
    assert served.missions() == before

    # with the key the MCP server passes it on: the API accepts and stores the mission
    status, body = served.tool("research_topic", {"query": "coastal erosion 2026", "depth": 2}, {"X-API-Key": KEY})
    result = json.loads(body)["result"]
    text = result["content"][0]["text"]
    assert status == 200 and result["isError"] is False, body
    assert "job_id" in text and "Invalid or missing API key" not in text, text
    after = served.missions()
    new = [row for row in after if row[0] != MISSION]
    assert len(new) == 1 and new[0][1] == "coastal erosion 2026" and new[0][2] == "queued", after
    assert new[0][0] in text
    for _ in range(50):
        if "PIPELINE-STAND-IN " + new[0][0] in served.output():
            break
        time.sleep(0.1)
    assert "PIPELINE-STAND-IN " + new[0][0] in served.output()

    # a refusal by the API (here: 422 for an invalid depth) is an error result, nothing is stored
    status, body = served.tool("research_topic", {"query": "coastal erosion 2026", "depth": 99},
                               {"Authorization": "Bearer " + KEY})
    assert status == 200 and json.loads(body)["result"]["isError"] is True, body
    assert served.missions() == after


def _port_closed(port, seconds=20):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
        except OSError:
            return True
        time.sleep(0.2)
    return False


@pytest.mark.parametrize("how", ["SIGTERM", "SIGKILL"])
def test_a_stopped_serve_leaves_no_mcp_server_behind(served, how):
    """Only the `behive serve` process gets the signal (as from `kill` or a supervisor). Its
    MCP subprocess must stop too: left behind it would keep the port and keep answering with
    the old key and settings after a restart. SIGKILL: the parent cannot clean up (Linux)."""
    assert _http(served.mcp, {"jsonrpc": "2.0", "id": 1, "method": "initialize"}, {"X-API-Key": KEY})[0] == 200
    os.kill(served.proc.pid, getattr(signal, how))
    served.proc.wait(30)
    assert _port_closed(served.api_port)
    assert _port_closed(served.mcp_port), "the MCP server outlived behive serve (%s)" % how
