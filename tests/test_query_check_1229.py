"""질문과 어긋난 조회·칸이 바뀐 답 표를 한 번 되묻는다 (ADR-044 · 2026-12-29).

특정 표나 질문에 맞춘 검사가 아님을 보이려고 통신과 무관한 가게 표로 시험한다. 마지막에 실제로 틀린 두 질문을 둔다.
"""
from __future__ import annotations

import json
import time
from collections import deque
from copy import deepcopy

import pytest

from datalens.application import query_args, query_check
from datalens.application.agent import BoundedAgent, _aggregation_meaning, _compact_schema_result, _ratios
from datalens.infrastructure.session_store import InMemorySessionStore
from datalens.ports.llm import AssistantTurn, ToolCall
from datalens.ports.queryforge import QueryForgeFailure, QueryForgeResult, QueryForgeToolDefinition

KINDS = {"1": ["방문 주문", "walk-in"], "2": ["확장 방문 주문"], "3": ["TAU"]}
LABELS = {"orders": {"KIND": KINDS}}
SUMS = [{"function": "sum", "column": "ATTEMPT", "alias": "A"}, {"function": "sum", "column": "SUCCESS", "alias": "S"}]
RATE = {"function": "ratio_pct", "numerator": "SUCCESS", "denominator": "ATTEMPT", "alias": "RATE"}


def spec(aggregations=None, order=None, **extra):
    out = {"source": {"table": "orders"}, "aggregations": deepcopy(aggregations or SUMS), **extra}
    if order:
        out.update({"group_by": ["SHOP"], "order_by": [{"column": order[0], "direction": order[1]}], "limit": 3})
    return out


def kind(value):
    return {"filters": {"all": [{"column": "KIND", "operator": "eq", "value": value}]}}


# ── 값 이름 ───────────────────────────────────────────────────────────────────

def test_the_longest_name_wins_and_spaces_do_not_matter():
    assert query_check.named_values("확장방문 주문 성공률", KINDS) == {"2": "확장 방문 주문"}
    assert query_check.named_values("방문주문과 TAU 비교", KINDS) == {"1": "방문 주문", "3": "TAU"}
    assert query_check.named_values("status 를 보여줘", KINDS) == {}


@pytest.mark.parametrize("arguments", [
    spec(**kind("1")), spec(group_by=["KIND"]),
    spec([{**SUMS[0], "where": {"column": "KIND", "operator": "eq", "value": "1"}}]),
])
def test_a_query_that_picked_the_named_value_passes(arguments):
    assert query_check.label_problem("방문 주문 성공률", arguments, LABELS) is None


@pytest.mark.parametrize("arguments", [spec(), spec(**kind("2"))])
def test_a_missing_or_wrong_value_is_told_with_the_right_condition(arguments):
    text = query_check.label_problem("방문 주문 성공률", arguments, LABELS)
    assert '{"column": "KIND", "operator": "eq", "value": "1"}' in text


@pytest.mark.parametrize("question", ["전체 성공률", "유형별 방문 주문 비교"])
def test_no_name_or_all_kinds_is_not_checked(question):
    assert query_check.label_problem(question, spec(), LABELS) is None


# ── 순위 ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("question, expected", [
    ("성공률이 가장 낮은 곳 3곳", ("asc", True, "good")), ("成功率が最も低い基地局", ("asc", True, "good")),
    ("lowest success rate", ("asc", True, "good")), ("실패율 상위 5개", ("desc", True, "bad")),
    ("시도가 가장 많은 3곳과 그 성공률", ("desc", False, None)), ("점유율이 가장 높은 곳", ("desc", True, None)),
    ("시도가 가장 많은 곳 중 성공률이 가장 낮은 곳", None), ("어제 성공률", None),
])
def test_what_the_question_ranks(question, expected):
    assert query_check.asked_rank(question) == expected


