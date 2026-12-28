"""Use the same first-draft tool in a registry containing SQL and NHANES studies."""
from dataclasses import replace
from types import SimpleNamespace

import duckdb
import pytest

from db_rag.catalog import SchemaCatalog
from db_rag.catalog_relationships import parse_catalog_relationships
from db_rag.relationships import build_relationship_inventory
from epi_agent.agent import build_general_system_prompt
from epi_agent.artifacts import StateArtifactStore
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.nhanes_mcp.provider import bind_studies
from epi_agent.protocol import ToolContext, ToolExecutionError
from epi_agent.studies import StudyBundle, StudyRegistry

SIMPLE = "dbrag-save_simple_dataset_plan"
FULL = "dbrag-save_dataset_plan"


@pytest.fixture
def ctx(tmp_path):
    path = tmp_path / "study.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE roster AS SELECT 1 AS pid, 20 AS age")
        db.execute("CREATE TABLE exam AS SELECT 1 AS pid, 170 AS height")
        db.execute("CREATE TABLE visits AS SELECT * FROM exam UNION ALL SELECT * FROM exam")
    catalog = {
        "catalog_version": 2, "join_keys": {"person": "pid"}, "relationships": [],
        "tables": [{"table": t, "has_person_join": True} for t in ("roster", "exam", "visits")],
        "columns": [{"table": t, "column": c} for t in ("roster", "exam", "visits")
                    for c in ("pid", "age" if t == "roster" else "height")],
    }
    inventory = build_relationship_inventory(path, relationship_spec=parse_catalog_relationships(catalog))
    study = StudyBundle("cohort", "Study", None, SchemaCatalog(catalog, default_source_id="db"),
                        {"db": SimpleNamespace(path=path, relationship_inventory=lambda: inventory)}, source_id="db")
    studies = bind_studies(StudyRegistry([study]), {
        "EPI_NHANES_MCP_ONLY": "1", "NHANES_MCP_CACHE": str(tmp_path),
        "EPI_NHANES_MCP_CYCLES": "2015-2016,2017-2018",
    })
    return ToolContext(studies=studies, artifact_store=StateArtifactStore(), thread_id="test", policy=None)


def save(ctx, plan):
    registry = build_db_rag_tool_registry(studies=ctx.studies)
    ref, = registry.invoke(FULL, {"plan": plan}, context=ctx).artifacts
    draft = ctx.artifact_store.require(ref)
    assert draft.status == "draft"
    registry.invoke("dbrag-validate_dataset_plan", dict(plan_id=ref.id, plan_version=ref.version), context=ctx)
    return draft.content


def test_single_advertised_tool_and_both_replay_formats(ctx):
    registry = build_db_rag_tool_registry(studies=ctx.studies)
    assert registry.spec(SIMPLE).evidence_capabilities == ("plan_dataset",)
    assert "prior_id" in registry.spec(FULL).args_model.model_fields
    for mcp in (False, True):
        prompt = build_general_system_prompt(include_db_rag=True, include_nhanes=mcp)
        assert SIMPLE not in prompt and FULL in prompt
    plan = dict(study_id="cohort", goal="Age", tables=[dict(names=["roster"], columns=["age"], join="anchor")])
    assert SIMPLE not in {tool.spec.name for tool in registry.tools()}
    registry.invoke(SIMPLE, {"plan": plan}, context=ctx)
    draft = save(ctx, plan)
    assert draft["study_id"] == "cohort" and not draft["operations"]
    assert draft["concepts"][0]["fields"][0]["source"] == "db"
    registry.invoke(FULL, {"plan": draft}, context=ctx)
    with pytest.raises(ToolExecutionError):
        registry.invoke(SIMPLE, {"plan": plan, "prior_id": "old", "prior_version": 1}, context=ctx)


@pytest.mark.parametrize("join", ["left", "inner"])
@pytest.mark.parametrize("explicit", [True, False])
def test_verified_sql_key_pair(ctx, join, explicit):
    keys = ["pid"] if explicit else []
    draft = save(ctx, dict(study_id="cohort", goal="Height by age", tables=[
        dict(names=["roster"], columns=keys + ["age"], join="anchor"),
        dict(names=["exam"], columns=keys + ["height"], join=join),
    ]))
    op, = draft["operations"]
    assert op["join_type"] == join and op["key_pairs"] == [{"left_column": "pid", "right_column": "pid"}]
    fields = draft["required_fields"] + [f for c in draft["concepts"] for f in c["fields"]]
    assert len({f.get("output_column") or f["column"] for f in fields}) == len(fields) == 4
    assert {f["table"] for f in fields if f["column"] == "pid"} == {"roster", "exam"}


