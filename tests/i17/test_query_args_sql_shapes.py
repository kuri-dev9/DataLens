"""ADR-042 재실측(2026-12-14) — 규칙 없이 부른 query 의 SQL 버릇 모양을 뜻 그대로 고친다(실제 단계 기록의 인자)."""
from __future__ import annotations

from datalens.application.query_args import normalize


def test_q5_sql_select_and_column_keyed_filters_and_scope() -> None:
    args = {
        "database": "pemdb6",
        "filters": {"EVENT_TIME": {"operator": "between", "value": ["2026-12-10 17:00:00", "2026-12-10 17:10:00"]}},
        "group_by": ["ENB_ID"],
        "partition_scope": {"EVENT_TIME": {"operator": "between", "value": ["2026-12-10 00:00:00", "2026-12-10 23:59:59"]}},
        "select": ["ENB_ID", "SUM(FAIL_SUBS) as total_fail_subs"],
        "source": {"table": "PM_COR_LTE_CALL_1M"},
    }
    fixed, notes = normalize(args)
    assert fixed["select"] == [{"column": "ENB_ID"}]
    assert fixed["aggregations"] == [{"function": "sum", "alias": "total_fail_subs", "column": "FAIL_SUBS"}]
    assert fixed["filters"] == {"all": [{"column": "EVENT_TIME", "operator": "between",
                                         "value_from": "2026-12-10 17:00:00", "value_to": "2026-12-10 17:10:00"}]}
    assert fixed["partition_scope"] == {"kind": "time_range", "column": "EVENT_TIME",
                                        "from": "2026-12-10 00:00:00", "to": "2026-12-10 23:59:59"}
    assert len(notes) >= 4


def test_q7_uppercase_function_and_avg() -> None:
    fixed, notes = normalize({"aggregations": [{"alias": "a", "column": "ATTEMPT", "function": "SUM"}],
                              "select": ["AVG(X)"], "source": {"table": "T"}})
    assert [a["function"] for a in fixed["aggregations"]] == ["sum", "mean"]
    assert "select" not in fixed and notes


def test_same_column_eq_and_becomes_in_and_correct_args_are_untouched() -> None:
    fixed, notes = normalize({"filters": {"all": [
        {"column": "HOST_SITE", "operator": "eq", "value": "a.com"},
        {"column": "HOST_SITE", "operator": "eq", "value": "b.com"},
        {"column": "MME_ID", "operator": "eq", "value": "5"},
    ]}})
    assert fixed["filters"]["all"] == [{"column": "HOST_SITE", "operator": "in", "values": ["a.com", "b.com"]},
                                       {"column": "MME_ID", "operator": "eq", "value": "5"}]
    good = {"source": {"table": "T"}, "select": [{"column": "A"}], "aggregations": [{"function": "sum", "column": "B", "alias": "s"}],
            "group_by": ["A"], "filters": {"all": [{"column": "T", "operator": "between", "value_from": 1, "value_to": 2}]},
            "partition_scope": {"kind": "time_range", "column": "T", "from": "a", "to": "b"}}
    assert normalize(good) == (good, [])


def test_q4_sql_time_function_in_group_by_becomes_bucket() -> None:
    fixed, notes = normalize({"group_by": ["DATE_FORMAT(EVENT_TIME, '%Y-%m-%d %H')"], "source": {"table": "T"},
                              "aggregations": [{"function": "sum", "column": "FAIL_SUBS", "alias": "f"}]})
    assert fixed["group_by"] == [{"column": "EVENT_TIME", "bucket": "hour", "alias": "HOUR"}] and notes
    assert normalize({"group_by": ["HOUR(EVENT_TIME)"], "select": [{"column": "EVENT_TIME"}]})[0] == {
        "group_by": [{"column": "EVENT_TIME", "bucket": "hour", "alias": "HOUR"}]}
