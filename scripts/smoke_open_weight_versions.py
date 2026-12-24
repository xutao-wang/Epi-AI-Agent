#!/usr/bin/env python3.12
from open_weight_trace import calls, trace
from epi_agent.open_weight_tools import normalize
from epi_agent.tool_packs.analysis.python.tools import CustomPythonArguments

_, replies = trace("deepseek", 1)
args = calls(replies, "analysis-run_custom_python")[0]["args"]
assert args["dataset_version"] == "1"
parsed = CustomPythonArguments.model_validate(normalize(args, CustomPythonArguments))
assert parsed.dataset_version == 1 and parsed.code == args["code"]
print("DeepSeek Q1 passes the real analysis schema with unchanged code.")
