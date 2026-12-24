"""Read recorded Bedrock replies for offline checks of the production runtime."""
import argparse
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys

from dotenv import dotenv_values
import ormsgpack
from langchain_core.messages import AIMessage

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from epi_agent.db_rag.tools import build_db_rag_tool_registry
from epi_agent.protocol import ToolContext
from epi_agent.runtime import EpiAgentRuntimeConfig
from epi_agent.studies import StudyRegistry
from utils import bedrock


def trace(model, number):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, help="Baseline benchmark runs directory")
    case = parser.parse_args().runs / model / f"E2E_NHN_{number:03}"
    saved = json.loads((case / "resolved-profile.json").read_text())
    base = saved["default"].removeprefix("bedrock:")
    settings = bedrock.resolve_bedrock_settings(dotenv_values(ROOT / ".env"))
    profile = bedrock._profile(base, base, saved["target"], "US", settings, bedrock._capabilities(base))
    profile = replace(profile, **{k: v for k, v in saved["limits"].items() if hasattr(profile, k)})
    studies = StudyRegistry()
    config = EpiAgentRuntimeConfig(
        agent_name="epi_agent", system_prompt="Use tools.", model_profile=profile,
        registry=build_db_rag_tool_registry(studies=studies), studies=studies,
        context_factory=lambda state, cfg, store: ToolContext(
            studies=studies, artifact_store=store, thread_id="offline", policy=None),
    )

    def decode(tag, payload):
        if tag == 5:
            return ormsgpack.unpackb(payload, ext_hook=decode)[2]

    replies = []
    db = (case / "runtime/checkpoints.db").resolve().as_uri()
    with sqlite3.connect(db + "?mode=ro&immutable=1", uri=True) as conn:
        for (payload,) in conn.execute("SELECT value FROM writes WHERE channel='messages' ORDER BY rowid"):
            for value in ormsgpack.unpackb(payload, ext_hook=decode):
                if isinstance(value, dict) and value.get("type") == "ai":
                    replies.append(AIMessage.model_validate(value))
    return config, replies


def calls(replies, name):
    return [c for msg in replies for c in msg.tool_calls if c["name"] == name]
