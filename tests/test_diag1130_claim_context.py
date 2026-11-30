"""Claim context next to the verbatim quote (I-CLAIMCTX), offline: only llm.complete is patched.

Context (subject, document, jurisdiction, period) is optional model-selected metadata. Each field must be a
short verbatim span of the same source excerpt; it never decides whether a claim is accepted and it is never
evidence. New names are looked up with getattr so the tests fail on an assertion, not on an import error.
"""
import asyncio
import json
import logging
import re
from pathlib import Path

import pytest

from behive.engine import claim_synthesis as cs
from behive.engine import llm
from behive.engine.source_extraction import extract_source_claims

try:
    from behive.engine import claim_context as cc
except ImportError:  # RED: the module does not exist yet
    cc = None

ROOT = Path(__file__).resolve().parents[1]
URL = 'https://example.test/nis2'
TOPIC = 'Cyberbezpieczeństwo'
CLAIM = 'Kolejne audyty trzeba będzie przeprowadzać co najmniej raz na trzy lata.'
SOURCE = ('Ustawa o krajowym systemie cyberbezpieczeństwa\n'
          'Podmioty kluczowe w Polsce podlegają nowym obowiązkom od 2026 roku.\n'
          + CLAIM + ' Dyrektywa NIS 2 obowiązuje w całej Unii Europejskiej.')
FIELDS = {'subject': 'Podmioty kluczowe', 'document': 'Ustawa o krajowym systemie cyberbezpieczeństwa',
          'jurisdiction': 'Polsce', 'period': 'od 2026 roku'}


def row(context='__absent__', **extra):
    data = {'claim': CLAIM, 'evidence': CLAIM, 'confidence': .9}
    data.update(extra)
    if context != '__absent__':
        data['context'] = context
    return data


def run(monkeypatch, rows, source=SOURCE, caplog=None, prompts=None):
    def complete(**kwargs):
        if prompts is not None:
            prompts.append(kwargs['prompt'])
        return json.dumps(rows)
    monkeypatch.setattr('behive.engine.llm.complete', complete)
    from behive.engine.source_extraction import ExtractionProgress
    progress = ExtractionProgress()
    claims = asyncio.run(extract_source_claims([{'url': URL, 'raw_text': source}], TOPIC, progress=progress))
    return claims, progress.counts


def context_of(claim):
    return getattr(claim, 'context', 'missing-attribute')


def need_module():
    assert cc is not None, 'behive.engine.claim_context does not exist'
    return cc


# ---- extraction ----------------------------------------------------------------------------------------

def test_grounded_fields_are_accepted_and_counted(monkeypatch):
    claims, counts = run(monkeypatch, [row(FIELDS)])
    assert len(claims) == 1 and claims[0].claim == CLAIM and claims[0].evidence == CLAIM
    assert context_of(claims[0]) == FIELDS
    assert counts['accepted'] == 1
    assert counts.get('context_fields_accepted') == 4
    assert counts.get('context_fields_dropped') == 0


def test_ungrounded_field_is_dropped_while_the_claim_is_kept(monkeypatch):
    claims, counts = run(monkeypatch, [row({'subject': 'Podmioty kluczowe', 'jurisdiction': 'Niemcy',
                                            'period': 'rok 1999'})])
    assert [c.claim for c in claims] == [CLAIM]
    assert context_of(claims[0]) == {'subject': 'Podmioty kluczowe'}
    assert counts.get('context_fields_accepted') == 1
    assert counts.get('context_fields_dropped') == 2


def test_row_without_any_valid_field_gets_no_context(monkeypatch):
    claims, counts = run(monkeypatch, [row({'subject': 'Wymyślony podmiot', 'period': 'kiedyś'})])
    assert len(claims) == 1
    assert context_of(claims[0]) is None
    assert counts.get('context_fields_accepted') == 0
    assert counts.get('context_fields_dropped') == 2


def test_claims_without_context_have_none(monkeypatch):
    claims, counts = run(monkeypatch, [row()])
    assert context_of(claims[0]) is None
    assert counts.get('context_fields_accepted') == 0 and counts.get('context_fields_dropped') == 0


