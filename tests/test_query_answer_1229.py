"""연도·실패 건수 순위·빈 결과·조회 기간·쓸 수 없는 표 (ADR-046 · 2026-12-29). 통신과 무관한 가게 표로 시험한다."""
from __future__ import annotations

import json
from copy import deepcopy
from datetime import date, datetime

import pytest

from datalens.application import query_answer, query_check
from datalens.application.agent import _aggregation_meaning, _compact_schema_result
from datalens.ports.queryforge import QueryForgeFailure, QueryForgeResult
from test_query_check_1229 import KINDS, LABELS, RATE, SCHEMA, SUMS, Forge, Provider, anyio_backend, ask, call, kind, ok, say, spec  # noqa: F401

TODAY = date(2026, 5, 20)
SEPARATES = {"orders": {"KIND": ["ATTEMPT", "SUCCESS", "COMPLETED"]}}
SUPPORTED = '"ratio_pct" "minus"'
FAILED = {"function": "sum", "column": "ATTEMPT", "minus": "SUCCESS", "alias": "F"}


def scope(start, end):
    return {"partition_scope": {"kind": "time_range", "column": "AT", "from": start, "to": end}}


# ── 연도 ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("question, start, expected", [
    ("5월 8일 10시대 주문", "2024-05-08T10:00:00", "2026-05-08T10:00:00"), ("5月8日の注文", "2025-05-08", "2026-05-08"),
    ("12월 31일 주문", "2026-12-31", "2025-12-31"), ("5/8 주문", "2024-05-08", "2026-05-08"),
    ("5월 8일과 5월 7일 비교", "2024-05-07", "2026-05-07"),
])
def test_a_year_nobody_said_comes_from_today(question, start, expected):
    arguments = scope(start, start)
    assert query_answer.fix_year(question, arguments, TODAY)
    assert arguments["partition_scope"]["from"] == arguments["partition_scope"]["to"] == expected


@pytest.mark.parametrize("question, start", [
    ("2024년 5월 8일 주문", "2024-05-08"), ("작년 5월 8일 주문", "2025-05-08"), ("2024-05-08 주문", "2024-05-08"),
    ("5월 8일 주문", "2026-05-08"), ("어제 주문", "2024-05-08"),
])
def test_a_said_or_right_year_is_left_alone(question, start):
    assert query_answer.fix_year(question, scope(start, start), TODAY) is None


# ── 순위 ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("question, aggregations, order, alias, direction", [
    ("실패 건수가 가장 많은 가게", SUMS, ("A", "desc"), "FAILED_COUNT", "desc"),
    ("失敗件数が最も多かった店", [{**SUMS[0], "alias": "FAIL_ATTEMPT"}], ("FAIL_ATTEMPT", "desc"), "FAILED_COUNT", "desc"),
    ("실패율이 가장 높은 3곳", SUMS, ("A", "desc"), "FAILURE_RATE", "desc"),
    ("성공률이 가장 낮은 3곳", SUMS, None, "SUCCESS_RATE", "asc"),
])
def test_a_computed_value_is_made_and_ranked(question, aggregations, order, alias, direction):
    arguments = spec(aggregations, order, group_by=["SHOP"])
    assert query_answer.fix_rank(question, arguments, SEPARATES, SUPPORTED)
    assert arguments["order_by"] == [{"column": alias, "direction": direction}] and arguments["limit"]
    assert query_check.rank_problem(question, arguments, True) is None


@pytest.mark.parametrize("question, arguments", [
    ("실패 건수가 가장 많은 가게", spec([FAILED], ("F", "desc"))), ("성공률이 가장 낮은 3곳", spec([RATE], ("RATE", "asc"))),
    ("시도가 가장 많은 3곳의 실패율", spec(SUMS, ("A", "desc"))), ("실패 건수", spec(SUMS, group_by=["SHOP"])),
    ("손실이 가장 큰 가게", spec([{"function": "sum", "column": "LOSS", "alias": "L"}], ("L", "desc"))),
])
def test_a_right_or_unknown_ranking_is_left_alone(question, arguments):
    before = deepcopy(arguments)
    assert query_answer.fix_rank(question, arguments, SEPARATES, SUPPORTED) is None and arguments == before