@pytest.mark.parametrize("question, aggregations, order, bad", [
    ("성공률이 가장 낮은 3곳", SUMS, ("A", "desc"), "order"),
    ("성공률이 가장 낮은 3곳", SUMS, ("RATIO", "desc"), "order_name"),
    ("성공률이 가장 낮은 3곳", [RATE], ("RATE", "desc"), "order"),
    ("성공률이 가장 낮은 3곳", [RATE], ("RATE", "asc"), None),
    ("실패율이 가장 높은 3곳", [RATE], ("RATE", "asc"), None),
    ("성공률이 가장 낮은 3곳", [{"function": "ratio_pct", "numerator": "ATTEMPT", "numerator_minus": "SUCCESS",
                          "denominator": "ATTEMPT", "alias": "F"}], ("F", "desc"), None),
    ("시도가 가장 많은 3곳과 그 성공률", SUMS, ("A", "desc"), None),
    ("시도가 가장 적은 3곳", SUMS, ("A", "desc"), "order"),
    ("성공률이 가장 낮은 3곳", SUMS, ("SHOP", "asc"), None),
])
def test_order_against_the_question(question, aggregations, order, bad):
    found = query_check.rank_problem(question, spec(aggregations, order), True)
    assert (found[0] if found else None) == bad


def test_an_uncut_result_or_an_old_queryforge_is_left_alone():
    uncut = spec(SUMS, ("A", "desc"))
    uncut.pop("limit")
    assert query_check.rank_problem("성공률이 가장 낮은 곳", uncut, True) is None
    assert query_check.rank_problem("성공률이 가장 낮은 3곳", spec(SUMS, ("A", "desc")), False) is None


def test_desc_flag_and_filled_order_follow_the_question():
    fixed, _ = query_args.normalize({"order_by": [{"alias": "R", "desc": True}, {"column": "B", "desc": False}]})
    assert fixed["order_by"] == [{"column": "R", "direction": "desc"}, {"column": "B", "direction": "asc"}]
    fixed, _ = query_args.normalize({"aggregations": [RATE], "group_by": ["SHOP"], "limit": 3}, rank="asc")
    assert fixed["order_by"] == [{"column": "RATE", "direction": "asc"}]


def test_ratio_meaning_and_compacted_labels():
    assert _aggregation_meaning({"aggregations": [RATE]}) == ["RATE = SUM(SUCCESS) / SUM(ATTEMPT) x 100, already a percentage"]
    body = {"ok": True, "action": "describe_table", "table": "orders",
            "columns": [{"name": "KIND", "type": "string", "labels": KINDS}]}
    assert json.loads(_compact_schema_result(json.dumps(body), "ko"))["labels"] == {
        "KIND": {"1": "방문 주문", "2": "확장 방문 주문", "3": "TAU"}}


# ── 답의 표 ───────────────────────────────────────────────────────────────────

RESULT = [{"keys": ["SHOP"], "aliases": ["A_ATTEMPT", "A_SUCCESS"],
           "rows": [{"SHOP": "s1", "A_ATTEMPT": 76127, "A_SUCCESS": 75755}, {"SHOP": "s2", "A_ATTEMPT": 50, "A_SUCCESS": 50}]}]


@pytest.mark.parametrize("table, count", [
    ("| 가게 | 시도 | 성공 | 성공률 |\n|---|---|---|---|\n| s1 | 75,755 | 76,127 | 99.51% |\n| s2 | 50 | 50 | 100% |", 1),
    ("| 가게 | 시도 수 | 성공 수 |\n|---|---|---|\n| **s1** | 76,127건 | 75,755건 |", 0),
    ("| 店 | 成功 | 試行 |\n|---|---|---|\n| s1 | 76,127 | 75,755 |", 1),
    ("표가 없는 답 76,127", 0),
])
def test_values_under_the_wrong_header(table, count):
    assert len(query_check.swapped_rows(table, RESULT)) == count


# ── agent 루프 ────────────────────────────────────────────────────────────────

def tool(name, functions=("sum", "ratio_pct")):
    return QueryForgeToolDefinition(name, name, {"type": "object", "properties": {
        "aggregations": {"type": "array", "items": {"type": "object", "properties": {"function": {"enum": list(functions)}}}}}})


class Provider:
    def __init__(self, *turns):
        self.turns, self.messages = deque(turns), []

    async def complete(self, messages, tools, deadline, output_policy):
        self.messages.append(list(messages))
        return self.turns.popleft()

    async def close(self):
        return None


class Forge:
    def __init__(self, *results):
        self.results, self.calls = deque(results), []

    async def discover_tools(self, timeout_seconds=None):
        return (tool("schema"), tool("query"))

    async def call_tool(self, name, arguments, *, application_session_id, timeout_seconds):
        self.calls.append((name, arguments))
        return self.results.popleft()


def call(name, arguments):
    return AssistantTurn("", (ToolCall("c", name, arguments),), "tool_calls")