def test_context_never_changes_acceptance_or_existing_counters(monkeypatch):
    bad_evidence = row(evidence='Cytat wymyślony przez model.')
    low_confidence = row(confidence=.5)
    rows = [bad_evidence, low_confidence, row(), row(claim='Dyrektywa NIS 2 obowiązuje w całej Unii Europejskiej.',
                                                  evidence='Dyrektywa NIS 2 obowiązuje w całej Unii Europejskiej.')]
    plain_claims, plain_counts = run(monkeypatch, rows)
    with_context = [dict(r, context=FIELDS) for r in rows]
    ctx_claims, ctx_counts = run(monkeypatch, with_context)
    key = lambda c: (c.claim, c.evidence, c.source_url, c.confidence)
    assert [key(c) for c in plain_claims] == [key(c) for c in ctx_claims]
    assert len(ctx_claims) == 2
    for name, value in plain_counts.items():
        if not name.startswith('context_'):
            assert ctx_counts[name] == value, name
    # Only ACCEPTED claims are inspected: the two rejected rows contribute no context counters.
    assert ctx_counts.get('context_fields_accepted') == 8
    assert ctx_counts['rejected_quote'] == 1 and ctx_counts['rejected_confidence'] == 1


def test_prompt_asks_for_context_and_keeps_the_quote_rules(monkeypatch):
    prompts = []
    run(monkeypatch, [row()], prompts=prompts)
    prompt = prompts[0]
    for word in ('context', 'subject', 'document', 'jurisdiction', 'period'):
        assert word in prompt
    assert 'verbatim' in prompt and 'claim, evidence, confidence' in prompt
    assert prompt.endswith(SOURCE) or SOURCE in prompt


@pytest.mark.parametrize('value, ok', [
    ('Podmioty kluczowe', True),
    ('podmioty KLUCZOWE', True),                         # casefold on both sides
    ('Podmioty   kluczowe', True),                       # whitespace is normalised
    ('Podmioty niekluczowe', False),
    ('', False), ('   ', False),
    ('https://example.test/nis2', False),                # URL, even when present in the source
    ('www.example.test', False),
    ('example.com', False),
    ('Ustawa o krajowym\nsystemie', False),              # newline in the value
    ('Ustawa o krajowym\rsystemie', False),
    ('Podmioty kluczowe\n', False),
])
def test_field_rules(value, ok):
    module = need_module()
    source = SOURCE + ' https://example.test/nis2 www.example.test example.com'
    context, accepted, dropped = module.validate_context({'subject': value}, source, CLAIM)
    assert (accepted, dropped) == ((1, 0) if ok else (0, 1))
    assert (context is not None) is ok


def test_length_cap_is_120_characters():
    module = need_module()
    source = 'x ' + 'a' * 121 + ' y'
    assert module.validate_context({'subject': 'a' * 120}, source, CLAIM)[1:] == (1, 0)
    assert module.validate_context({'subject': 'a' * 121}, source, CLAIM)[1:] == (0, 1)


def test_field_equal_to_the_claim_is_rejected():
    module = need_module()
    context, accepted, dropped = module.validate_context({'subject': CLAIM.upper()}, SOURCE, CLAIM)
    assert (context, accepted, dropped) == (None, 0, 1)


@pytest.mark.parametrize('bad', [
    'Podmioty kluczowe', ['Podmioty kluczowe'], 5, True, 1.5, None, [],
    {'subject': 5}, {'subject': ['Podmioty kluczowe']}, {'subject': None}, {'subject': {'x': 1}},
    {'unknown': 'Podmioty kluczowe'}, {'Subject': 'Podmioty kluczowe'}, {5: 'Podmioty kluczowe'},
])
def test_malformed_context_is_ignored_safely_and_the_claim_is_kept(monkeypatch, bad):
    claims, counts = run(monkeypatch, [row(bad)])
    assert [c.claim for c in claims] == [CLAIM]
    assert counts['accepted'] == 1
    assert context_of(claims[0]) is None
    assert counts.get('context_fields_accepted') == 0


def test_unknown_keys_next_to_valid_fields_are_not_stored(monkeypatch):
    claims, counts = run(monkeypatch, [row({'subject': 'Podmioty kluczowe', 'mood': 'Polsce', 'document': 7})])
    assert context_of(claims[0]) == {'subject': 'Podmioty kluczowe'}
    assert counts.get('context_fields_accepted') == 1


def test_stored_value_is_the_source_span_not_the_model_spelling(monkeypatch):
    claims, _ = run(monkeypatch, [row({'subject': 'podmioty   KLUCZOWE'})])
    assert context_of(claims[0]) == {'subject': 'Podmioty kluczowe'}


# ---- module: serialisation -------------------------------------------------------------------------------

