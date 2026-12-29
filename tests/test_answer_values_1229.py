"""겹쳐 센 줄의 합계 · 다른 것까지 센 수치 · 옮겨 적은 비율 (ADR-051 · 2026-12-29). 통신과 무관한 가게 표로 시험한다."""
from __future__ import annotations

import json

import pytest

from datalens.application import answer_values, query_answer, query_args, query_check
from datalens.application.agent import _compact_schema_result
from test_query_check_1229 import KINDS, RATE, SUMS, Forge, Provider, anyio_backend, ask, call, codes, ok, say, spec  # noqa: F401

SEPARATES = {"orders": {"KIND": ["ATTEMPT", "SUCCESS"]}}
LABELS = {"orders": {"KIND": KINDS}}
MINUS = '"minus" "ratio_pct"'
REPEATS = {"orders": {"KIND"}}
TRIPLE = [{"KIND": k, "A": 1200} for k in "123"]
COLUMNS = [{"name": "KIND", "type": "string", "labels": KINDS, "separates": ["ATTEMPT", "SUCCESS"], "repeats": True, "comment": "종류"},
           {"name": "ENDED", "type": "bigint", "net_of": "RETURNED"}]


# ── 겹쳐 센 줄 ────────────────────────────────────────────────────────────────

def test_repeated_rows_have_no_total_but_an_overall_value_when_all_agree():
    arguments = spec([SUMS[0]], group_by=["KIND"])
    payload = {"row_count": 3, "preview": TRIPLE}
    assert "total_of_all_rows" not in query_check.kind_totals(arguments, payload, "KIND", LABELS, True)
    assert query_check.kind_totals(arguments, payload, "KIND", LABELS)["total_of_all_rows"] == {"A": 3600}
    assert answer_values.overall(arguments, payload, "KIND") == {"A": 1200}
    assert answer_values.overall(arguments, {**payload, "preview": [*TRIPLE[:2], {"KIND": "3", "A": 7}]}, "KIND") == {}
    assert answer_values.overall(arguments, {**payload, "row_count": 9}, "KIND") == {}


@pytest.mark.parametrize("answer, found", [
    ("합계는 3,600건입니다", [3600]), ("모두 3600건", [3600]), ("전체는 1,200건입니다", []), ("비율 3600.5", []), ("13,600건", [])])
def test_a_sum_over_repeated_rows_is_found(answer, found):
    results = [(spec([SUMS[0]], group_by=["KIND"]), {"preview": TRIPLE})]
    assert answer_values.added_up(answer, results, REPEATS, set()) == found
    assert answer_values.added_up(answer, results, {}, set()) == []  # 표 설명이 말하지 않으면 더해도 되는 줄이다
    assert answer_values.added_up(answer, results, REPEATS, {3600}) == []


def test_two_repeated_rows_and_other_groups_are_summed_the_same_way():
    rows = [{"SHOP": s, "KIND": k, "A": a} for s, a in (("x", 500), ("y", 700)) for k in "12"]
    results = [(spec([SUMS[0]], group_by=["SHOP", "KIND"]), {"preview": rows})]
    assert answer_values.added_up("x 는 1,000건, 전체 2,400건, y 는 700건", results, REPEATS, set()) == [1000, 2400]
    # 가게끼리 더한 것(1,200)은 맞는 셈이다
    assert answer_values.added_up("전체 1,200건", results, REPEATS, set()) == []


@pytest.mark.anyio
async def test_the_model_is_told_once_and_the_answer_says_so_if_it_stays():
    for last, expected in (("전체 1,200건입니다", False), ("전체 합계 3,600건입니다", True)):
        forge = Forge(ok(action="describe_table", table="orders", columns=COLUMNS), ok(row_count=3, columns=[], preview=TRIPLE))
        provider = Provider(call("schema", {}), call("query", spec([SUMS[0]])), say("전체 합계 3,600건입니다"), say(last))
        result = await ask("시도 건수", provider, forge)
        seen = json.loads(provider.messages[2][-1].content)
        assert forge.calls[1][1]["group_by"] == ["KIND"]
        assert "전체 값은 A 1200" in seen["repeat_note"] and "total_of_all_rows" not in json.dumps(seen)
        assert codes(result) == ["DATALENS_ADDED_REPEATS_RETRY"] and "KIND 값마다" in provider.messages[3][-1].content
        assert ("쓰지 마세요" in result.answer) is expected