def say(text):
    return AssistantTurn(text, (), "stop")


def ok(**payload):
    return QueryForgeResult(True, "Q" * 22, {"ok": True, "warnings": [], **payload})


SCHEMA = ok(action="describe_table", table="orders", columns=[{"name": "KIND", "type": "string", "labels": KINDS}])
ROWS = ok(row_count=1, columns=[], preview=[{"SHOP": "s1", "A_ATTEMPT": 76127, "A_SUCCESS": 75755}])
NAMED = [{"function": "sum", "column": "ATTEMPT", "alias": "A_ATTEMPT"}, {"function": "sum", "column": "SUCCESS", "alias": "A_SUCCESS"}]


async def ask(question, provider, forge):
    agent = BoundedAgent(provider, forge, max_tool_calls=8, recovery_budget=1)
    return await agent.run(InMemorySessionStore(60).create(), question, time.monotonic() + 5)


def codes(result):
    return [w.get("code") for w in result.warnings]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_missing_kind_and_wrong_ranking_are_asked_back_together_before_running():
    other = [{"function": "sum", "column": "PRICE", "alias": "A"}]  # 시도·성공 열을 몰라 스스로 고칠 수 없는 조회
    provider = Provider(call("schema", {}), call("query", {**spec(other, ("A", "desc")), **kind("2")}),
                        call("query", {**spec([RATE], ("RATE", "asc")), **kind("1")}), say("s1 입니다"))
    forge = Forge(SCHEMA, ROWS)
    result = await ask("방문 주문 성공률이 가장 낮은 3곳", provider, forge)
    assert [name for name, _ in forge.calls] == ["schema", "query"]
    told = provider.messages[2][-1].content
    assert "KIND" in told and "ratio_pct" in told
    assert codes(result) == ["DATALENS_QUERY_MISMATCH_RETRY"] and result.recovery_count == 0
    assert set(result.trace["query_check"]) == {"label", "order"}


@pytest.mark.anyio
async def test_the_same_mismatch_again_runs_with_a_note():
    wrong = spec(**kind("2"))
    provider = Provider(call("schema", {}), call("query", wrong), call("query", wrong), say("끝"))
    result = await ask("방문 주문 성공률", provider, Forge(SCHEMA, ROWS))
    assert "check_note" in provider.messages[3][-1].content
    assert codes(result) == ["DATALENS_QUERY_MISMATCH_RETRY", "DATALENS_QUERY_MISMATCH"]


@pytest.mark.anyio
async def test_names_learned_from_a_rejection_are_used_too():
    rejected = QueryForgeResult(False, "Q" * 22, {}, QueryForgeFailure(
        "INVALID_AGGREGATION", "mixed", False, "pick one", (), {"column": "KIND", "values": {"1": "방문 주문", "3": "TAU"}}))
    provider = Provider(call("query", spec()), call("query", spec(**kind("3"))), call("query", spec(**kind("1"))), say("끝"))
    forge = Forge(rejected, ROWS)
    await ask("방문 주문 성공률", provider, forge)
    assert len(forge.calls) == 2 and "「방문 주문」 = KIND 1" in provider.messages[2][-1].content


@pytest.mark.anyio
async def test_a_swapped_table_is_rewritten_once_then_warned():
    bad = "| 가게 | 시도 | 성공 |\n|---|---|---|\n| s1 | 75,755 | 76,127 |"
    good = "| 가게 | 시도 | 성공 |\n|---|---|---|\n| s1 | 76,127 | 75,755 |"
    query = call("query", spec(NAMED, group_by=["SHOP"]))
    result = await ask("가게별 시도와 성공", Provider(query, say(bad), say(good)), Forge(ROWS))
    assert result.answer == good and codes(result) == ["DATALENS_TABLE_MISMATCH_RETRY"]
    result = await ask("가게별 시도와 성공", Provider(query, say(bad), say(bad)), Forge(ROWS))
    assert codes(result) == ["DATALENS_TABLE_MISMATCH_RETRY", "DATALENS_TABLE_MISMATCH"]


TOTAL = [{"keys": [], "aliases": ["A_ATTEMPT", "A_SUCCESS"], "rows": [{"A_ATTEMPT": 76127, "A_SUCCESS": 75755}]}]


