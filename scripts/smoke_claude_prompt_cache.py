#!/usr/bin/env python3.12
"""Verify Claude Converse settings and price a pair of real Epi-Agent sessions.

Pass the Opus and Sonnet benchmark attempt directories in that order.
This check uses saved Bedrock usage without generating additional requests.
"""
import argparse
import json
from pathlib import Path
import signal
import sqlite3
import sys
from decimal import Decimal

import ormsgpack
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from utils import bedrock
from utils.conversation_cost import conversation_price_for, estimate_model_cost


def decode(tag, value):
    if tag == 5:
        return ormsgpack.unpackb(value, ext_hook=decode)[2]


def verify(directory, base):
    meta = json.loads((directory / "resolved-profile.json").read_text())
    assert meta["target"] == "us." + base
    env = dotenv_values(ROOT / ".env")
    settings = bedrock.resolve_bedrock_settings(env)
    profile = bedrock._profile(base, base, meta["target"], "US", settings, bedrock._capabilities(base))
    model = bedrock.build_bedrock_chat(
        profile, env["BEDROCK_API_KEY"], temperature=None, top_p=None, request_attempts=1,
    )
    fields = model.additional_model_request_fields
    assert fields["cache_control"] == {"type": "ephemeral"}
    assert fields["thinking"]["type"] == "adaptive" and "output_config" not in fields
    price = conversation_price_for(profile)
    recorded = json.loads((directory / "thread-export.json").read_text())
    assert recorded["agent_usage"]["served_model_id"] == meta["target"]
    db = (directory / "runtime/checkpoints.db").resolve().as_uri()
    cost = Decimal(0)
    reads = writes = inputs = 0
    with sqlite3.connect(db + "?mode=ro", uri=True) as connection:
        for (value,) in connection.execute("SELECT value FROM writes WHERE channel='messages' ORDER BY rowid"):
            for item in ormsgpack.unpackb(value, ext_hook=decode):
                if not isinstance(item, dict) or item.get("type") != "ai":
                    continue
                usage = item["usage_metadata"]
                details = usage["input_token_details"]
                reads += details["cache_read"]
                writes += details["cache_creation"]
                inputs += usage["input_tokens"]
                cost += estimate_model_cost(price, usage)
    assert reads > 0 and writes > 0 and reads + writes <= inputs
    assert inputs == recorded["agent_usage"]["input_tokens"]
    costs = recorded["conversation_cost"]
    assert not costs["is_partial"] and costs["pending_calls"] == 0
    assert 0 < cost <= Decimal(str(costs["model_cost_usd"]))
    print(base, "cache reads", reads, "writes", writes, "agent USD", cost)


if __name__ == "__main__":
    signal.alarm(295)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("opus", type=Path)
    parser.add_argument("sonnet", type=Path)
    args = parser.parse_args()
    verify(args.opus, bedrock.OPUS_55)
    verify(args.sonnet, "anthropic.claude-sonnet-5-5")
