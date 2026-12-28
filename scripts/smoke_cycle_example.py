#!/usr/bin/env python3.12
"""Read and validate the mapping from the actual NHANES prompt."""
import json
import signal
import sys
from pathlib import Path

signal.alarm(300)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from epi_agent.agent import build_general_system_prompt
from epi_agent.db_rag.simple_plan import SimpleSaveArguments

prompt = build_general_system_prompt(include_db_rag=True, include_nhanes=True)
line, = [s for s in prompt.splitlines() if s.startswith('{"plan": {"study_id": "nhanes-multi-cycle"')]
plan = SimpleSaveArguments.model_validate_json(line).plan
assert list(zip(plan.cycles, plan.tables[0].names)) == [("2015-2016", "DEMO_I"), ("2017-2018", "DEMO_J")]
print("Both release mappings passed the production save-plan argument schema.")
