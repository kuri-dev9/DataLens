"""QueryForge `query` 인자 — 작은 모델이 반복해서 틀리는 모양을 고치고, 못 고치면 바른 모양을 알린다 (2026-11-08).

## 왜 생겼나

graphio 일반 질의에서 gemma4:12b 가 `query` 인자를 같은 자리에서 거듭 틀렸다. 에스터 재현
(18번 사건 "기지국별 영향 통계")에서 도구를 7번 부르다 `DL_AGENT_LIMIT` 으로 멈췄고 134초가
걸렸다. 틀린 모양은 매번 같았다 —

  filters          조건 목록을 `all` 로 감싸지 않음 (목록 그대로 · 조건 하나를 그대로)
  in / not_in      `values` 배열 대신 `value` 에 목록을 담음
  group_by         열 이름 문자열 대신 `{alias, column}` 객체
  partition_scope  `column` 이 빠짐

검증 오류만 돌려주면 anyOf 스키마라 "is not valid under any of the given schemas" 수준이고
기대 스키마가 400자를 넘어 생략된다 — 모델은 무엇을 고칠지 모른 채 다시 추측한다.

## 무엇을 하나

1. **고쳐도 뜻이 같은 모양만 서버에서 고친다**(`normalize`). 위 넷 중 앞의 셋이다.
   * 조건 목록 · 조건 하나 → `{"all": [...]}` — AND 로 묶는 것 외의 해석이 없다
   * `in`/`not_in` 의 `value` → `values` (스칼라면 한 원소 목록)
   * `group_by` 의 `{column}` 또는 `{column, alias}`(bucket 없음) → `"column"` — 시간 버킷이 아닌
     객체는 열 하나를 뜻할 수밖에 없다. alias 는 버린다: 문자열 group_by 에는 별칭 자리가 없다
2. **뜻을 추측해야 하는 것은 고치지 않는다.** `partition_scope.column` 은 파티션 키를 알아야
   채울 수 있고, 시간 창을 넓히거나 좁히는 것도 모델의 결정이다. 대신 검증 오류에 그 자리의
   바른 모양을 붙인다(`shape_hint`).

QueryForge 가 실행 단계에서 거절한 경우(`INVALID_QUERY_SPEC` · `details.path`)에도 같은 문장을 붙인다 —
`select`·`aggregations` 가 둘 다 없는 호출은 스키마로는 통과하고 QueryForge 에서만 걸린다.

고친 내역은 호출 로그와 화면 이벤트에 남긴다 — 서버가 인자를 바꾼 사실이 감춰지면 안 된다.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import Any

# 검증 오류가 난 최상위 인자별 바른 모양. 도구 오류 응답에만 실린다(시스템 프롬프트가 아니다).
_SHAPES: dict[str, str] = {
    "filters": (
        'filters 는 {"all":[조건,...]} 이다. 조건: {"column":"C","operator":"eq","value":"x"} · '
        '{"column":"C","operator":"in","values":["a","b"]} (in/not_in 은 values 배열) · '
        '{"column":"T","operator":"between","value_from":"…","value_to":"…"}. 문자열 열에는 문자열 값을 준다'
    ),
    "group_by": (
        'group_by 는 열 이름 문자열 목록이다: ["C1","C2"]. 시간 버킷만 객체다: '
        '{"column":"T","bucket":"minute|hour|day|month","alias":"t"}'
    ),
    "partition_scope": (
        'partition_scope 는 {"kind":"time_range","column":"<partition.keys 의 시간 열>","from":"YYYY-MM-DD HH:MM:SS",'
        '"to":"YYYY-MM-DD HH:MM:SS","inclusive_end":false} 이다. column 은 schema describe_table 의 partition.keys 에서 고른다'
    ),
    "aggregations": (
        'aggregations 는 [{"function":"count","alias":"n"},{"function":"sum","column":"C","alias":"s"}] 모양이다. '
        "alias 는 반드시 준다. 비율(성공률 등)은 도구가 받으면 "
        '{"function":"ratio_pct","numerator":"S","denominator":"A","alias":"R"} 로 만든다. 열 자리에는 열 이름 하나만 적는다 — '
        '두 합계의 차(A - B)는 {"function":"sum","column":"A","minus":"B","alias":"D"}, 뺀 값의 비율은 ratio_pct 에 "numerator_minus":"B" 를 더한다'
    ),
    "order_by": 'order_by 는 [{"column":"열 또는 집계 alias","direction":"asc|desc"}] 이다. 가장 낮은 것은 asc, 가장 높은 것은 desc',
    "select": (
        'select 는 [{"column":"C"}] 모양이다. select 와 aggregations 중 하나는 반드시 준다(둘 다 없으면 거절된다). '
        "집계와 함께면 select 의 열은 group_by 에도 있어야 한다"
    ),
}


def shape_hint(error_paths: list[str]) -> str | None:
    """검증 오류가 난 최상위 인자들의 바른 모양. 해당 없으면 None."""
    keys: list[str] = []
    for path in error_paths:
        head = path.split("/", 1)[0]
        if head in _SHAPES and head not in keys:
            keys.append(head)
    if not keys:
        return None
    return " || ".join(_SHAPES[key] for key in keys)


def normalize(
    arguments: Any,
    partition_keys: dict[str, list[str]] | None = None,
    table_columns: dict[str, set[str]] | None = None,
    rank: str = "desc",
) -> tuple[Any, list[str]]:
    """뜻이 바뀌지 않는 모양 고침만 한다. (고친 인자, 고친 내역) — 고칠 것이 없으면 내역이 빈다.

    ``partition_keys`` — 이번 턴에 `schema` 로 본 표의 파티션 키(표 → 키 목록). 있으면 아래 두 가지도 고친다.
    ``rank`` — 빠진 order_by 를 채울 방향. 질문이 가장 낮은 쪽을 물으면 부르는 쪽이 ``asc`` 를 준다(ADR-044).
    """
    if not isinstance(arguments, dict):
        return arguments, []
    fixed = deepcopy(arguments)
    notes: list[str] = []

    # time_range 에 column 이 빠진 경우(2026-11-10 · graphio 16번) — 표의 파티션 키가 **하나뿐**이면 그 키다.
    # 여럿이거나 이번 턴에 표를 보지 않았으면 고치지 않는다(지금처럼 거부되어 모델이 고친다)
    scope = fixed.get("partition_scope")
    source = fixed.get("source")
    table = source.get("table") if isinstance(source, dict) else None
    keys = (partition_keys or {}).get(str(table)) if table else None
    if (isinstance(scope, dict) and scope.get("kind") == "time_range" and not scope.get("column")
            and isinstance(keys, list) and len(keys) == 1):
        scope["column"] = keys[0]
        notes.append(f"partition_scope/column: 빠짐 → 표 {table} 의 파티션 키 {keys[0]}")

    word = "오름차순" if rank == "asc" else "내림차순"
    _fix_condition_words(fixed, (table_columns or {}).get(str(table)) if table else None, notes)
    _fix_scope_in_filters(fixed, keys, notes)
    _fix_differences(fixed, notes)
    _fix_plain_groups(fixed, (table_columns or {}).get(str(table)) if table else None, notes)
    _fix_sql_shapes(fixed, notes, rank)
    _fix_bucket_alias(fixed, keys, (table_columns or {}).get(str(table)) if table else None, notes)
    _fix_raw_rows(fixed, table_columns or {}, notes)

    # 시간 아닌 열로 묶은 집계에 order_by 가 없으면 첫 집계값 내림차순 (로컬 12b D5 Q5 — 정렬 없는 1000+ 행의 앞
    # 20행에서 상위 3 을 골랐다). 행 집합은 같고 순서만 정해진다. 파티션 키(시간 열)로 묶은 추이는 건드리지 않는다
    aggregations = [a for a in fixed.get("aggregations") or () if isinstance(a, dict) and a.get("alias")]
    group_by = fixed.get("group_by")
    if (isinstance(group_by, list) and group_by and aggregations and not fixed.get("order_by") and isinstance(keys, list)
            and all(isinstance(g, str) and g not in keys for g in group_by)):
        fixed["order_by"] = [{"column": aggregations[0]["alias"], "direction": rank}]
        notes.append(f"order_by: 빠짐 → {aggregations[0]['alias']} {word}({'작은' if rank == 'asc' else '큰'} 묶음부터 보이게)")

    filters = fixed.get("filters")
    if isinstance(filters, list):
        fixed["filters"] = {"all": filters}
        notes.append("filters: 목록 → {all: 목록}")
    elif isinstance(filters, dict) and "operator" in filters and "column" in filters:
        fixed["filters"] = {"all": [filters]}
        notes.append("filters: 조건 하나 → {all: [조건]}")
    group = fixed.get("filters")
    if isinstance(group, dict):
        conditions = group.get("all")
        if isinstance(conditions, list):
            _fix_conditions(conditions, "filters/all", notes)
        any_groups = group.get("any_groups")
        if isinstance(any_groups, list):
            for index, inner in enumerate(any_groups):
                if isinstance(inner, list):
                    _fix_conditions(inner, f"filters/any_groups/{index}", notes)

    for index, item in enumerate(fixed.get("aggregations") or ()):
        if isinstance(item, dict) and isinstance(item.get("where"), dict):
            _fix_in(item["where"], f"aggregations/{index}/where", notes)

    group_by = fixed.get("group_by")
    if isinstance(group_by, str):
        fixed["group_by"] = [group_by]
        notes.append("group_by: 문자열 → [문자열]")
    elif isinstance(group_by, list):
        for index, item in enumerate(group_by):
            if (
                isinstance(item, dict)
                and isinstance(item.get("column"), str)
                and "bucket" not in item
                and set(item) <= {"column", "alias"}
            ):
                group_by[index] = item["column"]
                notes.append(f"group_by/{index}: {{column}} 객체 → 열 이름 문자열")
    # 집계와 함께 보낸 select 열 중 **eq 거름으로 값이 하나로 고정된 열**은 뺀다(2026-11-10 · graphio 16번).
    # QueryForge 는 group_by 에 없는 select 열을 거부한다(INVALID_QUERY_SPEC). 값이 하나인 열은 결과 행을
    # 바꾸지 않으니 빼도 뜻이 같다. 고정되지 않은 열은 group_by 로 옮기면 합계가 분해로 바뀌어 뜻이 달라지므로 둔다
    if fixed.get("aggregations") and isinstance(fixed.get("select"), list):
        grouped = {g for g in fixed.get("group_by") or () if isinstance(g, str)}
        pinned = {c.get("column") for c in ((fixed.get("filters") or {}).get("all") or ())
                  if isinstance(c, dict) and c.get("operator") == "eq"} if isinstance(fixed.get("filters"), dict) else set()
        # group_by 가 없는 합계에서 **집계 대상 열 자체**를 select 에 둔 것도 뺀다(2026-11-10 · graphio 16번
        # `sum(ATTEMPT)` + `select ATTEMPT` · 맥스 재현 10회 중 5회). 결과가 한 행 합계라 같은 열의 raw 값을 함께
        # 고를 방법이 없고 QueryForge 가 거부한다. group_by 가 있으면 뜻이 모호해 두고 거부·hint 에 맡긴다
        agg_cols = set() if grouped else {a.get("column") for a in fixed["aggregations"] if isinstance(a, dict)}
        keep = []
        for item in fixed["select"]:
            col = item.get("column") if isinstance(item, dict) else None
            if col and col not in grouped and col in pinned:
                notes.append(f"select: {col} 는 eq 거름으로 고정된 열이라 집계와 함께 빼냄")
                continue
            if col and col in agg_cols:
                notes.append(f"select: {col} 는 집계 대상 열이라 group_by 없는 합계에서 빼냄")
                continue
            keep.append(item)
        if len(keep) != len(fixed["select"]):
            if keep:
                fixed["select"] = keep
            else:
                fixed.pop("select")
    return fixed, notes


_SQL_AGGREGATE = re.compile(r"^\s*(sum|count|mean|avg|min|max|stddev|variance)\s*\(\s*([A-Za-z_][A-Za-z0-9_]*|\*)\s*\)\s*(?:as\s+([A-Za-z_][A-Za-z0-9_]*))?\s*$", re.I)
_RANGE_OPERATORS = {"between"}

_NAME = r"((?:[A-Za-z_]\w*\.)?[A-Za-z_]\w*)"
#: 두 합계의 차 — `A - B` · `t.A - t.B` · `SUM(A) - SUM(B)` · `SUM(A - B)`. 셋 이상이나 다른 셈은 읽지 않는다
_DIFFERENCES = (re.compile(rf"^\s*{_NAME}\s*[-−]\s*{_NAME}\s*(?:as\s+(\w+)\s*)?$", re.I),
                re.compile(rf"^\s*sum\s*\(\s*{_NAME}\s*\)\s*[-−]\s*sum\s*\(\s*{_NAME}\s*\)\s*(?:as\s+(\w+)\s*)?$", re.I),
                re.compile(rf"^\s*sum\s*\(\s*{_NAME}\s*[-−]\s*{_NAME}\s*\)\s*(?:as\s+(\w+)\s*)?$", re.I))


def _difference(text: Any) -> tuple[str, str, str | None] | None:
    for pattern in _DIFFERENCES if isinstance(text, str) else ():
        match = pattern.match(text)
        if match:
            return match.group(1), match.group(2), match.group(3)
    return None


def _fix_differences(fixed: dict[str, Any], notes: list[str]) -> None:
    """열 자리에 적은 뺄셈을 `minus` 로 — 도구가 받는 셈은 그 모양 하나인데, 식을 그대로 적어 거절되기를 되풀이했다.

    합계의 차만이다. 평균·최댓값의 차는 줄마다 뺀 것과 뜻이 달라 두고 거절에 맡긴다."""
    def name(column: str) -> str:
        return column if fixed.get("joins") else column.rsplit(".", 1)[-1]

    aggregations = fixed.get("aggregations")
    written: dict[tuple[str, str], str] = {}
    for index, item in enumerate(aggregations if isinstance(aggregations, list) else ()):
        if not isinstance(item, dict):
            continue
        for key, minus in (("column", "minus"), ("numerator", "numerator_minus")):
            found = _difference(item.get(key))
            if found is None or item.get(minus) or (key == "column" and str(item.get("function") or "sum").lower() != "sum"):
                continue
            text = item[key]
            item[key], item[minus] = name(found[0]), name(found[1])
            if key == "column":
                item["function"] = "sum"
                item.setdefault("alias", found[2] or f"{item[key]}_MINUS_{item[minus]}")
                written[(item[key], item[minus])] = item["alias"]
            notes.append(f"aggregations/{index}/{key}: {text!r} → {key} {item[key]} · {minus} {item[minus]}")
    select = fixed.get("select")
    if isinstance(select, list):
        kept = []
        for item in select:
            text = item.get("column") if isinstance(item, dict) else item
            found = _difference(text)
            if found is None or "sum" not in str(text).lower():
                kept.append(item)
                continue
            alias = found[2] or (item.get("alias") if isinstance(item, dict) else None) or f"{name(found[0])}_MINUS_{name(found[1])}"
            fixed["aggregations"] = [*(fixed.get("aggregations") or ()),
                                     {"function": "sum", "column": name(found[0]), "minus": name(found[1]), "alias": alias}]
            written[(name(found[0]), name(found[1]))] = alias
            notes.append(f"select: {text!r} → aggregations 의 minus")
        if len(kept) != len(select):
            fixed["select"] = kept
            if not kept:
                fixed.pop("select")
    # 정렬 · 조건 자리에 적은 뺄셈 — 같은 셈이 없으면 만들어 그 이름을 쓴다. 묶지 않은 조회의 식은 뜻이 줄마다라 두고 본다
    for part, key in (("order_by", "column"), ("having", "alias"), ("having", "column")):
        for item in fixed.get(part) if isinstance(fixed.get(part), list) else ():
            found = _difference(item.get(key)) if isinstance(item, dict) else None
            if not found:
                continue
            pair = (name(found[0]), name(found[1]))
            if pair not in written:
                same = next((a["alias"] for a in fixed.get("aggregations") or () if isinstance(a, dict) and a.get("function") == "sum"
                             and a.get("alias") and (a.get("column"), a.get("minus")) == pair), None)
                if same is None and not fixed.get("group_by"):
                    continue
                written[pair] = same or f"{pair[0]}_MINUS_{pair[1]}"
                if same is None:
                    fixed["aggregations"] = [*(fixed.get("aggregations") or ()),
                                             {"function": "sum", "column": pair[0], "minus": pair[1], "alias": written[pair]}]
            notes.append(f"{part}: {item[key]!r} → 집계 {written[pair]}")
            item.pop(key)
            item["alias" if part == "having" else "column"] = written[pair]


_NOT_EACH = r"(?<!특)(?<!식)(?<!구)(?<!차)(?<!이)"
_EACH = re.compile(rf"[가-힣A-Za-z)\]]{_NOT_EACH}별(?=로|\s|[,.·의은는을이?]|$)|마다|각각|ごと|(?<![特識区個])別(?=[にの、,\s]|$)|それぞれ|\bper\b|\beach\b", re.I)


def fix_selected(question: str, arguments: Any, partition_keys: dict[str, list[str]], ranked: bool) -> list[str]:
    """묶는 열 없이 합계와 함께 고른 열 — 도구가 거절하고, 모델은 같은 조회를 그대로 되풀이했다.

    질문이 「별 · 마다 · 순위」면 묶는 열이고, 아니면 한 줄짜리 합계라 뺀다. 뺀 것은 내역으로 결과에 남는다."""
    if not isinstance(arguments, dict) or not arguments.get("aggregations") or arguments.get("group_by"):
        return []
    select = arguments.get("select")
    names = [i.get("column") if isinstance(i, dict) else i for i in select] if isinstance(select, list) else []
    if not names or not all(isinstance(n, str) and re.fullmatch(_NAME, n) for n in names):
        return []
    source = arguments.get("source")
    keys = partition_keys.get(str(source.get("table"))) or [] if isinstance(source, dict) else []
    scope = arguments.get("partition_scope")
    times = {*keys, scope.get("column") if isinstance(scope, dict) else None}
    grouped = [n for n in names if n.rsplit(".", 1)[-1] not in times]
    if ranked or _EACH.search(question):
        if len(grouped) != len(names):
            return []  # 시각 열은 무엇으로 묶을지(시간 · 일) 질문을 읽어야 안다
        arguments["group_by"] = list(dict.fromkeys(names))
        return [f"group_by: 질문이 나눠서 묻는 {', '.join(names)} 로 묶음(select 에만 있었다)"]
    arguments.pop("select")
    order = arguments.get("order_by")
    if isinstance(order, list):
        order = [o for o in order if not (isinstance(o, dict) and o.get("column") in names)]
        arguments["order_by"] = order
        if not order:
            arguments.pop("order_by")
    return [f"select: {', '.join(names)} 는 묶는 열이 아니라 빼고 전체 합계로 조회함 — 나눠 보려면 group_by 에 넣는다"]


def signature(arguments: Any) -> str:
    return json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=str)


def sample(arguments: Any, columns: Any = None, keys: list[str] | None = None) -> dict[str, Any] | None:
    """거절된 조회에서 받을 수 있는 조각만 모은 본보기. 모델이 적은 표 · 열 · 기간만 쓰고 새로 지어내지 않는다."""
    fixed, _ = normalize(arguments)
    if not isinstance(fixed, dict) or not isinstance(fixed.get("source"), dict) or not fixed["source"].get("table"):
        return None
    known = set(columns or ())

    def usable(name: Any) -> bool:
        return isinstance(name, str) and bool(re.fullmatch(_NAME, name)) and (not known or name.rsplit(".", 1)[-1] in known)

    out: dict[str, Any] = {"source": {"table": fixed["source"]["table"]}}
    scope = fixed.get("partition_scope")
    if isinstance(scope, dict) and scope.get("from") and scope.get("to"):
        out["partition_scope"] = {"kind": "time_range", "column": scope.get("column") or (keys or ["<partition.keys 의 시간 열>"])[0],
                                  "from": scope["from"], "to": scope["to"]}
    elif isinstance(scope, dict) and scope.get("kind") == "not_partitioned":
        out["partition_scope"] = {"kind": "not_partitioned"}
    aggregations = []
    for item in fixed.get("aggregations") if isinstance(fixed.get("aggregations"), list) else ():
        parts = [item[k] for k in ("column", "minus", "numerator", "numerator_minus", "denominator") if item.get(k)] if isinstance(item, dict) else []
        if isinstance(item, dict) and item.get("function") and item.get("alias") and all(usable(p) for p in parts) and (parts or item["function"] == "count"):
            aggregations.append({k: item[k] for k in ("function", "column", "minus", "numerator", "numerator_minus", "denominator", "alias") if item.get(k)})
    names = [i.get("column") if isinstance(i, dict) else i for i in fixed.get("select") or () ] if isinstance(fixed.get("select"), list) else []
    if aggregations:
        out["aggregations"] = aggregations
        group = [g for g in fixed.get("group_by") or () if usable(g) or (isinstance(g, dict) and g.get("bucket") and usable(g.get("column")))]
        time = (out.get("partition_scope") or {}).get("column")
        group += [n for n in names if usable(n) and n not in group and n != time]
        if group:
            out["group_by"] = group
    elif [n for n in names if usable(n)]:
        out["select"] = [{"column": n} for n in names if usable(n)]
    else:
        return None
    filters = fixed.get("filters")
    conditions = [c for c in filters.get("all") or () if isinstance(c, dict) and usable(c.get("column")) and c.get("operator")] if isinstance(filters, dict) else []
    if conditions:
        out["filters"] = {"all": conditions}
    aliases = {a["alias"] for a in aggregations}
    order = [o for o in fixed.get("order_by") or () if isinstance(o, dict) and o.get("column") in aliases] if isinstance(fixed.get("order_by"), list) else []
    if order:
        out["order_by"] = order
    if isinstance(fixed.get("limit"), int):
        out["limit"] = fixed["limit"]
    return out if signature(out) != signature(arguments) else None


def _fix_plain_groups(fixed: dict[str, Any], columns: Any, notes: list[str]) -> None:
    """group_by 에 열 하나를 객체로 적은 것 → 열 이름 (ADR-049). 뜻이 하나뿐인 모양만 고친다.

    · {"alias": C} — C 가 표의 열이거나 select 에 있는 열일 때
    · {"column": C, "type": "GROUPING"} — 덧붙인 말이 시간 단위가 아닐 때
    · {"column": C, "bucket": "hour"} — 표 정의에서 본 C 의 형식이 날짜·시각이 아닐 때(그런 묶음은 없다)
    """
    group_by, select = fixed.get("group_by"), fixed.get("select")
    if not isinstance(group_by, list):
        return
    types = columns if isinstance(columns, dict) else {}
    chosen = [c.get("column") if isinstance(c, dict) else c for c in select] if isinstance(select, list) else []
    for index, item in enumerate(group_by):
        if not isinstance(item, dict):
            continue
        name, extra = item.get("column"), {k: v for k, v in item.items() if k not in ("column", "alias")}
        if name is None and set(item) == {"alias"} and (item["alias"] in types or item["alias"] in chosen):
            name = item["alias"]
        elif not isinstance(name, str):
            continue
        elif item.get("bucket"):
            kind = str(types.get(name) or "").lower()
            if not kind or kind.startswith(("date", "time")):
                continue
        elif not extra or not set(extra) <= {"type", "kind"} or any(not isinstance(v, str) or _unit_of(v) for v in extra.values()):
            continue
        group_by[index] = name
        if name not in chosen:
            fixed["select"] = [*(fixed["select"] if isinstance(fixed.get("select"), list) else []), {"column": name}]
            chosen.append(name)
        notes.append(f"group_by/{index}: {item} → 열 이름 {name}")


def _fix_sql_shapes(fixed: dict[str, Any], notes: list[str], rank: str = "desc") -> None:
    """SQL 버릇으로 쓴 모양을 QuerySpec 으로 — 뜻이 하나뿐인 것만 (ADR-042 재실측 2026-12-14).

    규칙을 받지 않고 바로 부른 query 가 이 모양으로 거부되고, 고치다가 복구 예산(5)을 다 써 도구 한도로 끝났다
    (Q4·Q5·Q7). 집계 함수 대문자 · select 의 "열" 문자열 · "SUM(X) as y" · 열 이름을 키로 쓴 filters/partition_scope.
    """
    # 0) 시간 묶음을 다른 낱말로 적은 것 — {"field":T,"format":"yyyy-MM-dd HH"}·{"column":T,"interval":"1h"} → 버킷 (ADR-045)
    _fix_bucket_words(fixed, notes)
    # 1) aggregations 의 function 대문자 → 소문자 ("SUM" 과 "sum" 은 같은 뜻)
    for index, item in enumerate(fixed.get("aggregations") or ()):
        if isinstance(item, dict) and isinstance(item.get("function"), str) and item["function"] != item["function"].lower():
            notes.append(f"aggregations/{index}/function: {item['function']} → {item['function'].lower()}")
            item["function"] = item["function"].lower()
    # 2) select 의 문자열 — 열 이름은 {"column"}, "SUM(X) as y" 는 aggregations 로
    select = fixed.get("select")
    if isinstance(select, list) and any(isinstance(item, str) for item in select):
        kept: list[Any] = []
        for item in select:
            if not isinstance(item, str):
                kept.append(item)
                continue
            match = _SQL_AGGREGATE.match(item)
            if match:
                function, column, alias = match.group(1).lower(), match.group(2), match.group(3)
                function = "mean" if function == "avg" else function
                aggregation: dict[str, Any] = {"function": function, "alias": alias or f"{function}_{column}".replace("*", "all")}
                if column != "*":
                    aggregation["column"] = column
                existing = fixed.setdefault("aggregations", [])
                if any(isinstance(a, dict) and (a.get("alias") == aggregation["alias"]
                       or (a.get("function") == function and a.get("column") == aggregation.get("column"))) for a in existing):
                    # aggregations 에 이미 같은 집계가 있다 — select 에 SQL 로 한 번 더 적은 것이라 뺀다(별칭 중복 거부 방지)
                    notes.append(f"select: {item!r} 는 aggregations 에 이미 있어 빼냄")
                else:
                    existing.append(aggregation)
                    notes.append(f"select: {item!r} → aggregations {aggregation}")
            elif _select_time_bucket(item):
                bucket = _select_time_bucket(item)
                group_by = fixed.get("group_by") if isinstance(fixed.get("group_by"), list) else []
                # 같은 열·단위를 SQL 식으로 group_by 에도 적었으면 그 항목을 이 버킷으로 바꾼다(중복 묶음 방지)
                group_by = [g for g in group_by if not (isinstance(g, str) and (_sql_time_bucket(g) or {}).get("column") == bucket["column"]
                                                        and (_sql_time_bucket(g) or {}).get("bucket") == bucket["bucket"])]
                group_by.append(bucket)
                fixed["group_by"] = group_by
                notes.append(f"select: {item!r} → group_by 버킷 {bucket}")
            elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", item.strip()):
                kept.append({"column": item.strip()})
                notes.append(f"select: {item!r} → {{column}}")
            else:
                kept.append(item)
        if kept:
            fixed["select"] = kept
        else:
            fixed.pop("select")
    # 2b) group_by 의 SQL 시간 함수 → 시간 버킷 (DATE_FORMAT(T,'%Y-%m-%d %H') · HOUR(T) · DATE(T)) — Q4 UNKNOWN_COLUMN
    group_by = fixed.get("group_by")
    if isinstance(group_by, list):
        for index, item in enumerate(group_by):
            bucket = _sql_time_bucket(item) if isinstance(item, str) else None
            if bucket:
                group_by[index] = bucket
                notes.append(f"group_by/{index}: {item!r} → 시간 버킷 {bucket['bucket']}")
                # 버킷에 쓴 원본 열을 select 에 두면 거부된다 — 같은 열은 뺀다
                if isinstance(fixed.get("select"), list):
                    fixed["select"] = [c for c in fixed["select"] if not (isinstance(c, dict) and c.get("column") == bucket["column"])] or None
                    if fixed["select"] is None:
                        fixed.pop("select")
    # 2c) select 에서 결과에 이미 나오는 것을 뺀다 (서버 26b 재실측 2026-12-14 — 같은 거부를 5번 되풀이해 한도로 끝남)
    #     · 집계 별칭(TOTAL_ATTEMPT) — 별칭은 집계 결과의 열 이름이지 표의 열이 아니다(UNKNOWN_COLUMN)
    #     · 시간 버킷으로 묶은 원본 열(EVENT_TIME) — 버킷 별칭으로 이미 나온다(INVALID_QUERY_SPEC)
    select = fixed.get("select")
    if isinstance(select, list):
        aliases = {a.get("alias") for a in fixed.get("aggregations") or () if isinstance(a, dict) and a.get("alias")}
        bucketed = {g.get("column") for g in fixed.get("group_by") or () if isinstance(g, dict) and g.get("bucket")}
        # 버킷 별칭도 결과의 열 이름이다 — select 에 한 번 더 적으면 UNKNOWN_COLUMN 이고, 모델은 같은 것을 되풀이해 실패로 끝났다
        aliases |= {g.get("alias") or f"{g.get('column')}_{g['bucket']}" for g in fixed.get("group_by") or ()
                    if isinstance(g, dict) and g.get("bucket")}
        kept = []
        for item in select:
            col = item.get("column") if isinstance(item, dict) else None
            if col and col in aliases:
                notes.append(f"select: {col} 는 집계·시간 묶음의 별칭이라 빼냄(결과에 이미 나온다)")
            elif col and col in bucketed:
                notes.append(f"select: {col} 는 시간 버킷으로 묶은 원본 열이라 빼냄(버킷 별칭으로 나온다)")
            else:
                kept.append(item)
        if len(kept) != len(select):
            if kept:
                fixed["select"] = kept
            else:
                fixed.pop("select")
    # 2d) partition_scope 에 column·from·to 가 다 있고 kind 만 빠짐 → time_range (그 모양은 time_range 하나뿐)
    scope = fixed.get("partition_scope")
    if isinstance(scope, dict) and "kind" not in scope and {"column", "from", "to"} <= set(scope):
        scope["kind"] = "time_range"
        notes.append("partition_scope/kind: 빠짐 → time_range")
    # 2e) 묶음 집계에 limit 만 있고 order_by 가 없음 → 첫 집계 별칭 내림차순 (로컬 12b D4 Q5 — 정렬 없이 limit 3 이라
    #     아무 3곳이 왔다). 정렬 없는 limit 은 어느 행이 올지 정해지지 않아 뜻이 없다; 「상위 N」이 이 모양의 유일한 쓰임이다
    aggregations = [a for a in fixed.get("aggregations") or () if isinstance(a, dict) and a.get("alias")]
    if fixed.get("group_by") and aggregations and fixed.get("limit") and not fixed.get("order_by"):
        fixed["order_by"] = [{"column": aggregations[0]["alias"], "direction": rank}]
        notes.append(f"order_by: 빠짐(limit 만 있음) → {aggregations[0]['alias']} {'오름차순' if rank == 'asc' else '내림차순'}")
    # 2f) group_by {"column":T,"function":"hour"} → bucket · order_by 의 대문자 방향·alias 키 · 최상위 table → source
    group_by = fixed.get("group_by")
    if isinstance(group_by, list):
        for index, item in enumerate(group_by):
            if (isinstance(item, dict) and "bucket" not in item and isinstance(item.get("function"), str)
                    and item["function"].lower() in ("minute", "hour", "day", "date", "month") and item.get("column")):
                unit = "day" if item["function"].lower() == "date" else item["function"].lower()
                group_by[index] = {"column": item["column"], "bucket": unit, "alias": item.get("alias") or unit.upper()}
                notes.append(f"group_by/{index}: function {item['function']} → bucket {unit}")
    order_by = fixed.get("order_by")
    if isinstance(order_by, list):
        for index, item in enumerate(order_by):
            if isinstance(item, str):
                order_by[index] = item = {"column": item}
                notes.append(f"order_by/{index}: 문자열 → {{column}}")
            if isinstance(item, dict):
                if "column" not in item and isinstance(item.get("alias"), str):
                    item["column"] = item.pop("alias")
                    notes.append(f"order_by/{index}: alias → column")
                for flag, on, off in (("desc", "desc", "asc"), ("asc", "asc", "desc")):
                    if isinstance(item.get(flag), bool):
                        value = item.pop(flag)
                        item.setdefault("direction", on if value else off)
                        notes.append(f"order_by/{index}: {flag} → direction")
                if isinstance(item.get("direction"), str) and item["direction"] != item["direction"].lower():
                    item["direction"] = item["direction"].lower()
                    notes.append(f"order_by/{index}: direction 소문자로")
    if "source" not in fixed and isinstance(fixed.get("table"), str):
        fixed["source"] = {"table": fixed.pop("table")}
        notes.append("source: 최상위 table → source.table")
    # 3) filters {"COL": {"operator": .., "value": ..}} → {"all": [{"column": "COL", ...}]}
    filters = fixed.get("filters")
    if isinstance(filters, dict) and filters and not ({"all", "any_groups"} & set(filters)) and "column" not in filters \
            and all(isinstance(value, dict) and "operator" in value for value in filters.values()):
        conditions = []
        for column, condition in filters.items():
            conditions.append(_range_condition({"column": column, **condition}))
        fixed["filters"] = {"all": conditions}
        notes.append("filters: {열: 조건} → {all: [조건]}")
    elif isinstance(filters, dict) and isinstance(filters.get("all"), list):
        filters["all"] = [_range_condition(c) if isinstance(c, dict) else c for c in filters["all"]]
    # 4) partition_scope {"COL": {"operator": "between", "value": [a, b]}} → time_range
    scope = fixed.get("partition_scope")
    if isinstance(scope, dict) and "kind" not in scope and len(scope) == 1:
        (column, condition), = scope.items()
        if isinstance(condition, dict) and condition.get("operator") in _RANGE_OPERATORS:
            bounds = _range_condition({"column": column, **condition})
            if "value_from" in bounds and "value_to" in bounds:
                fixed["partition_scope"] = {"kind": "time_range", "column": column, "from": bounds["value_from"], "to": bounds["value_to"]}
                notes.append("partition_scope: {열: between} → time_range")
    # 5) 같은 열의 eq 를 AND 로 여럿 — 늘 0행이다. 모델의 뜻은 「이 값들 중 하나」라 in 하나로 (ADR-042 열린 항목)
    filters = fixed.get("filters")
    if isinstance(filters, dict) and isinstance(filters.get("all"), list):
        by_column: dict[str, list[int]] = {}
        for index, condition in enumerate(filters["all"]):
            if isinstance(condition, dict) and condition.get("operator") == "eq" and "value" in condition:
                by_column.setdefault(str(condition.get("column")), []).append(index)
        for column, indexes in by_column.items():
            if len(indexes) < 2:
                continue
            values = [filters["all"][index]["value"] for index in indexes]
            merged = {"column": column, "operator": "in", "values": values}
            filters["all"] = [c for index, c in enumerate(filters["all"]) if index not in indexes[1:]]
            filters["all"][indexes[0]] = merged
            notes.append(f"filters: {column} eq 여러 개(AND, 늘 0행) → in {values}")


#: `select *` 를 펼칠 때 싣는 열 수 — 표가 33~73열이라 전부는 QueryForge 상한에 걸리고 읽을 수도 없다
RAW_ROW_COLUMNS = 12


def _fix_raw_rows(fixed: dict[str, Any], table_columns: dict[str, Any], notes: list[str]) -> None:
    """「테이블 데이터 보여줘」 모양 — `select *`·select 생략·limit "20" (2026-12-15 재현: 모두 거부됐다).

    열 목록을 이번 턴에 봤을 때만 펼친다(표 정의 순서라 키 열이 앞이다). 싣지 못한 열 이름은 내역에 적어 모델이
    빠진 열을 알고 답하거나 골라서 다시 조회하게 한다.
    """
    limit = fixed.get("limit")
    if isinstance(limit, str) and limit.strip().isdigit():
        fixed["limit"] = int(limit)
        notes.append("limit: 문자열 → 정수")
    if fixed.get("aggregations") or fixed.get("group_by"):
        return
    select = fixed.get("select")
    items = [select] if isinstance(select, str) else select if isinstance(select, list) else []

    def star(item: Any) -> bool:
        name = item.get("column") if isinstance(item, dict) else item
        return isinstance(name, str) and (name.strip() == "*" or name.strip().endswith(".*"))

    if items and not any(star(item) for item in items):
        return
    source = fixed.get("source")
    columns = list(table_columns.get(str(source.get("table"))) or ()) if isinstance(source, dict) else []
    if not columns:
        return
    chosen = [item for item in items if not star(item)]
    named = {item.get("column") for item in chosen if isinstance(item, dict)}
    chosen += [{"column": c} for c in columns if c not in named][: max(0, RAW_ROW_COLUMNS - len(chosen))]
    fixed["select"] = chosen
    shown = {item.get("column") for item in chosen if isinstance(item, dict)}
    rest = [c for c in columns if c not in shown]
    notes.append(f"select: 전체 열 → {len(chosen)}개 열" + (f". 싣지 않은 열: {', '.join(rest)} — 필요하면 select 에 적는다" if rest else ""))


_BUCKET_WORD = re.compile(r"(minute|hour|day|month)", re.I)


_UNIT_WORDS = (("minute", re.compile(r"^(?:1\s*)?(?:min(?:ute)?s?|m|분|分)$", re.I)), ("hour", re.compile(r"^(?:1\s*)?(?:hours?|hourly|h|시간|時間)$", re.I)),
               ("day", re.compile(r"^(?:1\s*)?(?:days?|daily|date|d|일|日)$", re.I)), ("month", re.compile(r"^(?:1\s*)?(?:months?|monthly|mo|월|月)$", re.I)))


_TRUNC = re.compile(r"date_trunc\s*\(\s*(?:'(?P<u1>\w+)'\s*,\s*)?(?P<column>\w+)(?:\s*,\s*'(?P<unit>\w+)')?\s*\)", re.I)


def _unit_of(text: str) -> str | None:
    """단위 낱말("1h"·"hour") 또는 날짜 서식("yyyy-MM-dd HH"·"%Y-%m-%d %H")이 뜻하는 시간 묶음. 모르면 None."""
    for unit, pattern in _UNIT_WORDS:
        if pattern.match(text.strip()):
            return unit
    if not re.search(r"%Y|%y|yy|%H|HH", text):
        return None
    if re.search(r"%i|%M(?![a-z])|mm", text) and re.search(r"%H|HH", text):
        return None if re.search(r":00|[: ]0+$", text) else "minute"
    if re.search(r"%H|%h|HH|hh", text):
        return "hour"
    if re.search(r"%d|%e|dd|DD", text):
        return "day"
    return "month" if re.search(r"%m|MM", text) else None


def _fix_bucket_words(fixed: dict[str, Any], notes: list[str]) -> None:
    group_by = fixed.get("group_by")
    if isinstance(group_by, dict):
        fixed["group_by"] = group_by = [group_by]
        notes.append("group_by: 객체 하나 → [객체]")
    # {"column":T,"function":"date_trunc"} 처럼 단위가 빠졌으면 select 의 date_trunc(T,'hour') 에서 읽는다
    truncs = {m.group("column"): m.group("unit") or m.group("u1") or "" for item in (fixed.get("select") if isinstance(fixed.get("select"), list) else ())
              for m in [_TRUNC.search(str(item.get("column") if isinstance(item, dict) else item))] if m}
    for item in group_by if isinstance(group_by, list) else ():
        if isinstance(item, dict) and not item.get("bucket") and "trunc" in str(item.get("function") or "").lower() and item.get("column") in truncs:
            item.pop("function")
            item["unit"] = truncs[item["column"]]
    if fixed.get("filters") == {}:
        fixed.pop("filters")
        notes.append("filters: 빈 조건을 빼냄")
    elif isinstance(fixed.get("filters"), dict) and isinstance(fixed["filters"].get("all"), list):
        nested = fixed["filters"]["all"]
        if any(isinstance(c, dict) and set(c) == {"all"} and isinstance(c["all"], list) for c in nested):
            fixed["filters"]["all"] = [x for c in nested for x in (c["all"] if isinstance(c, dict) and set(c) == {"all"} else [c])]
            notes.append("filters.all: 겹친 all 을 폄")
    for index, item in enumerate(group_by if isinstance(group_by, list) else ()):
        if not isinstance(item, dict):
            continue
        column = item.get("column") or item.get("field") or item.get("name")
        word = next((str(item[k]) for k in ("bucket", "format", "interval", "unit", "granularity", "time_bucket") if isinstance(item.get(k), str)), None)
        unit = _unit_of(word) if word else None
        if not isinstance(column, str) or unit is None or (set(item) <= {"column", "bucket", "alias"} and item.get("bucket") == unit):
            continue
        alias = item.get("alias")
        group_by[index] = {"column": column, "bucket": unit, "alias": alias if isinstance(alias, str) and alias and alias != column else f"{unit.upper()}_BUCKET"}
        notes.append(f"group_by/{index}: {word!r} → 시간 버킷 {unit}")
    select = fixed.get("select")
    buckets = {g["column"] for g in fixed.get("group_by") or () if isinstance(g, dict) and g.get("bucket")}

    def dead(item: Any) -> bool:
        found = _TRUNC.search(str(item.get("column") if isinstance(item, dict) else item or ""))
        return item is None or bool(found and found.group("column") in buckets)
    if isinstance(select, list) and any(dead(item) for item in select):
        fixed["select"] = [item for item in select if not dead(item)]
        notes.append("select: 빈 항목·시간 자르기 식을 빼냄(묶음의 별칭으로 나온다)")
        if not fixed["select"]:
            fixed.pop("select")


def _fix_bucket_alias(fixed: dict[str, Any], keys: list[str] | None, columns: set[str] | None, notes: list[str]) -> None:
    """시간 버킷을 열처럼 쓴 모양 → group_by 버킷 (서버 배포본 실측 2026-12-14 Q4 — UNKNOWN_COLUMN 5회로 끝남).

    · select 항목에 bucket 이 붙음 {"column":T,"bucket":"hour","alias":A} → group_by 로 옮긴다(select 는 bucket 을 못 받는다)
    · group_by 의 문자열이 표에 없는 이름이고 hour/day/minute/month 를 담음("hour_bucket"·"hour_of_day") → 표의 시간
      파티션 키를 그 단위로 묶는다. 이번 턴에 describe_table 로 열 목록을 봤고 파티션 키가 하나일 때만 — 진짜 열이면 둔다
    """
    select = fixed.get("select")
    if isinstance(select, list):
        moved = [item for item in select if isinstance(item, dict) and item.get("bucket") and item.get("column")]
        if moved:
            group_by = fixed.get("group_by") if isinstance(fixed.get("group_by"), list) else []
            for item in moved:
                bucket = {"column": item["column"], "bucket": str(item["bucket"]).lower(),
                          "alias": item.get("alias") or f"{item['column']}_{str(item['bucket']).lower()}"}
                group_by = [g for g in group_by if g != bucket["alias"]]
                if bucket not in group_by:
                    group_by.append(bucket)
                notes.append(f"select: bucket 항목 {item} → group_by 버킷")
            fixed["group_by"] = group_by
            kept = [item for item in select if item not in moved]
            if kept:
                fixed["select"] = kept
            else:
                fixed.pop("select")
    group_by = fixed.get("group_by")
    if not (isinstance(group_by, list) and isinstance(keys, list) and len(keys) == 1 and columns):
        return
    for index, item in enumerate(group_by):
        if not isinstance(item, str) or item in columns:
            continue
        match = _BUCKET_WORD.search(item)
        if match:
            group_by[index] = {"column": keys[0], "bucket": match.group(1).lower(), "alias": item}
            notes.append(f"group_by/{index}: {item!r} 는 표에 없는 이름 → {keys[0]} 의 {match.group(1).lower()} 버킷")
            if isinstance(fixed.get("select"), list):
                fixed["select"] = [c for c in fixed["select"]
                                   if not (c == item or (isinstance(c, dict) and c.get("column") in (item, keys[0])))] or None
                if fixed["select"] is None:
                    fixed.pop("select")


_DATE_FORMAT = re.compile(r"^\s*date_format\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*,\s*['\"]([^'\"]+)['\"]\s*\)\s*$", re.I)
_TIME_FN = re.compile(r"^\s*(hour|date|minute|month)\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)\s*$", re.I)


def _select_time_bucket(text: str) -> dict[str, str] | None:
    """select 의 "HOUR(T) as h" · "DATE_FORMAT(T,'%H') AS h" → 별칭 h 의 시간 버킷."""
    match = re.fullmatch(r"\s*(.+?)\s+as\s+([A-Za-z_][A-Za-z0-9_]*)\s*", text, re.I)
    expression, alias = (match.group(1), match.group(2)) if match else (text, None)
    bucket = _sql_time_bucket(expression)
    if bucket and alias:
        bucket["alias"] = alias
    return bucket


def _sql_time_bucket(text: str) -> dict[str, str] | None:
    match = _DATE_FORMAT.match(text)
    if match:
        column, fmt = match.groups()
        unit = "minute" if "%i" in fmt else "hour" if "%H" in fmt or "%h" in fmt else "day" if "%d" in fmt else "month" if "%m" in fmt else None
        return {"column": column, "bucket": unit, "alias": unit.upper()} if unit else None
    match = _TIME_FN.match(text)
    if match:
        fn, column = match.group(1).lower(), match.group(2)
        unit = {"hour": "hour", "date": "day", "minute": "minute", "month": "month"}[fn]
        return {"column": column, "bucket": unit, "alias": unit.upper()}
    return None


#: 비교 말의 다른 표기 → QuerySpec 의 말 (ADR-050). 뜻이 하나뿐인 것만 둔다 — like · is · ~ 처럼 여럿으로 읽히는 말은 두고 거절에 맡긴다
_OPERATOR_WORDS = {
    **dict.fromkeys(("=", "==", "equal", "equals", "equal_to"), "eq"),
    **dict.fromkeys(("!=", "<>", "≠", "neq", "not_equal", "not_equals", "not_equal_to"), "ne"),
    **dict.fromkeys((">", "greater_than", "greater"), "gt"),
    **dict.fromkeys((">=", "≥", "=>", "ge", "greater_than_or_equal", "greater_than_or_equal_to", "greater_than_or_equals", "greater_or_equal"), "gte"),
    **dict.fromkeys(("<", "less_than", "less"), "lt"),
    **dict.fromkeys(("<=", "≤", "=<", "le", "less_than_or_equal", "less_than_or_equal_to", "less_than_or_equals", "less_or_equal"), "lte"),
    **dict.fromkeys(("nin", "notin"), "not_in"),
    **dict.fromkeys(("isnull",), "is_null"), **dict.fromkeys(("isnotnull", "notnull", "not_null"), "is_not_null"),
    **{word: word for word in ("eq", "ne", "gt", "gte", "lt", "lte", "in", "not_in", "is_null", "is_not_null", "between",
                               "contains", "starts_with", "ends_with")},
}
#: 거름 묶음에서 열 이름이 아닌 말
_FILTER_WORDS = {"all", "any", "any_groups", "and", "or", "not", "none", "column", "field", "operator", "op", "value", "values",
                 "value_from", "value_to", "from", "to", "conditions", "filters", "where"}
_DATE_LIKE = re.compile(r"^\s*(?:19|20)\d\d[-/.]\d{1,2}(?!\d)")
_CLOCK = re.compile(r"\d\d:\d\d")


def _operator_word(word: Any) -> str | None:
    """비교 말 하나 → 받는 말. 모르면 None."""
    if not isinstance(word, str):
        return None
    return _OPERATOR_WORDS.get(re.sub(r"[\s-]+", "_", word.strip().lower()).lstrip("$"))


def _column_condition(column: str, value: Any) -> list[dict[str, Any]] | None:
    """``{열: 값}`` 한 쌍을 조건으로. 뜻이 여럿이면 None — 날짜 하나는 그날인지 그 시각인지, 날짜 목록은 구간인지 각각인지 알 수 없다."""
    def plain(item: Any) -> bool:
        return isinstance(item, (str, int, float)) and not _DATE_LIKE.match(str(item))

    if plain(value):
        return [{"column": column, "operator": "eq", "value": value}]
    if isinstance(value, list) and value and all(plain(item) for item in value):
        return [{"column": column, "operator": "in", "values": list(value)}]
    if isinstance(value, dict) and value:
        if "operator" in value:
            return [{"column": column, **value}]
        words = [_operator_word(key) for key in value]
        # {열: {"gte": a, "lt": b}} — 열쇠가 모두 두 값을 견주는 말일 때만
        if all(word in ("eq", "ne", "gt", "gte", "lt", "lte") for word in words) and not any(isinstance(v, (dict, list)) or v is None for v in value.values()):
            return [{"column": column, "operator": word, "value": v} for word, v in zip(words, value.values(), strict=True)]
    return None


def _fix_condition_words(fixed: dict[str, Any], columns: Any, notes: list[str]) -> None:
    """거름 조건의 비교 말과 ``{열: 값}`` 모양을 받는 모양으로 (ADR-050). 하나라도 뜻이 분명하지 않으면 그 묶음은 그대로 둔다."""
    known = {str(name) for name in columns} if columns else set()

    def is_column(name: Any) -> bool:
        return (isinstance(name, str) and re.fullmatch(_NAME, name) is not None and name.lower() not in _FILTER_WORDS
                and (not known or "." in name or name in known))

    def words(condition: Any, path: str) -> None:
        if isinstance(condition, dict) and isinstance(condition.get("operator"), str):
            word = _operator_word(condition["operator"])
            if word and word != condition["operator"]:
                notes.append(f"{path}/operator: {condition['operator']} → {word}")
                condition["operator"] = word

    filters = fixed.get("filters")
    if isinstance(filters, dict) and not ("column" in filters and "operator" in filters):
        names = [key for key in filters if key not in ("all", "any_groups")]
        found = [_column_condition(key, filters[key]) if is_column(key) else None for key in names]
        if names and all(found) and isinstance(filters.get("all", []), list):
            filters = {**{key: value for key, value in filters.items() if key == "any_groups"},
                       "all": [*filters.get("all", []), *(condition for group in found for condition in group or ())]}
            fixed["filters"] = filters
            notes.append(f"filters: {{열: 값}} → {{all: [조건]}} ({', '.join(names)})")
    flat = (filters if isinstance(filters, list) else [filters] if isinstance(filters, dict) and "operator" in filters
            else filters.get("all") if isinstance(filters, dict) else None)
    for index, condition in enumerate(flat if isinstance(flat, list) else ()):
        words(condition, f"filters/all/{index}")
    groups = filters.get("any_groups") if isinstance(filters, dict) else None
    for index, group in enumerate(groups if isinstance(groups, list) else ()):
        for inner, condition in enumerate(group if isinstance(group, list) else ()):
            words(condition, f"filters/any_groups/{index}/{inner}")
    for index, item in enumerate(fixed.get("aggregations") or ()):
        where = item.get("where") if isinstance(item, dict) else None
        if isinstance(where, dict) and len(where) == 1:
            (column, value), = where.items()
            found_one = _column_condition(column, value) if is_column(column) else None
            if found_one and len(found_one) == 1:
                item["where"] = where = found_one[0]
                notes.append(f"aggregations/{index}/where: {{열: 값}} → 조건")
        words(where, f"aggregations/{index}/where")
    for index, condition in enumerate(fixed["having"] if isinstance(fixed.get("having"), list) else ()):
        words(condition, f"having/{index}")


def _fix_scope_in_filters(fixed: dict[str, Any], keys: list[str] | None, notes: list[str]) -> None:
    """partition_scope 없이 파티션 시간 열의 두 끝을 filters 에 적은 것 → time_range (ADR-050).

    끝이 날짜뿐인 「이하」는 옮기지 않는다 — 거름에서는 그날 0시까지이고 범위에서는 그날 끝까지라 뜻이 달라진다."""
    filters = fixed.get("filters")
    conditions = filters if isinstance(filters, list) else filters.get("all") if isinstance(filters, dict) else None
    if "partition_scope" in fixed or not isinstance(keys, list) or len(keys) != 1 or not isinstance(conditions, list) or fixed.get("joins"):
        return
    ends = [c for c in conditions if isinstance(c, dict) and str(c.get("column")).rsplit(".", 1)[-1] == keys[0]]
    by_word = {c.get("operator"): c for c in ends}
    if len(ends) == 1 and set(by_word) == {"between"}:
        both = _range_condition(ends[0])
        low, high, inclusive = both.get("value_from"), both.get("value_to"), True
    elif len(ends) == 2 and set(by_word) in ({"gte", "lte"}, {"gte", "lt"}):
        inclusive = "lte" in by_word
        low, high = by_word["gte"].get("value"), by_word["lte" if inclusive else "lt"].get("value")
    else:
        return
    if not all(isinstance(end, str) and _DATE_LIKE.match(end) for end in (low, high)) or (inclusive and not _CLOCK.search(str(high))):
        return
    fixed["partition_scope"] = {"kind": "time_range", "column": keys[0], "from": low, "to": high, "inclusive_end": inclusive}
    rest = [c for c in conditions if not any(c is end for end in ends)]
    if isinstance(filters, list):
        fixed["filters"] = rest
    else:
        filters["all"] = rest
    if not rest and (isinstance(filters, list) or not filters.get("any_groups")):
        fixed.pop("filters")
    notes.append(f"filters: {keys[0]} 의 두 끝 → partition_scope time_range")


def _range_condition(condition: dict[str, Any]) -> dict[str, Any]:
    """between 의 value [a, b] · {"from": a, "to": b} → value_from/value_to."""
    if condition.get("operator") in _RANGE_OPERATORS and "value_from" not in condition:
        value = condition.get("value")
        if isinstance(value, (list, tuple)) and len(value) == 2:
            rest = {key: item for key, item in condition.items() if key != "value"}
            return {**rest, "value_from": value[0], "value_to": value[1]}
        for low, high in (("from", "to"), ("start", "end"), ("value_from", "value_to")):
            if isinstance(value, dict) and set(value) == {low, high}:
                return {**{key: item for key, item in condition.items() if key != "value"}, "value_from": value[low], "value_to": value[high]}
    return condition


def _fix_conditions(conditions: list[Any], path: str, notes: list[str]) -> None:
    for index, condition in enumerate(conditions):
        if isinstance(condition, dict):
            conditions[index] = _range_condition(condition)
            if conditions[index] is not condition:
                notes.append(f"{path}/{index}: between 의 value → value_from · value_to")
            _fix_in(conditions[index], f"{path}/{index}", notes)


def _fix_in(condition: dict[str, Any], path: str, notes: list[str]) -> None:
    if condition.get("operator") not in {"in", "not_in"} or "values" in condition or "value" not in condition:
        return
    value = condition.pop("value")
    condition["values"] = value if isinstance(value, list) else [value]
    notes.append(f"{path}: in 의 value → values")
