"""Missions left 'queued' by an API restart are re-scheduled on startup (offline).

The pipeline (`_run_pipeline`) is replaced by a recorder: no engine child, no model, no network. The mission
table is a real SQL engine (sqlite file) behind a patched `server.get_db`, so the resume query itself is executed;
the PostgreSQL behaviour is covered by tests/test_diag1130_queue_resume_pg.py.
"""
import asyncio
import json
import logging
import sqlite3
import time

import pytest

from behive import server

# These tests exercise the startup resume itself; tests/conftest.py makes it inert for every other test.
pytestmark = pytest.mark.resume_queued

NEW_NAME = "_resume_queued_missions"


@pytest.fixture
def calls(monkeypatch):
    """Record what the resume hands to the pipeline; reset the module-level resume state around each test."""
    recorded = []

    async def fake_pipeline(mission_id, topic, depth, scale=30):
        recorded.append((mission_id, topic, depth, scale))

    monkeypatch.setattr(server, "_run_pipeline", fake_pipeline)
    monkeypatch.setattr(server, "_resumed_mission_ids", set(), raising=False)
    monkeypatch.setattr(server, "_resume_tasks", set(), raising=False)
    monkeypatch.setattr(server, "_emit_event", lambda *a, **k: None)
    return recorded


@pytest.fixture
def make_db(tmp_path, monkeypatch):
    """rows: (id, topic, status, config_text_or_None, created_at); returns the patched factory."""
    def build(rows):
        path = str(tmp_path / "missions.sqlite")
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE hive_missions (id TEXT PRIMARY KEY, topic TEXT, status TEXT, phase TEXT, "
                    "config TEXT, created_at TEXT)")
        con.executemany("INSERT INTO hive_missions VALUES (?,?,?,?,?,?)",
                        [(i, t, s, s, c, ts) for i, t, s, c, ts in rows])
        con.commit()
        con.close()
        monkeypatch.setattr(server, "get_db", lambda: sqlite3.connect(path))
        return path
    return build


def _resume_fn():
    fn = getattr(server, NEW_NAME, None)
    assert fn is not None, f"behive.server.{NEW_NAME} does not exist: queued missions are not resumed on startup"
    return fn


def _run_resume():
    """Call the resume inside a running loop (it creates tasks) and let the created tasks run."""
    fn = _resume_fn()

    async def go():
        ids = fn()
        for _ in range(5):
            await asyncio.sleep(0)
        return ids
    return asyncio.run(go())


def _config(**kw):
    return json.dumps(kw)


def test_only_queued_missions_are_scheduled_oldest_first_with_their_depth_and_scale(calls, make_db):
    make_db([
        ("m-late", "late topic", "queued", _config(depth=5, scale=100), "2026-11-30 10:00:00"),
        ("m-done", "done topic", "done", _config(depth=1, scale=10), "2026-11-30 01:00:00"),
        ("m-early", "early topic", "queued", _config(depth=2, scale=50), "2026-11-30 08:00:00"),
        ("m-running", "running topic", "running", _config(depth=4, scale=60), "2026-11-30 07:00:00"),
        ("m-error", "error topic", "error", _config(depth=4, scale=60), "2026-11-30 06:00:00"),
        ("m-upper", "upper topic", "Queued", _config(depth=4, scale=60), "2026-11-30 05:00:00"),
        ("m-null", "null topic", None, _config(depth=4, scale=60), "2026-11-30 04:00:00"),
    ])
    ids = _run_resume()
    assert ids == ["m-early", "m-late"]
    assert calls == [("m-early", "early topic", 2, 50), ("m-late", "late topic", 5, 100)]


def test_same_created_at_is_ordered_by_id(calls, make_db):
    make_db([
        ("m-b", "b", "queued", _config(depth=3, scale=30), "2026-11-30 08:00:00"),
        ("m-a", "a", "queued", _config(depth=3, scale=30), "2026-11-30 08:00:00"),
    ])
    assert _run_resume() == ["m-a", "m-b"]
    assert [c[0] for c in calls] == ["m-a", "m-b"]


@pytest.mark.parametrize("config", [
    None,
    "",
    "not json",
    "[1, 2]",
    "null",
    "{}",
    _config(depth=9, scale=5),            # both out of the ResearchRequest range
    _config(depth="x", scale=None),
    _config(depth=True, scale=False),     # booleans are not numbers here
    _config(depth=2.5, scale="40"),
    _config(reasoning_effort="low"),      # efforts only: no depth/scale
])
def test_missing_or_invalid_config_falls_back_to_request_defaults(calls, make_db, config):
    make_db([("m-1", "topic", "queued", config, "2026-11-30 08:00:00")])
    assert _run_resume() == ["m-1"]
    assert calls == [("m-1", "topic", 3, 30)]


def test_one_valid_and_one_invalid_field_are_resolved_separately(calls, make_db):
    make_db([("m-1", "t", "queued", _config(depth=4, scale=9999), "2026-11-30 08:00:00"),
             ("m-2", "t", "queued", _config(depth=0, scale=77), "2026-11-30 09:00:00")])
    _run_resume()
    assert calls == [("m-1", "t", 4, 30), ("m-2", "t", 3, 77)]


