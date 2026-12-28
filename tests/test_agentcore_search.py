from __future__ import annotations

import importlib
import json
from types import SimpleNamespace

from botocore.credentials import Credentials
import httpx
import pytest


def client(handler, *, credentials=True):
    module = importlib.import_module('utils.bedrock_search')
    session = SimpleNamespace(get_credentials=lambda: Credentials('test-access', 'test-secret', 'test-session') if credentials else None)
    return module.AgentCoreWebSearch(session=session, transport=httpx.MockTransport(handler))


def test_signed_search_returns_citable_results_without_third_party_keys(monkeypatch):
    monkeypatch.delenv('TAVILY_API_KEY', raising=False)
    monkeypatch.setenv('BEDROCK_API_KEY', 'must-not-be-used-for-search')
    requests = []
    order = []
    def handler(request):
        order.append('dispatch')
        requests.append(request)
        return httpx.Response(200, json={'results': [{'title': 'NIH', 'url': 'https://www.nih.gov/',
            'text': 'Public health information.', 'publishedAt': '2026-11-01T00:00:00Z'}]})
    result = client(handler).search(' NIH public health ', 3, before_dispatch=lambda: order.append('reserve'))
    assert order == ['reserve', 'dispatch']
    request, = requests
    assert str(request.url) == 'https://bedrock-agentcore.us-east-1.amazonaws.com/web-search/web-search.v1/invoke'
    assert request.method == 'POST'
    assert json.loads(request.content) == {'searchQuery': 'NIH public health', 'maxResults': 3}
    assert request.headers['authorization'].startswith('AWS4-HMAC-SHA256 ')
    assert '/us-east-1/bedrock-agentcore/aws4_request' in request.headers['authorization']
    assert request.headers['x-amz-security-token'] == 'test-session'
    assert 'must-not-be-used-for-search' not in str(request.headers)
    assert result['provider'] == 'amazon-bedrock-agentcore'
    assert result['results'] == [{'title': 'NIH', 'url': 'https://www.nih.gov/',
        'content': 'Public health information.', 'published_at': '2026-11-01T00:00:00Z'}]


@pytest.mark.parametrize('query,count', [('', 5), ('  ', 5), ('x' * 201, 5), ('x', 0), ('x', 11), ('x', True)])
def test_invalid_search_never_reserves_or_dispatches(query, count):
    calls = []
    search = client(lambda request: calls.append(request))
    with pytest.raises(ValueError):
        search.search(query, count, before_dispatch=lambda: calls.append('reserve'))
    assert not calls


def test_missing_iam_credentials_fails_before_accounting_or_network():
    calls = []
    with pytest.raises(RuntimeError, match='AWS credentials'):
        client(lambda request: calls.append(request), credentials=False).search('NIH', before_dispatch=lambda: calls.append('reserve'))
    assert not calls


def test_budget_rejection_prevents_http_dispatch():
    calls = []
    def denied():
        raise RuntimeError('limit reached')
    with pytest.raises(RuntimeError, match='limit reached'):
        client(lambda request: calls.append(request)).search('NIH', before_dispatch=denied)
    assert not calls


@pytest.mark.parametrize('status', [302, 403, 429, 500, 503])
def test_provider_errors_are_safe_and_never_retried(status):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(status, text='SECRET provider error and request details', headers={'location': 'https://untrusted.example/'})
    with pytest.raises(RuntimeError, match=f'HTTP {status}') as caught:
        client(handler).search('NIH')
    assert len(calls) == 1
    assert 'SECRET' not in str(caught.value)


def test_transport_timeout_is_not_retried_or_exposed():
    calls = []
    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout('SECRET details', request=request)
    with pytest.raises(RuntimeError, match='timed out') as caught:
        client(handler).search('NIH')
    assert len(calls) == 1 and 'SECRET' not in str(caught.value)


def test_malformed_provider_response_is_not_success():
    with pytest.raises(RuntimeError, match='invalid response'):
        client(lambda request: httpx.Response(200, json={'results': 'invalid'})).search('NIH')


def test_optional_result_metadata_and_unsafe_urls():
    result = client(lambda request: httpx.Response(200, json={'results': [
        {'url': 'https://www.nih.gov/', 'text': 'NIH'},
        {'url': 'javascript:alert(1)', 'text': 'unsafe'},
    ]})).search('NIH')
    assert result['results'] == [{'title': 'https://www.nih.gov/', 'url': 'https://www.nih.gov/', 'content': 'NIH'}]


@pytest.mark.parametrize('extract', ['研究 evidence ', '漢', '"', '\\'])
def test_large_extracts_fit_model_tool_message_without_losing_source_urls(extract):
    from epi_agent.protocol import ToolResult, serialize_tool_result
    rows = [{'title': f'NIH {index}', 'url': f'https://www.nih.gov/source/{index}',
             'text': extract * 5000} for index in range(10)]
    result = client(lambda request: httpx.Response(200, json={'results': rows})).search('NIH', 10)
    message = json.dumps(result, ensure_ascii=True, separators=(',', ':'), sort_keys=True)
    observation = serialize_tool_result(ToolResult(message=message))
    assert len(observation) <= 32_000
    delivered = json.loads(json.loads(observation)['message'])
    assert delivered.get('code') != 'MODEL_TOOL_MESSAGE_TOO_LARGE'
    assert delivered == result
    assert len(result['results']) == 10
    assert all(row['content'] and row['url'].startswith('https://www.nih.gov/') for row in result['results'])


def test_search_preserves_extracts_that_fit_the_larger_tool_budget():
    rows = [{'url': f'https://www.nih.gov/source/{i}', 'text': 'x' * 2000} for i in range(10)]
    result = client(lambda request: httpx.Response(200, json={'results': rows})).search('NIH', 10)
    assert [item['content'] for item in result['results']] == [row['text'] for row in rows]