def test_serialise_and_parse_roundtrip_keep_only_known_short_strings():
    module = need_module()
    text = module.serialize({'subject': 'Alpha', 'period': '2026'})
    assert json.loads(text) == {'subject': 'Alpha', 'period': '2026'}
    assert module.serialize(None) is None and module.serialize({}) is None
    assert module.parse(text) == {'subject': 'Alpha', 'period': '2026'}
    assert module.parse({'subject': 'Alpha', 'x': 'y', 'period': 5, 'document': 'd' * 121}) == {'subject': 'Alpha'}
    assert module.parse(None) is None and module.parse('not json') is None and module.parse('[1]') is None
    assert module.parse({'x': 'y'}) is None


# ---- report ----------------------------------------------------------------------------------------------

def report_rows(with_context=True):
    rows = [
        {'id': 1, 'claim': 'Kolejne audyty trzeba będzie przeprowadzać co najmniej raz na trzy lata.',
         'source_url': 'https://alpha.test/nis2', 'confidence': .9},
        {'id': 2, 'claim': 'Beta certifies its steel to marine classification requirements.',
         'source_url': 'https://beta.test/steel', 'confidence': .8},
        {'id': 3, 'claim': 'Gamma produces specialist plate in its European rolling mill.',
         'source_url': 'https://gamma.test/steel', 'confidence': .7},
        {'id': 4, 'claim': 'Delta supplies heavy plate for naval ships every year.',
         'source_url': 'https://delta.test/steel', 'confidence': .6},
    ]
    if with_context:
        rows[0]['claim_context'] = {'subject': 'Podmioty kluczowe', 'document': 'Ustawa o KSC',
                                    'jurisdiction': 'Polsce', 'period': 'od 2026 roku'}
    return rows


def model_doc(extra=None):
    points = [
        {'text': 'Beta certifies steel for marine use.', 'cites': [2]},
        {'text': 'Gamma produces specialist plate.', 'cites': [3]},
        {'text': 'Delta supplies heavy plate for naval ships.', 'cites': [4]},
        {'text': 'Audits are repeated at least every three years.', 'cites': [1]},
    ]
    return {'summary': points + ([extra] if extra else []), 'sections': [], 'gaps': ['No price data.']}


def prompt_data(prompt):
    return json.loads(prompt.split('DATA_JSON:\n', 1)[1].split('\n', 1)[0])


def test_report_model_input_carries_context_as_data(monkeypatch):
    prompts = []
    def complete(prompt, **kwargs):
        prompts.append((prompt, kwargs))
        return json.dumps(model_doc())
    monkeypatch.setattr(llm, 'complete', complete)
    result = cs.synthesize_claims('Audyty', report_rows())
    assert result['metadata']['method'] == 'model'
    data = prompt_data(prompts[0][0])
    first = next(c for c in data['claims'] if 'audyty' in c['text'])
    assert first.get('context') == report_rows()[0]['claim_context']
    assert all('context' not in c for c in data['claims'] if c is not first)
    assert 'not evidence' in prompts[0][1]['system'].lower()


def test_report_without_context_keeps_input_and_system_prompt_unchanged(monkeypatch):
    prompts = []
    def complete(prompt, **kwargs):
        prompts.append((prompt, kwargs))
        return json.dumps(model_doc())
    monkeypatch.setattr(llm, 'complete', complete)
    cs.synthesize_claims('Audyty', report_rows(with_context=False))
    assert 'context' not in prompts[0][0]
    assert prompts[0][1]['system'] == cs.SYSTEM


def test_name_present_only_in_context_is_still_rejected():
    claims = cs.number_claims(report_rows())
    assert 'KSC' not in claims[0]['claim'] and 'Polsce' not in claims[0]['claim']
    doc = model_doc(extra={'text': 'Ustawa KSC nakłada obowiązek audytów.', 'cites': [1]})
    doc['summary'].append({'text': 'Podmioty kluczowe w Polsce powtarzają audyty co trzy lata.', 'cites': [1]})
    parsed = cs.validate_model_output(json.dumps(doc), claims, 'Audyty')
    assert parsed['points_dropped'] == 2 and parsed['points_valid'] == 4
    rendered = json.dumps(parsed['document'], ensure_ascii=False)
    assert 'KSC' not in rendered and 'Polsce' not in rendered
    assert cs.unverified_names('Ustawa o KSC w Polsce', [claims[0]]) == ['KSC', 'Polsce']


