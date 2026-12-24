#!/usr/bin/env python3.12
"""Exercise bounded duplicate rejection at the DB-RAG executor and prompt boundary."""
import json
from pathlib import Path
import signal
import sys

from langchain_core.messages import AIMessage, HumanMessage

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.runtime import _initial_graph_state
from epi_agent.artifacts import StateArtifactStore
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.protocol import ToolContext
from epi_agent.runtime import (
    EpiAgentRuntimeConfig,
    _execute_tools,
    _prepare_model_request,
    _tool_failure_recovery_required,
)
from epi_agent.studies import StudyRegistry
from utils.model_runtime_profiles import model_runtime_profile


def main():
    signal.alarm(280)
    studies = StudyRegistry()
    thread = "duplicate-recovery"
    config = EpiAgentRuntimeConfig(
        agent_name="epi_agent", system_prompt="Use the saved records.",
        model_profile=model_runtime_profile("gpt-5.4"),
        registry=build_db_rag_tool_registry(studies=studies), studies=studies,
        context_factory=lambda state, cfg, store: ToolContext(
            studies=studies, artifact_store=store, thread_id=thread, policy=None,
        ),
    )
    state = _initial_graph_state(thread, HumanMessage(content="Check the plan and query."))
    store = StateArtifactStore.from_state(state)
    ref = store.save_artifact(kind="validated_sql", content={"sql": "SELECT 42"})
    state["artifacts"] = store.snapshot()

    def call(name, **args):
        history = state["messages"]
        request = {"name": name, "args": args, "id": f"call-{len(history)}"}
        history.append(AIMessage(content="", tool_calls=[request]))
        result = _execute_tools(state, {"configurable": {"thread_id": thread}}, agent_config=config)
        history.extend(result.pop("messages"))
        state.update(result)
        assert not state.get("terminal_error")
        assert history[-1].tool_call_id == request["id"]
        return history[-1]

    def check_mode(*, final):
        assert _tool_failure_recovery_required(state["failure_signatures"]) is final
        messages = _prepare_model_request(state, agent_config=config)[3]
        assert sum("TOOL_FAILURE_RECOVERY" in m.content for m in messages) == int(final)

    def validate():
        message = call("dbrag-validate_dataset_plan", plan_id="unavailable", plan_version=1)
        return json.loads(message.content)["error"]["code"]

    assert validate() == "ARTIFACT_NOT_FOUND"
    assert validate() == "REPEATED_TOOL_CALL_REJECTED"
    check_mode(final=False)
    query = call("dbrag-open_artifact", artifact_id=ref.id, version=ref.version)
    assert query.status == "success" and "SELECT 42" in query.content
    check_mode(final=False)
    print("First duplicate blocked. The alternate lookup returned the saved query.")
    assert validate() == "REPEATED_TOOL_CALL_REJECTED"
    check_mode(final=True)
    print("The lookup preserved the first rejection. The second triggered text-only recovery.")

    state = _initial_graph_state(thread, HumanMessage(content="Check the plan again."))
    assert validate() == "ARTIFACT_NOT_FOUND"
    check_mode(final=False)
    print("The next request started with a fresh allowance.")


if __name__ == "__main__":
    main()