def test_an_old_queryforge_gets_no_difference():
    assert query_answer.fix_rank("실패 건수가 가장 많은 가게", spec(SUMS, ("A", "desc")), SEPARATES, "") is None


def test_a_minimum_goes_on_the_group_total():
    arguments = {**spec([RATE], ("RATE", "desc")), "filters": {"all": [{"column": "ATTEMPT", "operator": "gte", "value": 30}]}}
    assert query_answer.fix_minimum("시도가 30건 이상인 곳 중 성공률이 가장 높은 3곳", arguments, SEPARATES)
    assert arguments["having"] == [{"alias": "ATTEMPT_TOTAL", "operator": "gte", "value": 30}] and arguments["filters"] == {"all": []}
    assert {"function": "sum", "column": "ATTEMPT", "alias": "ATTEMPT_TOTAL"} in arguments["aggregations"]
    assert query_answer.fix_minimum("시도가 30건 이상인 곳", arguments, SEPARATES) is None
    arguments = spec(SUMS, ("A", "desc"))
    assert query_answer.fix_minimum("失敗が5件以上の店", arguments, SEPARATES)
    assert arguments["having"] == [{"alias": "FAILED_COUNT", "operator": "gte", "value": 5}]
    assert query_answer.fix_minimum("30건 이상", spec(SUMS, ("A", "desc")), SEPARATES) is None


# ── 값 이름 · 시간 묶음 · 빈 결과 ─────────────────────────────────────────────

def test_a_name_written_as_a_value_becomes_the_value():
    arguments = spec(filters={"all": [{"column": "KIND", "operator": "in", "values": ["방문주문", "Walk-In", "3"]}]})
    assert query_check.fix_values(arguments, LABELS)
    assert arguments["filters"]["all"][0]["values"] == ["1", "1", "3"]


def test_hourly_rows_of_a_whole_day_are_cut_to_the_asked_hour():
    grouped = {"group_by": [{"column": "AT", "bucket": "hour", "alias": "H"}]}
    arguments = spec(**grouped, **scope("2026-05-08T00:00:00", "2026-05-08T23:59:59"))
    assert query_check.narrow_buckets("5월 8일 13시대 주문", arguments)
    assert arguments["partition_scope"]["from"] == "2026-05-08T13:00:00" and arguments["partition_scope"]["to"] == "2026-05-08T13:59:59"
    assert query_check.narrow_buckets("5월 8일 13시대 주문", arguments) is None
    assert query_check.narrow_buckets("5월 7일과 8일 13시대", spec(**grouped, **scope("2026-05-07T13:00:00", "2026-05-08T13:59:59"))) is None


def test_an_empty_result_lists_its_own_conditions():
    arguments = spec(**kind("9"), having=[{"alias": "A", "operator": "gte", "value": 30}], group_by=["SHOP"])
    text = query_answer.empty_note(arguments, {"row_count": 0, "preview": []}, LABELS)
    assert "KIND eq" in text and "1=방문 주문" in text and "A gte 30" in text
    assert query_answer.empty_note(spec(), {"row_count": 1, "preview": [{"A": None, "S": None}]}, LABELS)
    assert query_answer.empty_note(spec(), {"row_count": 1, "preview": [{"A": 3, "S": 0}]}, LABELS) is None


# ── 답에 남길 것 ──────────────────────────────────────────────────────────────

def test_the_real_windows_replace_the_written_period():
    windows = [(datetime(2026, 5, 8, 16), datetime(2026, 5, 8, 16, 59, 59)), (datetime(2026, 5, 8, 11), datetime(2026, 5, 8, 11, 59, 59))]
    assert query_answer.true_period("같습니다\n\n* **조회 기간**: 11:00 ~ 16:59", windows).endswith("2026-05-08 11:00~11:59, 16:00~16:59")
    assert query_answer.true_period("照会期間：x", windows[:1]) == "照会期間：2026-05-08 16:00~16:59"
    day = [(datetime(2026, 5, 8), datetime(2026, 5, 8, 23, 59, 59))]
    assert query_answer.true_period("조회 기간: x", day) == "조회 기간: 2026-05-08"
    assert query_answer.true_period("기간 말 없음", windows) == "기간 말 없음"


