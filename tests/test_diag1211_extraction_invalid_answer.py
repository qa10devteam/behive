"""One invalid model answer fails only its document (I-JSON-DOC, DEC-ISSUE9 option a), offline.

Only llm.complete is patched. An answer that is not JSON or not an array of objects fails that document like a
provider failure: no claims, no on_document (the URL stays pending), documents_failed + invalid_json/invalid_shape,
the pass goes on and ends 'partial'. MAX_CONSECUTIVE_FAILED_DOCUMENTS failed documents in a row (any cause) and a
pass without a single valid answer stay fatal. The provider's text never reaches a log line or an exception.
"""
import asyncio
import json
import logging
import re
import threading

import pytest

from behive.engine import source_extraction as source
from behive.engine.source_extraction import ExtractionProgress, extract_source_claims

TOPIC = 'Warehouse monitoring'
MARKER = 'PRIVATE_PROVIDER_MARKER_7731'
INVALID_JSON = 'truncated [{"claim": "' + MARKER
INVALID_SHAPES = ['{"x": "' + MARKER + '"}', '[3, "' + MARKER + '"]']


class BadGatewayError(Exception):
    """Named like the transient provider errors the extraction retries once."""


def text(i):
    return f'Acme supplied {i}0 warehouse monitoring systems in Poland during 2025.'


def docs(n):
    return [{'url': f'https://example.test/doc{i}', 'raw_text': text(i)} for i in range(1, n + 1)]


def valid(i):
    return json.dumps([{'claim': text(i), 'evidence': text(i), 'confidence': .9}])


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv('BEHIVE_A3_CONCURRENCY', '1')
    monkeypatch.delenv('BEHIVE_PHASE_DEADLINE', raising=False)
    monkeypatch.setattr(source, 'TRANSIENT_RETRY_DELAY_S', 0)


def fake_model(monkeypatch, answers, calls=None, gate=None):
    """answers: {doc number: response text, or an Exception to raise}; documents default to a valid answer."""
    def complete(**kwargs):
        i = int(re.search(r'Acme supplied (\d)0', kwargs['prompt']).group(1))
        if calls is not None:
            calls.append(i)
        if gate is not None and i in (1, 2):
            gate.wait(timeout=10)  # documents 1 and 2 must be in flight together
        answer = answers.get(i, valid(i))
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr('behive.engine.llm.complete', complete)


def run(n, caplog):
    committed = []
    progress = ExtractionProgress()
    with caplog.at_level(logging.DEBUG):
        claims = asyncio.run(extract_source_claims(
            docs(n), TOPIC, on_document=lambda url, found: committed.append((url, list(found))), progress=progress))
    return claims, committed, progress


def run_raises(n, caplog, exc=ValueError):
    committed = []
    progress = ExtractionProgress()
    with caplog.at_level(logging.DEBUG), pytest.raises(exc) as caught:
        asyncio.run(extract_source_claims(
            docs(n), TOPIC, on_document=lambda url, found: committed.append((url, list(found))), progress=progress))
    return caught.value, committed, progress


def summary(caplog):
    records = [r for r in caplog.records if hasattr(r, 'source_extraction_counts')]
    assert len(records) == 1, 'Every extraction must emit one payload-free summary'
    return records[0]


def urls(committed):
    return [url for url, _ in committed]


def doc_urls(*numbers):
    return [f'https://example.test/doc{i}' for i in numbers]


def assert_one_failed_document(claims, committed, progress, caplog, bucket):
    assert [c.claim for c in claims] == [text(i) for i in (1, 3, 4, 5)]
    assert urls(committed) == doc_urls(1, 3, 4, 5), 'the invalid document must not reach on_document'
    assert all(found for _, found in committed)
    counts = progress.counts
    assert counts[bucket] == 1
    assert counts['invalid_json'] + counts['invalid_shape'] == 1
    assert counts['documents_failed'] == 1
    assert counts['responses'] == 5 and counts['model_calls'] == 5 and counts['accepted'] == 4
    assert progress.status == 'partial'
    record = summary(caplog)
    assert record.source_extraction_status == 'partial'
    assert record.levelno == logging.WARNING
    assert MARKER not in caplog.text


def test_invalid_json_for_one_document_fails_only_that_document(monkeypatch, caplog):
    fake_model(monkeypatch, {2: INVALID_JSON})
    claims, committed, progress = run(5, caplog)
    assert_one_failed_document(claims, committed, progress, caplog, 'invalid_json')


@pytest.mark.parametrize('answer', INVALID_SHAPES)
def test_wrong_shape_for_one_document_fails_only_that_document(monkeypatch, caplog, answer):
    fake_model(monkeypatch, {2: answer})
    claims, committed, progress = run(5, caplog)
    assert_one_failed_document(claims, committed, progress, caplog, 'invalid_shape')


def test_three_consecutive_invalid_answers_stay_fatal(monkeypatch, caplog):
    calls = []
    fake_model(monkeypatch, {1: INVALID_JSON, 2: INVALID_JSON, 3: INVALID_JSON}, calls)
    error, committed, progress = run_raises(5, caplog)
    assert source.MAX_CONSECUTIVE_FAILED_DOCUMENTS == 3
    assert str(error) == 'Source extraction returned invalid JSON'
    assert calls == [1, 2, 3], 'documents after the streak must not be attempted'
    assert committed == []
    record = summary(caplog)
    assert record.source_extraction_status == progress.status == 'failed'
    assert record.source_extraction_stage == 'json'
    assert record.source_extraction_error_type == 'ValueError'
    assert record.source_extraction_counts['invalid_json'] == 3
    assert record.source_extraction_counts['documents_failed'] == 3
    assert MARKER not in caplog.text and MARKER not in str(error) and error.__cause__ is None


