"""질문대로 조회하고 답에 근거를 남기게 돕는 것들 (ADR-046 · 2026-12-29).

`query_check` 가 조회의 모양이 질문과 맞는지를 본다면, 여기는 그 앞뒤를 맡는다 — 질문에 없는 연도를 지금 시각으로
정하고, 계산해야 나오는 값(실패 건수)으로 줄을 세우고, 답에 순위의 기준 값과 실제 조회 기간이 남게 한다.
특정 표·열·질문은 없다. 판단할 근거가 모자라면 아무것도 하지 않는다.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any

from datalens.application import query_check
from datalens.application.query_check import _aggregations, _concept, _leaf, _moment, _tone

# ── 연도 ──────────────────────────────────────────────────────────────────────

_YEAR_SAID = re.compile(r"(?<!\d)(?:19|20)\d\d\s*(?:년|年|[-/.]\s*\d)|작년|재작년|지난해|昨年|去年|一昨年|last year|\d\s*년\s*전|\d\s*年前", re.I)
_MONTH_DAY = re.compile(r"(?<!\d)(\d{1,2})\s*(?:월|月)\s*(\d{1,2})\s*(?:일|日)|(?<![\d/.:])(\d{1,2})/(\d{1,2})(?![\d/.])")


def _past_date(month: int, day: int, today: date) -> date | None:
    """그 월·일 가운데 오늘이거나 오늘에서 가장 가까운 지난 날."""
    for year in range(today.year, today.year - 5, -1):  # 2월 29일도 찾게 4년까지
        try:
            found = date(year, month, day)
        except ValueError:
            continue
        if found <= today:
            return found
    return None


def asked_dates(question: str, today: date) -> set[date]:
    out = set()
    for m in _MONTH_DAY.finditer(question):
        month, day = (int(v) for v in (m.group(1) or m.group(3), m.group(2) or m.group(4)))
        found = _past_date(month, day, today)
        if found:
            out.add(found)
    return out


def fix_year(question: str, arguments: Any, today: date) -> str | None:
    """질문이 연도를 말하지 않았는데 조회가 다른 해를 골랐으면 해만 맞춘다. 월·일과 시각은 그대로 둔다."""
    scope = arguments.get("partition_scope") if isinstance(arguments, dict) else None
    if not isinstance(scope, dict) or scope.get("kind") != "time_range" or _YEAR_SAID.search(question):
        return None
    start, end = _moment(scope.get("from")), _moment(scope.get("to"))
    asked = asked_dates(question, today)
    if start is None or end is None or not asked:
        return None
    right = next((d for d in asked if (d.month, d.day) == (start.month, start.day)), None) or _past_date(start.month, start.day, today)
    if right is None or right.year == start.year:
        return None
    shift = right.year - start.year
    before = f"{scope['from']} ~ {scope['to']}"
    for key, value in (("from", start), ("to", end)):
        text = str(scope[key])
        if not re.match(r"\d{4}-", text):
            return None
        scope[key] = f"{value.year + shift:04d}{text[4:]}"
    return f"partition_scope: 질문에 연도가 없어 오늘({today.isoformat()}) 기준으로 {before} → {scope['from']} ~ {scope['to']}"


# ── 계산한 값의 순위 · 「N건 이상」 ───────────────────────────────────────────

_MINIMUM = re.compile(r"(\d[\d,]*)\s*(?:건|회|콜|명|번|件|回|呼|人)\s*(이상|以上|초과|넘|超|미만|未満|이하|以下)")
_OPERATORS = {"이상": "gte", "以上": "gte", "초과": "gt", "넘": "gt", "超": "gt", "미만": "lt", "未満": "lt", "이하": "lte", "以下": "lte"}


def measures(arguments: dict[str, Any], separates: dict[str, dict[str, list[str]]]) -> dict[str, str]:
    """이 표의 시도·성공 열 — 섞으면 안 되는 수치 목록(`separates`)과 조회가 쓴 열에서 찾는다. 하나로 정해지지 않으면 뺀다."""
    table = str((arguments.get("source") or {}).get("table")) if isinstance(arguments.get("source"), dict) else ""
    names = [n for listed in separates.get(table, {}).values() for n in listed]
    names += [_leaf(a[k]) for a in _aggregations(arguments) for k in ("column", "minus", "numerator", "numerator_minus", "denominator") if a.get(k)]
    found: dict[str, set[str]] = {}
    for name in names:
        concept = _concept(name)
        if concept:
            found.setdefault(concept, set()).add(name)
    return {concept: columns.pop() for concept, columns in found.items() if len(columns) == 1}


def _alias_of(arguments: dict[str, Any], wanted: dict[str, Any]) -> str:
    """같은 계산이 있으면 그 이름, 없으면 넣고 그 이름."""
    for a in _aggregations(arguments):
        if not a.get("where") and a.get("alias") and {k: _leaf(v) for k, v in a.items() if k != "alias"} == {
                k: v for k, v in wanted.items() if k != "alias"}:
            return str(a["alias"])
    taken = {str(a.get("alias")) for a in _aggregations(arguments)}
    alias = wanted["alias"]
    while alias in taken:
        alias += "_2"
    arguments["aggregations"] = [*(arguments.get("aggregations") or ()), {**wanted, "alias": alias}]
    return alias


def fix_rank(question: str, arguments: Any, separates: dict[str, dict[str, list[str]]], functions: str) -> str | None:
    """질문의 순위가 실패·성공의 건수나 비율이고 조회가 다른 값으로 줄을 세웠으면 그 값을 만들어 줄을 세운다.

    시도와 성공 열이 하나씩으로 정해질 때만이다. ``functions`` 는 QueryForge 조회 정의(지원하는 계산을 본다)."""
    asked = query_check.asked_rank(question)
    if asked is None or asked[2] is None or not isinstance(arguments, dict) or not arguments.get("group_by") or arguments.get("joins"):
        return None
    if any(isinstance(g, dict) and g.get("bucket") for g in arguments["group_by"]):
        return None  # 시간 순서로 볼 수 있는 조회다
    direction, rate, tone = asked
    columns = measures(arguments, separates)
    if not {"attempt", "success"} <= set(columns) or "fail" in columns:
        return None
    order = arguments.get("order_by")
    first = order[0] if isinstance(order, list) and order and isinstance(order[0], dict) else {}
    current = next((a for a in _aggregations(arguments) if a.get("alias") == first.get("column")), None)
    if current is not None:
        own = query_check._aggregation_tone(current)
        if own is not None and (current.get("function") == "ratio_pct") == rate and (rate or own == tone):
            return None  # 맞는 값으로 줄을 세웠다(방향은 rank_problem 이 본다)
        if current.get("where"):
            return None
    attempt, success = columns["attempt"], columns["success"]
    if rate:
        if "ratio_pct" not in functions:
            return None
        wanted = {"function": "ratio_pct", "numerator": attempt if tone == "bad" else success, "denominator": attempt,
                  "alias": "FAILURE_RATE" if tone == "bad" else "SUCCESS_RATE"}
        if tone == "bad":
            wanted["numerator_minus"] = success
    elif tone == "bad":
        if '"minus"' not in functions:
            return None
        wanted = {"function": "sum", "column": attempt, "minus": success, "alias": "FAILED_COUNT"}
    else:
        wanted = {"function": "sum", "column": success, "alias": "SUCCESS_COUNT"}
    alias = _alias_of(arguments, wanted)
    arguments["order_by"] = [{"column": alias, "direction": direction}]
    arguments.setdefault("limit", 10)
    return f"order_by: 질문이 묻는 {'실패' if tone == 'bad' else '성공'} {'비율' if rate else '건수'} {alias} 로 줄을 세움"


def fix_minimum(question: str, arguments: Any, separates: dict[str, dict[str, list[str]]]) -> str | None:
    """「시도 30건 이상인 곳」 — 묶은 뒤의 합계에 거는 조건(`having`)이다. 빠졌거나 행 조건(`filters`)으로 적었으면 옮긴다."""
    if not isinstance(arguments, dict) or not arguments.get("group_by") or not _aggregations(arguments):
        return None
    found = list(_MINIMUM.finditer(question))
    if len(found) != 1:
        return None
    m = found[0]
    value, operator = int(m.group(1).replace(",", "")), _OPERATORS[m.group(2)]
    before = question[max(0, m.start() - 20):m.start()]
    concepts = [c for c in ("attempt", "success", "fail") if query_check._CONCEPTS_BY_NAME[c].search(before)]
    columns = measures(arguments, separates)
    if len(concepts) != 1:
        return None
    if concepts[0] == "fail" and "fail" not in columns:
        if not {"attempt", "success"} <= set(columns):
            return None
        column, wanted = columns["attempt"], {"function": "sum", "column": columns["attempt"], "minus": columns["success"], "alias": "FAILED_COUNT"}
    elif concepts[0] in columns:
        column = columns[concepts[0]]
        wanted = {"function": "sum", "column": column, "alias": f"{column}_TOTAL"}
    else:
        return None
    filters = arguments.get("filters")
    moved = False
    if isinstance(filters, dict) and isinstance(filters.get("all"), list):
        kept = [c for c in filters["all"] if not (isinstance(c, dict) and _leaf(c.get("column")) == column and c.get("value") == value)]
        moved = len(kept) != len(filters["all"])
        if moved:
            filters["all"] = kept
    having = [h for h in arguments.get("having") or () if isinstance(h, dict)]
    if not moved and any(h.get("value") == value for h in having):
        return None
    alias = _alias_of(arguments, wanted)
    arguments["having"] = [*having, {"alias": alias, "operator": operator, "value": value}]
    return f"having: 질문의 「{m.group(0)}」 조건을 묶음 합계 {alias} 에 걺"


# ── 빈 결과 ───────────────────────────────────────────────────────────────────

def empty_note(arguments: dict[str, Any], payload: dict[str, Any], labels: query_check.Labels) -> str | None:
    """0행이거나 합계가 모두 비었으면, 무엇으로 걸렀는지와 다시 볼 자리를 준다."""
    rows = [r for r in payload.get("preview") or () if isinstance(r, dict)]
    grouped = bool(arguments.get("group_by"))
    aliases = [str(a.get("alias")) for a in _aggregations(arguments)]
    blank = not grouped and aliases and len(rows) == 1 and all(rows[0].get(a) in (None, 0) for a in aliases)
    if payload.get("row_count") != 0 and not blank:
        return None
    parts = []
    scope = arguments.get("partition_scope") or {}
    if scope.get("from"):
        parts.append(f"기간 {scope['from']} ~ {scope.get('to')}")
    known = labels.get(str((arguments.get("source") or {}).get("table")), {})
    for c in ((arguments.get("filters") or {}).get("all") or ()) if isinstance(arguments.get("filters"), dict) else ():
        if isinstance(c, dict):
            shown = c["values"] if isinstance(c.get("values"), list) else c.get("value")
            text = f"{c.get('column')} {c.get('operator')} {json.dumps(shown, ensure_ascii=False, default=str)}"
            valid = known.get(_leaf(c.get("column")))
            if valid and any(str(v) not in valid for v in (shown if isinstance(shown, list) else [shown])):
                text += f"(이 열의 값은 {', '.join(f'{v}={n[0]}' for v, n in valid.items())})"
            parts.append(text)
    parts += [f"{h.get('alias')} {h.get('operator')} {h.get('value')}" for h in arguments.get("having") or () if isinstance(h, dict)]
    return ("맞는 행이 없다. 이번 조회의 조건: " + " / ".join(parts) + ". 답하기 전에 이 조건이 질문과 같은지 하나씩 다시 보고, 다르거나 "
            "질문에 없는 조건이 있으면 고쳐 한 번 더 조회한다. 같은 조회는 되풀이하지 않는다. 그래도 없으면 이 조건으로 찾은 자료가 없다고 답한다")


# ── 답에 남길 것 ──────────────────────────────────────────────────────────────

def ranked_rows(question: str, arguments: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
    """질문이 순위를 물었고 조회가 집계값으로 줄을 세웠으면 {alias, keys, rows}."""
    order = arguments.get("order_by")
    first = order[0] if isinstance(order, list) and order and isinstance(order[0], dict) else {}
    alias = str(first.get("column") or "")
    keys = [_leaf(g) for g in arguments.get("group_by") or () if isinstance(g, str)]
    rows = [r for r in payload.get("preview") or () if isinstance(r, dict) and isinstance(r.get(alias), (int, float))]
    if (query_check.asked_rank(question) is None or not keys or not rows
            or alias not in {str(a.get("alias")) for a in _aggregations(arguments)} or any(k not in r for r in rows for k in keys)):
        return None
    return {"alias": alias, "keys": keys, "rows": rows}


def _written(answer: str, value: Any) -> bool:
    forms = {str(value)}
    if isinstance(value, float):
        forms |= {f"{value:.{n}f}" for n in range(1, 5)} | ({str(int(value))} if value.is_integer() else set())
    return any(re.search(rf"(?<![\d.]){re.escape(form)}(?!\d|\.\d)", answer) for form in forms)


def missing_rank_values(answer: str, ranked: dict[str, Any] | None) -> list[dict[str, Any]]:
    """답이 말한 줄 가운데 순위의 기준 값이 답에 없는 줄. 답이 어느 줄도 말하지 않았으면 빈 목록."""
    if not ranked:
        return []
    text = re.sub(r"(?<=\d),(?=\d{3})", "", answer)
    alias, keys = ranked["alias"], ranked["keys"]
    if _written(text, ranked["rows"][0][alias]):
        return []  # 첫째 줄의 값을 적은 답은 기준을 아는 답이다
    # 한두 자리 번호는 날짜·시각에도 나온다 — 그런 열쇠뿐이면 줄을 짚을 수 없으므로 첫째 줄만 본다
    vague = all(len(str(r[k])) < 3 and str(r[k]).isdigit() for r in ranked["rows"] for k in keys)
    said = ranked["rows"][:1] if vague else [r for r in ranked["rows"] if all(_written(text, r[k]) for k in keys)]
    return [{**{k: r[k] for k in keys}, alias: r[alias]} for r in said if not _written(text, r[alias])]


def failures(arguments: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """시도와 성공 합계를 함께 받은 줄마다 그 차(실패 건수) — 모델이 손으로 빼 21,708 을 21,635 로 적었다."""
    names: dict[str, list[str]] = {}
    for a in _aggregations(arguments):
        concept = _concept(_leaf(a.get("column")))
        if a.get("function") == "sum" and concept and a.get("alias") and not a.get("minus") and not a.get("where"):
            names.setdefault(concept, []).append(str(a["alias"]))
    rows = [r for r in payload.get("preview") or () if isinstance(r, dict)]
    if len(names.get("attempt", ())) != 1 or len(names.get("success", ())) != 1 or not rows:
        return {}
    top, low = names["attempt"][0], names["success"][0]
    if any(not isinstance(r.get(n), int) or isinstance(r.get(n), bool) for r in rows for n in (top, low)) or any(r[top] < r[low] for r in rows):
        return {}
    others = [k for k in rows[0] if k not in {str(a.get("alias")) for a in _aggregations(arguments)}]
    return {f"{top} - {low}": {" · ".join(str(r.get(k)) for k in others) or "all": r[top] - r[low] for r in rows}}


_BIG_INT = re.compile(r"(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d{4,})(?![\d,]*\.?\d)")


def whole_numbers(value: Any) -> set[int]:
    """도구 결과나 글에 나온 천 이상의 정수."""
    if isinstance(value, dict):
        return set().union(*(whole_numbers(v) for pair in value.items() for v in pair)) if value else set()
    if isinstance(value, (list, tuple)):
        return set().union(*(whole_numbers(v) for v in value)) if value else set()
    if isinstance(value, bool) or value is None:
        return set()
    if isinstance(value, (int, float)):
        return {int(value)} if value >= 1000 and float(value).is_integer() else set()
    return {int(m.group(1).replace(",", "")) for m in _BIG_INT.finditer(str(value))}


def made_up(answer: str, known: set[int]) -> list[int]:
    """답에만 있는 큰 정수. 받은 두 값의 합이나 차로 맞게 계산한 것은 뺀다. 연도처럼 보이는 네 자리와 날짜·시각은 보지 않는다."""
    text = re.sub(r"\d{4}-\d\d-\d\d\S*", " ", answer)
    said = [n for n in sorted(whole_numbers(text)) if n not in known and not 1900 <= n <= 2100]
    return [n for n in said if not any((n - k) in known or (n + k) in known for k in known)]


_YEAR = re.compile(r"(?<!\d)(20\d\d)(?=\s*[年년]|-\d\d-\d\d)")


def years(value: Any) -> set[str]:
    return set(_YEAR.findall(str(value)))


def asked_years(question: str, today: date) -> set[str]:
    """답에 나와도 되는 연도: 질문이 말한 해, 말하지 않았으면 그 날짜의 가장 가까운 지난 해. 올해는 늘 된다."""
    return {str(today.year)} | set(re.findall(r"(?<!\d)20\d\d(?!\d)", question)) | {str(d.year) for d in asked_dates(question, today)}


_PERIOD_LINE = re.compile(r"^(\W*(?:조회\s*(?:한\s*)?기간|照会(?:した)?期間|照会対象期間)\W*?[:：]\**\s*)(\S.*)$", re.M)


def window(arguments: dict[str, Any]) -> tuple[datetime, datetime] | None:
    found = query_check._scope(arguments)
    return (found[1], found[2]) if found else None


def _window_text(start: datetime, end: datetime, with_day: bool = True) -> str:
    if (start.hour, start.minute) == (0, 0) and (end.hour, end.minute) == (23, 59):
        return start.strftime("%Y-%m-%d") + ("" if start.date() == end.date() else end.strftime("~%Y-%m-%d"))
    head = start.strftime("%Y-%m-%d %H:%M" if with_day else "%H:%M")
    return head + end.strftime("~%H:%M" if start.date() == end.date() else " ~ %Y-%m-%d %H:%M")


def true_period(answer: str, windows: list[tuple[datetime, datetime]]) -> str:
    """답이 적은 「조회 기간」을 실제로 조회한 구간으로 바꾼다. 떨어진 두 구간을 하나로 이어 적던 것을 막는다."""
    unique = sorted(set(windows))
    if not unique or len(unique) > 4:
        return answer
    parts = [_window_text(s, e, i == 0 or s.date() != unique[i - 1][0].date()) for i, (s, e) in enumerate(unique)]
    return _PERIOD_LINE.sub(lambda m: m.group(1) + ", ".join(parts), answer)


_OLDER_LINE = {
    "ko": "\n\n과거 값은 {table} 표에서 읽었습니다. 두 표에 담긴 범위가 달라 건수는 서로 견줄 수 없고, 비율만 견줄 수 있습니다.",
    "ja": "\n\n過去の値は {table} テーブルから読みました。二つのテーブルは対象範囲が異なるため、件数は比べられず、割合だけを比べられます。",
}
_ONLY_RATES = re.compile(r"비율만|(?:割合|比率|率)(?:だけ|のみ)")


def older_table(payload: Any) -> set[str]:
    found = payload.get("older_data") if isinstance(payload, dict) else None
    return {str(found["table"])} if isinstance(found, dict) and found.get("table") else set()


def on_older_table(arguments: dict[str, Any], result: Any) -> dict[str, Any] | None:
    """기간이 보유 구간 밖이라 거절됐고 과거 표가 있으면, 표만 바꾼 조회. 묶어 읽거나(joins) 표 이름을 붙여 적은 조회는 그대로 둔다."""
    failure = result.error
    if result.ok or failure is None or failure.code != "PARTITION_SCOPE_TOO_WIDE":
        return None
    tables = older_table(failure.safe_metadata)
    source = arguments.get("source")
    if len(tables) != 1 or not isinstance(source, dict) or not source.get("table") or arguments.get("joins"):
        return None
    if f"{source['table']}." in json.dumps(arguments, default=str) or source["table"] in tables:
        return None
    return {**arguments, "source": {**source, "table": next(iter(tables))}}


def share_kinds(parent: Any, tables: set[str], *known: dict[str, Any]) -> None:
    """과거 표는 같은 열을 가진 표다. 따로 보지 않았으면 원래 표에서 배운 값 이름·섞으면 안 되는 열·파티션 키를 그대로 쓴다."""
    for table in tables:
        for learned in known:
            if str(parent) in learned:
                learned.setdefault(table, learned[str(parent)])


def say_older(answer: str, tables: set[str], locale: str) -> str:
    """과거를 가진 다른 표에서 읽은 값이 있으면, 어느 표인지와 건수를 견줄 수 없음을 밝힌다."""
    if not tables or (_ONLY_RATES.search(answer) and all(t in answer for t in tables)):
        return answer
    return answer + _OLDER_LINE.get(locale, _OLDER_LINE["ko"]).format(table=", ".join(sorted(tables)))


# ── 쓸 수 없는 표 ─────────────────────────────────────────────────────────────

_DOTTED = re.compile(r"(?<![\w.])([A-Za-z_]\w*)\.([A-Za-z_]\w*)(?![\w.])")
_NAMED = re.compile(r"(?<![\w.])([A-Za-z]\w*_\w+)(?![\w.])\s*(?:표|테이블|テーブル|表|table\b)", re.I)


def named_tables(question: str) -> list[tuple[str, tuple[str, ...]]]:
    """질문이 콕 집은 표 이름 → 있는지 확인할 이름들. `표.열` 일 수 있어 점의 양쪽을 다 본다. 주소처럼 보이는 것은 뺀다."""
    out = [(m.group(0), (m.group(1), m.group(2))) for m in _DOTTED.finditer(question) if "_" in m.group(2) or m.group(2).isupper()]
    out += [(m.group(1), (m.group(1),)) for m in _NAMED.finditer(question)]
    return list(dict.fromkeys(out))[:2]


_UNUSABLE_NOTE = {
    "ko": "[DataLens 안내] 질문이 말한 표 {name} 은(는) 여기서 조회할 수 없습니다. 답의 첫 문장에 그 사실을 쓰고, 다른 표의 값으로 답한다면 어느 표인지 밝히세요.",
    "ja": "[DataLens 案内] 質問にあるテーブル {name} は、ここでは照会できません。回答の最初の一文でそのことを述べ、別のテーブルの値で答える場合はどのテーブルかを明記してください。",
}
_UNUSABLE_FIRST = {"ko": "말씀하신 {name} 표는 여기서 조회할 수 없습니다.{other}\n\n", "ja": "ご指定のテーブル {name} は、ここでは照会できません。{other}\n\n"}
_UNUSABLE_OTHER = {"ko": " 아래는 {table} 표에서 조회한 값입니다.", "ja": "以下は {table} テーブルから照会した値です。"}
_CANNOT = re.compile(r"없|않|못|불가|できま|できな|ありませ|不可|cannot|not ", re.I)


def unusable_note(names: list[str], locale: str) -> str:
    return _UNUSABLE_NOTE.get(locale, _UNUSABLE_NOTE["ko"]).format(name=", ".join(names))


def say_unusable(answer: str, names: list[str], used: str | None, locale: str) -> str:
    """첫 문장이 쓸 수 없는 표를 밝히지 않았으면 그 문장을 앞에 둔다."""
    lang = "ja" if locale == "ja" else "ko"
    head = answer.strip()[:200]
    if not names or (all(n in head for n in names) and _CANNOT.search(head)):
        return answer
    other = _UNUSABLE_OTHER[lang].format(table=used) if used else ""
    return _UNUSABLE_FIRST[lang].format(name=", ".join(names), other=other) + answer
