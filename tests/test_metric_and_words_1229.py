"""비교 말의 다른 표기 · 열 이름을 열쇠로 쓴 거름 · 답에서 빠진 지표 (ADR-050 · 2026-12-29).

특정 표나 질문에 맞춘 것이 아님을 보이려고 가게 표로 시험한다."""
from __future__ import annotations

from copy import deepcopy

import pytest

from datalens.application import query_answer, query_args
from test_query_check_1229 import NAMED, RATE, SUMS, Forge, Provider, anyio_backend, ask, call, codes, ok, say, spec  # noqa: F401

KEYS = {"orders": ["T"]}
TYPES = {"orders": {"T": "datetime", "SHOP": "varchar(30)", "KIND": "varchar(16)", "ATTEMPT": "bigint", "SUCCESS": "bigint"}}
FROM, TO = "2026-12-28 14:00:00", "2026-12-28 14:59:59"


def fix(**extra):
    return query_args.normalize(spec(**extra), KEYS, TYPES)


# ── 비교 말 ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("said, meant", [
    ("ge", "gte"), ("LE", "lte"), (">=", "gte"), ("<", "lt"), ("==", "eq"), ("<>", "ne"), ("$gte", "gte"),
    ("Greater Than Or Equal", "gte"), ("not in", "not_in"), ("IS NOT NULL", "is_not_null"), ("BETWEEN", "between"),
])
def test_a_word_with_one_meaning_is_replaced(said, meant):
    assert query_args._operator_word(said) == meant


@pytest.mark.parametrize("said", ["like", "is", "~", "match", "", None, 3])
def test_a_word_with_more_than_one_meaning_is_left(said):
    assert query_args._operator_word(said) is None
    condition = {"column": "SHOP", "operator": said, "value": "a"}
    fixed, notes = fix(filters={"all": [dict(condition)]})
    assert fixed["filters"]["all"] == [condition] and not notes


def test_every_place_a_condition_can_stand_is_read():
    fixed, notes = query_args.normalize({
        "source": {"table": "orders"}, "aggregations": [{**SUMS[0], "where": {"column": "KIND", "operator": "=", "value": "1"}}],
        "filters": {"all": [{"column": "ATTEMPT", "operator": ">", "value": 0}],
                    "any_groups": [[{"column": "SHOP", "operator": "==", "value": "a"}]]},
        "having": [{"alias": "A", "operator": "ge", "value": 20}]}, KEYS, TYPES)
    assert fixed["aggregations"][0]["where"]["operator"] == "eq" and fixed["filters"]["all"][0]["operator"] == "gt"
    assert fixed["filters"]["any_groups"][0][0]["operator"] == "eq" and fixed["having"][0]["operator"] == "gte" and len(notes) == 4


# ── {열: 값} ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("filters, expected", [
    ({"SHOP": "a"}, [{"column": "SHOP", "operator": "eq", "value": "a"}]),
    ({"SHOP": "a", "ATTEMPT": {">=": 1, "lt": 9}}, [{"column": "SHOP", "operator": "eq", "value": "a"},
                                                  {"column": "ATTEMPT", "operator": "gte", "value": 1}, {"column": "ATTEMPT", "operator": "lt", "value": 9}]),
    ({"SHOP": ["a", "b"]}, [{"column": "SHOP", "operator": "in", "values": ["a", "b"]}]),
    ({"SHOP": {"operator": "=", "value": "a"}, "KIND": "1"}, [{"column": "SHOP", "operator": "eq", "value": "a"}, {"column": "KIND", "operator": "eq", "value": "1"}]),
    ({"all": [{"column": "KIND", "operator": "eq", "value": "1"}], "SHOP": "a"}, [{"column": "KIND", "operator": "eq", "value": "1"}, {"column": "SHOP", "operator": "eq", "value": "a"}]),
])
def test_a_column_used_as_a_key_becomes_a_condition(filters, expected):
    fixed, notes = fix(filters=filters)
    assert fixed["filters"] == {"all": expected} and notes


@pytest.mark.parametrize("filters", [
    {"T": "2026-12-28"}, {"T": [FROM, TO]},            # 그날인가 그 시각인가 · 구간인가 두 시각인가
    {"SHOP": "a", "T": "2026-12-28"},                  # 하나라도 분명하지 않으면 모두 둔다
    {"SHOP": None}, {"SHOP": []}, {"SHOP": {"like": "a"}}, {"SHOP": {"from": "a", "to": "b"}},
    {"NOWHERE": "a"}, {"or": ["a"]}, {"value": "a"},   # 표에 없는 열 · 열 이름이 아닌 말
])
def test_anything_unclear_is_left_for_the_refusal(filters):
    fixed, _ = fix(filters=deepcopy(filters))
    assert fixed["filters"] == filters


def test_a_condition_of_one_total_can_be_written_the_same_way():
    fixed, _ = query_args.normalize(spec([{**SUMS[0], "where": {"KIND": "1"}}]), KEYS, TYPES)
    assert fixed["aggregations"][0]["where"] == {"column": "KIND", "operator": "eq", "value": "1"}


# ── 거름에 적은 시간 구간 ─────────────────────────────────────────────────────

def ends(low="ge", high="le", to=TO):
    return [{"column": "T", "operator": low, "value": FROM}, {"column": "T", "operator": high, "value": to}]


@pytest.mark.parametrize("conditions, inclusive", [
    (ends(), True), (ends(high="<"), False), ([{"column": "T", "operator": "between", "value": [FROM, TO]}], True)])
