"""Claim context on the real boundary: private PostgreSQL, the real source-extraction writer and snapshot.

Only llm.complete is patched. The migration file is executed as shipped; the writer must work with and
without the column and never issue DDL itself. New names are looked up with getattr (RED fails on assertions).
"""
import asyncio
import json
import logging
from pathlib import Path

import pytest
from psycopg2.extras import Json

from test_repair1022_support import live_db  # noqa: F401  (fixture)

try:
    from behive.engine import claim_context as cc
except ImportError:  # RED: the module does not exist yet
    cc = None

pytestmark = pytest.mark.pg_harness

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / 'src/behive/migrations/20261130_claim_context.sql'
M = 'ctx-m'
URL_A = 'https://example.test/nis2-a'
URL_B = 'https://example.test/nis2-b'
CLAIM_1 = 'Kolejne audyty trzeba będzie przeprowadzać co najmniej raz na trzy lata.'
CLAIM_2 = 'Podmioty kluczowe w Polsce podlegają nowym obowiązkom od 2026 roku.'
CLAIM_3 = 'Dyrektywa NIS 2 obowiązuje w całej Unii Europejskiej.'
SOURCE = 'Ustawa o krajowym systemie cyberbezpieczeństwa. ' + CLAIM_2 + ' ' + CLAIM_1
CONTEXT_1 = {'subject': 'Podmioty kluczowe', 'document': 'Ustawa o krajowym systemie cyberbezpieczeństwa',
             'jurisdiction': 'Polsce', 'period': 'od 2026 roku'}


def reset_cache():
    assert cc is not None, 'behive.engine.claim_context does not exist'
    reset = getattr(cc, 'reset_column_cache', None)
    assert reset is not None, 'claim_context.reset_column_cache is missing'
    reset()


@pytest.fixture
def ctx_db(live_db, monkeypatch):  # noqa: F811
    with live_db.conn, live_db.conn.cursor() as cur:
        cur.execute('CREATE SEQUENCE hive_facts_seq START 9000')
        cur.execute("INSERT INTO hive_missions (id, topic, status, config) VALUES (%s, 'NIS 2', 'running', %s)",
                    (M, Json({})))
        for url in (URL_A, URL_B):
            cur.execute('INSERT INTO hive_content (id, mission_id, url, raw_text) VALUES '
                        '((SELECT COALESCE(MAX(id), 0) + 1 FROM hive_content), %s, %s, %s)', (M, url, SOURCE))
    return live_db


def migrate(db):
    with db.conn, db.conn.cursor() as cur:
        cur.execute(MIGRATION.read_text())


def drones():
    from behive.engine.process import ProcessingDrones
    instance = object.__new__(ProcessingDrones)
    instance.mission_id = M
    return instance


def fake_model(rows):
    def complete(**kwargs):
        return json.dumps(rows)
    return complete


def extract(monkeypatch, docs, rows, source=SOURCE):
    monkeypatch.setattr('behive.engine.llm.complete', fake_model(rows))
    return asyncio.run(drones()._extract_source_claims(
        [{'url': u, 'raw_text': source} for u in docs], 'NIS 2'))


def stored(db):
    with db.conn, db.conn.cursor() as cur:
        cur.execute('SELECT claim, source_url FROM hive_claims ORDER BY id')
        return cur.fetchall()


def stored_context(db):
    with db.conn, db.conn.cursor() as cur:
        cur.execute('SELECT claim, claim_context FROM hive_claims ORDER BY id')
        return cur.fetchall()


def rows_with_context():
    return [{'claim': CLAIM_1, 'evidence': CLAIM_1, 'confidence': .9, 'context': CONTEXT_1},
            {'claim': CLAIM_2, 'evidence': CLAIM_2, 'confidence': .85}]


def migration_warnings(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING and '20261130_claim_context.sql' in r.getMessage()]


def test_migration_runs_twice_without_error(ctx_db):
    assert MIGRATION.is_file(), MIGRATION
    with ctx_db.conn, ctx_db.conn.cursor() as cur:
        cur.execute("INSERT INTO hive_claims (id, mission_id, claim) VALUES (1, %s, 'before the migration')", (M,))
    migrate(ctx_db)
    migrate(ctx_db)
    with ctx_db.conn, ctx_db.conn.cursor() as cur:
        cur.execute("SELECT data_type, is_nullable FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = 'hive_claims' "
                    "AND column_name = 'claim_context'")
        assert cur.fetchall() == [('jsonb', 'YES')]
        cur.execute('SELECT claim_context FROM hive_claims WHERE id = 1')
        assert cur.fetchone() == (None,)


def test_writer_stores_context_json_when_the_column_exists(ctx_db, monkeypatch, caplog):
    migrate(ctx_db)
    reset_cache()
    with caplog.at_level(logging.WARNING):
        assert extract(monkeypatch, [URL_A], rows_with_context()) == 2
    assert dict(stored_context(ctx_db)) == {CLAIM_1: CONTEXT_1, CLAIM_2: None}
    assert migration_warnings(caplog) == []


