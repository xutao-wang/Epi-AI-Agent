import inspect

import db_rag.config as config
from db_rag.config import EMBEDDING_MODEL, resolve_db_rag_dataset_naming_model
from db_rag.embedding_profiles import load_embedding_profile_registry
from db_rag.readiness import resolve_db_rag_readiness


def test_embedding_profiles_cover_default_and_bedrock_indexes() -> None:
    registry = load_embedding_profile_registry()
    default = registry.profile_by_id(registry.default_profile)
    assert default.index_compatibility == EMBEDDING_MODEL == "OpenAI/text-embedding-3-large"
    cohere = registry.profile_by_id("bedrock-cohere-embed-v4")
    assert cohere.enabled and cohere.index_compatibility == "Bedrock/cohere-embed-v4-1536"


def test_config_has_no_global_study_specific_join_keys() -> None:
    assert not hasattr(config, "DEFAULT_DB_RAG_JOIN_KEY_COLUMN")
    assert not hasattr(config, "DB_RAG_JOIN_KEY_COLUMN")
    assert not hasattr(config, "PRIMARY_JOIN_KEY_ALIAS")
    assert not hasattr(config, "SECONDARY_JOIN_KEY_ALIAS")


def test_dataset_naming_preserves_explicit_sol_override(monkeypatch) -> None:
    monkeypatch.setenv("DB_RAG_DATASET_NAMING_MODEL", "gpt-6.1-sol")

    assert resolve_db_rag_dataset_naming_model() == "gpt-6.1-sol"


def test_dataset_naming_defaults_to_terra_model(monkeypatch) -> None:
    monkeypatch.delenv("DB_RAG_DATASET_NAMING_MODEL", raising=False)
    monkeypatch.setattr(
        "db_rag.config.load_app_environment",
        lambda _project_root: None,
    )

    assert resolve_db_rag_dataset_naming_model() == "gpt-6.1-terra"


def test_package_readiness_exposes_only_required_runtime_paths() -> None:
    parameters = inspect.signature(resolve_db_rag_readiness).parameters

    assert tuple(parameters) == ("paths", "expected_embedding_model")
    assert parameters["paths"].default is inspect.Parameter.empty