def test_the_period_moves_to_the_partition_scope(conditions, inclusive):
    kept = {"column": "SHOP", "operator": "eq", "value": "a"}
    for filters in ({"all": [kept, *deepcopy(conditions)]}, [kept, *deepcopy(conditions)]):
        fixed, _ = fix(filters=filters)
        assert fixed["partition_scope"] == {"kind": "time_range", "column": "T", "from": FROM, "to": TO, "inclusive_end": inclusive}
        assert fixed["filters"] == {"all": [kept]}
    assert "filters" not in fix(filters={"all": deepcopy(conditions)})[0]


@pytest.mark.parametrize("conditions", [ends(to="2026-12-28"), ends(low="gt"), ends()[:1], [*ends(), *ends()[:1]]])
def test_a_period_that_would_change_its_meaning_stays(conditions):
    assert "partition_scope" not in fix(filters={"all": conditions})[0]


def test_a_given_scope_or_an_unknown_table_is_left_alone():
    scope = {"kind": "time_range", "column": "T", "from": "x", "to": "y"}
    assert fix(filters={"all": ends()}, partition_scope=scope)[0]["partition_scope"] == scope
    assert "partition_scope" not in query_args.normalize(spec(filters={"all": ends()}))[0]


# ── 빠진 지표 ─────────────────────────────────────────────────────────────────

ROWS = [{"SHOP": f"s{n}", "A_ATTEMPT": 1000 + n, "A_SUCCESS": 900 + n} for n in range(30)]
TOTALS = (spec(NAMED, group_by=["SHOP"]), {"preview": ROWS})
COUNTS = "s0 은 시도 1,000건, 성공 900건입니다."


def test_a_rate_that_was_asked_and_can_be_worked_out_is_missed():
    found = query_answer.missing_metrics("가게별 시도 건수와 성공률", COUNTS, [TOTALS])
    assert list(found) == ["성공률"] and found["성공률"][0] == {"SHOP": "s0", "성공률": "90%"} and len(found["성공률"]) == 30
    assert query_answer.missing_metrics("가게별 실패율", COUNTS, [TOTALS])["실패율"][0]["실패율"] == "10%"
    assert list(query_answer.missing_metrics("成功率と失敗件数", COUNTS, [TOTALS])) == ["成功率", "失敗件数"]


@pytest.mark.parametrize("question, answer", [
    ("가게별 성공률", "s0 은 90.0%입니다"), ("가게별 성공률", "s0 은 약 90%입니다"), ("가게별 성공률", "s0 의 실패율은 10%입니다"),
    ("가게별 성공률", "| 가게 | 성공률(%) |\n|---|---|\n| s0 | 90.00 |"),
    ("가게별 시도 건수", COUNTS), ("가게별 실패 건수", "s0 은 100건"), ("가게별 매출", COUNTS),
    ("성공률이 90% 이하인 가게", COUNTS), ("비율은 빼고 시도 건수만", COUNTS), ("가게별 점유율", COUNTS),
])
def test_an_answer_that_has_it_or_was_not_asked_is_left(question, answer):
    assert query_answer.missing_metrics(question, answer, [TOTALS]) == {}


def test_what_the_result_does_not_have_is_not_asked_for():
    only = (spec([SUMS[0]], group_by=["SHOP"]), {"preview": [{"SHOP": "s0", "A": 1000}]})
    assert query_answer.missing_metrics("가게별 성공률", COUNTS, [only]) == {}
    filtered = (spec([{**NAMED[0], "where": {"column": "KIND", "operator": "eq", "value": "1"}}, NAMED[1]]), {"preview": ROWS[:1]})
    assert query_answer.missing_metrics("성공률", COUNTS, [filtered]) == {}
    given = (spec([RATE], group_by=["SHOP"]), {"preview": [{"SHOP": "s0", "RATE": 90.0}]})
    assert query_answer.missing_metrics("가게별 점유율", COUNTS, [given]) == {"점유율": [{"SHOP": "s0", "점유율": "90%"}]}


@pytest.mark.anyio
async def test_the_answer_is_written_once_more_with_the_values():
    good = "s0 은 시도 1,000건, 성공 900건, 성공률 90%입니다."
    provider = Provider(call("query", spec(NAMED, group_by=["SHOP"])), say(COUNTS), say(good))
    result = await ask("가게별 시도와 성공률", provider, Forge(ok(row_count=30, columns=[], preview=ROWS[:24])))
    assert result.answer == good and codes(result) == ["DATALENS_METRIC_RETRY"] and result.trace["rank_retry"]["metrics"] == ["성공률"]
    assert '"성공률": "90%"' in provider.messages[2][-1].content


@pytest.mark.anyio
async def test_a_missing_metric_and_a_missing_ranking_value_share_one_rewrite():
    query = call("query", {**spec(NAMED, ("A_ATTEMPT", "desc"))})
    bad = "s1 이 가장 많습니다."
    provider = Provider(query, say(bad), say(bad))
    result = await ask("시도 건수가 가장 많은 3곳과 그 성공률", provider, Forge(ok(row_count=2, columns=[], preview=ROWS[1::-1])))
    assert len(provider.messages) == 3 and "A_ATTEMPT" in provider.messages[2][-1].content and '"성공률"' in provider.messages[2][-1].content
    assert codes(result) == ["DATALENS_RANK_VALUE_RETRY", "DATALENS_METRIC_RETRY"]
    assert result.trace["rank_retry"]["metrics"] == ["성공률"]  # 시도 건수는 순위의 기준 값으로 이미 말했다
