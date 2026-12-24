"""Offline tests use the real OpenAI SDK and HTTPX response pipeline."""
from __future__ import annotations

import asyncio

import httpx
import pytest
from langchain_core.messages import HumanMessage

from utils.conversation_cost import ConversationCostStore, MeteredModel, conversation_price_for

RETRY_HEADER = 'x-epi-sdk-retry-count'


@pytest.mark.parametrize('asynchronous', [False, True])
@pytest.mark.parametrize('retried', [False, True])
def test_chat_sdk_retry_evidence_survives_sync_async_and_tools(tmp_path, monkeypatch, asynchronous, retried):
    from tests.test_bedrock_openrouter_models import kimi_profile, ENV, TARGET
    from utils import bedrock_chat_completions
    from utils.bedrock import build_bedrock_chat

    profile = kimi_profile()
    store = ConversationCostStore(tmp_path / 'cost.sqlite')
    seen = []
    def intercept(request):
        seen.append(request.headers.get('x-stainless-retry-count'))
        if retried and len(seen) == 1:
            return httpx.Response(503, headers={'retry-after-ms': '1'}, json={'error': {'message': 'retry'}})
        return httpx.Response(200, headers={RETRY_HEADER: '0'}, json={
            'id': 'offline', 'object': 'chat.completion', 'created': 0, 'model': TARGET,
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'answer'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 2, 'total_tokens': 12},
        })
    original = bedrock_chat_completions.BedrockChatCompletions
    sync_client = httpx.Client(transport=httpx.MockTransport(intercept))
    async_client = httpx.AsyncClient(transport=httpx.MockTransport(intercept))
    monkeypatch.setattr(bedrock_chat_completions, 'BedrockChatCompletions', lambda **kwargs: original(
        http_client=sync_client, http_async_client=async_client, **kwargs))
    model = build_bedrock_chat(profile, ENV["BEDROCK_API_KEY"], temperature=None, top_p=None)
    assert model.max_retries == 2
    metered = MeteredModel(model, store.tracker('owner', 'thread'), TARGET, conversation_price_for(profile))
    bound = metered.bind_tools([{'name': 'check', 'description': 'check',
        'parameters': {'type': 'object', 'properties': {}}}], parallel_tool_calls=True)
    async def invoke():
        try:
            return await bound.ainvoke([HumanMessage(content='question')])
        finally:
            await async_client.aclose()
    try:
        answer = asyncio.run(invoke()) if asynchronous else bound.invoke([HumanMessage(content='question')])
        assert answer.content == 'answer'
        assert answer.response_metadata.get('headers', {}).get(RETRY_HEADER) == ('1' if retried else '0')
        assert seen == (['0', '1'] if retried else ['0'])
        summary = store.summary('owner', 'thread')
        assert summary['is_partial'] is retried
        assert summary['estimated_total_usd'] == (None if retried else 0.000088)
        assert summary['unpriced_calls'] == int(retried)
    finally:
        sync_client.close()
        if not asynchronous:
            asyncio.run(async_client.aclose())


def test_chat_retry_hook_missing_counter_overrides_server_claim():
    from utils.bedrock_chat_completions import _record_sdk_retry_count
    response = httpx.Response(200, request=httpx.Request('POST', 'https://example.test',
        headers={'Authorization': 'Bearer private-key'}), headers={RETRY_HEADER: '0'})
    _record_sdk_retry_count(response)
    assert response.headers[RETRY_HEADER] == 'unknown'
    assert 'authorization' not in response.headers


def test_reusing_custom_clients_does_not_duplicate_chat_response_hooks():
    from utils.bedrock_chat_completions import BedrockChatCompletions, _record_sdk_retry_count, _arecord_sdk_retry_count
    sync_client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    async_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    try:
        for _ in range(2):
            BedrockChatCompletions(model='us.moonshotai.kimi-k3.1', api_key='offline-key',
                             http_client=sync_client, http_async_client=async_client)
        assert sync_client.event_hooks['response'].count(_record_sdk_retry_count) == 1
        assert async_client.event_hooks['response'].count(_arecord_sdk_retry_count) == 1
    finally:
        sync_client.close()
        asyncio.run(async_client.aclose())