def test_sql_repeated_records_need_explicit_choice(ctx):
    with pytest.raises(ToolExecutionError, match=FULL):
        save(ctx, dict(study_id="cohort", goal="Visits", tables=[
            dict(names=["roster"], columns=["age"], join="anchor"),
            dict(names=["visits"], columns=["height"], join="left"),
        ]))


@pytest.fixture
def pooled(ctx):
    cycles = ["2015-2016", "2017-2018"]
    for cycle, suffix in zip(cycles, "IJ"):
        for table, col in [("DEMO_", "RIDAGEYR"), ("DIQ_", "DIQ010")]:
            for study in ("nhanes-" + cycle, "nhanes-multi-cycle"):
                ctx.artifact_store.save_artifact(kind="nhanes_codebook", content={
                    "cycle": cycle, "table": table+suffix, "fields": {"SEQN": {}, col: {}, **({"NEWAGE": {}} if table == "DEMO_" and suffix == "J" else {})}, "sha256": "a"*64},
                    provenance={"study_id": study, "thread_id": "test"})
    return dict(study_id="nhanes-multi-cycle", goal="Age and diabetes", cycles=cycles, tables=[
        dict(names=["DEMO_I", "DEMO_J"], columns=["RIDAGEYR"], join="anchor", compatibility="Age in years"),
        dict(names=["DIQ_I", "DIQ_J"], columns=["DIQ010"], join="left", compatibility="Reported diagnosis")])


@pytest.mark.parametrize("single", [True, False])
def test_nhanes_drafts_are_bound_and_validated(ctx, pooled, single):
    if single:
        pooled["study_id"] = "nhanes-2015-2016"
        pooled["cycles"].pop()
        for t in pooled["tables"]:
            t["names"].pop()
    draft = save(ctx, pooled)
    assert len(draft["source_codebooks"]) == (2 if single else 4)
    assert draft["operations"][0]["key_pairs"] == [dict(left_column="SEQN", right_column="SEQN")]
    if not single:
        assert [m["cycle"] for m in draft["cycle_mappings"]] == pooled["cycles"]
        assert draft["cycle_mappings"][1]["tables"]["t2"]["table"] == "DIQ_J"


@pytest.mark.parametrize("bad", ["scope","column","order","duplicate","cycle","study","extra","key","join","rationale","count"])
def test_invalid_plan_leaves_store_unchanged(ctx, pooled, bad):
    a, b = pooled["tables"]
    if bad == "scope": ctx = replace(ctx, thread_id="other")
    if bad == "column": b["columns"] = ["UNKNOWN"]
    if bad == "order": b["names"].reverse()
    if bad == "duplicate": b["columns"] *= 2
    if bad == "cycle": pooled["cycles"][1] = pooled["cycles"][0]
    if bad == "study": pooled["study_id"] = "cohort"
    if bad == "extra": pooled["filters"] = [{}]
    if bad == "key": a["columns"].append("SEQN")
    if bad == "join": b["join"] = "anchor"
    if bad == "rationale": b["compatibility"] = " "
    if bad == "count": a["names"].pop()
    before = ctx.artifact_store.snapshot()
    with pytest.raises(ToolExecutionError):
        save(ctx, pooled)
    assert before == ctx.artifact_store.snapshot()


def test_malformed_physical_name_is_recoverable(ctx, pooled):
    pooled["tables"][0]["names"][0] = "bad name"
    with pytest.raises(ToolExecutionError) as exc:
        save(ctx, pooled)
    assert exc.value.recoverable


def test_ambiguous_sql_source_requires_selection(ctx):
    cohort = ctx.studies.require("cohort")
    mixed = replace(cohort, data_sources={**cohort.data_sources, "extra": object()})
    ctx = replace(ctx, studies=StudyRegistry([mixed]))
    with pytest.raises(ToolExecutionError, match=FULL):
        save(ctx, dict(study_id="cohort", goal="Age",
                       tables=[dict(names=["roster"], columns=["age"], join="anchor")]))