def test_without_the_column_claims_are_stored_as_today_with_one_warning(ctx_db, monkeypatch, caplog):
    reset_cache()
    with caplog.at_level(logging.WARNING):
        assert extract(monkeypatch, [URL_A], rows_with_context()) == 2
        # A second document and a second pass in the same process must not repeat the warning.
        assert extract(monkeypatch, [URL_B], [dict(rows_with_context()[0], claim=CLAIM_3, evidence=CLAIM_3,
                                                context={'subject': 'Dyrektywa NIS 2'})],
                       source=CLAIM_3) == 1
    assert sorted(c for c, _ in stored(ctx_db)) == sorted([CLAIM_1, CLAIM_2, CLAIM_3])
    with ctx_db.conn, ctx_db.conn.cursor() as cur:
        cur.execute("SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
                    "AND table_name = 'hive_claims' AND column_name = 'claim_context'")
        assert cur.fetchall() == [], 'the writer must never create the column itself'
    assert len(migration_warnings(caplog)) == 1


def test_no_warning_when_no_claim_has_context(ctx_db, monkeypatch, caplog):
    reset_cache()
    plain = [{'claim': CLAIM_1, 'evidence': CLAIM_1, 'confidence': .9}]
    with caplog.at_level(logging.WARNING):
        assert extract(monkeypatch, [URL_A], plain) == 1
    assert migration_warnings(caplog) == []
    assert len(stored(ctx_db)) == 1


def test_dedupe_contract_is_unchanged_with_the_column(ctx_db, monkeypatch):
    migrate(ctx_db)
    reset_cache()
    first = dict(rows_with_context()[0])
    duplicate = dict(first, context={'subject': 'Podmioty kluczowe'})
    assert extract(monkeypatch, [URL_A], [first, duplicate]) == 1
    assert extract(monkeypatch, [URL_B], [duplicate]) == 0  # same claim text on another page
    assert stored_context(ctx_db) == [(CLAIM_1, CONTEXT_1)]


def test_one_transaction_per_document_is_unchanged(ctx_db, monkeypatch):
    migrate(ctx_db)
    reset_cache()
    with ctx_db.conn, ctx_db.conn.cursor() as cur:
        cur.execute("ALTER TABLE hive_claims ADD CONSTRAINT no_second CHECK (claim NOT LIKE '%trzy lata%')")
    rows = [dict(rows_with_context()[1], context={'subject': 'Podmioty kluczowe'}), rows_with_context()[0]]
    with pytest.raises(RuntimeError):
        extract(monkeypatch, [URL_A], rows)
    assert stored(ctx_db) == [], 'claims and progress of one document share one transaction'
    with ctx_db.conn, ctx_db.conn.cursor() as cur:
        cur.execute('SELECT config FROM hive_missions WHERE id = %s', (M,))
        config = cur.fetchone()[0]
    assert URL_A not in (config.get('source_extraction') or {}).get('attempted_urls', [])


def seed_snapshot(db, with_context):
    with db.conn, db.conn.cursor() as cur:
        for i, (claim, url) in enumerate([(CLAIM_1, URL_A), (CLAIM_2, URL_B)], start=1):
            if with_context:
                cur.execute('INSERT INTO hive_claims (id, mission_id, claim, source_url, confidence, claim_type, '
                            'claim_context) VALUES (%s,%s,%s,%s,%s,%s,%s)',
                            (i, M, claim, url, .9 - i / 100, 'source_extraction', Json(CONTEXT_1) if i == 1 else None))
            else:
                cur.execute('INSERT INTO hive_claims (id, mission_id, claim, source_url, confidence, claim_type) '
                            'VALUES (%s,%s,%s,%s,%s,%s)', (i, M, claim, url, .9 - i / 100, 'source_extraction'))


def test_snapshot_reads_context_when_the_column_exists(ctx_db):
    from behive.engine import claim_synthesis as cs
    migrate(ctx_db)
    seed_snapshot(ctx_db, True)
    rows = cs.load_snapshot(M)['rows']
    by_claim = {r['claim']: r.get('claim_context', 'missing') for r in rows}
    assert by_claim == {CLAIM_1: CONTEXT_1, CLAIM_2: None}


def test_snapshot_and_report_work_without_the_column(ctx_db, monkeypatch):
    from behive.engine import claim_synthesis as cs, llm
    seed_snapshot(ctx_db, False)
    snapshot = cs.load_snapshot(M)
    assert sorted(r['claim'] for r in snapshot['rows']) == sorted([CLAIM_1, CLAIM_2])
    assert all(not r.get('claim_context') for r in snapshot['rows'])
    prompts = []
    def complete(prompt, **kwargs):
        prompts.append(prompt)
        raise RuntimeError('offline')
    monkeypatch.setattr(llm, 'complete', complete)
    result = cs.persist_claim_synthesis(M, dry_run=True)
    assert CLAIM_1 in result['report'] and CLAIM_2 in result['report']
    assert all('"context"' not in p for p in prompts)


def test_persisted_context_reaches_the_report_input(ctx_db, monkeypatch):
    from behive.engine import claim_synthesis as cs, llm
    migrate(ctx_db)
    seed_snapshot(ctx_db, True)
    prompts = []
    def complete(prompt, **kwargs):
        prompts.append(prompt)
        raise RuntimeError('offline')
    monkeypatch.setattr(llm, 'complete', complete)
    cs.persist_claim_synthesis(M, dry_run=True)
    data = json.loads(prompts[0].split('DATA_JSON:\n', 1)[1].split('\n', 1)[0])
    contexts = {c['text']: c.get('context') for c in data['claims']}
    assert contexts == {CLAIM_1: CONTEXT_1, CLAIM_2: None}
