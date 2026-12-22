"""Zu große Requests werden verkleinert statt an alle Backends weitergereicht.

Hintergrund (22.12.2026): drei Groq-Backends mit demselben 8000-Token-Limit
lehnten nacheinander denselben Request (8188–9102 Tokens) ab, danach lief
alles über das langsame lokale Modell.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from piclaw.llm.base import LLMResponse, Message, ToolCall, ToolDefinition
from piclaw.llm.budget import (
    estimate_prompt_tokens,
    fit_request,
    parse_retry_after,
    parse_too_large,
)
from piclaw.llm.classifier import ClassificationResult
from piclaw.llm.multirouter import MultiLLMRouter
from piclaw.llm.registry import BackendConfig

LIMIT = 8000


def _tool(name, desc="x" * 400):
    return ToolDefinition(name, desc, {"type": "object"})


TOOLS = [_tool(f"fuell_{i}") for i in range(80)] + [
    _tool(n) for n in ("agent_list", "ha_turn_on", "parcel_status", "probe")
]


def _msgs(text="Wo ist mein Paket?"):
    return [Message(role="system", content="S" * 2000), Message(role="user", content=text)]


def test_small_request_is_untouched():
    m = _msgs()
    assert fit_request(m, TOOLS[:2], 1000, LIMIT) == (m, TOOLS[:2], 1000)


def test_fit_keeps_relevant_and_used_tools():
    m = _msgs() + [
        Message(role="assistant", content="", tool_calls=[ToolCall("1", "probe", {})]),
        Message(role="tool", content="R" * 50_000, tool_call_id="1"),
    ]
    messages, tools, out = fit_request(m, TOOLS, 4096, LIMIT)
    names = {t.name for t in tools}
    assert {"parcel_status", "probe", "agent_list"} <= names
    assert estimate_prompt_tokens(messages, tools) + out <= LIMIT
    assert out >= 1024
    assert [x.role for x in messages] == ["system", "user", "assistant", "tool"]


def test_old_history_goes_first_without_orphaned_results():
    m = _msgs("alt")
    m += [Message(role="assistant", content="", tool_calls=[ToolCall("1", "probe", {})]),
          Message(role="tool", content="R" * 30_000, tool_call_id="1"),
          Message(role="assistant", content="A"), Message(role="user", content="neu")]
    messages, _, _ = fit_request(m, TOOLS, 4096, LIMIT)
    assert messages[0].role == "system" and messages[-1].content == "neu"
    assert not any(x.role == "tool" for x in messages)


def test_impossible_fit_returns_none():
    assert fit_request([Message(role="user", content="x" * 100_000)], None, 100, LIMIT) is None


def test_parse_groq_message():
    assert parse_too_large("(TPM): Limit 8000, Requested 9102, please") == (8000, 9102)
    assert parse_too_large("too large") is None


class _Groq:
    """Zählt strenger als unsere Schätzung und rechnet max_tokens mit."""

    def __init__(self):
        self.max_tokens = 4096
        self.calls = []

    async def chat(self, messages, tools=None):
        size = int(estimate_prompt_tokens(messages, tools) * 1.2) + self.max_tokens
        self.calls.append(size)
        if size > LIMIT:
            raise RuntimeError(f"OpenAI/NIM API error 413: Limit {LIMIT}, Requested {size}")
        return LLMResponse("ok", [], "stop")


@pytest.mark.parametrize("known_budget", [0, LIMIT])
async def test_router_shrinks_and_stays_on_same_backend(known_budget):
    cfgs = [BackendConfig(name=n, provider="openai", model="m", tags=["general"],
                          max_input_tokens=known_budget) for n in ("a", "b")]
    registry = MagicMock()
    registry.find_by_tags.return_value = cfgs
    registry.list_enabled.return_value = cfgs
    router = MultiLLMRouter(registry, None)
    router._local = MagicMock(chat=AsyncMock())
    groq = _Groq()
    seen = []
    # copy.copy() teilt die Liste, deshalb landen alle Versuche in groq.calls
    router._get_instance = lambda cfg: (seen.append(cfg.name), groq)[1]
    resp = await router._call_with_fallback(
        cfgs[0], _msgs(), TOOLS, ClassificationResult(["general"], 1.0, "test"))
    assert resp.content == "ok"
    assert seen == ["a"]
    assert groq.calls[-1] <= LIMIT
    assert groq.max_tokens == 4096
    router._local.chat.assert_not_awaited()


def _router(cfg, backend):
    registry = MagicMock()
    registry.find_by_tags.return_value = [cfg]
    registry.list_enabled.return_value = [cfg]
    registry.get.return_value = cfg
    router = MultiLLMRouter(registry, None)
    router._local = MagicMock(chat=AsyncMock(return_value=LLMResponse("lokal", [], "stop")))
    router._get_instance = lambda _cfg: backend
    return router


async def _ask(router, cfg):
    return await router._call_with_fallback(
        cfg, _msgs(), TOOLS, ClassificationResult(["general"], 1.0, "test"))


async def test_learned_limit_is_stored_without_monitor():
    cfg = BackendConfig(name="a", provider="openai", model="m", tags=["general"])
    router = _router(cfg, _Groq())
    await _ask(router, cfg)
    router.registry.update.assert_called_with("a", max_input_tokens=LIMIT)


@pytest.mark.parametrize(
    "wait, expected, slept", [("22.5s", "ok", [23.5]), ("7m12s", "lokal", [])])
async def test_short_rate_limit_is_waited_out(monkeypatch, wait, expected, slept):
    cfg = BackendConfig(name="a", provider="openai", model="m", tags=["general"])
    error = RuntimeError(f"OpenAI/NIM API error 429: Please try again in {wait}. Need more?")
    backend = MagicMock(chat=AsyncMock(side_effect=[error, LLMResponse("ok", [], "stop")]))
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr("piclaw.llm.multirouter.asyncio.sleep", fake_sleep)
    resp = await _ask(_router(cfg, backend), cfg)
    assert resp.content == expected
    assert sleeps == slept


def test_parse_retry_after():
    assert parse_retry_after("try again in 1m2.5s.") == 62.5
    assert parse_retry_after("try again in 850ms.") == 0.85
    assert parse_retry_after("try again in 2h3m1s") == 7381
    assert parse_retry_after("try again later") is None


def test_status_code_is_not_read_from_token_counts():
    err = Exception("OpenAI/NIM API error 413: Limit 8000, Requested 9429")
    assert MultiLLMRouter._extract_error_code(None, err) == 413