def test_ambiguous_direct_sql_paths_require_keys(ctx, monkeypatch):
    source = ctx.studies.require("cohort").data_sources["db"]
    inventory = source.relationship_inventory()
    edge = inventory.profile_relationship("roster", "exam", [("pid", "pid")])
    monkeypatch.setattr(source, "relationship_inventory", lambda: SimpleNamespace(
        find_join_paths=lambda *a, **kw: [{"profiles": [edge.model_dump()]}] * 2))
    with pytest.raises(ToolExecutionError, match=FULL):
        save(ctx, dict(study_id="cohort", goal="Height", tables=[
            dict(names=["roster"], columns=["age"], join="anchor"),
            dict(names=["exam"], columns=["height"], join="left"),
        ]))


def test_invalid_catalog_relationship_shape_is_recoverable(ctx, monkeypatch):
    source = ctx.studies.require("cohort").data_sources["db"]
    monkeypatch.setattr(source, "relationship_inventory", lambda: SimpleNamespace(
        find_join_paths=lambda *a, **kw: [{"profiles": []}]))
    with pytest.raises(ToolExecutionError, match=FULL):
        save(ctx, dict(study_id="cohort", goal="Height", tables=[
            dict(names=["roster"], columns=["age"], join="anchor"),
            dict(names=["exam"], columns=["height"], join="left"),
        ]))


@pytest.mark.parametrize("use_pooled", [False, True], ids=["sql", "nhanes"])
def test_unchanged_draft_keeps_its_reference_for_review_or_a_real_revision(ctx, pooled, use_pooled):
    plan = pooled if use_pooled else dict(study_id="cohort", goal="Age",
        tables=[dict(names=["roster"], columns=["age"], join="anchor")])
    registry = build_db_rag_tool_registry(studies=ctx.studies)
    ref, = registry.invoke(FULL, {"plan": plan}, context=ctx, from_model=True).artifacts
    before = ctx.artifact_store.snapshot()
    # An explicit default is the same expanded draft, even with different input syntax.
    args = dict(plan={**plan, "source": ""}, prior_id=ref.id, prior_version=ref.version)
    with pytest.raises(ToolExecutionError) as exc:
        registry.invoke(FULL, args, context=ctx, from_model=True)
    assert exc.value.code == "PLAN_DRAFT_UNCHANGED" and exc.value.recoverable
    assert "dbrag-request_dataset_plan_review" in str(exc.value)
    assert exc.value.details["plan_id"] == ref.id and exc.value.details["version"] == ref.version
    assert ctx.artifact_store.snapshot() == before
    registry.invoke("dbrag-validate_dataset_plan", dict(plan_id=ref.id, plan_version=ref.version), context=ctx)

    args["plan"]["row_definition"] = "One row per study participant"
    revised, = registry.invoke(FULL, args, context=ctx, from_model=True).artifacts
    assert revised.version == ref.version + 1 and revised.id != ref.id
    assert ctx.artifact_store.require(revised).content["row_definition"] == args["plan"]["row_definition"]


def test_pooled_mapping_filter_reduction_and_revision(ctx, pooled):
    demo, diq = pooled["tables"]
    demo.update(columns=["AGE"], column_map={"AGE": ["RIDAGEYR", "NEWAGE"]},
                filters=[dict(column="AGE", operator=">=", value=18)])
    diq.update(any_match=[dict(column="DIQ010", operator="=", value=1)], aliases={"DIQ010": "EVER"})
    registry = build_db_rag_tool_registry(studies=ctx.studies)
    ref, = registry.invoke(FULL, {"plan": pooled}, context=ctx).artifacts
    pooled["goal"] = "Revised goal"
    revised, = registry.invoke(FULL, dict(plan=pooled, prior_id=ref.id, prior_version=ref.version), context=ctx).artifacts
    assert revised.version == ref.version + 1
    registry.invoke("dbrag-validate_dataset_plan", dict(plan_id=revised.id, plan_version=revised.version), context=ctx)
    draft = ctx.artifact_store.require(revised).content
    assert draft["cycle_mappings"][1]["tables"]["t1"]["columns"]["AGE"] == "NEWAGE"
    assert draft["filters"][0]["value_constraints"][0]["column"] == "AGE"
    assert draft["reductions"][0]["group_by"][0]["column"] == "SEQN"
    assert draft["concepts"][1]["fields"][0]["output_column"] == "EVER"


