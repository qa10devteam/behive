"""One invalid model answer on the real boundary (I-JSON-DOC): private PostgreSQL, the real source-extraction writer.

Only llm.complete is patched. The invalid document must not be stored or marked attempted (it stays pending for a
later pass); the other documents of the same pass are stored and marked attempted.
"""
import asyncio
import json
import logging
import re

import pytest
from psycopg2.extras import Json

from test_repair1022_support import live_db  # noqa: F401  (fixture)

pytestmark = pytest.mark.pg_harness

M = 'invalid-answer-m'
MARKER = 'PRIVATE_PROVIDER_MARKER_7731'
URLS = [f'https://example.test/doc{i}' for i in range(1, 5)]


def text(i):
    return f'Acme supplied {i}0 warehouse monitoring systems in Poland during 2025.'


@pytest.fixture
def invalid_db(live_db, monkeypatch):  # noqa: F811
    monkeypatch.setenv('BEHIVE_A3_CONCURRENCY', '1')
    monkeypatch.delenv('BEHIVE_PHASE_DEADLINE', raising=False)
    with live_db.conn, live_db.conn.cursor() as cur:
        cur.execute('CREATE SEQUENCE hive_facts_seq START 9000')
        cur.execute("INSERT INTO hive_missions (id, topic, status, config) VALUES (%s, 'Warehouse', 'running', %s)",
                    (M, Json({})))
        for i, url in enumerate(URLS, start=1):
            cur.execute('INSERT INTO hive_content (id, mission_id, url, raw_text) VALUES (%s, %s, %s, %s)',
                        (i, M, url, text(i)))
    return live_db


def drones():
    from behive.engine.process import ProcessingDrones
    instance = object.__new__(ProcessingDrones)
    instance.mission_id = M
    return instance


def fake_model(answers):
    def complete(**kwargs):
        i = int(re.search(r'Acme supplied (\d)0', kwargs['prompt']).group(1))
        return answers.get(i, json.dumps([{'claim': text(i), 'evidence': text(i), 'confidence': .9}]))
    return complete


def extract(monkeypatch, answers):
    monkeypatch.setattr('behive.engine.llm.complete', fake_model(answers))
    return asyncio.run(drones()._extract_source_claims(
        [{'url': url, 'raw_text': text(i)} for i, url in enumerate(URLS, start=1)], 'Warehouse'))


def stored(db):
    with db.conn, db.conn.cursor() as cur:
        cur.execute('SELECT claim, source_url FROM hive_claims ORDER BY id')
        return cur.fetchall()


def source_extraction_state(db):
    with db.conn, db.conn.cursor() as cur:
        cur.execute('SELECT config FROM hive_missions WHERE id = %s', (M,))
        config = cur.fetchone()[0]
    return json.loads(config) if isinstance(config, str) else config


def phase_summary(caplog):
    records = [r for r in caplog.records if hasattr(r, 'phase_a3_counts')]
    assert len(records) == 1
    return records[0]


@pytest.mark.parametrize('answer', ['truncated [{"claim": "' + MARKER, '{"x": "' + MARKER + '"}', '[3]'])
def test_invalid_answer_for_one_document_leaves_it_pending_and_stores_the_rest(invalid_db, monkeypatch, caplog, answer):
    with caplog.at_level(logging.DEBUG):
        saved = extract(monkeypatch, {2: answer})
    assert saved == 3
    assert stored(invalid_db) == [(text(i), URLS[i - 1]) for i in (1, 3, 4)]
    state = source_extraction_state(invalid_db)['source_extraction']
    assert state['attempted_urls'] == sorted([URLS[0], URLS[2], URLS[3]])
    assert URLS[1] not in state['attempted_urls']
    assert state['pending'] == 1
    record = phase_summary(caplog)
    assert record.phase_a3_status == 'partial'
    assert record.phase_a3_counts['pending'] == 1
    assert record.phase_a3_counts['claims_saved'] == 3
    assert MARKER not in caplog.text


def test_next_pass_retries_only_the_invalid_document(invalid_db, monkeypatch):
    assert extract(monkeypatch, {2: 'truncated [{'}) == 3
    calls = []
    inner = fake_model({})

    def complete(**kwargs):
        calls.append(int(re.search(r'Acme supplied (\d)0', kwargs['prompt']).group(1)))
        return inner(**kwargs)
    monkeypatch.setattr('behive.engine.llm.complete', complete)
    saved = asyncio.run(drones()._extract_source_claims(
        [{'url': url, 'raw_text': text(i)} for i, url in enumerate(URLS, start=1)], 'Warehouse'))
    assert saved == 1 and calls == [2]
    assert sorted(c for c, _ in stored(invalid_db)) == sorted(text(i) for i in range(1, 5))
    assert source_extraction_state(invalid_db)['source_extraction']['pending'] == 0