def test_only_rows_the_answer_names_need_their_value():
    ranked = {"alias": "F", "keys": ["SHOP"], "rows": [{"SHOP": "s1", "F": 1234}, {"SHOP": "s2", "F": 74.1935}]}
    assert query_answer.missing_rank_values("s1 은 1,234건, s2 는 74.19%", ranked) == []
    assert query_answer.missing_rank_values("s1 입니다", ranked) == [{"SHOP": "s1", "F": 1234}]
    assert query_answer.missing_rank_values("s1 은 11,234건", ranked) == [{"SHOP": "s1", "F": 1234}]
    assert query_answer.missing_rank_values("모르겠습니다", ranked) == []
    codes = {"alias": "N", "keys": ["KIND"], "rows": [{"KIND": "4", "N": 1174}, {"KIND": "1", "N": 43}]}
    assert query_answer.missing_rank_values("13시대 상위 1곳: 착신 1,174건", codes) == []
    assert query_answer.missing_rank_values("착신입니다", codes) == [{"KIND": "4", "N": 1174}]


@pytest.mark.parametrize("question, names", [
    ("olddb.ORDER_LOG 에서 세어줘", ["olddb.ORDER_LOG"]), ("ORDER_LOG 표의 건수", ["ORDER_LOG"]), ("ORDER_LOG テーブルの件数", ["ORDER_LOG"]),
    ("example.com 접속 수", []), ("CALL_TYPE 별 건수", []), ("성공률 99.5 이상", []),
])
def test_table_names_in_the_question(question, names):
    assert [name for name, _ in query_answer.named_tables(question)] == names


def test_meaning_and_the_compacted_schema_keep_the_new_parts():
    assert _aggregation_meaning({"aggregations": [FAILED]}) == ["F = SUM(ATTEMPT) - SUM(SUCCESS), a difference of totals"]
    body = {"ok": True, "action": "describe_table", "table": "orders", "older_data": {"table": "orders_old"}}
    assert json.loads(_compact_schema_result(json.dumps(body), "ko"))["older_data"] == {"table": "orders_old"}


# ── 한 턴 ─────────────────────────────────────────────────────────────────────

TOP = ok(row_count=1, columns=[], preview=[{"SHOP": "s1", "F": 18}])


@pytest.mark.anyio
async def test_the_ranking_value_is_asked_for_once_then_added():
    query = call("query", spec([FAILED], ("F", "desc")))
    result = await ask("실패 건수가 가장 많은 가게", Provider(query, say("s1 입니다"), say("s1, 실패 18건")), Forge(TOP))
    assert result.answer == "s1, 실패 18건" and "DATALENS_RANK_VALUE_RETRY" in [w["code"] for w in result.warnings]
    result = await ask("실패 건수가 가장 많은 가게", Provider(query, say("s1 입니다"), say("s1 입니다")), Forge(TOP))
    assert result.answer.endswith("순위의 기준 값: SHOP s1, F 18")


@pytest.mark.anyio
@pytest.mark.parametrize("answer, first", [
    ("시도는 5건입니다", "말씀하신 olddb.ORDER_LOG 표는"), ("olddb.ORDER_LOG 는 조회할 수 없습니다. 대신 orders", "olddb.ORDER_LOG 는"),
])
async def test_a_table_that_cannot_be_read_is_said_first(answer, first):
    unknown = QueryForgeResult(False, "Q" * 22, {}, QueryForgeFailure("UNKNOWN_TABLE", "unknown", False, None, (), {}))
    provider = Provider(call("query", spec()), say(answer))
    forge = Forge(unknown, unknown, ok(row_count=1, columns=[], preview=[{"A": 5, "S": 5}]))
    result = await ask("olddb.ORDER_LOG 의 시도 건수", provider, forge)
    assert result.answer.startswith(first) and "olddb.ORDER_LOG" in provider.messages[0][-1].content


