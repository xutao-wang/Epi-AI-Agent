#!/usr/bin/env python3.12
"""Exercise DB-RAG validation, artifact retrieval and model-facing repair history offline."""
import json
from pathlib import Path
import signal
import sys

from langchain_core.messages import AIMessage, HumanMessage

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from epi_agent.artifacts import StateArtifactStore
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.protocol import ToolContext
from epi_agent.runtime import EpiAgentRuntimeConfig, _execute_tools, _prepare_model_request
from epi_agent.studies import StudyRegistry
from utils.model_runtime_profiles import model_runtime_profile


def main():
    signal.alarm(280)
    studies = StudyRegistry()
    config = EpiAgentRuntimeConfig(
        agent_name="epi_agent", system_prompt="Inspect the saved artifact.",
        model_profile=model_runtime_profile("gpt-5.4"),
        registry=build_db_rag_tool_registry(studies=studies), studies=studies,
        context_factory=lambda state, cfg, store: ToolContext(
            studies=studies, artifact_store=store, thread_id="offline", policy=None,
        ),
    )
    store = StateArtifactStore()
    ref = store.save_artifact(kind="validated_sql", content={"sql": "SELECT 42"})
    state = {"messages": [HumanMessage(content="Inspect the saved query.")],
             "artifacts": store.snapshot()}

    def call(name, **args):
        history = state["messages"]
        request = {"name": name, "args": args, "id": f"tool-{len(history)}"}
        history.append(AIMessage(content="", tool_calls=[request]))
        patch = _execute_tools(state, {"configurable": {"thread_id": "offline"}}, agent_config=config)
        history.extend(patch.pop("messages"))
        state.update(patch)
        assert history[-1].tool_call_id == request["id"]
        return history[-1]

    def prompt():
        return [m.content for m in _prepare_model_request(state, agent_config=config)[3]]

    opened = "dbrag-open_artifact"
    bad = call(opened, artifact_id=ref.id, version=0)
    original_error = bad.content
    assert json.loads(prompt()[-1])["error"]["details"]["repair_attempts_remaining"] == 1
    good = call(opened, artifact_id=ref.id, version=ref.version)
    assert good.status == "success" and "SELECT 42" in good.content
    assert not state["tool_argument_repair_attempted"]
    assert all("repair_required" not in text for text in prompt())
    assert bad.content == original_error
    print("Corrected artifact retrieval succeeded and the stored error was preserved.")

    call("dbrag-save_dataset_plan", plan="invalid")
    assert call(opened, artifact_id=ref.id, version=ref.version).status == "success"
    assert state["tool_argument_repair_attempted"]
    assert sum("repair_required" in text for text in prompt()) == 1
    first = json.loads(call("dbrag-save_dataset_plan", plan="invalid").content)["error"]
    assert first["code"] == "REPEATED_TOOL_CALL_REJECTED" and first["recoverable"]
    assert first["details"]["instruction"] in prompt()[-1]
    assert all("Do not call any tool" not in text for text in prompt())
    assert call(opened, artifact_id=ref.id, version=ref.version).status == "success"
    second = json.loads(call("dbrag-save_dataset_plan", plan="invalid").content)["error"]
    assert second["code"] == "REPEATED_TOOL_CALL_REJECTED" and not second["recoverable"]
    assert sum("Do not call any tool" in text for text in prompt()) == 1
    assert all("repair_required" not in text for text in prompt())
    assert StateArtifactStore.from_state(state).require(ref).content == {"sql": "SELECT 42"}
    print("The first duplicate allowed recovery. The second produced one final instruction.")


if __name__ == "__main__":
    main()