def test_sql_chain_explicit_keys_and_aggregate(ctx):
    draft = save(ctx, dict(study_id="cohort", goal="Visit averages", tables=[
        dict(names=["roster"], columns=["age"], join="anchor", filters=[dict(column="age", operator=">=", value=18)]),
        dict(names=["exam"], columns=["height"], join="inner"),
        dict(names=["visits"], columns=["height"], join="left", join_from="exam", keys={"pid": "pid"},
             aliases={"height": "mean_height"}, group_by=["pid"], aggregate={"height": "avg"}),
    ]))
    assert draft["operations"][1]["left_table"] == "exam"
    assert draft["reductions"][0]["aggregates"][0]["function"] == "avg"
    assert len(draft["required_fields"]) == 3


@pytest.mark.parametrize("change", [
    dict(column_map={"RIDAGEYR":["RIDAGEYR"]}), dict(column_map={"AGE":["RIDAGEYR","NEWAGE"]}),
    dict(join_from="DIQ_I"), dict(aliases={"typo":"age"}), dict(keys={"invalid":"key"}),
    dict(aggregate={"RIDAGEYR":"max"}, any_match=[dict(column="RIDAGEYR",operator="=",value=1)]),
    dict(filters=[dict(column="RIDAGEYR",operator="IN",value=12)]), dict(concepts=[]),
])
def test_never_silently_drop_unusable_instructions(ctx, pooled, change):
    if "concepts" in change:
        pooled.update(change)
    else:
        pooled["tables"][0].update(change)
    before = ctx.artifact_store.snapshot()
    with pytest.raises(ToolExecutionError):
        save(ctx, pooled)
    assert before == ctx.artifact_store.snapshot()


def test_sql_single_tool_schema_keeps_unsupported_options_out(ctx):
    registry = build_db_rag_tool_registry(studies=StudyRegistry([ctx.studies.require("cohort")]))
    params = registry.spec(FULL).model_schema(inline_local_references=True)["function"]["parameters"]
    fields = params["properties"]["plan"]["properties"]
    assert "tables" in fields and not {"cycles", "predicates", "pool_derivations", "concepts"} & fields.keys()
    table = fields["tables"]["items"]["properties"]
    assert not {"column_map", "compatibility"} & table.keys()
    assert "physical" in table["columns"]["description"] and "aliases" in table["columns"]["description"]
    assert '{"measurement": "avg"}' in table["aggregate"]["description"]
    assert "any_match" in table["aggregate"]["description"]


def test_sql_first_record_and_filter(ctx):
    draft = save(ctx, dict(study_id="cohort", goal="First measured height", tables=[
        dict(names=["visits"], columns=["height"], join="anchor", group_by=["pid"], first_by=["height"],
             filters=[dict(column="height", operator="IS NOT NULL")]),
    ]))
    assert draft["reductions"][0]["order_by"]["column"] == "height"
    constraint, = draft["filters"][0]["value_constraints"]
    assert constraint["value"] is None and constraint["operator"] == "!="


def test_sql_explicit_raw_grain_and_authorized_link(ctx):
    plan = dict(study_id="cohort", goal="Visits", row_definition="One record per visit", tables=[
        dict(names=["roster"], columns=["age"], join="anchor"),
        dict(names=["visits"], columns=["height"], join="inner", keys={"age": "height"}),
    ])
    with pytest.raises(ToolExecutionError):
        save(ctx, plan)
    plan["tables"][1]["keys"] = {"pid": "pid"}
    draft = save(ctx, plan)
    assert not draft["reductions"] and draft["row_definition"] == plan["row_definition"]


def test_quoted_version_normalization_works_for_both_formats(ctx):
    from epi_agent.open_weight_tools import normalize

    registry = build_db_rag_tool_registry(studies=ctx.studies)
    plan = dict(study_id="cohort", goal="Age", tables=[dict(names=["roster"], columns=["age"], join="anchor")])
    spec = registry.spec(FULL)
    ref, = registry.invoke(FULL, dict(plan=plan), context=ctx).artifacts
    for revision in [plan, ctx.artifact_store.require(ref).content]:
        revision = {**revision, "goal": f"Updated goal for version {ref.version + 1}"}
        args = {"plan": revision, "prior_id": ref.id, "prior_version:": str(ref.version)}
        args = normalize(args, spec.input_model(args))
        revised, = registry.invoke(FULL, args, context=ctx).artifacts
        assert revised.version == ref.version + 1
        ref = revised


