#!/usr/bin/env python3.12
"""Exercise real scoped requests, dispatch, SQL, MCP and the LangGraph review boundary offline."""
import argparse
import json
from pathlib import Path
from shutil import copytree
import signal
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from api.runtime import _initial_graph_state
from db_rag.session_studies import bind_session_studies
from epi_agent.agent import build_general_agent_config
from epi_agent.artifacts import StateArtifactStore
from epi_agent.optional_provider import bind_studies
from epi_agent.runtime import _execute_tools, _model_tool_schemas, _prepare_model_request
from study_package.registry import discover_studies
from utils.attachment_artifacts import LocalAttachmentStore
from utils.attachment_readers import AttachmentReaderService
from utils.model_runtime_profiles import model_runtime_profile

SAVE = "dbrag-save_dataset_plan"
REPORT = "report-india-synthetic"
POOLED = "nhanes-multi-cycle"


class Check:
    def __init__(self, config, thread, question):
        self.config = config
        self.options = {"configurable": {"thread_id": thread}}
        self.state = _initial_graph_state(thread, HumanMessage(content=question))

    def request(self):
        current = self.config.for_state(self.state)
        _, _, _, messages, _ = _prepare_model_request(self.state, agent_config=current)
        schemas = _model_tool_schemas(current, self.state)
        tools = {entry["function"]["name"]: entry["function"] for entry in schemas}
        # Keep historical messages separate from newly injected model instructions.
        system = messages[0].content
        context = current.context_prompt_factory(self.state)
        packed = json.dumps(schemas, sort_keys=True, separators=(",", ":"))
        print("Studies", current.studies.ids, "tools", len(tools), "new context characters",
              len(system) + len(context) + len(packed), flush=True)
        return system + context + packed, tools

    def call(self, name, args, *, review=False):
        # Supply the actual input contract of the tools node. No model or model
        # replacement is used by this backend check.
        history = self.state["messages"]
        call = dict(id=f"step-{len(history)}", name=name, args=args)
        self.state["messages"] = [*history, AIMessage(content="", tool_calls=[call])]
        if review:
            def request_review(state):
                return _execute_tools(state, self.options, agent_config=self.config)
            workflow = StateGraph(dict)
            workflow.add_node("review", request_review)
            workflow.add_edge(START, "review")
            workflow.add_edge("review", END)
            graph = workflow.compile(checkpointer=InMemorySaver())
            result = graph.invoke(self.state, self.options)
            assert result.get("__interrupt__"), str(result.get("terminal_error"))
            return result["__interrupt__"][0].value["view"]
        patch = _execute_tools(self.state, self.options, agent_config=self.config)
        replies = patch.pop("messages")
        assert not patch.get("terminal_error") and all(m.status == "success" for m in replies), replies
        self.state.update(patch)
        self.state["messages"].extend(replies)
        return replies[0].artifact

    def check_plan(self, plan, keys):
        ref, = self.call(SAVE, {"plan": plan})
        self.call("dbrag-validate_dataset_plan", dict(plan_id=ref.id, plan_version=ref.version))
        draft = StateArtifactStore.from_state(self.state).require(ref)
        assert draft.status == "draft"
        pair, = draft.content["operations"][0]["key_pairs"]
        assert (pair["left_column"], pair["right_column"]) == keys
        view = self.call("dbrag-request_dataset_plan_review",
                         dict(plan_id=ref.id, version=ref.version), review=True)
        assert view["selected_fields"]
        print("Verified", plan["study_id"], keys, "and the live plan review interrupt.", flush=True)


