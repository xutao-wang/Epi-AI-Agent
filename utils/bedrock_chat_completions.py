"""Retry accounting for OpenAI-compatible Bedrock Runtime requests."""
from langchain_openai import ChatOpenAI
from openai import DefaultAsyncHttpxClient, DefaultHttpxClient
from pydantic import model_validator

SDK_RETRY_COUNT_HEADER = "x-epi-sdk-retry-count"


def _record_sdk_retry_count(response):
    # Copy only the SDK attempt counter, never request credentials or payload.
    # Overwrite any server-supplied value with evidence from this exact request.
    raw = response.request.headers.get("x-stainless-retry-count")
    count = (str(int(raw)) if isinstance(raw, str) and 0 < len(raw) <= 6
             and raw.isascii() and raw.isdigit() else "unknown")
    response.headers[SDK_RETRY_COUNT_HEADER] = count


async def _arecord_sdk_retry_count(response):
    _record_sdk_retry_count(response)


class BedrockChatCompletions(ChatOpenAI):
    """Keep SDK retry evidence for Bedrock Chat Completions cost tracking."""

    @model_validator(mode="before")
    @classmethod
    def _retain_sdk_retry_evidence(cls, values):
        if not isinstance(values, dict):
            return values
        values = dict(values)
        values["include_response_headers"] = True
        for name, factory, hook in (
            ("http_client", DefaultHttpxClient, _record_sdk_retry_count),
            ("http_async_client", DefaultAsyncHttpxClient, _arecord_sdk_retry_count),
        ):
            client = values.get(name)
            if client is None:
                client = factory()
                values[name] = client
            hooks = client.event_hooks.setdefault("response", [])
            if hook not in hooks:
                hooks.append(hook)
        return values
