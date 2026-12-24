#!/usr/bin/env python3
# Copyright 2026 Adam Rhys Heaton (Ap6pack) and contributors
# SPDX-License-Identifier: Apache-2.0
"""Tests for how the LLM providers shape requests for current models."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.providers.anthropic_provider import AnthropicProvider
from api.providers.openai_provider import OpenAIProvider
from config.settings import Settings


def test_default_models_are_current():
    s = Settings(_env_file=None)
    assert s.anthropic_model == "claude-sonnet-5"
    assert s.openai_model == "gpt-5.6-terra"


def _anthropic(model):
    provider = AnthropicProvider(api_key="test", model=model)
    response = SimpleNamespace(
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text="hello")],
        usage=SimpleNamespace(input_tokens=3, output_tokens=4),
        model=model,
    )
    provider.client.messages.create = AsyncMock(return_value=response)
    return provider


async def test_anthropic_sonnet_5_omits_temperature_and_disables_thinking():
    provider = _anthropic("claude-sonnet-5")
    result = await provider.complete("hi", temperature=0.3, max_tokens=500)
    kwargs = provider.client.messages.create.call_args.kwargs
    assert "temperature" not in kwargs
    assert "extra_body" not in kwargs
    assert kwargs["thinking"] == {"type": "disabled"}
    assert kwargs["max_tokens"] == 500
    assert result["content"] == "hello"


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-haiku-5-5"])
async def test_anthropic_newer_models_turn_thinking_off_their_own_way(model):
    provider = _anthropic(model)
    await provider.complete("hi", temperature=0.3, max_tokens=500)
    kwargs = provider.client.messages.create.call_args.kwargs
    assert kwargs["thinking"] == {"type": "between_tools" if "sonnet" in model else "disabled"}
    assert "extra_body" not in kwargs


async def test_anthropic_refusal_is_not_an_answer():
    provider = _anthropic("claude-sonnet-5")
    provider.client.messages.create.return_value.stop_reason = "refusal"
    assert (await provider.complete("hi"))["content"] == ""


async def test_anthropic_caches_the_system_message():
    provider = _anthropic("claude-sonnet-5")
    await provider.complete("hi", system_message="rules")
    system = provider.client.messages.create.call_args.kwargs["system"]
    assert system == [{"type": "text", "text": "rules", "cache_control": {"type": "ephemeral"}}]


@pytest.mark.parametrize("model", ["claude-fable-5-1", "claude-opus-5-6", "claude-sonnet-5-6"])
async def test_anthropic_always_thinking_model_gets_room(model):
    provider = _anthropic(model)
    await provider.complete("hi", max_tokens=100)
    kwargs = provider.client.messages.create.call_args.kwargs
    assert "thinking" not in kwargs
    assert "temperature" not in kwargs
    assert kwargs["max_tokens"] >= 16000


async def test_anthropic_older_model_keeps_temperature():
    provider = _anthropic("claude-haiku-4-5")
    await provider.complete("hi", temperature=0.3)
    kwargs = provider.client.messages.create.call_args.kwargs
    assert kwargs["extra_body"] == {"temperature": 0.3}
    assert "temperature" not in kwargs  # a TypeError on anthropic>=1.0
    assert "thinking" not in kwargs


def _openai(model):
    provider = OpenAIProvider(api_key="test", model=model)
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=2, total_tokens=3),
        model=model,
    )
    provider.client.chat.completions.create = AsyncMock(return_value=response)
    return provider


@pytest.mark.parametrize("model", ["gpt-5.6-terra", "gpt-6-astra"])
async def test_openai_reasoning_model_params(model):
    provider = _openai(model)
    await provider.complete("hi", temperature=0.7, max_tokens=800)
    kwargs = provider.client.chat.completions.create.call_args.kwargs
    assert "temperature" not in kwargs
    assert "max_tokens" not in kwargs
    assert kwargs["max_completion_tokens"] == 4000  # room for reasoning
    assert kwargs["reasoning_effort"] == "low"


async def test_openai_classic_model_params():
    provider = _openai("gpt-4.1")
    await provider.complete("hi", temperature=0.2, max_tokens=50)
    kwargs = provider.client.chat.completions.create.call_args.kwargs
    assert kwargs["temperature"] == 0.2
    assert kwargs["max_tokens"] == 50


# ---------------------------------------------------------------------------
# Real SDK against a local stub server
# ---------------------------------------------------------------------------
#
# The tests above mock the SDK client, so they can't notice when an SDK release
# changes its method signatures (anthropic 1.0 turned `temperature=` into a
# TypeError). These run the installed SDK for real, pointed at a local server.


def _stub_server(reply_for):
    """Start a local HTTP server; reply_for(request_json) -> response dict."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server API
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append({"path": self.path, **json.loads(body)})
            reply = json.dumps(reply_for(seen[-1])).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


@pytest.fixture
def anthropic_stub(monkeypatch):
    server, seen = _stub_server(
        lambda req: {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": req["model"],
            "content": [{"type": "text", "text": "ready"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 5, "output_tokens": 1},
        }
    )
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    yield seen
    server.shutdown()


@pytest.fixture
def openai_stub(monkeypatch):
    server, seen = _stub_server(
        lambda req: {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 0,
            "model": req["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ready"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
        }
    )
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    yield seen
    server.shutdown()


@pytest.mark.parametrize(
    ("model", "expect_temperature", "expect_thinking"),
    [("claude-haiku-4-5", True, False), ("claude-sonnet-5", False, True), ("claude-fable-5-1", False, False)],
)
async def test_anthropic_real_sdk_request(anthropic_stub, model, expect_temperature, expect_thinking):
    provider = AnthropicProvider(api_key="test-key", model=model)
    result = await provider.complete("hi", system_message="sys", temperature=0.3, max_tokens=50)

    assert result["content"] == "ready"
    sent = anthropic_stub[-1]
    assert sent["model"] == model
    assert ("temperature" in sent) is expect_temperature
    if expect_temperature:
        assert sent["temperature"] == 0.3
    assert ("thinking" in sent) is expect_thinking


@pytest.mark.parametrize(
    ("model", "reasoning"),
    [("gpt-5.6-terra", True), ("gpt-6-astra", True), ("gpt-4.1", False)],
)
async def test_openai_real_sdk_request(openai_stub, model, reasoning):
    provider = OpenAIProvider(api_key="test-key", model=model)
    result = await provider.complete("hi", system_message="sys", temperature=0.3, max_tokens=50)

    assert result["content"] == "ready"
    sent = openai_stub[-1]
    assert sent["path"].endswith("/chat/completions")
    assert sent["model"] == model
    assert sent["messages"][0] == {"role": "system", "content": "sys"}
    if reasoning:
        assert sent["max_completion_tokens"] == 4000
        assert sent["reasoning_effort"] == "low"
        assert "temperature" not in sent and "max_tokens" not in sent
    else:
        assert sent["temperature"] == 0.3
        assert sent["max_tokens"] == 50
