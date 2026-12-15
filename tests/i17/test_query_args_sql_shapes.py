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


def test_26b_select_of_aggregation_alias_is_dropped() -> None:
    """서버 26b 재실측(2026-12-14) Q2·Q7 — select 에 집계 별칭을 넣어 UNKNOWN_COLUMN 으로 5번 거부됐다."""
    args = {"aggregations": [{"function": "sum", "column": "ATTEMPT", "alias": "TOTAL_ATTEMPT"},
                             {"function": "sum", "column": "SUCCESS", "alias": "TOTAL_SUCCESS"}],
            "partition_scope": {"kind": "time_range", "column": "EVENT_TIME",
                                "from": "2026-12-10 17:09:00", "to": "2026-12-10 17:10:00"},
            "select": ["TOTAL_ATTEMPT", "TOTAL_SUCCESS"], "source": {"table": "PM_COR_LTE_CALL_1M"}}
    fixed, notes = normalize(args)
    assert "select" not in fixed
    assert any("별칭" in note for note in notes)


def test_26b_raw_select_of_bucketed_column_is_dropped() -> None:
    """서버 26b 재실측 Q4 — 시간 버킷으로 묶은 EVENT_TIME 을 select 에 raw 로 두어 INVALID_QUERY_SPEC 5번."""
    args = {"aggregations": [{"function": "sum", "column": "FAIL_SUBS", "alias": "total_fail_subs"}],
            "group_by": [{"alias": "hour_of_day", "bucket": "hour", "column": "EVENT_TIME"}],
            "partition_scope": {"kind": "time_range", "column": "EVENT_TIME",
                                "from": "2026-12-10 14:00:00", "to": "2026-12-10 17:59:59"},
            "select": ["EVENT_TIME"], "source": {"table": "PM_COR_LTE_CALL_1M"}}
    fixed, _ = normalize(args)
    assert "select" not in fixed
    assert fixed["group_by"] == [{"alias": "hour_of_day", "bucket": "hour", "column": "EVENT_TIME"}]


def test_26b_partition_scope_without_kind_becomes_time_range() -> None:
    """서버 26b 재실측 Q2 — column·from·to 는 있는데 kind 만 빠져 거부됐다."""
    fixed, notes = normalize({"aggregations": [{"function": "sum", "column": "ATTEMPT", "alias": "a"}],
                              "partition_scope": {"column": "EVENT_TIME", "from": "2026-12-10 15:00:00",
                                                  "to": "2026-12-10 15:59:59"},
                              "source": {"table": "PM_COR_LTE_CALL_1M"}})
    assert fixed["partition_scope"]["kind"] == "time_range" and notes


def test_d4_grouped_limit_without_order_gets_desc_order() -> None:
    """로컬 12b D4 Q5 — group_by ENB_ID + limit 3 에 order_by 가 없어 아무 3곳이 왔다."""
    fixed, notes = normalize({"aggregations": [{"alias": "fail_subs_sum", "column": "FAIL_SUBS", "function": "sum"}],
                              "group_by": ["ENB_ID"], "limit": 3, "source": {"table": "PM_COR_LTE_CALL_1M"}})
    assert fixed["order_by"] == [{"column": "fail_subs_sum", "direction": "desc"}] and notes
    untouched, _ = normalize({"aggregations": [{"alias": "n", "function": "count"}], "group_by": ["ENB_ID"], "limit": 3,
                              "order_by": [{"column": "n", "direction": "asc"}], "source": {"table": "T"}})
    assert untouched["order_by"] == [{"column": "n", "direction": "asc"}]


def test_d5_grouped_by_non_time_column_gets_desc_order_but_time_trend_is_untouched() -> None:
    """로컬 12b D5 Q5 — group_by ENB_ID 에 정렬·limit 이 없어 1000+ 행의 앞 20행에서 상위 3 을 골랐다."""
    keys = {"PM_COR_LTE_CALL_1M": ["EVENT_TIME"]}
    base = {"aggregations": [{"alias": "TOTAL_FAIL_SUBS", "column": "FAIL_SUBS", "function": "sum"}],
            "partition_scope": {"kind": "time_range", "column": "EVENT_TIME", "from": "a", "to": "b"},
            "source": {"table": "PM_COR_LTE_CALL_1M"}}
    fixed, _ = normalize({**base, "group_by": ["ENB_ID"], "select": ["ENB_ID"]}, keys)
    assert fixed["order_by"] == [{"column": "TOTAL_FAIL_SUBS", "direction": "desc"}]
    trend, _ = normalize({**base, "group_by": ["EVENT_TIME"]}, keys)
    assert "order_by" not in trend