def test_live_model_cannot_use_archived_planners(ctx):
    registry = build_db_rag_tool_registry(studies=ctx.studies)
    plan = dict(study_id="cohort", goal="Age", tables=[dict(names=["roster"], columns=["age"], join="anchor")])
    ref, = registry.invoke(FULL, {"plan": plan}, context=ctx, from_model=True).artifacts
    expanded = ctx.artifact_store.require(ref).content
    before = ctx.artifact_store.snapshot()
    for name, payload in ((SIMPLE, plan), (FULL, expanded)):
        with pytest.raises(ToolExecutionError) as exc:
            registry.invoke(name, {"plan": payload}, context=ctx, from_model=True)
        assert exc.value.recoverable
        assert ctx.artifact_store.snapshot() == before
    # Existing plans and historical raw requests are still usable outside live inference.
    assert registry.invoke(FULL, {"plan": expanded}, context=ctx).artifacts


def test_explicit_sql_source_must_own_the_selected_fields(ctx):
    study = ctx.studies.require("cohort")
    study = replace(study, data_sources={**study.data_sources, "other": study.data_sources["db"]})
    ctx = replace(ctx, studies=StudyRegistry([study]))
    plan = dict(study_id="cohort", goal="Age", source="other",
                tables=[dict(names=["roster"], columns=["age"], join="anchor")])
    before = ctx.artifact_store.snapshot()
    with pytest.raises(ToolExecutionError, match="roster.age"):
        save(ctx, plan)
    assert ctx.artifact_store.snapshot() == before
    plan["source"] = "db"
    assert save(ctx, plan)["concepts"][0]["fields"][0]["source"] == "db"


def test_sql_reduction_cannot_discard_join_key(ctx):
    plan = dict(study_id="cohort", goal="Visit means", row_definition="One row per participant", tables=[
        dict(names=["roster"], columns=["age"], join="anchor"),
        dict(names=["visits"], columns=["pid"], join="left", keys={"pid": "pid"},
             group_by=["height"], aggregate={"pid": "max"}),
    ])
    before = ctx.artifact_store.snapshot()
    with pytest.raises(ToolExecutionError, match="group_by"):
        save(ctx, plan)
    assert ctx.artifact_store.snapshot() == before


def _outputs(draft):
    fields = draft["required_fields"] + [f for c in draft["concepts"] for f in c["fields"]]
    return {(f["table"], f["column"]): f.get("output_column") or f["column"] for f in fields}


def test_distinguish_all_sql_measurements_and_keys_without_mutating_input(ctx):
    from copy import deepcopy
    plan = dict(study_id="cohort", goal="Height at exam and each visit",
                row_definition="One row per visit", tables=[
        dict(names=["roster"], columns=["pid", "age"], identifiers=["pid"], join="anchor"),
        dict(names=["exam"], columns=["pid", "height"], join="left"),
        dict(names=["visits"], columns=["pid", "height"], keys={"pid": "pid"}, join="inner"),
    ])
    original = deepcopy(plan)
    draft = save(ctx, plan)
    names = _outputs(draft)
    assert plan == original and names == _outputs(save(ctx, plan))
    assert len(names) == len({n.casefold() for n in names.values()}) == 6
    assert names["roster", "age"] == "age"
    assert names["exam", "height"] != names["visits", "height"]
    assert [op["join_type"] for op in draft["operations"]] == ["left", "inner"]
    assert not draft["reductions"]


def test_protect_user_aliases_even_when_they_match_a_generated_name(ctx):
    plan = dict(study_id="cohort", goal="Exam and visit", row_definition="Per visit", tables=[
        dict(names=["roster"], columns=["age"], join="anchor"),
        dict(names=["exam"], columns=["height"], join="left"),
        dict(names=["visits"], columns=["height"], join="left", keys={"pid":"pid"}),
    ])
    alias = _outputs(save(ctx, plan))["exam","height"].upper()
    plan["tables"][0]["aliases"] = {"age":alias}
    names = _outputs(save(ctx, plan))
    assert names["roster","age"] == alias
    assert len(names) == len({v.casefold() for v in names.values()})
    plan["tables"][1]["aliases"] = {"height":alias.lower()}
    before = ctx.artifact_store.snapshot()
    with pytest.raises(ToolExecutionError, match="alias"):
        save(ctx, plan)
    assert ctx.artifact_store.snapshot() == before


