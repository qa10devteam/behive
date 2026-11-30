"""Queued missions are resumed after an API restart, on the real boundary: private PostgreSQL (live-shaped DDL).

`_run_pipeline` is replaced by a recorder (no engine child, no model, nothing leaves the process). The resume
reads hive_missions through the server's own `get_db`; every row must come out of it unchanged.
"""
import asyncio
import json
import logging
import time

import psycopg2
import pytest

from test_repair1022_support import live_db  # noqa: F401  (fixture)

pytestmark = pytest.mark.pg_harness

# id, topic, status, phase, config, hours ago
ROWS = [
    ("q-late", "late topic", "queued", "queued", {"depth": 5, "scale": 100, "reasoning_effort": "low"}, 1),
    ("q-early", "early topic", "queued", "queued", {"depth": 2, "scale": 50}, 3),
    ("q-nodepth", "no depth topic", "queued", "queued", {"scale": 77}, 2),
    ("m-done", "done topic", "done", "done", {"depth": 1, "scale": 10}, 9),
    ("m-running", "running topic", "running", "harvest", {"depth": 4, "scale": 60}, 8),
    ("m-error", "error topic", "error", "synth", {"depth": 4, "scale": 60}, 7),
    ("m-upper", "other case", "Queued", "queued", {"depth": 4, "scale": 60}, 6),
]
EXPECTED = [("q-early", "early topic", 2, 50), ("q-nodepth", "no depth topic", 3, 77), ("q-late", "late topic", 5, 100)]


@pytest.fixture
def env(live_db, monkeypatch):
    from behive import server

    calls = []

    async def fake_pipeline(mission_id, topic, depth, scale=30):
        calls.append((mission_id, topic, depth, scale))

    monkeypatch.setattr(server, "get_db", lambda: psycopg2.connect(live_db.dsn))
    monkeypatch.setattr(server, "_run_pipeline", fake_pipeline)
    monkeypatch.setattr(server, "_resumed_mission_ids", set(), raising=False)
    monkeypatch.setattr(server, "_resume_tasks", set(), raising=False)
    events = []
    monkeypatch.setattr(server, "_emit_event", lambda mid, ev, data=None, *a, **k: events.append((mid, ev, data)))
    with live_db.conn, live_db.conn.cursor() as cur:
        for mid, topic, status, phase, config, hours in ROWS:
            cur.execute(
                "INSERT INTO hive_missions (id, topic, status, phase, config, created_at) "
                "VALUES (%s,%s,%s,%s,%s::jsonb, NOW() - make_interval(hours => %s))",
                (mid, topic, status, phase, json.dumps(config), hours))
    return server, calls, events, live_db


def _snapshot(live_db):
    live_db.conn.rollback()
    with live_db.conn.cursor() as cur:
        cur.execute("SELECT * FROM hive_missions ORDER BY id")
        rows = cur.fetchall()
    live_db.conn.rollback()
    return rows


def _resume(server):
    fn = getattr(server, "_resume_queued_missions", None)
    assert fn is not None, "behive.server._resume_queued_missions does not exist"

    async def go():
        ids = fn()
        for _ in range(5):
            await asyncio.sleep(0)
        return ids
    return asyncio.run(go())


def test_resume_schedules_exactly_the_queued_missions_oldest_first_and_changes_no_row(env):
    server, calls, events, live_db = env
    before = _snapshot(live_db)
    assert len(before) == len(ROWS)

    ids = _resume(server)

    assert ids == ["q-early", "q-nodepth", "q-late"]
    assert calls == EXPECTED
    assert [(m, e) for m, e, _ in events] == [("q-early", "queued"), ("q-nodepth", "queued"), ("q-late", "queued")]
    assert all(d == {"resumed": True, "message": "Resumed after API restart"} for _, _, d in events)
    after = _snapshot(live_db)
    assert after == before                      # every row: status, phase, config, timestamps untouched
    assert {r[0]: (r[10], r[3]) for r in after} == {m: (s, p) for m, _, s, p, _, _ in ROWS}


def test_second_call_in_the_same_process_schedules_nothing_new(env):
    server, calls, _, live_db = env
    fn = getattr(server, "_resume_queued_missions", None)
    assert fn is not None, "behive.server._resume_queued_missions does not exist"

    async def go():
        first = fn()
        for _ in range(5):
            await asyncio.sleep(0)
        return first, fn()

    first, second = asyncio.run(go())
    assert first == ["q-early", "q-nodepth", "q-late"]
    assert second == []                        # the rows are still 'queued' (the recorder does not run them)
    assert calls == EXPECTED


def test_api_startup_resumes_once_with_the_real_database(env):
    from fastapi.testclient import TestClient

    server, calls, _, live_db = env
    before = _snapshot(live_db)
    with TestClient(server.app):
        end = time.monotonic() + 3
        while len(calls) < 3 and time.monotonic() < end:
            time.sleep(0.01)
    assert calls == EXPECTED
    assert _snapshot(live_db) == before


def test_database_error_does_not_stop_the_api(env, monkeypatch, caplog):
    from fastapi.testclient import TestClient

    server, calls, _, live_db = env

    def refuse():
        raise RuntimeError("Cannot connect to PostgreSQL")

    monkeypatch.setattr(server, "get_db", refuse)
    caplog.set_level(logging.WARNING, logger=server.log.name)
    with TestClient(server.app) as client:
        assert client.get("/docs").status_code == 200
    assert calls == []
    assert any(r.levelno == logging.WARNING for r in caplog.records)
