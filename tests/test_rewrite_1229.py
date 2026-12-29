"""고쳐 쓰는 동안의 시간과 생각하기 · 거절되던 조회 모양 · 다른 나라 글자 (ADR-049 · 2026-12-29).

특정 표나 질문에 맞춘 것이 아님을 보이려고 가게 표로 시험한다."""
from __future__ import annotations

import asyncio
import json
import time
from collections import deque

import pytest

from datalens.application import query_answer, query_args, query_check
from datalens.application.agent import BoundedAgent, _query_args_summary
from datalens.infrastructure.session_store import InMemorySessionStore
from datalens.ports.llm import AssistantTurn, LLMUnavailable, ToolCall
from test_query_check_1229 import LABELS, RATE, ROWS, SUMS, Forge, anyio_backend, spec  # noqa: F401

TYPES = {"orders": {"T": "datetime", "SHOP": "varchar(30)", "KIND": "varchar(16)", "ATTEMPT": "bigint", "SUCCESS": "bigint"}}
SEPARATES = {"orders": {"KIND": ["ATTEMPT", "SUCCESS"]}}


# ── 조회 모양 ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("group", [
    [{"alias": "SHOP"}, {"alias": "KIND"}],
    [{"column": "SHOP", "type": "GROUPING"}, {"column": "KIND", "type": "GROUPING"}],
    [{"column": "SHOP", "bucket": "hour", "alias": "H"}, {"column": "KIND", "bucket": "minute", "alias": "M"}],
])
def test_a_plain_column_written_as_an_object_becomes_its_name(group):
    fixed, notes = query_args.normalize(spec(group_by=group, select=[{"column": "SHOP"}]), {"orders": ["T"]}, TYPES)
    assert fixed["group_by"] == ["SHOP", "KIND"] and fixed["select"] == [{"column": "SHOP"}, {"column": "KIND"}] and notes


@pytest.mark.parametrize("item", [
    {"column": "T", "bucket": "hour", "alias": "H"}, {"column": "T", "type": "hour"},  # 시간 묶음이다
    {"column": "UNSEEN", "bucket": "hour", "alias": "H"},  # 형식을 모르면 두고 거절에 맡긴다
    {"alias": "아무개"}, {"column": "SHOP", "type": ["x"]},
])
def test_anything_with_another_meaning_is_left_alone(item):
    before = json.dumps(item, ensure_ascii=False)
    query_args._fix_plain_groups(arguments := {"group_by": [item]}, TYPES["orders"], [])
    assert json.dumps(arguments["group_by"][0], ensure_ascii=False) == before


@pytest.mark.parametrize("value", [["a", "b"], {"from": "a", "to": "b"}, {"start": "a", "end": "b"}, {"value_from": "a", "value_to": "b"}])
def test_both_ends_of_a_range_are_read(value):
    condition = {"column": "T", "operator": "between", "value": value}
    assert query_args._range_condition(condition) == {"column": "T", "operator": "between", "value_from": "a", "value_to": "b"}
    assert query_args._range_condition({**condition, "value": {"from": "a"}})["value"] == {"from": "a"}


def test_a_range_is_read_when_the_filters_are_a_plain_list():
    fixed, _ = query_args.normalize(spec(filters=[{"column": "T", "operator": "between", "value": {"from": "a", "to": "b"}}]))
    assert fixed["filters"] == {"all": [{"column": "T", "operator": "between", "value_from": "a", "value_to": "b"}]}


@pytest.mark.parametrize("aggregations", [SUMS, [SUMS[0], RATE]])
def test_totals_that_would_be_refused_for_mixing_kinds_are_split(aggregations):
    arguments = spec(aggregations, group_by=["SHOP"], select=[{"column": "SHOP"}])
    assert "KIND" in query_check.split_groups("가게별 성공률", arguments, LABELS, SEPARATES)
    assert arguments["group_by"] == ["SHOP", "KIND"] and {"column": "KIND"} in arguments["select"]


