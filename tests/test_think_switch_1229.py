"""질문마다 켜고 끄는 think (ADR-048 · 2026-12-29)."""
from __future__ import annotations

import json
import time
from collections import deque

import httpx
import pytest
from pydantic import ValidationError

from datalens.api.app import MessageRequest
from datalens.application.agent import BoundedAgent
from datalens.application.chat import ChatApplicationService
from datalens.infrastructure.ollama import OllamaProvider
from datalens.infrastructure.session_store import InMemorySessionStore
from datalens.ports.llm import AssistantTurn, LLMEmptyResponse, TokenUsage
from test_query_check_1229 import Forge, anyio_backend  # noqa: F401


class Provider:
    """정한 답을 차례로 낸다. 스트림이라 글을 먼저 흘린다."""

    def __init__(self, *turns):
        self.turns, self.policies, self.messages = deque(turns), [], []

    async def complete_stream(self, messages, tools, deadline, policy, on_token, on_progress=None):
        self.policies.append(policy)
        self.messages.append(list(messages))
        turn = self.turns.popleft()
        if isinstance(turn, Exception):
            raise turn
        await on_token(turn.content)
        return turn


def said(text, stop="stop", chars=0):
    return AssistantTurn(text, (), stop, TokenUsage(10, 20, thinking_chars=chars, thinking_ms=chars))


async def run(provider, think):
    events = []

    async def sink(event, data):
        events.append((event, data))

    agent = BoundedAgent(provider, Forge(), max_tool_calls=4, recovery_budget=1, think_num_predict=9000)
    kwargs = {} if think is None else {"think": think}
    result = await agent.run(InMemorySessionStore(60).create(), "안녕", time.monotonic() + 5, sink, **kwargs)
    return result, "".join(d["text"] for e, d in events if e == "token")


@pytest.mark.anyio
@pytest.mark.parametrize("think, sent, limit", [(None, None, None), (False, False, None), (True, True, 9000)])
async def test_only_a_question_that_says_so_changes_the_policy(think, sent, limit):
    provider = Provider(said("답", chars=30))
    result, shown = await run(provider, think)
    policy = provider.policies[0]
    assert (policy.think, policy.max_output_tokens) == (sent, limit) and shown == result.answer == "답"
    assert (policy.options or {}).get("num_ctx") is None  # 바꾸면 모델을 다시 올린다
    if think is None:
        assert result.think is None
    else:
        assert result.think["requested"] is think and result.think["thinking_chars"] == 30 and result.think["retried"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("first, reason", [
    (said("잘린 답", "length", 500), "length"),
    (LLMEmptyResponse("empty", {"thinking_chars": 500, "thinking_ms": 500, "thinking_head": "비밀"}), "empty"),
])
async def test_a_cut_or_empty_answer_is_given_once_more_without_thinking(first, reason):
    provider = Provider(first, said("짧은 답"))
    result, shown = await run(provider, True)
    assert [p.think for p in provider.policies] == [True, False] and provider.policies[1].max_output_tokens is None
    assert result.answer == shown == "짧은 답"  # 잘린 글은 화면에 나가지 않았다
    assert result.think["retried"] and result.think["retry_reason"] == reason and result.think["thinking_chars"] == 500
    assert [w["code"] for w in result.warnings] == ["DATALENS_THINK_OFF_RETRY"]
    assert provider.messages[0] == provider.messages[1] and "비밀" not in json.dumps(result.trace["messages"], default=str, ensure_ascii=False)


@pytest.mark.anyio
async def test_it_does_not_go_round_twice():
    provider = Provider(said("a", "length"), said("b", "length"))
    result, _ = await run(provider, True)
    assert result.answer == "b" and len(provider.policies) == 2


@pytest.mark.anyio
async def test_the_provider_counts_but_does_not_return_the_thinking():
    lines = [{"message": {"thinking": "속으로 한 말"}}, {"message": {"content": "답"}}, {"message": {}, "done": True, "done_reason": "stop"}]
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, text="\n".join(json.dumps(line) for line in lines))

    provider = OllamaProvider("http://m", "g", request_timeout_seconds=5, num_ctx=4096, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    from datalens.ports.llm import OutputPolicy
    turn = await provider.complete([], (), time.monotonic() + 5, OutputPolicy(think=True, max_output_tokens=77))
    assert seen["think"] is True and seen["options"]["num_predict"] == 77 and seen["options"]["num_ctx"] == 4096
    assert turn.content == "답" and turn.usage.thinking_chars == len("속으로 한 말")


def test_the_request_and_the_call_keep_their_old_shape_when_it_is_left_out():
    assert MessageRequest(message="a").think is None and MessageRequest(message="a", think=True).think is True
    with pytest.raises(ValidationError):
        MessageRequest(message="a", think="yes")
    assert ChatApplicationService._mode_kwargs("agent") == {}
    assert ChatApplicationService._mode_kwargs("evidence", False) == {"mode": "evidence", "think": False}