@pytest.mark.anyio
async def test_a_table_that_exists_adds_nothing():
    provider = Provider(say("설명"))
    result = await ask("ORDER_LOG 표는 뭐야", provider, Forge(SCHEMA))
    assert result.answer == "설명" and "안내" not in provider.messages[0][-1].content


@pytest.mark.anyio
async def test_values_from_the_older_table_say_so():
    schema = ok(action="describe_table", table="orders", columns=[], older_data={"table": "orders_old"})
    old = {**spec([RATE]), "source": {"table": "orders_old"}}
    rows = ok(row_count=1, columns=[], preview=[{"RATE": 99.21}])
    result = await ask("5월 7일 성공률", Provider(call("schema", {}), call("query", old), say("99.21% 입니다")), Forge(schema, rows))
    assert result.answer.startswith("99.21% 입니다\n\n과거 값은 orders_old 표에서") and "비율만" in result.answer
    result = await ask("5월 7일 성공률", Provider(call("schema", {}), call("query", spec([RATE])), say("99.21% 입니다")), Forge(schema, rows))
    assert result.answer == "99.21% 입니다"
    assert query_answer.say_older("orders_old 값이라 비율만 봅니다", {"orders_old"}, "ko") == "orders_old 값이라 비율만 봅니다"


@pytest.mark.anyio
async def test_a_top_n_is_not_called_cut_off():
    rows = ok(row_count=3, columns=[], preview=[{"SHOP": f"s{i}", "F": 9 - i} for i in range(3)], )
    rows.payload["warnings"] = [{"code": "RESULT_TRUNCATED"}]
    for limit, shown in ((3, False), (5, True)):
        provider = Provider(call("query", {**spec([FAILED], ("F", "desc")), "limit": limit}), say("s0 9, s1 8, s2 7"))
        await ask("실패 건수가 가장 많은 3곳", provider, Forge(rows))
        assert ("RESULT_TRUNCATED" in provider.messages[1][-1].content) is shown


@pytest.mark.parametrize("question, extra, values", [
    ("방문 주문 성공률", {"group_by": ["KIND"]}, ["1"]), ("방문 주문과 TAU 비교", {"group_by": ["KIND"]}, ["1", "3"]),
    ("유형별 방문 주문 비교", {"group_by": ["KIND"]}, None), ("전체 성공률", {"group_by": ["KIND"]}, None),
    ("방문 주문 성공률", {"group_by": ["KIND"], **kind("2")}, None), ("방문 주문 성공률", {"group_by": ["SHOP"]}, None),
])
def test_rows_of_other_kinds_are_not_returned(question, extra, values):
    arguments = spec(**extra)
    fixed = query_check.narrow_kinds(question, arguments, LABELS)
    assert bool(fixed) == bool(values)
    if values:
        assert arguments["filters"]["all"] == [{"column": "KIND", "operator": "in", "values": values}]


@pytest.mark.anyio
async def test_the_older_table_is_asked_for_the_same_kind():
    schema = ok(action="describe_table", table="orders", columns=[{"name": "KIND", "type": "string", "labels": KINDS}], older_data={"table": "orders_old"})
    old = {**spec(group_by=["KIND"]), "source": {"table": "orders_old"}}
    forge = Forge(schema, ok(row_count=1, columns=[], preview=[{"KIND": "1", "A": 9, "S": 8}]))
    await ask("5월 7일 방문 주문 성공률", Provider(call("schema", {}), call("query", old), say("88.89%")), forge)
    assert forge.calls[1][1]["filters"]["all"] == [{"column": "KIND", "operator": "in", "values": ["1"]}]