@pytest.mark.parametrize("question, arguments", [
    ("가게별 시도", spec([SUMS[0]], group_by=["SHOP"])),                    # 하나만 더하면 거절되지 않는다
    ("성공률이 가장 낮은 가게 3곳", spec([RATE], group_by=["SHOP"])),        # 순위의 뜻이 달라진다
    ("가게별 성공률", spec([RATE], group_by=["SHOP"], limit=3)),
    ("가게별 방문 주문 성공률", spec([RATE], group_by=["SHOP"])),            # 말한 종류가 있다
    ("가게별 성공률", spec([RATE], group_by=["SHOP"], filters={"all": [{"column": "KIND", "operator": "eq", "value": "1"}]})),
    ("성공률", spec([RATE])),                                                # split_kinds 의 몫이다
])
def test_other_queries_are_not_split(question, arguments):
    before = json.dumps(arguments, ensure_ascii=False)
    assert query_check.split_groups(question, arguments, LABELS, SEPARATES) is None and json.dumps(arguments, ensure_ascii=False) == before


def test_the_log_keeps_what_a_rate_is_made_of():
    assert '"numerator":"SUCCESS","denominator":"ATTEMPT"' in _query_args_summary(spec([RATE]))


# ── 고쳐 쓰기 ─────────────────────────────────────────────────────────────────

ASK = AssistantTurn("", (ToolCall(call_id="c", name="query", arguments=spec([SUMS[0]])),), "tool_calls")
BAD, GOOD = AssistantTurn("시도는 9,999,991건입니다.", (), "stop"), AssistantTurn("확인했습니다.", (), "stop")


class Slow:
    """(걸리는 시간, 낼 것) 을 차례로 낸다."""

    def __init__(self, *turns):
        self.turns, self.policies = deque(turns), []

    async def complete(self, messages, tools, deadline, policy):
        self.policies.append(policy)
        seconds, turn = self.turns.popleft()
        await asyncio.sleep(seconds)
        if isinstance(turn, Exception):
            raise turn
        return turn


async def ask(provider, seconds, think=True, reserve=0.0):
    agent = BoundedAgent(provider, Forge(ROWS), max_tool_calls=4, recovery_budget=1, reply_reserve_seconds=reserve)
    return await agent.run(InMemorySessionStore(60).create(), "시도 건수", time.monotonic() + seconds, think=think)


def codes(result):
    return [w["code"] for w in result.warnings if isinstance(w, dict)]


@pytest.mark.anyio
async def test_a_rewrite_does_not_think_again():
    provider = Slow((0, ASK), (0, BAD), (0, GOOD))
    result = await ask(provider, 5)
    assert result.answer == "확인했습니다." and [p.think for p in provider.policies] == [True, True, False]


@pytest.mark.anyio
async def test_without_time_the_first_answer_is_shown_with_what_was_not_confirmed():
    provider = Slow((0, ASK), (0.3, BAD))
    result = await ask(provider, 0.5)
    assert len(provider.policies) == 2 and "DATALENS_REWRITE_SKIPPED" in codes(result)
    first, rest = result.answer.split("\n\n", 1)
    assert "9,999,991" in first and "확인하지 못한" in first and rest == BAD.content


@pytest.mark.anyio
@pytest.mark.parametrize("last", [(5, GOOD), (0, LLMUnavailable("down"))])
async def test_a_rewrite_that_does_not_finish_falls_back_to_the_first_answer(last):
    started = time.monotonic()
    result = await ask(Slow((0, ASK), (0, BAD), last), 1, think=None)
    assert time.monotonic() - started < 2 and "DATALENS_FIRST_ANSWER_KEPT" in codes(result)
    assert "확인하지 못한" in result.answer and result.answer.endswith(BAD.content) and result.trace["stop_reason"] == "first_answer"


@pytest.mark.anyio
async def test_the_answer_arrives_before_the_caller_hangs_up():
    started = time.monotonic()
    await ask(Slow((0, ASK), (0, BAD), (5, GOOD)), 1.0, reserve=0.5)
    assert time.monotonic() - started < 0.9


# ── 다른 나라 글자 ────────────────────────────────────────────────────────────

def test_a_word_in_another_script_is_found_unless_it_was_given():
    assert query_answer.foreign_words("4 (خدمة 착신) · привет", ["없음"]) == ["خدمة", "привет"]
    assert query_answer.foreign_words("привет", ["привет 는 무슨 뜻"]) == []
    assert query_answer.foreign_words("MME 1 · 平均 サービス 서비스 · 3μs Δ", []) == []


@pytest.mark.anyio
async def test_it_is_written_once_more():
    result = await ask(Slow((0, ASK), (0, AssistantTurn("خدمة 착신입니다.", (), "stop")), (0, GOOD)), 5, think=None)
    assert result.answer == "확인했습니다." and "DATALENS_FOREIGN_WORD_RETRY" in codes(result)
