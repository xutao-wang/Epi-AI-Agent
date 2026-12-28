"""Exercise the unified planner and its actual review interruption."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph


FULL = "dbrag-save_dataset_plan"


def review(registry, ctx, plan, columns):
    ref, = registry.invoke(FULL, {"plan": plan}, context=ctx, from_model=True).artifacts
    result = registry.invoke("dbrag-validate_dataset_plan", {
        "plan_id": ref.id, "plan_version": ref.version,
    }, context=ctx)
    print(FULL, plan["study_id"], result.message, flush=True)

    def request(state):
        registry.invoke("dbrag-request_dataset_plan_review",
                        {"plan_id": ref.id, "version": ref.version}, context=ctx)
        return state

    graph = StateGraph(dict)
    graph.add_node("review", request)
    graph.add_edge(START, "review")
    graph.add_edge("review", END)
    app = graph.compile(checkpointer=InMemorySaver())
    paused = app.invoke({}, {"configurable": {"thread_id": ctx.thread_id}})
    visible = json.dumps(paused["__interrupt__"][0].value["view"])
    assert all(c in visible for c in columns)
    draft = ctx.artifact_store.require(ref)
    assert draft.status == "draft"
    return draft.content
