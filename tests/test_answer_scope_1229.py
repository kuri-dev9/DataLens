"""조회가 담은 범위와 답이 말하는 범위 (ADR-052 · 2026-12-29). 통신과 무관한 가게 표로 시험한다."""
from __future__ import annotations

import json
import time

import pytest

from datalens.application import answer_scope
from datalens.application.agent import BoundedAgent
from datalens.infrastructure.session_store import InMemorySessionStore
from datalens.ports.queryforge import QueryForgeFailure, QueryForgeResult
from test_query_check_1229 import RATE, SUMS, Forge, Provider, anyio_backend, ask, call, codes, ok, say, spec  # noqa: F401


def scope(start, end):
    return {"partition_scope": {"kind": "time_range", "column": "AT", "from": start, "to": end}}


DAY1, DAY2 = scope("2026-05-07T00:00:00", "2026-05-07T23:59:59"), scope("2026-05-08T00:00:00", "2026-05-08T23:59:59")


# ── 시간대별 ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("question, unit", [
    ("시간대별 주문 수", "hour"), ("10시 30분부터 13시까지 시간별 추이", "hour"), ("時間帯別の注文数", "hour"), ("1時間ごとの推移", "hour"), ("hourly orders", "hour"),
    ("날짜별로 시간대별 주문", "hour"), ("최근 사흘 일별 주문", "day"),
    ("3시간별 주문", None), ("시간대별로 1분 최고 주문", None), ("5분 단위로 시간별", None), ("몇 시간 동안 주문이 있었나", None), ("주문 추이", None)])
@pytest.mark.parametrize("group", ["AT", {"column": "AT", "bucket": "minute", "alias": "M"}])
def test_the_unit_asked_for_is_used(question, unit, group):
    name = group if isinstance(group, str) else "M"
    arguments = spec(**DAY1, group_by=[group, "SHOP"], select=[{"column": name}, {"column": "SHOP"}], order_by=[{"column": name, "direction": "asc"}])
    before = json.dumps(arguments)
    note = answer_scope.fix_time_unit(question, arguments, {"AT": "datetime", "SHOP": "text"})
    if unit is None:
        assert note is None and json.dumps(arguments) == before
        return
    assert arguments["group_by"] == [{"column": "AT", "bucket": unit, "alias": f"{unit.upper()}_BUCKET"}, "SHOP"]
    assert arguments["order_by"][0]["column"] == f"{unit.upper()}_BUCKET" and arguments["select"] == [{"column": "SHOP"}]


@pytest.mark.parametrize("arguments, columns", [
    (spec(**DAY1, group_by=["AT"]), {"AT": "date"}), (spec(**DAY1, group_by=["SHOP"]), {}), (spec(group_by=["AT"]), {}),
    (spec(**DAY1, group_by=[{"column": "AT", "bucket": "hour", "alias": "H"}]), {}), ({"source": {"table": "orders"}, **DAY1, "select": [{"column": "AT"}]}, {})])
def test_other_queries_keep_their_time(arguments, columns):
    assert answer_scope.fix_time_unit("시간대별 주문", arguments, columns) is None


# ── 곳수 ──────────────────────────────────────────────────────────────────────

def shops(shown, total, **extra):
    return ok(row_count=total, columns=[], preview=[{"SHOP": f"s{i}", "A": 9000 - i, "S": 8000 - i} for i in range(shown)], **extra)


@pytest.mark.parametrize("answer, wrong", [
    ("모두 24곳입니다.", True), ("24개 가게가 해당합니다.", True), ("전체 210곳 가운데 24곳만 봅니다.", False), ("상위 24곳은 아래와 같습니다.", False), ("210곳입니다.", False),
    ("24개월 동안", False), ("24시간 동안", False), ("24대 가운데", False)])
def test_shown_rows_are_not_the_number_of_places(answer, wrong):
    found = answer_scope.group_count(spec(group_by=["SHOP"]), {"row_count": 210, "preview": [{}] * 24})
    assert found == {"shown": 24, "total": 210, "rows": 210, "key": "SHOP", "single": True}
    assert bool(answer_scope.wrong_count("주문이 있던 가게는 몇 곳인가", answer, [found])) is wrong