@pytest.mark.parametrize("results", [RESULT, TOTAL])
@pytest.mark.parametrize("answer, count", [
    ("시도 75,755건, 성공 76,127건으로 성공률은 99.51%입니다.", 1),
    ("시도 수는 **75,755건** 중 76,127건이 성공했습니다.", 1),
    ("試行数は75,755件、成功数は76,127件です。", 1),
    ("There were attempts: 75,755 and successes: 76,127", 1),
    ("| 시도 | 성공 |\n|---|---|\n| 75,755 | 76,127 |", 1),
    ("시도 76,127건, 성공 75,755건으로 성공률은 99.51%입니다.", 0),
    ("시도 76,127건 중 75,755건이 성공했습니다.", 0),
    ("76,127건 시도에 75,755건 성공, 성공률 99.5%", 0),
    ("試行76,127件のうち成功は75,755件です。成功率99.51%", 0),
    ("성공 75,755건(성공률 99.51%), 실패 372건", 0),
    ("시도가 많았고 성공률은 99.51%입니다.", 0),
])
def test_values_given_under_the_wrong_name_in_a_sentence(answer, count, results):
    assert len(query_check.swapped_rows(answer, results)) == count


def test_a_row_that_mirrors_another_is_not_a_swap():
    mirror = [{"keys": ["SHOP"], "aliases": ["A_ATTEMPT", "A_FAIL"],
               "rows": [{"SHOP": "s1", "A_ATTEMPT": 7, "A_FAIL": 9}, {"SHOP": "s2", "A_ATTEMPT": 9, "A_FAIL": 7}]}]
    assert query_check.swapped_rows("s2 는 시도 9건, 실패 7건입니다.", mirror) == []


@pytest.mark.anyio
async def test_a_swapped_total_in_a_sentence_is_rewritten_once():
    query = call("query", spec(NAMED))
    total = ok(row_count=1, columns=[], preview=TOTAL[0]["rows"])
    good = "시도 76,127건, 성공 75,755건입니다."
    result = await ask("전체 시도와 성공", Provider(query, say("시도 75,755건, 성공 76,127건입니다."), say(good)), Forge(total))
    assert result.answer == good and codes(result) == ["DATALENS_TABLE_MISMATCH_RETRY"]


# ── 시간 묶음 · 기간 · 종류를 말하지 않은 질문 · 실패 답 (ADR-045) ─────────────

HOURLY = {"column": "SOLD_AT", "bucket": "hour", "alias": "HOUR_BUCKET"}


def at(start, end, **extra):
    return {"partition_scope": {"kind": "time_range", "column": "SOLD_AT", "from": start, "to": end}, **extra}


def test_a_bucket_name_repeated_in_select_is_dropped():
    fixed, notes = query_args.normalize(spec(group_by=[dict(HOURLY)], select=[{"column": "HOUR_BUCKET"}, None, {"column": "SHOP"}]))
    assert fixed["select"] == [{"column": "SHOP"}] and fixed["group_by"][0] == HOURLY and notes


@pytest.mark.parametrize("item, unit", [
    ({"field": "SOLD_AT", "format": "yyyy-MM-dd HH"}, "hour"), ({"column": "SOLD_AT", "format": "%Y-%m-%d %H:00"}, "hour"),
    ({"column": "SOLD_AT", "interval": "1h"}, "hour"), ({"column": "SOLD_AT", "unit": "day"}, "day"),
    ({"column": "SOLD_AT", "format": "%Y-%m-%d %H:%i"}, "minute"), ({"column": "SOLD_AT", "bucket": "시간"}, "hour"),
])
def test_other_words_for_a_time_bucket(item, unit):
    for group_by in ([item], item):
        fixed, _ = query_args.normalize(spec(group_by=deepcopy(group_by)))
        assert (fixed["group_by"][0]["column"], fixed["group_by"][0]["bucket"]) == ("SOLD_AT", unit)


@pytest.mark.parametrize("question, expected", [
    ("28일 18시부터 19시까지 시도 합계", (1080, 1140, True)), ("28일 18시대 시도", (1080, 1140, False)),
    ("28日18時から19時まで", (1080, 1140, True)), ("28日の18時台", (1080, 1140, False)), ("09:30~10:15 시도", (570, 615, False)),
    ("17시부터 20시대까지", (1020, 1260, False)), ("오후 6시부터 7시까지", None), ("최근 3시간", None),
    ("매일 18시부터 19시", None), ("18시대와 19시대 비교", None), ("어제 시도", None),
])
def test_the_hours_a_question_names(question, expected):
    assert query_check.asked_hours(question) == expected