@pytest.mark.parametrize("rule", [
    {"aggregate":{"height":"avg"}}, {"any_match":[{"column":"height","operator":">","value":150}]},
    {"first_by":["height"]},
])
def test_sql_verified_key_can_fill_missing_group_for_explicit_reduction(ctx, rule):
    plan = dict(study_id="cohort", goal="Summarize visits", tables=[
        dict(names=["roster"], columns=["age"], join="anchor"),
        dict(names=["visits"], columns=["height"], join="left", **rule),
    ])
    saved = save(ctx, plan)
    assert "group_by" not in plan["tables"][1]
    reduction, = saved["reductions"]
    assert reduction["group_by"] == [{"source":"db", "table":"visits","column":"pid"}]


def test_sql_unresolved_repetition_identifies_table_key_and_actual_choices(ctx):
    with pytest.raises(ToolExecutionError) as caught:
        save(ctx, dict(study_id="cohort", goal="Visits", tables=[
            dict(names=["roster"], columns=["age"], join="anchor"),
            dict(names=["visits"], columns=["height"], join="left"),
        ]))
    assert all(k in str(caught.value) for k in ("visits", "pid", "row_definition", "any_match"))


def test_sql_grouping_without_operation_does_not_recommend_another_provider(ctx):
    with pytest.raises(ToolExecutionError) as caught:
        save(ctx,dict(study_id="cohort", goal="Height",tables=[
            dict(names=["visits"],columns=["height"],group_by=["pid"],join="anchor")]))
    error=str(caught.value)
    assert "NHANES" not in error and "SEQN" not in error and "aggregate" in error


def test_many_to_one_preserves_rows_without_retyping_catalog_keys(ctx):
    draft = save(ctx,dict(study_id="cohort", goal="Age at each visit",
                          row_definition="One record per visit", tables=[
        dict(names=["visits"],columns=["height"],join="anchor"),
        dict(names=["roster"],columns=["age"],join="left"),
    ]))
    assert draft["operations"][0]["key_pairs"] == [{"left_column":"pid","right_column":"pid"}]
    assert not draft["reductions"]


def test_nhanes_alias_collision_is_still_rejected(ctx, pooled):
    a,b=pooled["tables"]
    a["aliases"]={"RIDAGEYR":"same"}
    b["aliases"]={"DIQ010":"SAME"}
    with pytest.raises(ToolExecutionError,match="alias"):
        save(ctx,pooled)


def test_duplicate_sql_names_are_visible_at_save(ctx):
    plan = dict(study_id="cohort", goal="Compare height", row_definition="Per visit", tables=[
        dict(names=["exam"], columns=["height"], join="anchor"),
        dict(names=["visits"], columns=["height"], join="left", keys={"pid":"pid"}),
    ])
    result = build_db_rag_tool_registry(studies=ctx.studies).invoke(
        FULL, {"plan":plan}, context=ctx, from_model=True)
    draft = ctx.artifact_store.require(result.artifacts[0]).content
    for name in _outputs(draft).values():
        assert name in result.message


def test_sql_only_planning_guidance_is_actionable_and_independent(ctx):
    prompt = " ".join(build_general_system_prompt(include_db_rag=True).split())
    assert "automatic output names" in prompt
    assert "one unambiguous grouping key" in prompt
    for plan in [
        dict(study_id="cohort", goal="Age", source="wrong", tables=[
            dict(names=["roster"], columns=["age"], join="anchor")]),
        dict(study_id="cohort", goal="Age", tables=[
            dict(names=["roster"], columns=["age"], join="anchor"),
            dict(names=["roster"], columns=["age"], join="left")]),
    ]:
        with pytest.raises(ToolExecutionError) as error:
            save(ctx,plan)
        assert all(s not in str(error.value).lower() for s in ("nhanes", "seqn", "cycle", "release"))