def test_event_log_line_and_task_references(calls, make_db, monkeypatch, caplog):
    events = []
    monkeypatch.setattr(server, "_emit_event", lambda mid, ev, data=None, *a, **k: events.append((mid, ev, data)))
    make_db([("m-1", "one", "queued", _config(depth=2, scale=20), "2026-11-30 08:00:00"),
             ("m-2", "two", "queued", _config(depth=2, scale=20), "2026-11-30 09:00:00"),
             ("m-3", "three", "running", _config(depth=2, scale=20), "2026-11-30 07:00:00")])
    fn = _resume_fn()
    caplog.set_level(logging.INFO, logger=server.log.name)

    async def go():
        ids = fn()
        held = set(server._resume_tasks)       # a reference is kept while the tasks are pending
        for _ in range(5):
            await asyncio.sleep(0)
        return ids, held

    ids, held = asyncio.run(go())
    assert ids == ["m-1", "m-2"]
    assert len(held) == 2 and all(isinstance(t, asyncio.Task) for t in held)
    assert server._resume_tasks == set()       # discarded on completion
    assert events == [("m-1", "queued", {"resumed": True, "message": "Resumed after API restart"}),
                      ("m-2", "queued", {"resumed": True, "message": "Resumed after API restart"})]
    info = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO and r.name == server.log.name]
    resumed = [m for m in info if "m-1" in m and "m-2" in m]
    assert len(resumed) == 1 and "2" in resumed[0] and "m-3" not in resumed[0]


def test_nothing_queued_schedules_nothing(calls, make_db):
    make_db([("m-1", "t", "done", _config(depth=2, scale=20), "2026-11-30 08:00:00")])
    assert _run_resume() == []
    assert calls == []


def test_a_second_call_in_the_same_process_does_not_schedule_again(calls, make_db):
    make_db([("m-1", "t", "queued", _config(depth=2, scale=20), "2026-11-30 08:00:00"),
             ("m-2", "t", "queued", _config(depth=2, scale=20), "2026-11-30 09:00:00")])
    fn = _resume_fn()

    async def go():
        first = fn()
        second = fn()                          # while the first tasks are still pending
        for _ in range(5):
            await asyncio.sleep(0)
        third = fn()                           # after they finished; the rows are still 'queued' in this fake
        for _ in range(5):
            await asyncio.sleep(0)
        return first, second, third

    first, second, third = asyncio.run(go())
    assert first == ["m-1", "m-2"] and second == [] and third == []
    assert [c[0] for c in calls] == ["m-1", "m-2"]


def test_database_unavailable_is_a_warning_not_an_error(calls, monkeypatch, caplog):
    def down():
        raise RuntimeError("Cannot connect to PostgreSQL")

    monkeypatch.setattr(server, "get_db", down)
    caplog.set_level(logging.WARNING, logger=server.log.name)
    assert _run_resume() == []
    assert calls == []
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_failing_query_is_a_warning_not_an_error(calls, tmp_path, monkeypatch, caplog):
    empty = str(tmp_path / "empty.sqlite")
    sqlite3.connect(empty).close()              # no hive_missions table: the query fails
    monkeypatch.setattr(server, "get_db", lambda: sqlite3.connect(empty))
    caplog.set_level(logging.WARNING, logger=server.log.name)
    assert _run_resume() == []
    assert calls == []
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def _wait_for(predicate, seconds=3.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not predicate():
        time.sleep(0.01)


def test_api_startup_triggers_the_resume_once(calls, make_db):
    from fastapi.testclient import TestClient

    make_db([("m-2", "second", "queued", _config(depth=2, scale=20), "2026-11-30 09:00:00"),
             ("m-1", "first", "queued", _config(depth=4, scale=80), "2026-11-30 08:00:00"),
             ("m-0", "other", "running", _config(depth=1, scale=10), "2026-11-30 07:00:00")])
    with TestClient(server.app):
        _wait_for(lambda: len(calls) >= 2)
        assert calls == [("m-1", "first", 4, 80), ("m-2", "second", 2, 20)]
    assert calls == [("m-1", "first", 4, 80), ("m-2", "second", 2, 20)]


def test_api_starts_when_the_database_is_down(calls, monkeypatch):
    from fastapi.testclient import TestClient

    def down():
        raise RuntimeError("Cannot connect to PostgreSQL")

    monkeypatch.setattr(server, "get_db", down)
    with TestClient(server.app) as client:
        assert client.get("/docs").status_code == 200
    assert calls == []


def test_api_starts_even_if_the_resume_itself_raises(calls, monkeypatch):
    from fastapi.testclient import TestClient

    def boom():
        raise ValueError("unexpected")

    monkeypatch.setattr(server, NEW_NAME, boom, raising=False)
    with TestClient(server.app) as client:
        assert client.get("/docs").status_code == 200
