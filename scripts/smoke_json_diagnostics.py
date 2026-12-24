#!/usr/bin/env python3.12
"""Exercise production tool validation with a malformed nested plan."""
import signal
import sys
from pathlib import Path

signal.alarm(300)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.protocol import ToolExecutionError
from epi_agent.studies import StudyRegistry

registry = build_db_rag_tool_registry(studies=StudyRegistry())
try:
    registry.invoke("dbrag-save_dataset_plan", {"plan": '{"study_id": "private",\n}'}, context=None)
except ToolExecutionError as error:
    issue = error.details["issues"][0]
    assert error.recoverable and error.code == "INVALID_ARGUMENTS"
    assert issue["loc"] == ["plan"] and "private" not in str(error.details)
    assert issue["json_syntax"]["line"] == 2 and issue["json_syntax"]["column"] == 1
    print("Registry rejected the plan and reported coordinates without exposing data.")
else:
    raise AssertionError("Invalid plan accepted")
