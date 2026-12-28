"""You.com opt-in backend: HTTP is the only replaced boundary, no live calls."""
import asyncio
import json

import pytest
from test_discovery_backends import HTTPBoundary, HTTPResponse, clean_vendor_environment  # noqa: F401

from behive.engine import search_backends as sb

REST = 'https://ydc-index.io/v1/search'
MCP = 'https://api.you.com/mcp/free'
KEY = 'test-only-not-a-real-key'

WEB = [
    {'url': 'https://example.com/a', 'title': 'A', 'description': 'About A', 'snippets': ['snip a']},
    {'url': 'https://example.com/b', 'title': 'B', 'description': '', 'snippets': ['first', 'second']},
    {'url': 'https://example.com/c', 'title': 'C', 'snippets': []},
]
NEWS = [{'url': 'https://news.example.com/n', 'title': 'N', 'description': 'News item'}]
PAYLOAD = {'results': {'web': WEB, 'news': NEWS}}


@pytest.fixture(autouse=True)
def youcom_env(monkeypatch):
    monkeypatch.delenv('YDC_API_KEY', raising=False)
    monkeypatch.delenv('BEHIVE_YOUCOM_SEARCH', raising=False)


def engine_only_youcom():
    engine = sb.SearchEngine()
    engine.backends = [b for b in engine.backends if b.name == 'youcom']
    return engine


def mcp_sse(payload, notify=True):
    result = {'result': {'content': [{'type': 'text', 'text': json.dumps(payload)}]}}
    parts = []
    if notify:
        parts.append('event: message\ndata: ' + json.dumps({'jsonrpc': '2.0', 'method': 'notifications/message', 'params': {'data': 'ok'}}))
    parts.append('event: message\ndata: ' + json.dumps(result))
    return '\n\n'.join(parts) + '\n\n'


def test_youcom_is_registered_but_off_by_default():
    assert 'youcom' in [cls.name for cls in sb.ALL_BACKENDS]
    assert 'youcom' not in sb.SearchEngine().available_backends


def test_default_backend_order_is_unchanged_when_youcom_is_not_enabled(monkeypatch):
    monkeypatch.setenv('BEHIVE_BROWSER_SEARCH', '0')
    baseline = sb.SearchEngine().available_backends
    monkeypatch.setenv('YDC_API_KEY', KEY)
    with_key = sb.SearchEngine().available_backends
    assert [n for n in with_key if n != 'youcom'] == baseline
    assert with_key.index('youcom') == with_key.index('keenable') + 1


@pytest.mark.parametrize('value', ['1', 'true', 'YES', 'on'])
def test_keyless_flag_enables_backend(monkeypatch, value):
    monkeypatch.setenv('BEHIVE_YOUCOM_SEARCH', value)
    assert 'youcom' in sb.SearchEngine().available_backends


@pytest.mark.parametrize('value', ['', '0', 'false', 'off'])
def test_falsy_flag_keeps_backend_off(monkeypatch, value):
    monkeypatch.setenv('BEHIVE_YOUCOM_SEARCH', value)
    assert 'youcom' not in sb.SearchEngine().available_backends


def test_blank_key_does_not_enable_backend(monkeypatch):
    monkeypatch.setenv('YDC_API_KEY', '   ')
    assert 'youcom' not in sb.SearchEngine().available_backends


def test_keyed_rest_request_and_result_mapping(monkeypatch):
    monkeypatch.setenv('YDC_API_KEY', KEY)
    http = HTTPBoundary({REST: HTTPResponse(PAYLOAD)})
    results = asyncio.run(engine_only_youcom().search('fuel telemetry', 10, None, http))
    method, url, kwargs = http.calls[0]
    assert (method, url) == ('GET', REST)
    assert kwargs['headers']['X-API-Key'] == KEY
    assert kwargs['params'] == {'query': 'fuel telemetry', 'count': 10}
    assert len(http.calls) == 1
    assert [r['source'] for r in results] == ['youcom'] * 4
    assert [r['url'] for r in results] == [
        'https://example.com/a', 'https://example.com/b', 'https://example.com/c', 'https://news.example.com/n']
    assert [r['snippet'] for r in results] == ['About A', 'first second', '', 'News item']


def test_keyed_rest_respects_result_limit(monkeypatch):
    monkeypatch.setenv('YDC_API_KEY', KEY)
    http = HTTPBoundary({REST: HTTPResponse(PAYLOAD)})
    results = asyncio.run(engine_only_youcom().search('q', 2, None, http))
    assert len(results) == 2
    assert http.calls[0][2]['params']['count'] == 2


def test_keyed_rest_does_not_fall_back_to_keyless_when_key_is_refused(monkeypatch):
    monkeypatch.setenv('YDC_API_KEY', KEY)
    http = HTTPBoundary({REST: HTTPResponse({}, 401)})
    engine = engine_only_youcom()
    for _ in range(2):
        assert asyncio.run(engine.search('q', 5, None, http)) == []
    assert [url for _, url, _ in http.calls] == [REST]  # circuit opened after the first refusal