@pytest.fixture
def clinic_study(tmp_path):
    path = tmp_path / "clinic.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE TABLE roster AS SELECT * FROM (VALUES (1), (2)) AS t(pid)")
        db.execute("CREATE TABLE clinics AS SELECT 10 AS clinic_id, 'urban' AS location")
        db.execute("CREATE TABLE members AS SELECT pid, 10 AS clinic_id FROM roster")
        db.execute("CREATE TABLE incomplete AS SELECT NULLIF(pid, 2) AS pid, 10 AS clinic_id FROM roster")
        db.execute("""CREATE TABLE visits AS SELECT * FROM (VALUES
            (1, 10, 1, 170), (1, 10, 2, 172), (2, 10, 1, 181)) AS t(pid, clinic_id, day, height)""")
        fields = db.execute("SELECT table_name, column_name FROM information_schema.columns").fetchall()
    catalog = {
        "catalog_version": 2, "join_keys": {"person": "pid", "clinic": "clinic_id"}, "relationships": [],
        "tables": [{"table": t, "has_person_join": t != "clinics", "has_clinic_join": t != "roster"}
                   for t in ("roster", "visits", "clinics", "members", "incomplete")],
        "columns": [{"table": t, "column": c} for t, c in fields],
    }
    inventory = build_relationship_inventory(path, relationship_spec=parse_catalog_relationships(catalog))
    study = StudyBundle("cohort", "Study", None, SchemaCatalog(catalog, default_source_id="db"),
                        {"db": SimpleNamespace(path=path, relationship_inventory=lambda: inventory)}, source_id="db")
    return study


@pytest.mark.parametrize("anchor", [True, False])
def test_first_visit_and_clinic_lookup_keep_the_person_as_the_unit(clinic_study, anchor):
    from epi_agent.db_rag.simple_plan import SimplePlan, expand

    study = clinic_study
    visit = dict(names=["visits"], columns=["pid", "height"], identifiers=["pid"],
                 join="anchor" if anchor else "left", first_by=["day"])
    tables = [] if anchor else [dict(names=["roster"], columns=["pid"], join="anchor")]
    tables.extend([visit, dict(names=["clinics"], columns=["location"], join_from="visits", join="left")])
    plan = SimplePlan(study_id="cohort", goal="First visit by clinic", row_definition="One row per person",
                      tables=tables)
    if anchor:
        with pytest.raises(ToolExecutionError, match="group_by"):
            expand(plan, study)
    plan.tables[-2].group_by = ["pid"]
    draft = expand(plan, study).plan
    assert [f.column for f in draft.reductions[0].group_by] == ["pid"]
    assert draft.operations[-1].key_pairs[0].left_column == "clinic_id"


@pytest.mark.parametrize("table,identifiers,allowed", [
    ("members", ["pid"], True),
    ("members", [], False),
    ("members", ["clinic_id"], False),
    ("incomplete", ["pid"], False),
    ("visits", ["pid"], False),
])
def test_shared_lookup_key_can_use_a_declared_unique_anchor_id(clinic_study, table, identifiers, allowed):
    from epi_agent.db_rag.simple_plan import SimplePlan, expand

    plan = SimplePlan(study_id="cohort", goal="Clinic for each member", tables=[
        dict(names=[table], columns=["pid", "clinic_id"], identifiers=identifiers, join="anchor"),
        dict(names=["clinics"], columns=["location"], join="inner"),
    ])
    if not allowed:
        with pytest.raises(ToolExecutionError, match="row_definition"):
            expand(plan, clinic_study)
        return
    saved = expand(plan, clinic_study).plan
    assert not saved.reductions
    assert saved.operations[0].key_pairs[0].left_column == "clinic_id"
    assert any(f.column == "pid" and f.table == table for f in saved.required_fields)


def test_verified_anchor_id_does_not_authorize_multiplying_rows(clinic_study):
    from epi_agent.db_rag.simple_plan import SimplePlan, expand

    plan = SimplePlan(study_id="cohort", goal="Visit height per member", tables=[
        dict(names=["roster"], columns=["pid"], identifiers=["pid"], join="anchor"),
        dict(names=["visits"], columns=["height"], join="left", keys={"pid": "pid"}),
    ])
    with pytest.raises(ToolExecutionError, match="row_definition"):
        expand(plan, clinic_study)