def test_server_q4_bucket_name_used_as_group_by_column() -> None:
    """서버 배포본 실측(2026-12-14) Q4 — group_by 에 "hour_bucket"·"hour_of_day" 를 열처럼 넣어 UNKNOWN_COLUMN 5회."""
    keys = {"PM_COR_LTE_CALL_1M": ["EVENT_TIME"]}
    cols = {"PM_COR_LTE_CALL_1M": {"EVENT_TIME", "FAIL_SUBS", "ENB_ID", "HO_CNT"}}
    base = {"aggregations": [{"alias": "s", "column": "FAIL_SUBS", "function": "sum"}],
            "source": {"table": "PM_COR_LTE_CALL_1M"}}
    for name in ("hour_bucket", "hour_of_day"):
        fixed, notes = normalize({**base, "group_by": [name], "select": [name]}, keys, cols)
        assert fixed["group_by"] == [{"column": "EVENT_TIME", "bucket": "hour", "alias": name}]
        assert "select" not in fixed and notes
    # 진짜 열이면 두고, 열 목록을 못 봤으면 두지 않는다(추측 금지)
    real, _ = normalize({**base, "group_by": ["ENB_ID"]}, keys, cols)
    assert real["group_by"] == ["ENB_ID"]
    unseen, _ = normalize({**base, "group_by": ["hour_bucket"]}, keys, None)
    assert unseen["group_by"] == ["hour_bucket"]


def test_server_q4_bucket_item_in_select_moves_to_group_by() -> None:
    """서버 배포본 실측 Q4 첫 호출 — select 에 bucket 을 붙여 schema_validation_failed."""
    fixed, _ = normalize({"aggregations": [{"alias": "s", "column": "FAIL_SUBS", "function": "sum"}],
                          "select": [{"column": "EVENT_TIME", "bucket": "hour", "alias": "hour_bucket"}],
                          "group_by": ["hour_bucket"], "source": {"table": "T"}})
    assert fixed["group_by"] == [{"column": "EVENT_TIME", "bucket": "hour", "alias": "hour_bucket"}]
    assert "select" not in fixed


def test_server_r4_time_function_select_and_order_by_shapes() -> None:
    """서버 배포본 재측정(2026-12-14) — 첫 query 가 매번 INVALID_TOOL_ARGUMENTS 로 한 바퀴 돌았다."""
    fixed, _ = normalize({"aggregations": [{"alias": "s", "column": "FAIL_SUBS", "function": "sum"}],
                          "select": ["HOUR(EVENT_TIME) as hour_of_day"], "group_by": ["HOUR(EVENT_TIME)"],
                          "source": {"table": "T"}})
    assert fixed["group_by"] == [{"column": "EVENT_TIME", "bucket": "hour", "alias": "hour_of_day"}]
    assert "select" not in fixed
    fn, _ = normalize({"aggregations": [{"alias": "s", "column": "X", "function": "sum"}],
                       "group_by": [{"column": "EVENT_TIME", "function": "hour"}], "source": {"table": "T"}})
    assert fn["group_by"] == [{"column": "EVENT_TIME", "bucket": "hour", "alias": "HOUR"}]
    order, _ = normalize({"aggregations": [{"alias": "s", "column": "X", "function": "sum"}], "group_by": ["ENB_ID"],
                          "order_by": [{"alias": "s", "direction": "DESC"}], "limit": 3, "table": "T"})
    assert order["order_by"] == [{"column": "s", "direction": "desc"}] and order["source"] == {"table": "T"}


def test_server_r4_sql_aggregate_in_select_duplicating_aggregations() -> None:
    fixed, _ = normalize({"source": {"table": "T"}, "select": ["SUM(ATTEMPT) as ATTEMPT"],
                          "aggregations": [{"function": "sum", "column": "ATTEMPT", "alias": "ATTEMPT"}]})
    assert fixed["aggregations"] == [{"function": "sum", "column": "ATTEMPT", "alias": "ATTEMPT"}] and "select" not in fixed


def test_raw_rows_star_or_missing_select_expands_to_known_columns() -> None:
    """「테이블 데이터 보여줘」(2026-12-15) — select *·select 생략·limit "20" 이 모두 거부됐다."""
    cols = {"T": dict.fromkeys(["EVENT_TIME", "ENB_ID"] + [f"C{i}" for i in range(30)])}
    for select in ({"select": ["*"]}, {"select": "*"}, {"select": [{"column": "*"}]}, {}):
        fixed, notes = normalize({"source": {"table": "T"}, "limit": "20", **select}, {"T": ["EVENT_TIME"]}, cols)
        assert [c["column"] for c in fixed["select"]][:3] == ["EVENT_TIME", "ENB_ID", "C0"] and len(fixed["select"]) == 12
        assert fixed["limit"] == 20 and any("C29" in note for note in notes)
    # 열을 골랐거나 집계면 그대로, 열 목록을 못 봤으면 추측하지 않는다
    picked, _ = normalize({"source": {"table": "T"}, "select": ["ENB_ID"]}, None, cols)
    assert picked["select"] == [{"column": "ENB_ID"}]
    total, _ = normalize({"source": {"table": "T"}, "aggregations": [{"function": "count", "alias": "n"}]}, None, cols)
    assert "select" not in total
    unseen, _ = normalize({"source": {"table": "U"}, "select": ["*"]}, None, cols)
    assert unseen["select"] == ["*"]