def test_non_adjacent_invalid_answers_do_not_make_the_pass_fatal(monkeypatch, caplog):
    fake_model(monkeypatch, {2: INVALID_JSON, 4: INVALID_SHAPES[0]})
    claims, committed, progress = run(5, caplog)
    assert [c.claim for c in claims] == [text(i) for i in (1, 3, 5)]
    assert urls(committed) == doc_urls(1, 3, 5)
    assert progress.status == 'partial'
    counts = progress.counts
    assert (counts['invalid_json'], counts['invalid_shape'], counts['documents_failed']) == (1, 1, 2)
    assert MARKER not in caplog.text


def test_streak_mixing_provider_failure_and_invalid_answers_is_fatal(monkeypatch, caplog):
    calls = []
    fake_model(monkeypatch, {1: BadGatewayError('upstream'), 2: INVALID_SHAPES[0], 3: INVALID_JSON}, calls)
    error, committed, progress = run_raises(5, caplog)
    assert isinstance(error, ValueError) and str(error) == 'Source extraction returned invalid JSON'
    assert sorted(set(calls)) == [1, 2, 3] and 4 not in calls and 5 not in calls
    assert committed == []
    record = summary(caplog)
    assert record.source_extraction_status == 'failed'
    assert record.source_extraction_stage == 'json'
    assert record.source_extraction_counts['documents_failed'] == 3
    assert MARKER not in caplog.text


def test_streak_ending_in_a_provider_failure_keeps_the_completion_stage(monkeypatch, caplog):
    fake_model(monkeypatch, {1: INVALID_JSON, 2: INVALID_SHAPES[1], 3: BadGatewayError('upstream')})
    error, committed, _ = run_raises(5, caplog, BadGatewayError)
    assert committed == []
    record = summary(caplog)
    assert record.source_extraction_status == 'failed'
    assert record.source_extraction_stage == 'completion'
    assert record.source_extraction_error_type == 'BadGatewayError'


@pytest.mark.parametrize('answers,stage,message', [
    ((INVALID_JSON, INVALID_JSON), 'json', 'Source extraction returned invalid JSON'),
    ((INVALID_JSON, INVALID_SHAPES[0]), 'shape', 'Source extraction must return an array of claim objects'),
    ((INVALID_SHAPES[1], INVALID_JSON), 'json', 'Source extraction returned invalid JSON'),
])
def test_pass_without_any_valid_answer_raises_the_last_invalid_answer(monkeypatch, caplog, answers, stage, message):
    fake_model(monkeypatch, {1: answers[0], 2: answers[1]})
    error, committed, progress = run_raises(2, caplog)
    assert str(error) == message
    assert committed == []
    record = summary(caplog)
    assert record.source_extraction_status == progress.status == 'failed'
    assert record.source_extraction_stage == stage
    assert record.source_extraction_error_type == 'ValueError'
    assert record.source_extraction_counts['responses'] == 2
    assert record.source_extraction_counts['documents_failed'] == 2
    assert MARKER not in caplog.text


def test_provider_failure_plus_invalid_answer_without_a_valid_one_raises(monkeypatch, caplog):
    fake_model(monkeypatch, {1: BadGatewayError('upstream'), 2: INVALID_JSON})
    error, committed, _ = run_raises(2, caplog)
    assert str(error) == 'Source extraction returned invalid JSON'
    assert committed == []
    assert summary(caplog).source_extraction_stage == 'json'


def test_an_empty_array_is_a_valid_answer(monkeypatch, caplog):
    fake_model(monkeypatch, {1: INVALID_JSON, 2: '[]'})
    claims, committed, progress = run(2, caplog)
    assert claims == []
    assert committed == [('https://example.test/doc2', [])]
    assert progress.status == 'partial'
    assert progress.counts['empty_responses'] == 1 and progress.counts['documents_failed'] == 1


@pytest.mark.parametrize('answer,bucket', [(INVALID_JSON, 'invalid_json'), (INVALID_SHAPES[0], 'invalid_shape')])
def test_one_invalid_answer_is_isolated_with_concurrent_extraction(monkeypatch, caplog, answer, bucket):
    monkeypatch.setenv('BEHIVE_A3_CONCURRENCY', '3')
    gate = threading.Barrier(2)  # raises BrokenBarrierError unless documents 1 and 2 overlap
    fake_model(monkeypatch, {2: answer}, gate=gate)
    claims, committed, progress = run(5, caplog)
    assert [c.claim for c in claims] == [text(i) for i in (1, 3, 4, 5)]
    assert sorted(urls(committed)) == doc_urls(1, 3, 4, 5)
    counts = progress.counts
    assert counts[bucket] == 1 and counts['documents_failed'] == 1 and counts['responses'] == 5
    assert progress.status == 'partial'
    assert summary(caplog).source_extraction_status == 'partial'
    assert MARKER not in caplog.text