def test_a_cut_result_does_not_know_the_total():
    found = answer_scope.group_count(spec(group_by=["SHOP"], limit=10), {"row_count": 10, "preview": [{}] * 10})
    assert found["total"] is None and "count_distinct" in answer_scope.count_note("가게가 몇 곳인가", found)
    assert answer_scope.wrong_count("가게가 몇 곳인가", "10곳입니다", [found])
    assert answer_scope.count_note("주문 많은 가게", found) == "" and not answer_scope.wrong_count("주문 많은 가게", "10곳입니다", [found])
    assert not answer_scope.wrong_count("상위 10곳은 몇 개", "10곳입니다", [found])


@pytest.mark.parametrize("arguments, payload", [
    (spec(group_by=["SHOP"]), {"row_count": 5, "preview": [{}] * 5}), (spec(group_by=["SHOP", {"column": "AT", "bucket": "hour", "alias": "H"}]), {"row_count": 99, "preview": [{}] * 24}),
    (spec(), {"row_count": 1, "preview": [{}]})])
def test_counts_are_not_known_when_rows_are_times(arguments, payload):
    assert answer_scope.group_count(arguments, payload) is None


@pytest.mark.anyio
async def test_the_whole_number_is_asked_for_once():
    provider = Provider(call("query", spec(group_by=["SHOP"])), say("모두 24곳입니다"), say("모두 210곳입니다"))
    result = await ask("주문이 있던 가게는 몇 곳인가", provider, Forge(shops(24, 210)))
    assert result.answer == "모두 210곳입니다" and codes(result) == ["DATALENS_PREVIEW_COUNT_RETRY"]
    assert "모두 210" in json.loads(provider.messages[1][-1].content)["count_note"] and "210 입니다" in provider.messages[2][-1].content


# ── 증감 ──────────────────────────────────────────────────────────────────────

def test_two_periods_are_compared_from_the_earlier_one():
    late, early = {"row_count": 1, "preview": [{"A": 150, "S": 90}]}, {"row_count": 1, "preview": [{"A": 120, "S": 90}]}
    found = answer_scope.changes(spec(**DAY1), early, [(spec(**DAY2), late)])
    assert found["values"]["all"]["A"] == {"before": 120, "after": 150, "difference": 30, "change": "+25.00%"}
    assert found["before_period"].startswith("2026-05-07") and found["values"]["all"]["S"]["change"] == "+0.00%"


def test_rates_differ_in_points_and_lengths_must_match_for_totals():
    half = scope("2026-05-08T00:00:00", "2026-05-08T11:59:59")
    found = answer_scope.changes(spec([SUMS[0], RATE], **half), {"preview": [{"A": 10, "RATE": 91.5}]}, [(spec([SUMS[0], RATE], **DAY1), {"preview": [{"A": 50, "RATE": 93.0}]})])
    assert found["values"] == {"all": {"RATE": {"before": 93.0, "after": 91.5, "difference": "-1.50%p"}}}


@pytest.mark.parametrize("other", [spec(**DAY1, group_by=["SHOP"]), spec(**DAY2), spec(**scope("2026-05-08T12:00:00", "2026-05-09T11:59:59")), spec()])
def test_only_the_same_query_over_another_period_is_compared(other):
    assert answer_scope.changes(spec(**DAY2), {"preview": [{"A": 1, "S": 1}]}, [(other, {"preview": [{"A": 2, "S": 1}]})]) == {}


def test_two_buckets_are_compared_and_a_zero_base_has_no_rate():
    arguments = spec([SUMS[0]], group_by=[{"column": "AT", "bucket": "day", "alias": "D"}, "SHOP"])
    rows = [{"D": d, "SHOP": s, "A": a} for d, s, a in (("2026-05-08", "x", 5), ("2026-05-07", "x", 0), ("2026-05-08", "y", 6), ("2026-05-07", "y", 8), ("2026-05-08", "z", 1))]
    found = answer_scope.changes(arguments, {"row_count": 5, "preview": rows}, [])["values"]
    assert "0 이라" in found["x"]["A"]["change"] and found["y"]["A"]["change"] == "-25.00%" and "z" not in found
    assert answer_scope.changes(arguments, {"row_count": 50, "preview": rows}, []) == {}


@pytest.mark.parametrize("answer, wrong", [
    ("어제보다 25% 늘었습니다", False), ("어제의 125% 로 증가했습니다", False), ("어제보다 20% 늘었습니다", True), ("성공률은 93.5% 였습니다", False),
    ("성공률 93.5% 를 유지하며 25.0% 증가했습니다", False), ("25% 증가했고 다른 가게 대비 40% 많습니다", False)])