def test_keyed_rest_ignores_keyless_flag(monkeypatch):
    monkeypatch.setenv('YDC_API_KEY', KEY)
    monkeypatch.setenv('BEHIVE_YOUCOM_SEARCH', '1')
    http = HTTPBoundary({REST: HTTPResponse(PAYLOAD)})
    asyncio.run(engine_only_youcom().search('q', 5, None, http))
    assert [url for _, url, _ in http.calls] == [REST]


def test_keyless_mcp_sse_skips_notification_and_maps_results(monkeypatch):
    monkeypatch.setenv('BEHIVE_YOUCOM_SEARCH', '1')
    http = HTTPBoundary({MCP: HTTPResponse(mcp_sse(PAYLOAD))})
    results = asyncio.run(engine_only_youcom().search('fuel telemetry', 10, None, http))
    method, url, kwargs = http.calls[0]
    assert (method, url) == ('POST', MCP)
    assert kwargs['json'] == {
        'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
        'params': {'name': 'you-search', 'arguments': {'query': 'fuel telemetry', 'count': 10}},
    }
    assert kwargs['headers']['Accept'] == 'application/json, text/event-stream'
    assert 'X-API-Key' not in kwargs['headers'] and 'Authorization' not in kwargs['headers']
    assert [r['url'] for r in results][:2] == ['https://example.com/a', 'https://example.com/b']
    assert {r['source'] for r in results} == {'youcom'}
    assert results[0]['snippet'] == 'About A'


def test_keyless_mcp_plain_json_body(monkeypatch):
    monkeypatch.setenv('BEHIVE_YOUCOM_SEARCH', '1')
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'content': [{'type': 'text', 'text': json.dumps(PAYLOAD)}]}})
    http = HTTPBoundary({MCP: HTTPResponse(body)})
    results = asyncio.run(engine_only_youcom().search('q', 10, None, http))
    assert len(results) == 4


def test_keyless_mcp_empty_results_is_a_healthy_empty_search(monkeypatch):
    monkeypatch.setenv('BEHIVE_YOUCOM_SEARCH', '1')
    http = HTTPBoundary({MCP: HTTPResponse(mcp_sse({'results': {'web': [], 'news': []}}))})
    engine = engine_only_youcom()
    assert asyncio.run(engine.search('q', 5, None, http)) == []
    assert asyncio.run(engine.search('q', 5, None, http)) == []
    assert len(http.calls) == 2  # no circuit for a normal empty result


@pytest.mark.parametrize('body', [
    json.dumps({'jsonrpc': '2.0', 'id': 1, 'error': {'code': -32602, 'message': 'bad params'}}),
    json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'isError': True, 'content': [{'type': 'text', 'text': 'search failed'}]}}),
    json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'content': [{'type': 'text', 'text': 'not json'}]}}),
    json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'content': [{'type': 'text', 'text': '[1, 2]'}]}}),
    'event: message\n\n',
    '<html>nope</html>',
])
def test_keyless_mcp_errors_and_malformed_bodies_return_no_results(monkeypatch, body):
    monkeypatch.setenv('BEHIVE_YOUCOM_SEARCH', '1')
    http = HTTPBoundary({MCP: HTTPResponse(body)})
    assert asyncio.run(engine_only_youcom().search('q', 5, None, http)) == []


@pytest.mark.parametrize('status', [402, 429, 503])
def test_keyless_mcp_refusal_opens_circuit_once(monkeypatch, status):
    monkeypatch.setenv('BEHIVE_YOUCOM_SEARCH', '1')
    http = HTTPBoundary({MCP: HTTPResponse({}, status)})
    engine = engine_only_youcom()
    for _ in range(3):
        assert asyncio.run(engine.search('q', 5, None, http)) == []
    assert len(http.calls) == 1


def test_youcom_results_are_aggregated_after_keenable_and_deduplicated(monkeypatch):
    monkeypatch.setenv('BEHIVE_YOUCOM_SEARCH', '1')
    monkeypatch.setenv('BEHIVE_BROWSER_SEARCH', '0')
    http = HTTPBoundary({
        'https://mcp.exa.ai/mcp': HTTPResponse({}, 503),
        'https://search.parallel.ai/mcp': HTTPResponse({}, 503),
        'https://api.keenable.ai/v1/search/public': HTTPResponse({'results': [{'url': 'https://example.com/a', 'title': 'dup'}]}),
        MCP: HTTPResponse(mcp_sse(PAYLOAD)),
    })
    engine = sb.SearchEngine()
    engine.backends = [b for b in engine.backends if b.name in ('exa', 'parallel', 'keenable', 'youcom')]
    results = asyncio.run(engine.search('q', 10, None, http))
    assert [r['source'] for r in results] == ['keenable', 'youcom', 'youcom', 'youcom']
    assert len({r['url'] for r in results}) == 4


def test_preferred_backend_can_put_youcom_first(monkeypatch):
    monkeypatch.setenv('BEHIVE_YOUCOM_SEARCH', '1')
    http = HTTPBoundary({MCP: HTTPResponse(mcp_sse(PAYLOAD))})
    engine = sb.SearchEngine()
    engine.backends = [b for b in engine.backends if b.name in ('keenable', 'youcom')]
    results = asyncio.run(engine.search('q', 2, 'youcom', http))
    assert [r['source'] for r in results] == ['youcom', 'youcom']

