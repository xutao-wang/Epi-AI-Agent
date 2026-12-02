"""Deterministic HTTP/SQLite/LangGraph regressions; no provider calls."""
from __future__ import annotations

import sqlite3
import threading
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
import pytest

from api.auth import AuthenticatedUser, RequestIdentity
from api.conversation_history import ConversationHistoryStore
from api.runtime import ReportAgentApiRuntime, _initial_graph_state, _should_recover_snapshot, graph_config
from api.server import create_app
from epi_agent.agent import EpiAgentState
from graph.conversation_events import append_conversation_event, build_user_event
from graph.state import MetaKeys


def _wait_idle(runtime):
    deadline = time.monotonic() + 2
    while runtime.active_run_count() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert runtime.active_run_count() == 0


@pytest.fixture
def boundary(tmp_path):
    database = tmp_path / 'checkpoint.sqlite3'
    connection = sqlite3.connect(database, check_same_thread=False)
    calls = []
    blank_started = threading.Event()
    release_blank = threading.Event()
    release_blank.set()

    def model(state):
        user_text = [message.content for message in state.get('messages', []) if isinstance(message, HumanMessage)]
        calls.append(user_text)
        if not user_text:
            blank_started.set()
            assert release_blank.wait(2)
        return {'messages': [AIMessage(content='Accepted user request' if user_text else 'Blank greeting')],
                'final_response': 'done'}

    builder = StateGraph(EpiAgentState)
    builder.add_node('model', model)
    builder.add_edge(START, 'model')
    builder.add_edge('model', END)
    graph = builder.compile(checkpointer=SqliteSaver(connection))
    runtime = ReportAgentApiRuntime(lambda _settings, _context: graph,
        {'model_name': 'gpt-5.6-terra', 'max_steps': 4, 'timeout_seconds': 5},
        ['gpt-5.6-terra'], runtime_root=tmp_path / 'runtime',
        checkpoint_path=database, history_store=ConversationHistoryStore(database))
    client = TestClient(create_app(runtime, provider_api_key="unit-offline"))
    session = '00000000-0000-4000-8000-000000000001'
    headers = {}
    identity = RequestIdentity(AuthenticatedUser('local-user'), session)
    thread_id = client.post('/api/threads', headers=headers).json()['thread_id']
    config = graph_config(thread_id, owner_user_id=identity.owner_user_id)
    try:
        yield SimpleNamespace(graph=graph, runtime=runtime, client=client, headers=headers,
            identity=identity, thread_id=thread_id, config=config, calls=calls,
            blank_started=blank_started, release_blank=release_blank)
    finally:
        release_blank.set()
        _wait_idle(runtime)
        runtime._title_executor.shutdown(wait=True)
        connection.close()


def test_poll_during_empty_bootstrap_cannot_steal_first_message_reservation(boundary, monkeypatch):
    b = boundary
    b.release_blank.clear()
    original_update = b.graph.update_state
    polls = []

    def update_then_poll(*args, **kwargs):
        result = original_update(*args, **kwargs)
        if kwargs.get('as_node') == START and not polls:
            response = b.client.get(f'/api/threads/{b.thread_id}/state', headers=b.headers)
            polls.append(response)
            assert response.status_code == 200
            if b.runtime.active_run_count():
                assert b.blank_started.wait(1), 'Reproduced recovery must enter the blank model before POST continues'
        return result

    monkeypatch.setattr(b.graph, 'update_state', update_then_poll)
    submitted = b.client.post(f'/api/threads/{b.thread_id}/messages', headers=b.headers,
        json={'text': 'Analyze this accepted first request'})
    assert submitted.status_code == 200, submitted.text
    assert len(polls) == 1 and polls[0].json()['run']['state'] == 'idle'
    b.release_blank.set()
    _wait_idle(b.runtime)
    assert b.calls == [['Analyze this accepted first request']]
    saved = b.graph.get_state(b.config)
    assert any(isinstance(message, HumanMessage) for message in saved.values['messages'])
    assert any(event['type'] == 'user' for event in saved.values['artifacts']['conversation_events'])
    assert b.runtime.list_conversations(b.identity)[0].thread_id == b.thread_id