@pytest.mark.parametrize("start, end, extra, bad", [
    ("2026-12-28T18:00:00", "2026-12-28T18:59:59", {}, False), ("2026-12-28T18:00:00", "2026-12-28T19:00:00", {}, False),
    ("2026-12-28T18:00:00", "2026-12-29T00:59:59", {}, True), ("2026-12-28", "2026-12-28", {}, True),
    ("2026-12-28", "2026-12-28", {"group_by": [HOURLY]}, False), ("2026-12-28T19:00:00", "2026-12-28T22:00:00", {"group_by": [HOURLY]}, True),
])
def test_the_period_against_the_question(start, end, extra, bad):
    arguments = spec(**at(start, end), **deepcopy(extra))
    text = query_check.period_problem("28일 18시부터 19시까지 시도 합계", arguments)
    assert bool(text) == bad and (not bad or '"to": "2026-12-28T18:59:59"' in text)


def test_the_last_minute_on_the_hour_is_not_counted():
    arguments = spec(**at("2026-12-28T18:00:00", "2026-12-28T19:00:00"))
    assert query_check.trim_end("18시부터 19시까지", arguments) and arguments["partition_scope"]["to"] == "2026-12-28T18:59:59"
    arguments = spec(**at("2026-12-28T18:00:00", "2026-12-28T20:00:00"))
    assert query_check.trim_end("18시부터 19시까지", arguments) is None


SEPARATES = {"orders": {"KIND": ["ATTEMPT", "SUCCESS"]}}


@pytest.mark.parametrize("question, extra, split", [
    ("시도 합계", {}, True), ("시간대별 시도", {"group_by": [HOURLY]}, True), ("TAU 시도 합계", {}, False),
    ("가게별 시도", {"group_by": ["SHOP"]}, False), ("시도 합계", kind("1"), False),
])
def test_a_question_without_a_kind_is_split_by_kind(question, extra, split):
    arguments = spec(**deepcopy(extra))
    assert query_check.split_kinds(question, arguments, LABELS, SEPARATES) == ("KIND" if split else None)
    assert ("KIND" in (arguments.get("group_by") or [])) == split
    assert arguments.get("select") == ([{"column": "KIND"}] if split else None)


def test_a_table_with_its_own_total_row_uses_that_row():
    labels = {"orders": {"KIND": {"0": ["모든 종류 합계"], "3": ["TAU"]}}}
    arguments = spec()
    assert query_check.split_kinds("시도 합계", arguments, labels, SEPARATES) is None
    assert arguments["filters"]["all"] == [{"column": "KIND", "operator": "eq", "value": "0"}] and "group_by" not in arguments


@pytest.mark.anyio
async def test_split_rows_reach_the_model_with_names_and_a_total():
    schema = ok(action="describe_table", table="orders", columns=[
        {"name": "KIND", "type": "string", "labels": KINDS, "separates": ["ATTEMPT"]}])
    rows = [{"KIND": str(n), "A": n * 10} for n in range(1, 12)]
    forge = Forge(schema, ok(row_count=11, columns=[], preview=rows))
    provider = Provider(call("schema", {}), call("query", spec([SUMS[0]], preview_rows=5)), say("시도는 모두 660건입니다"))
    await ask("시도 합계", provider, forge)
    sent, seen = forge.calls[1][1], json.loads(provider.messages[2][-1].content)
    assert sent["group_by"] == ["KIND"] and sent["preview_rows"] == 24 and len(seen["preview"]) == 11
    assert seen["kinds"]["total_of_all_rows"] == {"A": 660} and seen["kinds"]["names"]["3"] == "TAU"


@pytest.mark.anyio
@pytest.mark.parametrize("code, word", [("UNKNOWN_COLUMN", "맞는 조건을 만들지"), ("TABLE_NOT_ALLOWED", "조회할 수 없게"), ("QUERY_TIMEOUT", "시간 안에")])
async def test_a_failed_query_is_told_in_words(code, word):
    failed = [QueryForgeResult(False, "Q" * 22, {}, QueryForgeFailure(code, "unknown column HOUR_X", False, "", (), {})) for _ in range(3)]
    query = call("query", spec(**at("2026-12-28T17:00:00", "2026-12-28T18:59:59")))
    agent = BoundedAgent(Provider(query, query, query), Forge(*failed), max_tool_calls=8, recovery_budget=1, explain_failure=True)
    result = await agent.run(InMemorySessionStore(60).create(), "시간대별 시도", time.monotonic() + 5)
    assert word in result.answer and "2026-12-28 17:00부터" in result.answer
    assert code not in result.answer and "HOUR_X" not in result.answer
    assert result.plan == () and codes(result)[-1] == "DATALENS_QUERY_GAVE_UP"


