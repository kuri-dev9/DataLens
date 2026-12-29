"""되풀이된 거절 · 뺄셈 식 · 여러 조건 · 두 시각 · 절단과 실패의 구분 (ADR-047 · 2026-12-29). 가게 표로 시험한다."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime

import pytest

from datalens.application import query_answer, query_args, query_check
from datalens.ports.queryforge import QueryForgeFailure, QueryForgeResult
from test_query_answer_1229 import FAILED, SEPARATES, SUPPORTED, scope
from test_query_check_1229 import RATE, ROWS, SCHEMA, SUMS, Forge, Provider, anyio_backend, ask, call, codes, ok, say, spec  # noqa: F401

DROPS = {"function": "sum", "column": "DROP_CNT", "minus": "DROP_NORMAL", "alias": "D"}
KEYS = {"orders": ["AT"]}


# ── 묶는 열 없이 고른 열 ──────────────────────────────────────────────────────

@pytest.mark.parametrize("question, grouped", [
    ("가게별 시도 합계", True), ("가게마다 시도", True), ("店舗ごとの試行", True), ("店舗別の試行", True), ("시도가 가장 많은 가게", True),
    ("어제 시도 합계", False), ("특별한 날의 시도", False), ("特別な日の試行", False), ("식별된 가게의 시도", False),
])
def test_a_selected_column_is_grouped_or_dropped(question, grouped):
    arguments = spec(select=[{"column": "SHOP"}])
    notes = query_args.fix_selected(question, arguments, KEYS, query_check.asked_rank(question) is not None)
    assert "SHOP" in notes[0]
    assert (arguments.get("group_by") == ["SHOP"]) == grouped and ("select" in arguments) == grouped


def test_a_time_column_or_a_grouped_query_is_left_alone():
    for arguments in (spec(select=[{"column": "AT"}]), spec(select=[{"column": "X"}], group_by=["SHOP"]), spec()):
        before = deepcopy(arguments)
        assert query_args.fix_selected("가게별 시간별 시도", arguments, KEYS, False) == [] and arguments == before


# ── 뺄셈 식 ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", ["DROP_CNT - DROP_NORMAL", "t.DROP_CNT - t.DROP_NORMAL", "SUM(DROP_CNT) - SUM(DROP_NORMAL)", "sum(DROP_CNT-DROP_NORMAL)"])
def test_a_subtraction_in_a_column_becomes_minus(text):
    arguments = spec([{"function": "sum", "column": text, "alias": "D"}])
    fixed, notes = query_args.normalize(arguments)
    assert fixed["aggregations"] == [DROPS] and notes


def test_a_subtraction_elsewhere():
    fixed, _ = query_args.normalize({"source": {"table": "orders"}, "select": ["SHOP", "SUM(A) - SUM(B) AS D"], "group_by": ["SHOP"],
                                     "order_by": [{"column": "SUM(A) - SUM(B)", "direction": "desc"}]})
    assert fixed["aggregations"] == [{"function": "sum", "column": "A", "minus": "B", "alias": "D"}] and fixed["order_by"][0]["column"] == "D"
    fixed, _ = query_args.normalize(spec([{"function": "ratio_pct", "numerator": "A - B", "denominator": "A", "alias": "R"}]))
    assert fixed["aggregations"][0]["numerator"] == "A" and fixed["aggregations"][0]["numerator_minus"] == "B"
    for item in ({"function": "max", "column": "A - B", "alias": "M"}, {"function": "sum", "column": "A - B - C", "alias": "M"}):
        assert query_args.normalize(spec([item]))[0]["aggregations"] == [item]


# ── 조건 여럿 · 비율 조건 ─────────────────────────────────────────────────────

def test_two_conditions_and_a_rate_condition():
    arguments = spec(SUMS, ("A", "desc"))
    assert query_answer.fix_minimum("시도 100건 이상이면서 성공률 95% 미만인 가게", arguments, SEPARATES, SUPPORTED)
    assert arguments["having"] == [{"alias": "A", "operator": "gte", "value": 100}, {"alias": "SUCCESS_RATE", "operator": "lt", "value": 95}]
    assert query_answer.fix_minimum("시도 100건 이상이면서 성공률 95% 미만인 가게", arguments, SEPARATES, SUPPORTED) is None


@pytest.mark.parametrize("question, condition", [
    ("成功率が 99.5% 以下の店", ("SUCCESS_RATE", "lte", 99.5)), ("실패율이 5%를 넘는 가게", ("FAILURE_RATE", "gt", 5)),
    ("성공률이 95%보다 낮은 가게", ("SUCCESS_RATE", "lt", 95)), ("성공률이 5% 이상 떨어진 가게", None), ("절단율이 5% 이상인 가게", None),
    ("95% 이상인 가게", None),
])
def test_what_a_percentage_means(question, condition):
    arguments = spec(SUMS, group_by=["SHOP"])
    query_answer.fix_minimum(question, arguments, SEPARATES, SUPPORTED)
    assert [tuple(h.values()) for h in arguments.get("having", ())] == ([condition] if condition else [])


def test_a_fraction_is_written_as_a_percentage():
    arguments = {**spec([RATE], ("RATE", "asc")), "having": [{"alias": "RATE", "operator": "lt", "value": 0.95}]}
    assert query_answer.fix_minimum("성공률 95% 미만", arguments, SEPARATES, SUPPORTED)
    assert arguments["having"] == [{"alias": "RATE", "operator": "lt", "value": 95}]


# ── 두 시각 ───────────────────────────────────────────────────────────────────

def at(start, end):
    return datetime(2026, 5, 8, start), datetime(2026, 5, 8, end - 1, 59, 59)


@pytest.mark.parametrize("question, windows, unread", [
    ("18시대와 20시대 비교", [at(18, 19)], ["20:00~21:00"]), ("18시대와 20시대 비교", [at(18, 19), at(20, 21)], []),
    ("18時台と20時台", [at(17, 22)], []), ("18시대 시도", [at(3, 4)], []), ("오후 6시대와 8시대", [at(3, 4)], []),
])
def test_a_span_nobody_queried(question, windows, unread):
    assert query_check.unread_spans(question, windows) == unread


@pytest.mark.anyio
async def test_the_other_hour_is_asked_for_once():
    row = ok(row_count=1, columns=[], preview=[{"A": 10, "S": 9}])
    first, second = scope("2026-05-08T18:00:00", "2026-05-08T18:59:59"), scope("2026-05-08T20:00:00", "2026-05-08T20:59:59")
    provider = Provider(call("query", spec(**first)), say("18시대만"), call("query", spec(**second)), say("둘 다"))
    result = await ask("18시대와 20시대 시도 비교", provider, Forge(row, row))
    assert result.answer.startswith("둘 다") and codes(result).count("DATALENS_UNREAD_PERIOD_RETRY") == 1
    assert "20:00~21:00" in provider.messages[2][-1].content


# ── 절단과 실패 ───────────────────────────────────────────────────────────────

def test_drops_less_normal_releases_are_a_right_ranking():
    arguments = spec([*SUMS, DROPS], ("D", "desc"))
    before = deepcopy(arguments)
    for question in ("절단이 가장 많은 3곳", "切断が最も多い店"):
        assert query_answer.fix_rank(question, arguments, SEPARATES, SUPPORTED) is None and arguments == before
        assert query_check.rank_problem(question, arguments, True) is None
    assert query_check.rank_problem("절단이 가장 많은 3곳", spec([DROPS], ("D", "asc")), True)[0] == "order"


def test_a_drop_and_a_failure_are_not_the_same_ranking():
    assert "절단" in query_check.rank_problem("절단이 가장 많은 3곳", spec([FAILED], ("F", "desc")), True)[1]
    arguments = spec([DROPS], ("D", "desc"))
    assert query_answer.fix_rank("실패 건수가 가장 많은 3곳", arguments, SEPARATES, SUPPORTED)
    assert arguments["order_by"][0]["column"] == "FAILED_COUNT"


# ── 되풀이된 거절 ─────────────────────────────────────────────────────────────

@pytest.mark.anyio
async def test_the_second_same_rejection_brings_an_example():
    wrong = spec([{"function": "max", "column": "ATTEMPT / 2", "alias": "M"}, SUMS[0]], select=[{"column": "SHOP"}], group_by=["KIND"],
                 **scope("2026-05-08T18:00:00", "2026-05-08T18:59:59"))
    no = QueryForgeResult(False, "Q" * 22, {}, QueryForgeFailure("UNKNOWN_COLUMN", "unknown column", True, None, (), {}))
    provider = Provider(call("query", wrong), call("query", wrong), say("끝"))
    from datalens.application.agent import BoundedAgent
    from datalens.infrastructure.session_store import InMemorySessionStore
    import time
    agent = BoundedAgent(provider, Forge(no, no), max_tool_calls=8, recovery_budget=5)
    await agent.run(InMemorySessionStore(60).create(), "시도", time.monotonic() + 5)
    assert "본보기" not in provider.messages[1][-1].content and "repeated" not in provider.messages[1][-1].content
    told = provider.messages[2][-1].content
    assert "2번 거절" in told and '\\"group_by\\": [\\"KIND\\", \\"SHOP\\"]' in told and "ATTEMPT / 2" not in told


def test_no_example_without_a_table_or_when_nothing_changes():
    assert query_args.sample({"aggregations": SUMS}) is None
    plain = {"source": {"table": "orders"}, "partition_scope": {"kind": "not_partitioned"}, "aggregations": SUMS}
    assert query_args.sample(plain) is None