def test_pristine_pending_checkpoint_remains_idle_on_repeated_poll(boundary):
    b = boundary
    b.graph.update_state(b.config, _initial_graph_state(b.thread_id, None), as_node=START)
    assert b.graph.get_state(b.config).next == ('model',)
    for _ in range(2):
        response = b.client.get(f'/api/threads/{b.thread_id}/state', headers=b.headers)
        assert response.status_code == 200
        assert response.json()['run']['state'] == 'idle'
    assert b.calls == []
    assert b.graph.get_state(b.config).next == ('model',)
    assert b.runtime.active_run_count() == 0


@pytest.mark.parametrize('evidence', ['human_message', 'attachments_only', 'turn_hash', 'user_event'])
def test_accepted_pending_checkpoint_still_recovers_through_http(boundary, evidence):
    b = boundary
    state = _initial_graph_state(b.thread_id, None)
    if evidence == 'human_message':
        state['messages'] = [HumanMessage(content='Previously accepted request')]
    elif evidence == 'attachments_only':
        state['messages'] = [HumanMessage(content='', additional_kwargs={'attachment_ids': ['attachment-accepted']})]
    elif evidence == 'turn_hash':
        state['meta'][MetaKeys.LAST_USER_MESSAGE_HASH] = 'accepted-turn'
    else:
        state = append_conversation_event(state, build_user_event(actor='human',
            user_turn_hash='accepted-turn', text='Previously accepted request'))
    b.graph.update_state(b.config, state, as_node=START)
    response = b.client.get(f'/api/threads/{b.thread_id}/state', headers=b.headers)
    assert response.status_code == 200
    _wait_idle(b.runtime)
    assert len(b.calls) == 1
    assert b.graph.get_state(b.config).next == ()
    b.client.get(f'/api/threads/{b.thread_id}/state', headers=b.headers)
    assert len(b.calls) == 1


@pytest.mark.parametrize('message', [
    {'type': 'human', 'data': {'content': 'serialized human'}},
    {'role': 'user', 'content': 'serialized user'},
])
def test_serialized_human_evidence_retains_recovery(message):
    snapshot = SimpleNamespace(values={'messages': [message]}, next=('model',), interrupts=[])
    assert _should_recover_snapshot(snapshot, {'state': 'idle'}) is True


@pytest.mark.parametrize('values', [
    {'messages': []},
    {'messages': [AIMessage(content='Blank greeting')]},
    {'messages': [{'role': 'assistant', 'content': 'Blank greeting'}]},
    {'messages': [], 'meta': {MetaKeys.LAST_USER_MESSAGE_HASH: ''}},
])
def test_empty_or_assistant_only_snapshot_is_not_user_work(values):
    snapshot = SimpleNamespace(values=values, next=('model',), interrupts=[])
    assert _should_recover_snapshot(snapshot, {'state': 'idle'}) is False


def test_fresh_runtime_recovers_durable_accepted_turn(boundary):
    b = boundary
    b.runtime.history_store.create(b.identity.owner_user_id, b.thread_id, model_name='gpt-5.6-terra')
    state = _initial_graph_state(b.thread_id, HumanMessage(content='Accepted before restart'))
    b.graph.update_state(b.config, state, as_node=START)
    recovered = ReportAgentApiRuntime(lambda _settings, _context: b.graph,
        dict(b.runtime.default_runtime_settings), ['gpt-5.6-terra'],
        runtime_root=b.runtime.runtime_root, checkpoint_path=b.runtime.checkpoint_path,
        history_store=ConversationHistoryStore(b.runtime.checkpoint_path))
    try:
        client = TestClient(create_app(recovered, provider_api_key="unit-offline"))
        assert client.get(f'/api/threads/{b.thread_id}/state', headers=b.headers).status_code == 200
        _wait_idle(recovered)
        assert b.calls == [['Accepted before restart']]
        assert b.graph.get_state(b.config).next == ()
    finally:
        _wait_idle(recovered)
        recovered._title_executor.shutdown(wait=True)
