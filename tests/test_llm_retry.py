"""Offline tests for retrying transient failures of the streaming API call."""
from __future__ import annotations

from types import SimpleNamespace

import anthropic
import httpx
import pytest

from codeshift import llm
from codeshift.llm import LLMClient


def _message(text="```typescript\nexport = 1;\n```"):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)],
        usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        model="claude-haiku-5-5", stop_reason="end_turn")


class _Stream:
    def __init__(self, outcome):
        self.outcome = outcome

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def _client(outcomes):
    """An LLMClient whose stream() returns `outcomes` in order."""
    c = object.__new__(LLMClient)
    c.provider, c.model, c.temperature, c.max_tokens = "anthropic", "claude-haiku-5-5", None, 1000
    calls = []

    def stream(**kwargs):
        calls.append(kwargs)
        return _Stream(outcomes[len(calls) - 1])

    c._client = SimpleNamespace(messages=SimpleNamespace(stream=stream))
    return c, calls


def _status_error(status: int, body: dict):
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return anthropic.APIStatusError("err", response=httpx.Response(status, request=req), body=body)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    slept = []
    monkeypatch.setattr(llm.time, "sleep", slept.append)
    return slept


def test_mid_stream_drops_are_retried_and_counted(no_sleep):
    c, calls = _client([httpx.ReadTimeout("timed out"), httpx.ReadError("reset"), _message()])
    resp = c.complete("migrate")
    assert len(calls) == 3
    assert resp.retry_errors == ["ReadTimeout", "ReadError"]
    assert resp.usage.retries == 2 and resp.usage.calls == 1
    assert resp.usage.input_tokens == 10          # only the attempt that finished
    assert len(no_sleep) == 2 and 2 <= no_sleep[0] < 3 and 4 <= no_sleep[1] < 5


def test_overloaded_error_event_in_stream_is_retried():
    overloaded = _status_error(200, {"type": "error", "error": {"type": "overloaded_error"}})
    c, calls = _client([overloaded, _message()])
    assert c.complete("migrate").retry_errors == ["APIStatusError"]
    assert len(calls) == 2


def test_client_errors_are_not_retried():
    c, calls = _client([_status_error(400, {"error": {"type": "invalid_request_error"}})])
    with pytest.raises(anthropic.APIStatusError):
        c.complete("migrate")
    assert len(calls) == 1


def test_gives_up_after_the_last_attempt():
    c, calls = _client([httpx.ReadError("reset")] * llm.RETRY_ATTEMPTS)
    with pytest.raises(httpx.ReadError):
        c.complete("migrate")
    assert len(calls) == llm.RETRY_ATTEMPTS


def test_usage_add_sums_retries():
    total = llm.Usage()
    total.add(llm.Usage(calls=1, retries=2))
    total.add(llm.Usage(calls=1, retries=1))
    assert (total.calls, total.retries) == (2, 3)