def test_a_change_the_model_worked_out_is_checked(answer, wrong):
    found = [{"values": {"all": {"A": {"before": 120, "after": 150, "difference": 30, "change": "+25.00%"}}}}]
    assert bool(answer_scope.wrong_changes("어제 대비 증감률", answer, found, {"93.5"})) is wrong


def test_two_rows_picked_from_many_are_checked_too():
    """여러 시간 가운데 둘을 골라 견준 답 — 답에 적힌 두 값으로 계산한다"""
    bucket = [{"column": "AT", "bucket": "hour", "alias": "H"}]
    rows = [{"H": f"2026-05-07T{h}:00:00", "A": a} for h, a in ((15, 9444), (16, 7000), (17, 6000))]
    results = [(spec([SUMS[0]], **DAY1, group_by=bucket), {"preview": rows}),
               (spec([{**SUMS[0], "alias": "B"}], **DAY2), {"preview": [{"B": 9544}]})]
    found = answer_scope.said_changes("9,444건에서 9,544건으로 2.06% 증가", results)
    assert found[0]["values"]["all"]["합계"]["change"] == "+1.06%" and found[0]["after_period"].startswith("2026-05-08")
    assert answer_scope.wrong_changes("증감률", "9,444건에서 9,544건으로 2.06% 증가", found, set())
    assert not answer_scope.wrong_changes("증감률", "9,444건에서 9,544건으로 1.06% 증가", found, set())
    assert not answer_scope.said_changes("9,444건, 7,000건, 9,544건", results) and not answer_scope.said_changes("9,444건", results)


def test_two_columns_can_name_one_place():
    found = answer_scope.group_count(spec(group_by=["AREA", "SHOP"], limit=50), {"row_count": 50, "preview": [{}] * 24})
    note = answer_scope.count_note("가게가 몇 곳", found)
    assert "row_count" in note and "count_distinct" not in note


@pytest.mark.anyio
async def test_the_right_change_is_given_once():
    provider = Provider(call("query", spec([SUMS[0]], **DAY1)), call("query", spec([SUMS[0]], **DAY2)), say("전날 대비 20% 증가했습니다"), say("전날 대비 25% 증가했습니다"))
    result = await ask("5월 8일 시도의 전날 대비 증감률", provider, Forge(ok(row_count=1, columns=[], preview=[{"A": 120}]), ok(row_count=1, columns=[], preview=[{"A": 150}])))
    assert "+25.00%" in provider.messages[2][-1].content and "changes_note" in provider.messages[2][-1].content
    assert "25%" in result.answer and codes(result) == ["DATALENS_WRONG_RATE_RETRY"] and "+25.00%" in provider.messages[3][-1].content


# ── 기준 ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("question, open_", [
    ("상태가 가장 나쁜 가게는", True), ("문제가 있는 가게 알려줘", True), ("調子が悪い店は", True), ("성공률이 나쁜 가게", False), ("응답이 나쁜 가게", False), ("실패가 심한 가게", False), ("가게 목록", False)])
def test_a_question_without_a_criterion(question, open_):
    assert answer_scope.vague(question) is open_


@pytest.mark.anyio
async def test_the_criterion_is_said():
    for first, asked in (("s0 입니다. 값은 9000 입니다", True), ("시도 건수를 기준으로 보면 s0(9000)입니다", False)):
        provider = Provider(call("query", spec(order=("A", "desc"))), say(first), say("시도 건수를 기준으로 보면 s0(9000)입니다"))
        result = await ask("상태가 나쁜 가게는", provider, Forge(shops(3, 3)))
        assert "기준" in result.answer and ("DATALENS_BASIS_RETRY" in codes(result)) is asked
        assert "basis_note" in provider.messages[1][-1].content


# ── 없는 열 ───────────────────────────────────────────────────────────────────

@pytest.mark.anyio
async def test_the_same_missing_column_in_another_shape_is_told_what_exists():
    def no():
        return QueryForgeResult(False, "Q" * 22, {}, QueryForgeFailure("UNKNOWN_COLUMN", "unknown column", True, None, (), {
            "table": "orders", "column": "REFUND", "columns": ["AT", "SHOP", "ATTEMPT"], "tables_with_column": ["refunds"]}))
    one = spec([{"function": "sum", "column": "REFUND", "alias": "R"}])
    provider = Provider(call("query", one), call("query", {**one, "limit": 5}), say("끝"))
    agent = BoundedAgent(provider, Forge(no(), no()), max_tool_calls=8, recovery_budget=5)
    await agent.run(InMemorySessionStore(60).create(), "환불", time.monotonic() + 5)
    first, second = provider.messages[1][-1].content, provider.messages[2][-1].content
    assert "refunds" in first and "repeated" not in first
    assert "2번 거절" in second and "AT, SHOP, ATTEMPT" in second and "source.table" in second