def test_render_shows_context_after_the_cited_claim_text(monkeypatch):
    monkeypatch.setattr(llm, 'complete', lambda prompt, **kw: json.dumps(model_doc()))
    result = cs.synthesize_claims('Audyty', report_rows())
    sources = result['report'].split('## Sources')[1]
    line = next(l for l in sources.splitlines() if 'alpha.test' in l)
    assert 'Podmioty kluczowe' in line
    assert line.index('Kolejne audyty') < line.index('Podmioty kluczowe') < line.index('alpha.test')
    for value in ('Ustawa o KSC', 'Polsce', 'od 2026 roku'):
        assert value in line
    plain = next(l for l in sources.splitlines() if 'beta.test' in l)
    assert plain == '- [2] Beta certifies its steel to marine classification requirements. — https://beta.test/steel'
    # Context is metadata and never enters the body of the report.
    assert 'Podmioty kluczowe' not in result['report'].split('## Sources')[0]


def test_malformed_stored_context_is_tolerated_in_the_report(monkeypatch):
    rows = report_rows(with_context=False)
    rows[0]['claim_context'] = '{"subject": 5, "x": "y"}'
    rows[1]['claim_context'] = ['list']
    rows[2]['claim_context'] = 'not json'
    prompts = []
    def complete(prompt, **kwargs):
        prompts.append(prompt)
        return json.dumps(model_doc())
    monkeypatch.setattr(llm, 'complete', complete)
    result = cs.synthesize_claims('Audyty', rows)
    assert result['metadata']['method'] == 'model'
    assert all('context' not in c for c in prompt_data(prompts[0])['claims'])


# ---- schema files and no runtime DDL ------------------------------------------------------------------------

def test_init_db_declares_the_nullable_jsonb_column():
    ddl = (ROOT / 'src/behive/init-db.sql').read_text()
    table = re.search(r'CREATE TABLE IF NOT EXISTS hive_claims \(.*?\n\);', ddl, re.S).group()
    assert re.search(r'\bclaim_context\s+JSONB\b(?!\s+NOT NULL)', table, re.I), table


def test_migration_file_is_explicit_and_idempotent():
    path = ROOT / 'src/behive/migrations/20261130_claim_context.sql'
    assert path.is_file(), path
    body = re.sub(r'--[^\n]*', '', path.read_text())
    assert re.search(r'ALTER TABLE hive_claims ADD COLUMN IF NOT EXISTS claim_context jsonb;', body)
    assert not re.search(r'\b(DROP|DELETE|UPDATE|TRUNCATE)\b', body, re.I)


def test_no_runtime_ddl_for_the_column():
    offenders = []
    for path in (ROOT / 'src').rglob('*.py'):
        text = path.read_text()
        if re.search(r'ALTER\s+TABLE\s+\S+[^;]*claim_context|CREATE\s+TABLE[^;]*claim_context', text, re.I | re.S):
            offenders.append(str(path))
    assert 'claim_context' in (ROOT / 'src/behive/init-db.sql').read_text()
    assert offenders == []


def test_other_claim_writers_do_not_write_the_column():
    for name in ('falsifier', 'claims_fallback', 'facts_to_claims'):
        assert 'claim_context' not in (ROOT / f'src/behive/engine/{name}.py').read_text(), name
    assert 'claim_context' not in (ROOT / 'src/behive/sr_bridge.py').read_text()
    assert (ROOT / 'src/behive/engine/claim_context.py').is_file()


# ---- token budget (R-47) ---------------------------------------------------------------------------------
# A truncated JSON response fails the whole extraction phase, and each row may now carry a context object:
# the extraction call must leave room for it (Grok 0.7.0 extraction responses reached 942 of 1024 tokens).

def test_extraction_call_uses_the_named_token_budget_of_at_least_2048(monkeypatch):
    from behive.engine import source_extraction as se
    budget = getattr(se, 'EXTRACTION_MAX_TOKENS', None)
    assert isinstance(budget, int) and budget >= 2048, f'EXTRACTION_MAX_TOKENS={budget!r}'
    seen = []

    def complete(**kwargs):
        seen.append(kwargs.get('max_tokens'))
        return json.dumps([row(context=FIELDS)])
    monkeypatch.setattr('behive.engine.llm.complete', complete)
    claims = asyncio.run(extract_source_claims([{'url': URL, 'raw_text': SOURCE}], TOPIC))
    assert seen == [budget] and len(claims) == 1
