"""Exercise the SQL installation in a fresh interpreter without the optional package."""
import os
from pathlib import Path
import shutil
import subprocess
import sys


def _run_without_provider(tmp_path, script):
    root = Path(__file__).resolve().parents[1]
    shutil.copytree(root / "epi_agent", tmp_path / "epi_agent", ignore=shutil.ignore_patterns(
        "nhanes_mcp", "__pycache__",
    ))
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(root)},
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_sql_installation_can_save_validate_and_review(tmp_path):
    _run_without_provider(tmp_path, """
from importlib.util import find_spec
from tests.test_optional_provider import _exercise_sql_planning
assert find_spec("epi_agent.nhanes_mcp") is None
_exercise_sql_planning()
""")


def _exercise_sql_planning():
    from types import SimpleNamespace

    import pytest

    import api.app
    from db_rag.catalog import SchemaCatalog
    from epi_agent.agent import build_general_system_prompt
    from epi_agent.artifacts import StateArtifactStore, dataset_plan_from_artifact
    from epi_agent.db_rag.reviews import _plan_review_view
    from epi_agent.db_rag.tools import build_db_rag_tool_registry
    from epi_agent.metadata_evidence import source_binding_is_current
    from epi_agent.protocol import ToolContext, ToolExecutionError
    from epi_agent.studies import StudyBundle, StudyRegistry
    from epi_agent.tool_packs.studies import render_installed_study_context

    catalog = SchemaCatalog({
        "tables": [{"table": "roster"}],
        "columns": [{"table": "roster", "column": "age"}],
    }, default_source_id="db")
    study = StudyBundle("cohort", "Study", None, catalog, {"db": SimpleNamespace(path="study.duckdb")}, source_id="db")
    studies = StudyRegistry([study])
    assert api.app.bind_nhanes_studies(studies, {}) is studies
    assert api.app.metadata_only_study_ids({}) == frozenset()
    assert '"db":"sql"' in render_installed_study_context(studies)
    assert "nhanes" not in build_general_system_prompt(include_db_rag=True).lower()
    assert source_binding_is_current(SimpleNamespace(
        kind="catalog_search", content={"study_id": "cohort", "source_ids": ["db"]},
    ), study)

    registry = build_db_rag_tool_registry(studies=studies)
    assert all(not tool.spec.name.startswith("nhanes-") for tool in registry.tools())
    context = ToolContext(studies=studies, artifact_store=StateArtifactStore(), thread_id="sql", policy=None)
    plan = dict(study_id="cohort", goal="Age", tables=[dict(names=["roster"], columns=["age"], join="anchor")])
    for changes, code in (
        ({"columns": ["unknown"]}, "PLAN_FIELD_UNAVAILABLE"),
        ({"group_by": ["age"]}, "SIMPLE_PLAN_UNSUPPORTED"),
    ):
        invalid = {**plan, "tables": [{**plan["tables"][0], **changes}]}
        with pytest.raises(ToolExecutionError) as error:
            registry.invoke("dbrag-save_dataset_plan", {"plan": invalid}, context=context)
        assert error.value.recoverable and error.value.code == code
        assert all(term not in str(error.value).lower() for term in ("nhanes", "seqn", "black swan"))
    ref, = registry.invoke("dbrag-save_dataset_plan", {"plan": plan}, context=context).artifacts
    registry.invoke("dbrag-validate_dataset_plan", dict(plan_id=ref.id, plan_version=ref.version), context=context)
    saved = dataset_plan_from_artifact(context.artifact_store.require(ref))
    view = _plan_review_view(saved, context=context, plan_id=ref.id, version=ref.version)
    assert view["selected_fields"] and view["warnings"] == [] and view["cycles"] == []


def test_explicit_provider_configuration_requires_installed_package(tmp_path):
    _run_without_provider(tmp_path, """
import pytest
from epi_agent.optional_provider import bind_studies, metadata_only_study_ids
from epi_agent.studies import StudyRegistry

for config in ({"EPI_NHANES_MCP_CYCLES": "2017-2018"}, {"EPI_NHANES_MCP_ONLY": "1"}):
    with pytest.raises(RuntimeError, match="epi_agent.nhanes_mcp"):
        bind_studies(StudyRegistry(), config)
    with pytest.raises(RuntimeError, match="epi_agent.nhanes_mcp"):
        metadata_only_study_ids(config)
""")


def test_broken_provider_dependency_is_not_treated_as_absent(tmp_path):
    _run_without_provider(tmp_path, """
from pathlib import Path
import pytest
from tests.test_optional_provider import _exercise_sql_planning
from epi_agent.optional_provider import bind_studies
from epi_agent.studies import StudyRegistry

package = Path("epi_agent/nhanes_mcp")
package.mkdir()
(package / "__init__.py").touch()
(package / "provider.py").write_text("import missing_provider_dependency")
_exercise_sql_planning()
with pytest.raises(ModuleNotFoundError, match="missing_provider_dependency"):
    bind_studies(StudyRegistry(), {"EPI_NHANES_MCP_ONLY": "1"})
""")