def test_where_the_arguments_were_wrong_is_logged_without_values():
    from datalens.ports.queryforge import QueryForgeToolDefinition
    tool = QueryForgeToolDefinition("query", "", {"type": "object", "properties": {"limit": {"type": "integer"}}, "additionalProperties": False})
    assert BoundedAgent._invalid_paths(tool, {"limit": "secret", "x": 1}) == ["$:additionalProperties", "limit:type"]


# ── 합과 건수로 나눠 담긴 평균 ────────────────────────────────────────────────

WAIT = {"SHOP": "text", "WAIT_SUM": "double", "WAIT_CNT": "bigint", "PRICE": "bigint"}


@pytest.mark.parametrize("item", [{"function": "mean", "column": "WAIT_SUM", "alias": "W"}, {"function": "avg", "column": "WAIT_SUM / WAIT_CNT", "alias": "W"},
                                  {"function": "sum", "column": "SUM(WAIT_SUM) / SUM(WAIT_CNT)", "alias": "W"}])
def test_an_average_is_the_sum_over_the_count(item):
    arguments = spec([item], group_by=["SHOP"], order_by=[{"column": "W", "direction": "desc"}], limit=3)
    assert answer_scope.fix_average(arguments, WAIT)
    assert [a["column"] for a in arguments["aggregations"]] == ["WAIT_SUM", "WAIT_CNT"] and "order_by" not in arguments and "limit" not in arguments
    rows = {"preview": [{"SHOP": "x", "WAIT_SUM": 90000.0, "WAIT_CNT": 2}, {"SHOP": "y", "WAIT_SUM": 0, "WAIT_CNT": 0}]}
    units: dict = {}
    answer_scope.learn_units(units, "orders", [{"name": "WAIT_SUM", "comment": "기다린 시간 합(microsecond)"}])
    assert answer_scope.averages(arguments, rows, units["orders"]) == {"WAIT_SUM / WAIT_CNT": {"x": "45.00 ms"}}
    assert answer_scope.averages(arguments, rows, set()) == {"WAIT_SUM / WAIT_CNT": {"x": 45000.0}}


@pytest.mark.parametrize("item", [{"function": "mean", "column": "PRICE", "alias": "P"}, {"function": "sum", "column": "WAIT_SUM", "alias": "W"},
                                  {"function": "mean", "column": "PRICE / WAIT_CNT", "alias": "P"}])
def test_other_averages_are_left_alone(item):
    arguments = spec([item])
    assert answer_scope.fix_average(arguments, WAIT) is None and arguments["aggregations"] == [item]


def test_a_rate_of_two_other_totals_is_missed_too():
    from datalens.application import query_answer
    totals = [{"function": "sum", "column": "RESENT", "alias": "R"}, {"function": "sum", "column": "SENT", "alias": "T"}]
    results = [(spec(totals, group_by=["SHOP"]), {"preview": [{"SHOP": "x", "R": 5, "T": 200}]})]
    assert query_answer.missing_metrics("가게별 재전송률", "x: 5, 200", results) == {"재전송률": [{"SHOP": "x", "재전송률": "2.5%"}]}
    assert not query_answer.missing_metrics("가게별 재전송률", "x 는 2.5% 입니다", results)


@pytest.mark.anyio
async def test_the_average_is_worked_out_for_the_model():
    columns = [{"name": n, "type": t, "comment": "합(microsecond)" if n == "WAIT_SUM" else ""} for n, t in WAIT.items()]
    provider = Provider(call("schema", {}), call("query", spec([{"function": "mean", "column": "WAIT_SUM", "alias": "W"}])), say("평균 45.00 ms 입니다"))
    forge = Forge(ok(action="describe_table", table="orders", columns=columns), ok(row_count=1, columns=[], preview=[{"WAIT_SUM": 90000.0, "WAIT_CNT": 2}]))
    result = await ask("평균 대기 시간", provider, forge)
    assert [a["column"] for a in forge.calls[1][1]["aggregations"]] == ["WAIT_SUM", "WAIT_CNT"]
    assert json.loads(provider.messages[2][-1].content)["averages"] == {"WAIT_SUM / WAIT_CNT": {"all": "45.00 ms"}} and codes(result) == []


