#!/usr/bin/env python3.12
from open_weight_trace import trace
from langchain_core.messages import AIMessage, HumanMessage
from epi_agent.runtime import _model_answer_patch, _prepare_model_request, _route_model_output

config, replies = trace("kimi", 10)
cut = replies[-1]
assert cut.response_metadata["finish_reason"] == "length" and cut.tool_calls
history = [HumanMessage(content="Prepare the dataset.")]
patch = _model_answer_patch({"messages": history}, agent_config=config, answer=cut,
                            duration_ms=0, iteration_count=2, output_state={}, phase="idle")
assert _route_model_output(patch) == "model"
state = {**patch, "messages": history + patch.get("messages", [])}
_, output, phase, prompt, budget = _prepare_model_request(state, agent_config=config)
assert phase == "automatic" and output["chain_output_tokens"] == budget == 16384
assert not any(isinstance(m, AIMessage) and m.tool_calls for m in prompt)
assert "from scratch" in prompt[-1].content
print("Kimi Q10 continuation omits the unfinished call and preserves the output budget.")