def test_the_background_of_a_kind_column_survives_compaction():
    body = {"ok": True, "action": "describe_table", "table": "orders", "columns": [
        {"name": "KIND", "type": "string", "comment": "1 은 평소에도 낮다", "separates": ["ATTEMPT"]},
        {"name": "SHOP", "type": "string", "comment": "가게"}]}
    assert json.loads(_compact_schema_result(json.dumps(body), "ko"))["column_notes"] == {"KIND": "1 은 평소에도 낮다"}


@pytest.mark.anyio
async def test_a_period_that_stays_wrong_is_set_to_the_asked_hours():
    wrong = call("query", spec([SUMS[0]], **kind("3"), **at("2026-12-28T18:00:00", "2026-12-29T00:59:59")))
    forge = Forge(ROWS)
    provider = Provider(wrong, wrong, say("끝"))
    result = await ask("28일 18시부터 19시까지 TAU 시도", provider, forge)
    assert forge.calls[0][1]["partition_scope"]["to"] == "2026-12-28T18:59:59" and len(forge.calls) == 1
    assert codes(result) == ["DATALENS_QUERY_MISMATCH_RETRY"] and "질문의 시각대로" in provider.messages[2][-1].content


def test_shapes_seen_with_the_real_model():
    fixed, _ = query_args.normalize(spec(group_by=[{"alias": "HOUR", "column": "SOLD_AT", "function": "date_trunc"}],
                                         select=["date_trunc(SOLD_AT, 'hour') AS HOUR"], filters={}))
    assert fixed["group_by"] == [{"column": "SOLD_AT", "bucket": "hour", "alias": "HOUR"}] and "select" not in fixed and "filters" not in fixed
    fixed, _ = query_args.normalize(spec(filters={"all": [{"all": [{"column": "KIND", "operator": "eq", "value": "1"}]}]}))
    assert fixed["filters"] == kind("1")["filters"]


def test_a_code_written_as_a_number_becomes_text():
    arguments = spec(filters={"all": [{"column": "KIND", "operator": "eq", "value": 3}, {"column": "SHOP_NO", "operator": "eq", "value": 3}]})
    assert query_check.fix_values(arguments, LABELS) and [c["value"] for c in arguments["filters"]["all"]] == ["3", 3]
    arguments = spec(filters={"all": [{"column": "KIND", "operator": "in", "value": [1, "3"]}]})
    query_check.fix_values(arguments, LABELS)
    assert arguments["filters"]["all"][0]["value"] == ["1", "3"]


def test_each_grouped_row_gets_its_ratio():
    rows = [{"KIND": "1", "A": 52394, "S": 23690}, {"KIND": "8", "A": 28849, "S": 28659}, {"KIND": "9", "A": 0, "S": 0}]
    arguments = spec(group_by=["KIND"])
    assert _ratios(arguments, {"row_count": 3, "preview": rows}) == {"S / A": {"1": "45.22%", "8": "99.34%"}}
    # 줄이 잘렸어도 보이는 줄의 비율은 준다(ADR-051)
    assert _ratios(arguments, {"row_count": 9, "preview": rows})["S / A"]["8"] == "99.34%"


@pytest.mark.anyio
async def test_a_kind_that_stays_missing_is_added():
    provider = Provider(call("schema", {}), call("query", spec([SUMS[0]])), say("끝"))
    forge = Forge(SCHEMA, ROWS)
    result = await ask("TAU 시도", provider, forge)
    assert forge.calls[1][1]["filters"] == kind("3")["filters"] and codes(result) == []


def test_a_kind_is_not_guessed_when_two_are_named_or_another_is_picked():
    assert query_check.fix_label("TAU 와 방문 주문 시도", spec(), LABELS) is None
    assert query_check.fix_label("TAU 시도", spec(**kind("1")), LABELS) is None
