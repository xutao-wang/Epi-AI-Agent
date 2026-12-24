#!/usr/bin/env python3.12
"""Replay the two rejected role submissions from Figure 5's same-arm runs."""
import json
import signal
from typing import get_args

from langchain_core.messages import AIMessage

from open_weight_trace import calls, trace
from epi_agent.artifacts import FieldRole
from epi_agent.runtime import _execute_tools


def main():
    signal.alarm(280)
    config, replies = trace("minimax", 8)
    plans = calls(replies, "dbrag-save_dataset_plan")
    assert len(plans) == 2
    state = {}
    for attempt, call in enumerate(plans):
        state["messages"] = [AIMessage(content="", tool_calls=[call])]
        state = _execute_tools(
            state, {"configurable": {"thread_id": "offline"}}, agent_config=config
        )
        message, = state["messages"]
        assert message.tool_call_id == call["id"] and message.status == "error"
        error = json.loads(message.content)["error"]
        assert error["code"] == ("INVALID_ARGUMENTS", "TOOL_ARGUMENT_REPAIR_EXHAUSTED")[attempt]
        assert error["details"]["repair_attempts_remaining"] == 1 - attempt
        issues = error["details"]["issues"]
        assert len(issues) == 3
        for issue in issues:
            assert issue["loc"][-2] == "roles"
            assert issue["expected"]["enum"] == list(get_args(FieldRole))
        assert "covariate" not in message.content and "outcome_support" not in message.content
        print(error["code"], len(issues), "role errors with declared choices")
    assert state["terminal_error"]["code"] == "TOOL_ARGUMENT_REPAIR_EXHAUSTED"


if __name__ == "__main__":
    main()
