"""One bounded Bedrock schema rerank request and its accounting."""
import json
import logging
import math
from concurrent.futures import Future
from decimal import Decimal
from threading import Thread
from time import monotonic

import boto3
from botocore.config import Config

MODEL_ID = "cohere.rerank-v3-5:0"
PRICE_USD = Decimal("0.002")
_REGION = "us-east-1"
_LOG = logging.getLogger("uvicorn.error.db_rag.bedrock_rerank")


def validate_inputs(query, documents):
    def bounded(text, maximum):
        return isinstance(text, str) and text.strip() and len(text.encode("utf-8")) <= maximum

    if not bounded(query, 224) or not isinstance(documents, (list, tuple)):
        raise ValueError("Invalid rerank inputs")
    if not 2 <= len(documents) <= 30 or not all(bounded(doc, 256) for doc in documents):
        raise ValueError("Invalid rerank candidates")


def validate_scores(values, count):
    if not isinstance(values, list) or len(values) != count or any(
        type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= 1
        for value in values
    ):
        raise ValueError("Invalid rerank scores")
    return list(map(float, values))


def invoke_rerank(query, documents, *, deadline):
    validate_inputs(query, documents)
    remaining = deadline - monotonic()
    if not math.isfinite(remaining) or remaining <= 0:
        raise TimeoutError()
    client = boto3.client(
        "bedrock-agent-runtime", region_name=_REGION,
        endpoint_url="https://bedrock-agent-runtime.us-east-1.amazonaws.com",
        config=Config(signature_version="v4", retries={"total_max_attempts": 1},
                      connect_timeout=remaining / 2, read_timeout=remaining / 2),
    )
    def check_deadline(**kwargs):
        if monotonic() >= deadline:
            raise TimeoutError()

    try:
        client.meta.events.register("before-send.bedrock-agent-runtime.Rerank", check_deadline)
        check_deadline()
        result = client.rerank(
            queries=[{"type": "TEXT", "textQuery": {"text": query}}],
            sources=[{"type": "INLINE", "inlineDocumentSource": {
                "type": "TEXT", "textDocument": {"text": doc}}} for doc in documents],
            rerankingConfiguration={"type": "BEDROCK_RERANKING_MODEL",
                "bedrockRerankingConfiguration": {"numberOfResults": len(documents),
                    "modelConfiguration": {"modelArn":
                        f"arn:aws:bedrock:{_REGION}::foundation-model/{MODEL_ID}"}}},
        )
    finally:
        client.close()
    ordered = [None] * len(documents)
    seen = set()
    for row in result["results"]:
        index = row["index"]
        if type(index) is not int or not 0 <= index < len(ordered) or index in seen:
            raise ValueError("Invalid rerank index")
        seen.add(index)
        ordered[index] = row["relevanceScore"]
    if len(result["results"]) != len(ordered):
        raise ValueError("Incomplete rerank results")
    return validate_scores(ordered, len(documents))


def log_rerank_event(count, duration_ms, reason):
    event = {"event": "bedrock_rerank", "model_id": MODEL_ID, "candidate_count": count,
             "duration_ms": duration_ms, "outcome": "fallback" if reason else "success",
             "fallback_reason": reason}
    _LOG.info(json.dumps(event), extra=event)


class BedrockReranker:
    def __init__(self, *, tracker, ledger, dispatch=invoke_rerank):
        self.tracker = tracker
        self.ledger = ledger
        self.dispatch = dispatch

    def score(self, query, documents, *, deadline):
        started = monotonic()
        reason = "invalid_input"
        count = len(documents) if isinstance(documents, (list, tuple)) else 0
        try:
            validate_inputs(query, documents)
            reason = "deadline"
            if not math.isfinite(deadline) or monotonic() >= deadline:
                return None
            # SQLite lock waits and SDK credential loading can both exceed the
            # remaining allowance. Let accounting finish even after fallback.
            result = Future()

            def run():
                try:
                    result.set_result(self._metered_score(query, documents, deadline))
                except Exception as error:
                    result.set_exception(error)

            Thread(target=run, daemon=True).start()
            scores, reason = result.result(timeout=max(0, deadline - monotonic()))
            if monotonic() >= deadline:
                reason = "deadline"
                return None
            return scores
        except TimeoutError:
            reason = "deadline"
            return None
        except ValueError:
            return None
        except Exception:
            reason = "accounting_unavailable"
            return None
        finally:
            log_rerank_event(count, round((monotonic() - started) * 1000), reason)

    def _metered_score(self, query, documents, deadline):
        if monotonic() >= deadline:
            return None, "deadline"
        # Native installations can leave conversation cost recording off.
        if self.tracker is None and self.ledger is None:
            try:
                scores = self.dispatch(query, documents, deadline=deadline)
                return validate_scores(scores, len(documents)), None
            except Exception as error:
                return None, "deadline" if isinstance(error, TimeoutError) else "provider_failure"
        reservation = None
        if self.ledger is not None:
            try:
                reservation = self.ledger.reserve(self.tracker.owner_user_id, MODEL_ID, PRICE_USD)
            except Exception:
                return None, "budget_unavailable"

        identifier = None
        if monotonic() < deadline:
            try:
                identifier = self.tracker.start("search", MODEL_ID)
            except Exception:
                pass
        if identifier is None or monotonic() >= deadline:
            try:
                if identifier is not None:
                    self.tracker.cancel_pending_search(identifier)
            finally:
                if self.ledger is not None:
                    self.ledger.settle(reservation, Decimal(0))
            return None, "deadline" if monotonic() >= deadline else "tracking_unavailable"

        try:
            scores = validate_scores(
                self.dispatch(query, documents, deadline=deadline), len(documents))
        except Exception as error:
            self.tracker.finish(identifier, None)
            return None, "deadline" if isinstance(error, TimeoutError) else "provider_failure"

        try:
            self.tracker.finish(identifier, PRICE_USD)
        except Exception:
            _LOG.warning("bedrock_rerank conversation settlement unavailable")
        if self.ledger is not None:
            try:
                self.ledger.settle(reservation, PRICE_USD)
            except Exception:
                _LOG.warning("bedrock_rerank budget settlement unavailable")
        return scores, None