# ── 곳수의 상한 · 종류를 넘은 순위 ────────────────────────────────────────────

@pytest.mark.parametrize("question, limit, raised", [
    ("주문이 1000건 넘는 가게는 몇 곳인가", None, True), ("何台ありますか", 50, True), ("주문이 많은 가게", None, False), ("몇 개인지 상위 10곳만", 10, False), ("몇 곳인지 10곳만 보여 줘", 10, False)])
def test_counting_places_is_not_cut(question, limit, raised):
    arguments = spec(group_by=["AREA", "SHOP"], **({"limit": limit} if limit else {}))
    assert bool(answer_scope.fix_count_limit(question, arguments)) is raised
    assert arguments.get("limit") == (answer_scope.COUNT_LIMIT if raised else limit)


def test_a_threshold_in_the_question_does_not_hide_a_cut_count():
    found = {"shown": 24, "total": None, "rows": 1000, "key": "SHOP", "single": True}
    assert answer_scope.wrong_count("주문이 1000건 넘는 가게는 몇 곳인가", "총 1,000곳입니다", [found])


@pytest.mark.parametrize("question, extra, told", [
    ("나쁜 가게", {}, True), ("종류별로 나쁜 가게", {}, False), ("나쁜 가게", {"filters": {"all": [{"column": "KIND", "operator": "eq", "value": "1"}]}}, False),
    ("나쁜 가게", {"order_by": [{"column": "A", "direction": "desc"}]}, False), ("나쁜 가게", {"group_by": ["KIND"]}, False)])
def test_rates_are_not_ranked_across_kinds(question, extra, told):
    arguments = {**spec([SUMS[0], RATE], group_by=["SHOP", "KIND"], order_by=[{"column": "RATE", "direction": "asc"}]), **extra}
    said = answer_scope.rank_across_kinds(question, arguments, {"orders": {"KIND": ["ATTEMPT", "SUCCESS"]}}, {"orders": {"KIND": {"1": ["방문"], "2": ["배달"]}}})
    assert bool(said) is told and (not said or "1=방문" in said)


def test_averages_follow_the_asked_order():
    arguments = spec([{"function": "sum", "column": c, "alias": c} for c in ("WAIT_SUM", "WAIT_CNT")], group_by=["SHOP"])
    rows = {"preview": [{"SHOP": s, "WAIT_SUM": a, "WAIT_CNT": b} for s, a, b in (("x", 900, 100), ("y", 50, 1), ("z", 0, 0), ("w", 30, 2))]}
    assert list(answer_scope.averages(arguments, rows, set(), answer_scope.longest("대기가 가장 긴 가게"))["WAIT_SUM / WAIT_CNT"]) == ["y", "w", "x"]
    assert list(answer_scope.averages(arguments, rows, set(), answer_scope.longest("一番短い店"))["WAIT_SUM / WAIT_CNT"]) == ["x", "w", "y"]
    assert answer_scope.longest("가장 긴 곳과 가장 짧은 곳") is None and answer_scope.longest("가게 목록") is None


def test_no_average_ranking_from_a_part_of_the_rows():
    arguments = spec([{"function": "sum", "column": c, "alias": c} for c in ("WAIT_SUM", "WAIT_CNT")], group_by=["SHOP"])
    rows = [{"SHOP": s, "WAIT_SUM": a, "WAIT_CNT": b} for s, a, b in (("x", 900, 100), ("y", 50, 1), ("z", 0, 0))]
    made = answer_scope.rank_by_average(arguments, {"preview": rows, "row_count": 3}, set(), "desc")
    assert [(r["SHOP"], r["AVG_WAIT"]) for r in made["rows"]] == [("y", 50.0), ("x", 9.0)]
    assert answer_scope.rank_by_average(arguments, {"preview": rows, "row_count": 90}, set(), "desc") is None
    assert answer_scope.rank_by_average(arguments, {"preview": rows, "row_count": 3}, set(), None) is None


