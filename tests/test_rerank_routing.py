import pytest

from db_rag.bedrock_rerank import MODEL_ID
from db_rag.config import resolve_db_rag_reranker_model


def test_rerank_configuration(monkeypatch):
    monkeypatch.setenv("DB_RAG_RERANKER_MODEL", "unregistered")
    assert resolve_db_rag_reranker_model({}) is None
    assert resolve_db_rag_reranker_model({"DB_RAG_RERANKER_MODEL": MODEL_ID}) == MODEL_ID
    with pytest.raises(ValueError):
        resolve_db_rag_reranker_model({"DB_RAG_RERANKER_MODEL": "unknown"})
    with pytest.raises(ValueError):
        resolve_db_rag_reranker_model({"DB_RAG_RERANKER_MODEL": MODEL_ID, "AWS_REGION": "us-west-2"})


@pytest.mark.parametrize("track", [True, False])
def test_native_binding_is_scoped_to_graph_owner(monkeypatch, tmp_path, track):
    from api import app
    from api.runtime import GraphBuildContext
    from db_rag.bedrock_rerank import invoke_rerank
    from native_application_fixtures import native_env, mixed_catalog
    from utils.user_storage import UserStorageLayout

    captured = []
    original_bind = app.bind_session_studies

    def capture(studies, *, embedding_route, reranker):
        captured.append(reranker)
        return original_bind(studies, embedding_route=embedding_route, reranker=reranker)

    monkeypatch.setattr(app, "bind_session_studies", capture)
    monkeypatch.setattr(app, "build_graph", lambda *args, **kwargs: None)
    monkeypatch.setattr(app, "build_chat_llm", lambda **kwargs: object())
    from db_rag.vectorstore import OpenAIEmbeddingFunction
    monkeypatch.setattr(OpenAIEmbeddingFunction, "embed_query", lambda *args: [[0.] * 3072])
    environment = dict(native_env(tmp_path), DB_RAG_RERANKER_MODEL=MODEL_ID,
                       REPORT_AGENT_CONVERSATION_COST_ENABLED="1" if track else "0")
    runtime = app.build_application(environ=environment, model_availability=mixed_catalog()).state.report_agent_runtime
    for owner in ("alice", "bob"):
        thread = f"{owner}-thread"
        context = GraphBuildContext(owner_user_id=owner, session_id="test", thread_id=thread,
                                    provider_api_key="unit-test",
                                    storage=UserStorageLayout(tmp_path).thread(owner, thread))
        runtime.graph_factory(runtime.runtime_info(), context)
    assert all(r.dispatch is invoke_rerank and r.ledger is None for r in captured)
    if not track:
        assert [r.tracker for r in captured] == [None, None]
        return
    assert [(r.tracker.owner_user_id, r.tracker.thread_id) for r in captured] == [
        ("alice", "alice-thread"), ("bob", "bob-thread")]


def test_only_matching_sql_catalog_receives_reranker(monkeypatch, tmp_path):
    from dataclasses import replace
    from db_rag import session_studies
    from db_rag.embedding_routes import EmbeddingRoute
    from epi_agent.studies import StudyRegistry
    from study_package.manifest import BEDROCK_COHERE_EMBEDDING_MODEL
    from test_session_studies import _bundle, _FakeClient, _available

    model = BEDROCK_COHERE_EMBEDDING_MODEL
    bundles = []
    from epi_agent.nhanes_mcp.provider import BlackSwanSource
    for study_id in ("report-india-synthetic", "nhanes-2017-2018", "legacy-index", "external"):
        bundle = _bundle(tmp_path, study_id, "records")
        if study_id != "legacy-index":
            bundle = replace(bundle, db_rag_paths=replace(bundle.db_rag_paths, embedding_model=model))
        if study_id == "external":
            source = BlackSwanSource("2017-2018", tmp_path, None)
            bundle = replace(bundle, data_sources={source.source_id: source})
        bundles.append(bundle)
    monkeypatch.setattr(session_studies.chromadb, "PersistentClient", _FakeClient)
    monkeypatch.setattr(session_studies, "resolve_db_rag_readiness", _available)
    route = EmbeddingRoute(model, "bedrock", "BEDROCK_API_KEY", "test", lambda *args: object())
    scorer = object()
    result = session_studies.bind_session_studies(StudyRegistry(bundles), embedding_route=route, reranker=scorer)
    assert result.studies.require("report-india-synthetic").catalog._reranker is scorer
    assert result.studies.require("nhanes-2017-2018").catalog._reranker is scorer
    assert result.studies.require("external").catalog._reranker is None
    assert getattr(result.studies.require("legacy-index").catalog, "_reranker", None) is None