# ── 다른 것까지 센 수치 ───────────────────────────────────────────────────────

NET = {"orders": {"ENDED": "RETURNED"}}
ENDED = {"function": "sum", "column": "ENDED", "alias": "E"}


def test_a_measure_that_counts_another_is_taken_apart():
    arguments = spec([ENDED, {"function": "ratio_pct", "numerator": "ENDED", "denominator": "ATTEMPT", "alias": "R"}])
    assert answer_values.fix_net("끊긴 주문 건수", arguments, NET)
    assert [a.get("minus") or a.get("numerator_minus") for a in arguments["aggregations"]] == ["RETURNED", "RETURNED"]


@pytest.mark.parametrize("question, aggregations", [
    ("ENDED 합계", [ENDED]), ("정상 해제 포함 끊긴 주문", [ENDED]), ("끊긴 주문", [ENDED, {**ENDED, "column": "RETURNED", "alias": "X"}]),
    ("끊긴 주문", [{**ENDED, "minus": "OTHER"}]), ("끊긴 주문", [{**ENDED, "function": "max"}])])
def test_it_is_left_alone_when_both_are_wanted_or_already_apart(question, aggregations):
    arguments = spec(aggregations)
    before = json.dumps(arguments)
    assert answer_values.fix_net(question, arguments, NET) is None and json.dumps(arguments) == before


# ── 차로 정렬하고 거르기 ──────────────────────────────────────────────────────

def test_a_difference_in_order_or_having_becomes_an_aggregation():
    fixed, notes = query_args.normalize(spec(group_by=["SHOP"], order_by=[{"column": "ATTEMPT - SUCCESS", "direction": "desc"}],
                                             having=[{"alias": "SUM(ATTEMPT) - SUM(SUCCESS)", "operator": "gte", "value": 5}]))
    made = {"function": "sum", "column": "ATTEMPT", "minus": "SUCCESS", "alias": "ATTEMPT_MINUS_SUCCESS"}
    assert fixed["aggregations"] == [*SUMS, made] and len(notes) == 2
    assert fixed["order_by"][0]["column"] == fixed["having"][0]["alias"] == made["alias"]
    held, _ = query_args.normalize(spec([made], group_by=["SHOP"], order_by=[{"column": "ATTEMPT-SUCCESS", "direction": "desc"}]))
    assert held["aggregations"] == [made] and held["order_by"][0]["column"] == made["alias"]


def test_an_undefined_failure_name_is_built_only_when_it_means_one_thing():
    columns = {"SHOP": "text", "ATTEMPT": "bigint", "SUCCESS": "bigint"}
    arguments = spec(order=("FAIL_COUNT", "desc"))
    assert query_answer.fix_order_name(arguments, SEPARATES, columns, MINUS)
    assert arguments["aggregations"][-1] == {"function": "sum", "column": "ATTEMPT", "minus": "SUCCESS", "alias": "FAIL_COUNT"}
    for name, known, functions in (("FAIL_COUNT", columns, ""), ("FAIL_COUNT", {**columns, "FAIL_COUNT": "int"}, MINUS), ("FAIL_COUNT", None, MINUS),
                                   ("FAIL_SUBS", columns, MINUS), ("A", columns, MINUS)):
        assert query_answer.fix_order_name(spec(order=(name, "desc")), SEPARATES, known, functions) is None


@pytest.mark.parametrize("question, expected", [
    ("실패 건수가 많은 가게 3곳", ("desc", False, "bad")), ("성공률이 낮은 가게 5개", ("asc", True, "good")),
    ("成功率が低い店を下から3台", ("asc", True, "good")), ("失敗件数が多い店を3つ", ("desc", False, "bad")),
    ("손님이 많은 가게의 시도", None), ("3시대에 많은 주문", None)])