@pytest.mark.anyio
async def test_the_biggest_total_is_not_the_longest_average():
    columns = [{"name": n, "type": t, "comment": "합(microsecond)" if n == "WAIT_SUM" else ""} for n, t in WAIT.items()]
    provider = Provider(call("schema", {}), call("query", spec([{"function": "mean", "column": "WAIT_SUM", "alias": "W"}], group_by=["SHOP"])),
                        say("대기가 가장 긴 가게는 21 입니다"), say("대기가 가장 긴 가게는 14 이고 평균 216.40 ms 입니다"))
    forge = Forge(ok(action="describe_table", table="orders", columns=columns),
                  ok(row_count=2, columns=[], preview=[{"SHOP": "21", "WAIT_SUM": 9000000.0, "WAIT_CNT": 100}, {"SHOP": "14", "WAIT_SUM": 2164000.0, "WAIT_CNT": 10}]))
    result = await ask("평균 대기 시간이 가장 긴 가게는 어디야", provider, forge)
    assert [r["SHOP"] for r in json.loads(provider.messages[2][-1].content)["preview"]] == ["14", "21"]
    assert codes(result) == ["DATALENS_RANK_VALUE_RETRY"] and "14" in result.answer


@pytest.mark.parametrize("select, left", [
    (["SHOP", "WAIT_SUM", "WAIT_CNT"], ["SHOP"]), (["SHOP", "WAIT_SUM / WAIT_CNT"], ["SHOP"]), (["SHOP", "T/C"], ["SHOP"]),
    ([{"column": "SHOP"}, {"alias": "W"}], [{"column": "SHOP"}]), (["WAIT_SUM"], None), (["SHOP", "T"], ["SHOP", "T"]), (["SHOP", "AREA"], ["SHOP", "AREA"])])
def test_totals_are_not_selected_again(select, left):
    arguments = spec([{"function": "sum", "column": "WAIT_SUM", "alias": "T"}, {"function": "sum", "column": "WAIT_CNT", "alias": "C"}], group_by=["SHOP"], select=select)
    assert bool(answer_scope.fix_selected_totals(arguments)) is (left != select)
    assert arguments.get("select") == left


def test_order_by_an_average_is_left_to_the_server():
    arguments = spec([{"function": "sum", "column": "WAIT_SUM", "alias": "T"}, {"function": "sum", "column": "WAIT_CNT", "alias": "C"}],
                     group_by=["SHOP"], order_by=[{"column": "T/C", "direction": "desc"}], limit=1)
    assert answer_scope.fix_selected_totals(arguments) and "order_by" not in arguments and "limit" not in arguments
    raw = {"source": {"table": "orders"}, "select": ["WAIT_SUM"]}
    assert answer_scope.fix_selected_totals(raw) == [] and raw["select"] == ["WAIT_SUM"]


@pytest.mark.parametrize("question, order, dropped", [
    ("평균 대기가 가장 긴 가게", "AVG_T", True), ("平均待ち時間が最も長い店", "AVG_T", True), ("대기 시간 합계가 가장 큰 가게", "AVG_T", False), ("평균 대기와 주문이 많은 가게", "C", False)])
def test_a_total_named_average_is_not_the_order(question, order, dropped):
    arguments = spec([{"function": "sum", "column": "WAIT_SUM", "alias": "AVG_T"}, {"function": "sum", "column": "WAIT_CNT", "alias": "C"}],
                     group_by=["SHOP"], order_by=[{"column": order, "direction": "desc"}], limit=1)
    assert bool(answer_scope.fix_average_order(question, arguments)) is dropped
    assert ("order_by" not in arguments and "limit" not in arguments) is dropped


@pytest.mark.parametrize("question, given, expected", [
    ("주문 건수가 가장 많은 가게", None, "desc"), ("주문 건수가 가장 많은 가게", "asc", "desc"), ("주문 건수가 가장 적은 가게", "desc", "asc"), ("注文件数が最も多い店", None, "desc"),
    ("주문 건수가 가장 많은 가게", "desc", "desc"), ("주문 성공률이 가장 높은 가게", "asc", "asc"), ("실패 건수가 가장 많은 가게", "asc", "asc"), ("가게별 주문 건수", "asc", "asc")])
def test_counts_are_ordered_the_way_asked(question, given, expected):
    arguments = spec([{"function": "sum", "column": "ORDERS", "alias": "N"}], group_by=["SHOP"], order_by=[{"column": "N", **({"direction": given} if given else {})}])
    assert bool(answer_scope.fix_count_direction(question, arguments)) is (given != expected)
    assert arguments["order_by"][0].get("direction") == expected
