"""Keep both requested SQL linkage columns distinguishable in the saved plan."""
from types import SimpleNamespace

import duckdb
import pytest

from db_rag.catalog import SchemaCatalog
from db_rag.catalog_relationships import parse_catalog_relationships
from db_rag.relationships import build_relationship_inventory
from epi_agent.artifacts import StateArtifactStore
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.protocol import ToolContext
from epi_agent.studies import StudyBundle, StudyRegistry


def save(tmp_path, *, how="left", alias=None, repeated=False, overlap=True,
         occupied=False, key="PID", both=True):
    path = tmp_path / "participants.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE roster (PID INTEGER, visit INTEGER, left_PID INTEGER)")
        db.execute("CREATE TABLE exam (PID INTEGER, visit INTEGER)")
        db.execute("INSERT INTO roster VALUES (1,1,0), (2,2,0)")
        db.execute("INSERT INTO exam VALUES (?,1)", [1 if overlap else 3])
        if repeated:
            db.execute("INSERT INTO exam VALUES (1,2)")
    catalog = {
        "catalog_version": 2,
        "join_keys": {"person": "PID"},
        "relationships": [],
        "tables": [{"table": t, "has_person_join": True} for t in ("roster", "exam")],
        "columns": [{"table": t, "column": c} for t in ("roster", "exam")
                    for c in ("PID", "visit")] + [{"table": "roster", "column": "left_PID"}],
    }
    inventory = build_relationship_inventory(path, relationship_spec=parse_catalog_relationships(catalog))
    source = SimpleNamespace(relationship_inventory=lambda: inventory)
    study = StudyBundle("study", "Study", None, SchemaCatalog(catalog, default_source_id="db"),
                        {"db": source}, source_id="db")
    ctx = ToolContext(studies=StudyRegistry([study]), artifact_store=StateArtifactStore(),
                      thread_id="aliases", policy=None)
    fields = [dict(source="db", table="exam", column=key)] if both else []
    fields.append(dict(source="db", table="roster", column="left_PID" if occupied else "visit"))
    plan = dict(study_id="study", goal="Compare enrollment and examination",
                required_fields=[dict(source="db", table="roster", column=key, output_column=alias)],
                concepts=[dict(concept_id="exam", label="Exam fields", fields=fields)],
                operations=[dict(name="join", source="db", left_table="roster", right_table="exam",
                                 join_type=how, key_pairs=[dict(left_column=key, right_column=key)])])
    registry = build_db_rag_tool_registry(studies=ctx.studies)
    result = registry.invoke("dbrag-save_dataset_plan", {"plan": plan}, context=ctx)
    draft = ctx.artifact_store.require(result.artifacts[0])
    assert draft.status == "draft"
    assert draft.content["operations"][0]["join_type"] == how
    outputs = draft.content["required_fields"] + draft.content["concepts"][0]["fields"]
    return [f.get("output_column") for f in outputs if f["column"] == key][:2 if both else 1]


@pytest.mark.parametrize("how", ["inner", "left"])
def test_two_requested_join_keys_are_distinct(tmp_path, how):
    assert save(tmp_path, how=how) == ["left_PID", "right_PID"]


@pytest.mark.parametrize("options,expected", [
    ({"alias": "original_id"}, ["original_id", None]),
    ({"repeated": True}, [None, None]),
    ({"overlap": False}, [None, None]),
    ({"occupied": True}, [None, None]),
    ({"key": "visit"}, [None, None]),
    ({"both": False}, [None]),
])
def test_other_outputs_are_unchanged(tmp_path, options, expected):
    assert save(tmp_path, **options) == expected