def verify(args, root):
    local = discover_studies(copytree(args.studies.resolve(), root / "studies"))
    cycles = ["2003-2004", "2005-2006"]
    cache = copytree(args.cache.resolve(), root / "cache")
    mixed = bind_studies(local, {"EPI_NHANES_MCP_ONLY": "1", "NHANES_MCP_CACHE": str(cache),
                                  "EPI_NHANES_MCP_CYCLES": "all"})
    config = build_general_agent_config(
        service=AttachmentReaderService(LocalAttachmentStore(root), runtime_root=root),
        studies=bind_session_studies(mixed).studies, runtime_root=root, model_profile=model_runtime_profile("gpt-5.4"),
    )
    sql = Check(config, "sql", "Link household contacts in RePORT India to their index case.")
    routing, tools = sql.request()
    assert REPORT in routing and POOLED in routing and SAVE not in tools
    assert "plan.cycles" not in routing and "SEQN" not in routing
    assert "dbrag-search_catalog" in tools and "nhanes-search" in tools and "nhanes-extract" not in tools
    sql.call("dbrag-search_catalog", dict(study_id=REPORT, queries=["INDEXPID", "SUBJID"]))
    prompt, tools = sql.request()
    assert "NHANES" not in prompt.upper() and "SEQN" not in prompt
    assert "dbrag-validate_and_extract" in tools and "Put renames in aliases" in prompt
    sql.call("study-design-search", dict(study_id=REPORT, query="Household contacts"))
    sql.check_plan(dict(study_id=REPORT, goal="Contact and index identifiers",
        row_definition="One row per household contact", tables=[
            dict(names=["Enrollment Cohort B"], columns=["SUBJID","INDEXPID"], identifiers=["SUBJID"], join="anchor"),
            dict(names=["Enrollment Cohort A"], columns=["SUBJID"], keys={"INDEXPID":"SUBJID"}, join="inner"),
        ]), ("INDEXPID","SUBJID"))

    single = Check(config, "single", "Compare waist circumference by age in NHANES 2003–04.")
    study_id = "nhanes-" + cycles[0]
    single.call("nhanes-codebooks", dict(study_id=study_id, tables=["DEMO_C", "BMX_C"],
                                         columns=["SEQN", "RIDAGEYR", "BMXWAIST"]))
    prompt, tools = single.request()
    assert REPORT not in prompt and "plan.cycles" in prompt and cycles[0] in prompt
    assert "nhanes-extract" in tools and "dbrag-validate_and_extract" not in tools
    single.check_plan(dict(study_id=study_id, cycles=cycles[:1], goal="Waist circumference by age", tables=[
        dict(names=["DEMO_C"], columns=["RIDAGEYR"], join="anchor"),
        dict(names=["BMX_C"], columns=["BMXWAIST"], join="left"),
    ]), ("SEQN","SEQN"))

    survey = Check(config, "survey", "In NHANES pool 2003–04 and 2005–06 and compare waist circumference by age.")
    for index, cycle in enumerate(cycles):
        survey.call("nhanes-codebooks", dict(study_id=POOLED, cycle=cycle,
                    tables=[["DEMO_C","DEMO_D"][index], ["BMX_C","BMX_D"][index]],
                    columns=["SEQN", "RIDAGEYR", "BMXWAIST"]))
    prompt, tools = survey.request()
    assert REPORT not in prompt and "SQL-backed studies only:" not in prompt and "SEQN" in prompt
    assert "nhanes-extract" in tools and "dbrag-validate_and_extract" not in tools
    assert "SQL" not in json.dumps(tools[SAVE])
    schemas = config.for_state(survey.state).registry.model_schemas(inline_local_references=True)
    planner, = [s["function"] for s in schemas if s["function"]["name"] == SAVE]
    fields = planner["parameters"]["properties"]["plan"]["properties"]
    assert "cycles" in fields and "cycle_mappings" not in fields
    assert {"names", "columns", "compatibility", "column_map"} <= fields["tables"]["items"]["properties"].keys()
    survey.check_plan(dict(study_id=POOLED, cycles=cycles, goal="Waist circumference by age", tables=[
        dict(names=["DEMO_C","DEMO_D"], columns=["RIDAGEYR"], join="anchor", compatibility="Age in years"),
        dict(names=["BMX_C","BMX_D"], columns=["BMXWAIST"], join="left", compatibility="Waist in cm"),
    ]), ("SEQN","SEQN"))
    assert config.for_state(sql.state).studies.ids == (REPORT,)
    assert config.for_state(single.state).studies.ids == (study_id,)
    print("PASS. Independent study scopes survived interleaved SQL and MCP requests.")


if __name__ == "__main__":
    signal.alarm(280)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studies", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    with TemporaryDirectory() as temp:
        verify(parser.parse_args(), Path(temp).resolve())
