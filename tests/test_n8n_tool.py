"""Unit tests for n8n_tool.py — covering pipe metadata and request shape."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from n8n_tool import Pipe


def test_pipes_metadata() -> None:
    p = Pipe()
    pipes = p.pipes()
    assert isinstance(pipes, list) and len(pipes) == 1
    assert pipes[0]["id"] == "n8n_tool"
    assert "name" in pipes[0]


def test_default_valves() -> None:
    p = Pipe()
    assert p.valves.N8N_WEBHOOK_URL == ""
    assert p.valves.N8N_BEARER_TOKEN == ""
    assert p.valves.TIMEOUT_SECONDS == 60
    assert p.valves.RESPONSE_KEY == "answer"


@pytest.mark.asyncio
async def test_pipe_returns_config_message_when_unconfigured() -> None:
    p = Pipe()
    out = await p.pipe({"messages": [{"role": "user", "content": "hi"}]}, {"id": "u1"})
    assert "not configured" in out.lower()


@pytest.mark.asyncio
async def test_pipe_sends_question_and_returns_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    p = Pipe()
    p.valves.N8N_WEBHOOK_URL = "http://fake-n8n/webhook/abc"
    p.valves.N8N_BEARER_TOKEN = "secret"

    captured: dict = {}

    class _Resp:
        status = 200

        async def json(self) -> dict:
            return {"answer": "121"}

        async def text(self) -> str:
            return ""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        def post(self, url, json, headers, timeout):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return _Resp()

    monkeypatch.setattr("n8n_tool.aiohttp.ClientSession", lambda: _Session())
    p._langfuse.ingest = AsyncMock(return_value=None)  # type: ignore[method-assign]

    result = await p.pipe(
        {
            "messages": [{"role": "user", "content": "calc 11*11"}],
            "model": "n8n_tool.n8n_tool",
            "session_id": "session-xyz",
        },
        {"id": "u-1"},
    )

    assert result == "121"
    assert captured["url"] == "http://fake-n8n/webhook/abc"
    assert captured["headers"]["Authorization"] == "Bearer secret"
    assert captured["json"]["question"] == "calc 11*11"
    assert captured["json"]["chatId"] == "session-xyz"
    assert captured["json"]["userId"] == "u-1"


@pytest.mark.asyncio
async def test_pipe_handles_non_200(monkeypatch: pytest.MonkeyPatch) -> None:
    p = Pipe()
    p.valves.N8N_WEBHOOK_URL = "http://fake-n8n/webhook/abc"

    class _Resp:
        status = 500

        async def json(self) -> dict:
            return {}

        async def text(self) -> str:
            return "boom"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        def post(self, *_a, **_kw):
            return _Resp()

    monkeypatch.setattr("n8n_tool.aiohttp.ClientSession", lambda: _Session())
    with patch.object(p._langfuse, "ingest", new=AsyncMock(return_value=None)):
        result = await p.pipe({"messages": [{"role": "user", "content": "hi"}]}, {"id": "u"})
    assert "HTTP 500" in result
    assert "boom" in result
