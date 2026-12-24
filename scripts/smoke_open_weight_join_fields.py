#!/usr/bin/env python3.12
from open_weight_trace import calls, trace
from epi_agent.open_weight_tools import normalize
from epi_agent.nhanes_mcp.joins import validate_join_operations

config, replies = trace("kimi", 1)
call = calls(replies, "dbrag-save_dataset_plan")[0]
schema = config.registry.spec(call["name"]).args_model
assert "join_type:" in call["args"]["plan"]["operations"][0]
plan = schema.model_validate(normalize(call["args"], schema)).plan
validate_join_operations(plan, "blackswan-2017-2018", {"DEMO_J", "DIQ_J"})
assert plan.operations[0].join_type == "left"
print("Kimi Q1 repaired keys pass the production participant join validator.")