def _outside(**details):
    return QueryForgeResult(False, "Q" * 22, {}, QueryForgeFailure("PARTITION_SCOPE_TOO_WIDE", "outside", False, "보유 구간", (), details))


@pytest.mark.anyio
async def test_a_period_already_gone_is_read_from_the_older_table():
    rows = ok(row_count=1, columns=[], preview=[{"RATE": 99.21}])
    forge = Forge(_outside(older_data={"table": "orders_old"}), rows)
    result = await ask("5월 7일 성공률", Provider(call("query", spec([RATE])), say("99.21%")), forge)
    assert [a["source"]["table"] for _, a in forge.calls] == ["orders", "orders_old"] and "orders_old" in result.answer
    provider = Provider(call("query", spec([RATE])), say("없습니다"))
    result = await ask("5월 7일 성공률", provider, Forge(_outside(older_data={"table": "orders_old"}), _outside(reason="outside_loaded_partition_range")))
    assert "두 표를 다 찾아봤고" in provider.messages[1][-1].content and result.answer == "없습니다"
    forge = Forge(_outside())
    await ask("5월 7일 성공률", Provider(call("query", spec([RATE])), say("없습니다")), forge)
    assert len(forge.calls) == 1


def test_failures_and_numbers_nobody_returned():
    rows = {"row_count": 1, "preview": [{"KIND": "3", "A": 9449547, "S": 9427839}]}
    assert query_answer.failures(spec(group_by=["KIND"]), rows) == {"A - S": {"3": 21708}}
    assert query_answer.failures(spec(), {"row_count": 1, "preview": [{"A": 5, "S": 9}]}) == {}
    known = query_answer.whole_numbers(rows)
    assert query_answer.made_up("실패 21,708건, 시도 9,449,547, 2026-05-08 09:00, 2026년, 99.77%", known) == []
    assert query_answer.made_up("실패 21,635건", known) == [21635]
    assert query_answer.made_up("9449547.5 와 12,3 와 0.12345", known) == []


@pytest.mark.anyio
async def test_a_number_from_nowhere_is_rewritten_once():
    rows = ok(row_count=1, columns=[], preview=[{"A": 9449547, "S": 9427839}])
    provider = Provider(call("query", spec()), say("실패 21,635건"), say("실패 21,708건"))
    result = await ask("TAU 실패 건수", provider, Forge(rows))
    assert result.answer == "실패 21,708건" and '"failures":{"A - S":{"all":21708}}' in provider.messages[1][-1].content
    result = await ask("TAU 실패 건수", Provider(call("query", spec()), say("실패 21,635건"), say("실패 21,635건")), Forge(rows))
    assert result.answer == "실패 21,635건"


@pytest.mark.anyio
async def test_a_year_nobody_queried_is_rewritten_once():
    rows = ok(row_count=1, columns=[], preview=[{"A": 9449547, "S": 9427839}])
    year = "2026"
    asked = spec(partition_scope={"kind": "time_range", "from": "2026-12-28 09:00:00", "to": "2026-12-28 10:00:00"})
    provider = Provider(call("query", asked), say("2019년 12월 28일 실패 21,708건"), say(f"{year}년 12월 28일 실패 21,708건"))
    result = await ask("TAU 실패 건수", provider, Forge(rows))
    assert result.answer.startswith(f"{year}년") and "2019" in provider.messages[-1][-1].content


def test_years_an_answer_may_name():
    today = date(2026, 12, 29)
    assert query_answer.asked_years("12월 15일 9시대 TAU", today) == {"2026"}
    assert query_answer.asked_years("2025년 12월 15일", today) == {"2025", "2026"}
    assert query_answer.asked_years("12월 31일", date(2027, 1, 2)) == {"2026", "2027"}


@pytest.mark.anyio
async def test_a_wrong_year_is_caught_even_when_no_query_worked():
    provider = Provider(say("2019-12-15 자료가 없습니다"), *[say("12월 15일 자료가 없습니다")] * 3)
    result = await ask("12월 15일 9시대 TAU 시도", provider, Forge())
    assert "2019" not in result.answer