def test_a_number_of_places_makes_it_a_ranking(question, expected):
    assert query_check.asked_rank(question) == expected


# ── 옮겨 적은 비율 ────────────────────────────────────────────────────────────

ROWS = {"preview": [{"SHOP": "1", "KIND": "3", "A": 10000, "S": 9977}, {"SHOP": "2", "KIND": "3", "A": 1000, "S": 990},
                    {"SHOP": "3", "KIND": "1", "A": 1000, "S": 450}]}
BY = [(spec(group_by=["SHOP", "KIND"]), ROWS)]


def table(head, *rows):
    return "\n".join("| " + " | ".join(r) + " |" for r in (head, ["---"] * len(head), *rows))


@pytest.mark.parametrize("head, rows, wrong", [
    (["가게", "종류", "성공률"], [["1", "TAU", "99.79%"], ["2", "TAU", "99.00%"]], ["99.77%"]),
    (["가게", "종류", "성공률(%)"], [["가게 1", "TAU", "99.8"], ["2", "3", "99"]], []),
    (["가게", "종류", "실패율"], [["1", "TAU", "0.23%"], ["2", "TAU", "1.5%"]], ["1.00%"]),
    (["순위", "가게", "종류", "성공률"], [["1", "2", "TAU", "99.0%"], ["2", "1", "TAU", "99.77%"]], []),
    (["가게", "종류", "비중(%)"], [["1", "TAU", "83.3%"]], []),
    (["가게", "종류", "성공률"], [["9", "TAU", "12.3%"]], []),
])
def test_a_rate_copied_wrong_into_a_table(head, rows, wrong):
    found = answer_values.wrong_rates(table(head, *rows), BY, LABELS)
    assert [next(v for k, v in item.items() if k in head and "율" in k or "률" in k) for item in found] == wrong


@pytest.mark.parametrize("answer, given, count", [
    ("가게 1 의 성공률은 99.79%입니다", "", 1), ("가게 1 의 성공률은 99.77%입니다", "", 0), ("성공률 99.8%", "", 0),
    ("성공률이 99.5% 이상인 곳", "", 0), ("성공률 기준 99.5% 를 넘었습니다", "성공률 99.5% 넘나", 0), ("성공률이 88.12%입니다", "", 0),
    ("성공률 차이는 0.77%입니다", "", 0)])
def test_a_rate_copied_wrong_into_a_sentence(answer, given, count):
    assert len(answer_values.wrong_rates(answer, BY, LABELS, given)) == count


def test_a_rate_from_the_query_itself_is_the_truth():
    results = [(spec([RATE], group_by=["SHOP"]), {"preview": [{"SHOP": "a", "RATE": 99.7712}]})]
    assert answer_values.wrong_rates("a 의 성공률은 99.79%", results, {}) and not answer_values.wrong_rates("a 의 성공률은 99.77%", results, {})


@pytest.mark.anyio
async def test_the_right_rows_are_given_once():
    forge = Forge(ok(row_count=3, columns=[], **ROWS))
    bad = table(["SHOP", "KIND", "성공률"], ["1", "3", "99.79%"], ["2", "3", "99.00%"])
    provider = Provider(call("query", spec(group_by=["SHOP", "KIND"])), say(bad), say(bad.replace("99.79", "99.77")))
    result = await ask("가게별 종류별 성공률", provider, forge)
    assert codes(result) == ["DATALENS_WRONG_RATE_RETRY"] and "99.77%" in result.answer
    assert '"성공률": "99.77%"' in provider.messages[2][-1].content


def test_what_a_table_says_about_its_columns_survives_compaction():
    body = json.dumps({"ok": True, "action": "describe_table", "table": "orders", "columns": COLUMNS})
    assert json.loads(_compact_schema_result(body, "ko"))["column_traits"] == {"KIND": {"repeats": True}, "ENDED": {"net_of": "RETURNED"}}
