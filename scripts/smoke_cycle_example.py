#!/usr/bin/env python3.12
"""Read and validate the mapping from the actual NHANES prompt."""
import json
import signal
import sys
from pathlib import Path

signal.alarm(300)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from epi_agent.agent import build_general_system_prompt
from epi_agent.db_rag.tools import SaveDatasetPlanArguments

prompt = build_general_system_prompt(include_db_rag=True, include_nhanes=True)
line, = [s for s in prompt.splitlines() if s.startswith('{"cycle_mappings":')]
plan = SaveDatasetPlanArguments.model_validate({"plan": {
    "study_id": "nhanes-multi-cycle", "goal": "Check release mappings",
    "concepts": [], **json.loads(line)
}}).plan
assert [(m.cycle, m.tables["demographics"].table) for m in plan.cycle_mappings] == [
    ("2015-2016", "DEMO_I"), ("2017-2018", "DEMO_J")
]
print("Both release mappings passed the production save-plan argument schema.")
