"""조회가 담은 범위와 답이 말하는 범위 맞추기 (ADR-052 · 2026-12-29).

조회는 돌았는데 답이 틀린 네 가지를 다룬다 — 미리보기로 받은 줄 수를 전체 곳수로 말함, 두 기간의 증감률을 모델이 손으로 셈함,
시간대별을 물었는데 분 단위로 묶어 앞 줄만 읽음, 무엇이 「나쁜」 것인지 정하지 않은 질문에 쓴 기준을 밝히지 않음.

특정 표 · 열 · 질문은 없다. 아는 것은 조회 인자와 이번 턴에 받은 줄뿐이고, 판단할 근거가 모자라면 아무것도 하지 않는다.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any

from datalens.application import query_check
from datalens.application.query_check import _aggregations, _leaf, _scope

# ── 시간대별 ──────────────────────────────────────────────────────────────────

_PER_HOUR = re.compile(r"시간\s*대\s*별|시간대\s*마다|(?<!\d)(?:1\s*)?시간\s*(?:별|마다|단위|간격)|매\s*시간|한\s*시간\s*(?:마다|단위|간격)"
                       r"|時間帯(?:別|ごと|毎)|(?<!\d)(?:1\s*)?時間(?:別|ごと|毎|単位|おき)|毎時|\bhourly\b|\b(?:by|per|each|every)\s+hour\b", re.I)
_PER_DAY = re.compile(r"일\s*별|일자\s*별|날짜\s*별|하루\s*단위|日別|日ごと|日付(?:別|ごと)|\b(?:by|per|each)\s+day\b", re.I)
#: 분 단위로 봐야 하는 말 — 있으면 고치지 않는다
_PER_MINUTE = re.compile(r"분\s*(?:단위|별|마다|간격|당)|(?<!\d)1\s*분(?!\d)|分(?:単位|別|ごと|毎|おき)|毎分|(?<!\d)1\s*分(?!\d)|\bminutes?\b|per[- ]minute", re.I)


def fix_time_unit(question: str, arguments: Any, columns: dict[str, str] | None = None) -> str | None:
    """「시간대별」을 물었는데 시각 열 그대로(또는 분으로) 묶은 집계를 한 시간으로 묶는다. 「일별」이면 하루로.

    한 시간에 60줄씩 와서 미리보기에는 앞의 몇십 분만 보였고, 모델은 그 줄로 답했다. 시각 열은 조회 기간을 건 열만 본다."""
    if not isinstance(arguments, dict) or not _aggregations(arguments) or _PER_MINUTE.search(question):
        return None
    unit = "hour" if _PER_HOUR.search(question) else "day" if _PER_DAY.search(question) else None
    scope, group_by = arguments.get("partition_scope"), arguments.get("group_by")
    time = _leaf(scope.get("column")) if isinstance(scope, dict) and scope.get("kind") == "time_range" else ""
    if unit is None or not time or not isinstance(group_by, list):
        return None
    kind = str((columns or {}).get(time) or "").lower()
    if kind and not kind.startswith(("datetime", "timestamp")):
        return None  # 날짜 열이거나 문자열이다
    for index, item in enumerate(group_by):
        raw = isinstance(item, str) and _leaf(item) == time
        if not raw and not (isinstance(item, dict) and item.get("bucket") == "minute" and _leaf(item.get("column")) == time):
            continue
        names = {item} if raw else {str(item.get("alias") or f"{time}_minute")}
        alias = f"{unit.upper()}_BUCKET"
        if alias in {str(a.get("alias")) for a in _aggregations(arguments)} | set(columns or ()):
            return None
        group_by[index] = {"column": time, "bucket": unit, "alias": alias}
        if isinstance(arguments.get("select"), list):
            kept = [c for c in arguments["select"] if _leaf(c.get("column") if isinstance(c, dict) else c) not in {time, *names}]
            arguments["select"] = kept
            if not kept:
                arguments.pop("select")
        for order in arguments.get("order_by") if isinstance(arguments.get("order_by"), list) else ():
            if isinstance(order, dict) and (order.get("column") in names or _leaf(order.get("column")) == time):
                order["column"] = alias
        return f"group_by/{index}: 질문이 {'시간대별' if unit == 'hour' else '일별'}이라 {time} 을 {unit} 로 묶음(이름 {alias})"
    return None


# ── 곳수 ──────────────────────────────────────────────────────────────────────

_HOW_MANY = re.compile(r"몇\s*(?:곳|개|대|명|군데|국|종)|(?:개수|곳수|대수|총\s*수|셀\s*수|기지국\s*수)|얼마나\s*(?:많은|되)|何\s*(?:箇所|か所|カ所|ヶ所|台|局|個|名|人|セル)|いくつ|\bhow many\b|\bnumber of\b", re.I)
_PLACES = re.compile(r"(?<![\d.,])(\d[\d,]*)\s*(?:곳|군데|개(?!\s*월)|대(?=[가는를의로 .,\n]|입|였|$)|명|国|局|台|箇所|か所|カ所|ヶ所|個|名)")
#: 일부임을 이미 밝힌 말
_PART_SAID = re.compile(r"상위|하위|일부|가운데|중에|앞의|보이는|표시|이상|上位|下位|一部|のうち|表示|以上|\btop\b|\bat least\b", re.I)


def group_count(arguments: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
    """열로 묶은 결과의 묶음 수 — {"shown": 보인 줄, "total": 전체(모르면 None)}. 모두 보였고 더 없으면 None. 기지국 번호와 셀 번호처럼 열 둘이 한 곳을 뜻하기도 한다.
    시간으로도 묶었으면 줄 수가 곳수가 아니라 보지 않는다."""
    group_by, rows = arguments.get("group_by") or [], payload.get("preview")
    count = payload.get("row_count")
    if not _aggregations(arguments) or not group_by or not all(isinstance(g, str) for g in group_by) or not isinstance(rows, list) or not isinstance(count, int):
        return None
    cut = any(isinstance(w, dict) and w.get("code") == "RESULT_TRUNCATED" for w in payload.get("warnings") or ())
    more = bool(payload.get("truncated")) or cut or (isinstance(arguments.get("limit"), int) and count >= arguments["limit"])
    if count <= len(rows) and not more:
        return None
    return {"shown": len(rows), "total": None if more else count, "rows": count, "key": " · ".join(_leaf(g) for g in group_by), "single": len(group_by) == 1}


#: 곳수를 셀 때의 줄 상한. 줄은 미리보기만큼만 모델에 가므로 크게 잡아도 글이 늘지 않는다
COUNT_LIMIT = 100_000


def fix_count_limit(question: str, arguments: Any) -> str | None:
    """「몇 곳인가」를 묶어서 세는 조회는 기본 상한(1,000줄)에서 잘려 「1,000곳」이 된다. 상한을 올려 전체 줄 수가 곧 곳수가 되게 한다."""
    if not isinstance(arguments, dict) or not _HOW_MANY.search(question) or not _aggregations(arguments) or query_check.asked_rank(question):
        return None
    group_by, limit = arguments.get("group_by"), arguments.get("limit")
    if not isinstance(group_by, list) or not group_by or not all(isinstance(g, str) for g in group_by) or (isinstance(limit, int) and limit >= COUNT_LIMIT):
        return None
    if isinstance(limit, int) and re.search(rf"(?<!\d){limit}\s*(?:곳|개|대|명|台|局|個|箇所|か所)", question):
        return None  # 「10곳만」처럼 줄 수를 정한 질문이다
    arguments["limit"] = COUNT_LIMIT
    return "limit: 곳수를 물어 상한을 올림(전체 줄 수 row_count 가 곳수다)"


def count_note(question: str, found: dict[str, Any]) -> str:
    """곳수를 물었거나 일부만 보였을 때 결과에 붙일 말. 「상위 N」만 물은 조회는 빈 글."""
    if found["total"] is not None:
        return f"조건에 맞는 {found['key']} 는 모두 {found['total']:,} 이고 여기에는 {found['shown']:,} 줄만 보인다. 곳수를 말할 때는 {found['total']:,} 을 쓴다"
    if not _HOW_MANY.search(question):
        return ""
    if not found["single"]:
        return (f"{found['rows']:,} 줄에서 잘렸으므로 전체 {found['key']} 수는 아직 모른다. {found['rows']:,} 을 곳수로 답하지 않는다. "
                "limit 을 빼고 다시 조회해 row_count 를 쓴다")
    return (f"{found['rows']:,} 줄에서 잘렸으므로 전체 {found['key']} 수는 아직 모른다. {found['rows']:,} 을 곳수로 답하지 않는다. "
            f'having 이 없으면 묶지 말고 {{"function":"count_distinct","column":"{found["key"]}","alias":"N"}} 로 세고, having 이 있으면 limit 을 빼고 다시 조회해 row_count 를 쓴다')


def wrong_count(question: str, answer: str, counts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """보인 줄 수(또는 잘린 줄 수)를 전체 곳수로 말한 답이면 그 조회의 곳수. 나중 조회에서 다 셌으면 없음."""
    asked = bool(_HOW_MANY.search(question))
    for found in reversed(counts):
        if found["total"] is not None and re.search(rf"(?<![\d.,]){found['total']:,}(?![\d,])|(?<![\d.,]){found['total']}(?!\d)", answer):
            continue
        if found["total"] is None and not asked:
            continue
        partial = {found["shown"], found["rows"]} - {found["total"]}
        for line in re.split(r"\n|(?<=[.。])\s*", answer):
            for m in _PLACES.finditer(line):
                n = int(m.group(1).replace(",", ""))
                if n > 2 and n in partial and not _PART_SAID.search(line) and not re.search(rf"(?<!\d){n}\s*(?:곳|군데|개|대|명|国|局|台|箇所|か所|カ所|ヶ所|個|名)", question):
                    return {**found, "said": n}
    return None


# ── 증감 ──────────────────────────────────────────────────────────────────────

_CHANGE = re.compile(r"증감|증가|감소|늘었|늘어|줄었|줄어|올랐|올라|내렸|떨어졌|상승|하락|변화|달라|대비|비교|차이|보다|増減|増加|減少|増え|減っ|上昇|低下|変化|比べ|比較|差|より"
                     r"|\b(?:change|increase|decrease|compare|versus|vs|growth|drop(?:ped)?)\b", re.I)
_PCT = re.compile(r"(?<![\d.])[-+−±]?(\d[\d,]*(?:\.\d+)?)\s*(?:%|％|퍼센트|パーセント)")
CHANGE_ROWS = 24
Runs = list[tuple[dict[str, Any], dict[str, Any]]]


def _delta(before: Any, after: Any, points: bool) -> dict[str, Any] | None:
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (before, after)):
        return None
    gap = round(after - before, 4)
    out = {"before": before, "after": after, "difference": f"{gap:+.2f}%p" if points else gap}
    if not points:
        out["change"] = f"{gap / abs(before) * 100:+.2f}%" if before else "앞의 값이 0 이라 증감률이 없다"
    return out


def _compared(arguments: dict[str, Any], pairs: list[tuple[str, dict[str, Any], dict[str, Any]]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, before, after in pairs[:CHANGE_ROWS]:
        for a in _aggregations(arguments):
            alias = str(a.get("alias"))
            found = _delta(before.get(alias), after.get(alias), a.get("function") == "ratio_pct")
            if found:
                out.setdefault(name, {})[alias] = found
    return out


def _named(row: dict[str, Any], keys: list[str]) -> str:
    return " · ".join(str(row.get(k)) for k in keys) or "all"


def _rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in payload.get("preview") or () if isinstance(r, dict)]


def changes(arguments: dict[str, Any], payload: dict[str, Any], earlier: Runs) -> dict[str, Any]:
    """기간만 다른 두 조회, 또는 두 구간으로 나온 시간 묶음의 차와 증감률. 기준은 언제나 앞선 기간이다.

    합계는 두 기간의 길이가 같을 때만 견준다. 「하루의 일부」인 날이 섞인 묶음은 부르는 쪽이 넘기지 않는다."""
    group_by = arguments.get("group_by") or []
    if not isinstance(group_by, list) or not _aggregations(arguments):
        return {}
    buckets = [g for g in group_by if isinstance(g, dict)]
    keys = [_leaf(g) for g in group_by if isinstance(g, str)]
    if len(buckets) == 1:
        alias, rows = str(buckets[0].get("alias") or f"{_leaf(buckets[0].get('column'))}_{buckets[0].get('bucket')}"), _rows(payload)
        times = sorted({str(r.get(alias)) for r in rows})
        if len(times) != 2 or payload.get("row_count") != len(rows):
            return {}
        held = {(str(r.get(alias)), _named(r, keys)): r for r in rows}
        pairs = [(name, held[times[0], name], held[times[1], name]) for name in dict.fromkeys(n for _, n in held) if (times[0], name) in held and (times[1], name) in held]
        found = _compared(arguments, pairs)
        return {"before_period": times[0], "after_period": times[1], "values": found} if found else {}
    if buckets:
        return {}

    def rest(spec: dict[str, Any]) -> str:
        scope = {k: v for k, v in (spec.get("partition_scope") or {}).items() if k not in ("from", "to", "inclusive_end")}
        kept = {k: v for k, v in spec.items() if k not in ("order_by", "limit", "session_id", "confirmation_token")}
        return json.dumps({**kept, "partition_scope": scope}, sort_keys=True, default=str)

    now = _scope(arguments)
    for other, held_payload in reversed(earlier):
        then = _scope(other)
        if now is None or then is None or rest(other) != rest(arguments) or (now[1], now[2]) == (then[1], then[2]):
            continue
        if max(now[1], then[1]) <= min(now[2], then[2]):
            continue  # 겹친 기간은 견줄 수 없다
        same = abs((now[2] - now[1]) - (then[2] - then[1])) <= timedelta(minutes=1)
        first, second = ((then, held_payload), (now, payload)) if then[1] < now[1] else ((now, payload), (then, held_payload))
        before = {_named(r, keys): r for r in _rows(first[1])}
        after = {_named(r, keys): r for r in _rows(second[1])}
        measured = arguments if same else {**arguments, "aggregations": [a for a in _aggregations(arguments) if a.get("function") in ("ratio_pct", "mean", "min", "max")]}
        found = _compared(measured, [(n, before[n], after[n]) for n in before if n in after])
        if found:
            span = lambda s: f"{s[1].isoformat()} ~ {s[2].isoformat()}"  # noqa: E731
            return {"before_period": span(first[0]), "after_period": span(second[0]), "values": found}
    return {}


def said_changes(answer: str, results: Runs) -> list[dict[str, Any]]:
    """답이 함께 적은, 같은 수치의 두 시점 값에서 계산한 증감. 시간 묶음의 여러 줄 가운데 둘을 골라 견준 답은 `changes` 로 미리 줄 수 없다.

    같은 열의 합계 가운데 답에 적힌 값이 꼭 둘이고 시점이 다를 때만 낸다."""
    said = {int(m.group().replace(",", "")) for m in re.finditer(r"(?<![\d.,])\d[\d,]*\d(?![\d,]*\.\d)", answer)}
    held: dict[str, dict[tuple[str, str], int]] = {}
    for arguments, payload in results:
        group_by = arguments.get("group_by") or []
        buckets = [str(g.get("alias")) for g in group_by if isinstance(g, dict)]
        keys, scope = [_leaf(g) for g in group_by if isinstance(g, str)], _scope(arguments)
        if len(buckets) > 1 or scope is None:
            continue
        for a in _aggregations(arguments):
            if a.get("function") not in ("sum", "count", "count_distinct"):
                continue
            name = json.dumps([arguments.get("source"), arguments.get("filters"), {k: v for k, v in a.items() if k != "alias"}], sort_keys=True, default=str)
            for row in _rows(payload):
                value = row.get(str(a.get("alias")))
                if isinstance(value, int) and not isinstance(value, bool) and value >= 100 and value in said:
                    at = re.sub(r"(?<=\d)T(?=\d)", " ", str(row.get(buckets[0]))) if buckets else scope[1].isoformat(" ")
                    held.setdefault(name, {})[at[:16], _named(row, keys)] = value
    out = []
    for values in held.values():
        times = sorted(values)
        if len(times) == 2 and times[0][0] != times[1][0] and times[0][1] == times[1][1]:
            found = _delta(values[times[0]], values[times[1]], False)
            if found:
                out.append({"before_period": times[0][0], "after_period": times[1][0], "values": {times[0][1]: {"합계": found}}})
    return out


CHANGES_NOTE = ("changes 는 서버가 계산한 두 기간의 차와 증감률이다. 기준은 앞선 기간(before)이다. 증감을 말할 때는 직접 셈하지 말고 difference · change 를 "
                "그대로 옮긴다. 비율 지표는 차를 %p 로 말한다")


def wrong_changes(question: str, answer: str, found: list[dict[str, Any]], known: set[str]) -> list[dict[str, Any]]:
    """답의 증감 줄에 서버가 계산한 증감률과 다른 % 가 있으면 맞는 값. ``known`` = 결과와 질문에 있는 % 값."""
    if not found or not _CHANGE.search(question):
        return []
    truth: list[tuple[str, str, float]] = []
    for item in found:
        for name, values in item["values"].items():
            for alias, v in values.items():
                shown = v.get("change", v["difference"])
                m = re.fullmatch(r"[-+](\d+\.\d+)%p?", str(shown))
                if m:
                    truth.append((f"{name} {alias}" if name != "all" else alias, str(shown), float(m.group(1))))
    if not truth:
        return []

    def same(said: str, value: float) -> bool:
        digits = len(said.split(".")[1]) if "." in said else 0
        return abs(float(said) - value) < 10 ** -digits

    others = [float(k) for k in known]
    # 「앞 기간의 N%」로 말한 것도 맞는 말이다
    others += [100 - v for _, s, v in truth if s.startswith("-") and v <= 100] + [100 + v for _, s, v in truth if s.startswith("+")]
    wrong, right = [], False
    for line in answer.splitlines():
        if not _CHANGE.search(line):
            continue
        for m in _PCT.finditer(line):
            said = m.group(1).replace(",", "")
            if any(same(said, v) for _, _, v in truth):
                right = True
            elif not any(same(said, v) for v in others):
                wrong.append(said)
    if not wrong:
        return []
    out = []
    for said in dict.fromkeys(wrong):
        name, shown, value = min(truth, key=lambda t: abs(t[2] - float(said)))
        if not right or abs(value - float(said)) <= 1.0:  # 맞는 증감률도 함께 적었고 멀리 떨어진 수면 다른 것을 견준 말일 수 있다
            out.append({"항목": name, "맞는 증감": shown, "답에 적은 값": f"{said}%"})
    return out


def percents(value: Any) -> set[str]:
    """결과나 글에 있는, % 로 말할 수 있는 값."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    out = {m.group(1).replace(",", "") for m in _PCT.finditer(text)}
    return out | set(re.findall(r"(?<![\d.\-:])\d{1,3}\.\d+(?![\d.])", text))


# ── 합과 건수로 나눠 담긴 평균 ────────────────────────────────────────────────

_SUM_NAME = re.compile(r"^(.+)_(?:SUM|TIME|TOTAL|TOT)$", re.I)
_DIVISION = re.compile(r"^\s*(?:SUM\()?\s*([A-Za-z_]\w*)\s*\)?\s*/\s*(?:SUM\()?\s*([A-Za-z_]\w*)\s*\)?\s*$", re.I)
_MICRO = re.compile(r"microseconds?|마이크로\s*초|マイクロ秒|[µμ]s", re.I)


def _count_of(column: str, columns: Any) -> str | None:
    """합 열(X_SUM · X_TIME)의 짝인 건수 열(X_CNT · X_COUNT)."""
    m = _SUM_NAME.match(column)
    known = {str(c).lower(): str(c) for c in columns or ()}
    return next((known[n] for n in ((f"{m.group(1)}_{s}".lower()) for s in ("cnt", "count")) if n in known), None) if m else None


def fix_average(arguments: Any, columns: Any) -> str | None:
    """합과 건수로 나눠 담긴 값의 평균은 줄 평균이 아니라 합 ÷ 건수다. `mean(X_SUM)` 이나 「X_SUM / X_CNT」를 두 합계로 바꾼다.

    줄마다의 합을 평균한 값(천만 단위)이 응답시간으로 답해졌다. 나눗셈은 서버가 `averages` 로 준다."""
    if not isinstance(arguments, dict) or not columns:
        return None
    made, notes, gone = [], [], set()
    for a in _aggregations(arguments):
        text = str(a.get("column") or "")
        parts, name = _DIVISION.match(text), _leaf(text)
        top, count = (parts.group(1), parts.group(2)) if parts else (name, _count_of(name, columns) if a.get("function") in ("mean", "avg") else None)
        if a.get("where") or a.get("minus") or not count or top not in columns or count not in columns or _count_of(top, columns) != count:
            made.append(a)
            continue
        made += [{"function": "sum", "column": c, "alias": c} for c in (top, count) if c not in {x.get("alias") for x in made}]
        gone.add(str(a.get("alias")))
        notes.append(f"aggregations: {a.get('alias')} → {top} 과 {count} 의 합계(평균은 averages 에 계산해 준다)")
    if not notes:
        return None
    arguments["aggregations"] = made
    if isinstance(arguments.get("select"), list):
        named = gone | {str(a.get("alias")) for a in made}
        arguments["select"] = [c for c in arguments["select"] if _leaf(c.get("column") if isinstance(c, dict) else c) not in named]
        if not arguments["select"]:
            arguments.pop("select")
    for key, field in (("order_by", "column"), ("having", "alias")):
        if isinstance(arguments.get(key), list):
            kept = [o for o in arguments[key] if not (isinstance(o, dict) and str(o.get(field)) in gone)]
            if len(kept) != len(arguments[key]):
                arguments.pop("limit", None)  # 평균으로는 줄을 세울 수 없다 — 잘라 받으면 엉뚱한 줄만 남는다
            arguments[key] = kept
            if not kept:
                arguments.pop(key)
    return " · ".join(notes)


def fix_selected_totals(arguments: Any) -> list[str]:
    """합계를 낸 열을 `select` 에도 그대로 적거나 두 합계의 나눗셈을 적은 것을 뺀다 — 집계값은 적지 않아도 함께 나온다.

    도구가 거절하는데 모델은 별칭만 바꿔 같은 조회를 다섯 번 되풀이하고 포기했다."""
    if not isinstance(arguments, dict):
        return []
    items, notes = _aggregations(arguments), []
    columns = {str(a.get("alias")): _leaf(a.get("column")) for a in items if a.get("function") == "sum" and not a.get("minus") and not a.get("where")}
    if not items:
        return []
    grouped = {_leaf(g.get("column") if isinstance(g, dict) else g) for g in arguments.get("group_by") or ()}
    known = {_leaf(a.get("column")) for a in items if a.get("column")}

    def pair(name: Any) -> tuple[str, str] | None:
        parts = _DIVISION.match(str(name or ""))
        a, b = ((columns.get(x, x) for x in parts.groups()) if parts else (None, None))
        return (a, b) if a in columns.values() and b in columns.values() else None

    if isinstance(arguments.get("select"), list):
        kept = []
        for item in arguments["select"]:
            name = item.get("column") if isinstance(item, dict) else item
            if name and (_leaf(name) not in known or _leaf(name) in grouped) and not pair(name):
                kept.append(item)
        if len(kept) != len(arguments["select"]):
            notes.append("select: 합계를 낸 열은 뺌 — 집계값은 select 에 적지 않아도 별칭으로 함께 나온다")
            arguments["select"] = kept
            if not kept:
                arguments.pop("select")
    if isinstance(arguments.get("order_by"), list):
        # 평균으로는 줄을 세울 수 없다 — 나눠 담긴 짝이면 전부 받아 averages 로 순위를 준다
        kept = [o for o in arguments["order_by"] if not (isinstance(o, dict) and (p := pair(o.get("column"))) and _count_of(p[0], columns.values()) == p[1])]
        if len(kept) != len(arguments["order_by"]):
            notes.append("order_by: 두 합계의 나눗셈은 뺌(평균은 averages 에 계산해 준다)")
            arguments["order_by"] = kept
            arguments.pop("limit", None)
            if not kept:
                arguments.pop("order_by")
    return notes


_AVERAGE = re.compile(r"평균|平均|\baverage\b|\bmean\b", re.I)


def fix_average_order(question: str, arguments: Any) -> str | None:
    """평균을 물었는데 나눠 담긴 합계(X_SUM)로 줄을 세운 것을 푼다. 전부 받아야 평균 순으로 놓을 수 있다.

    합계에 「평균」이라는 별칭을 붙이고 그 순서로 한 줄만 받아, 건수가 많은 곳을 평균이 가장 긴 곳으로 답했다."""
    if not isinstance(arguments, dict) or not _AVERAGE.search(question) or not isinstance(arguments.get("order_by"), list):
        return None
    totals = {str(a.get("alias")): _leaf(a.get("column")) for a in _aggregations(arguments) if a.get("function") == "sum" and not a.get("minus") and not a.get("where")}
    first = arguments["order_by"][0] if arguments["order_by"] else None
    name = str(first.get("column") or first.get("alias") or "") if isinstance(first, dict) else ""
    top = totals.get(name) or (_leaf(name) if _leaf(name) in totals.values() else None)
    if not top or not _count_of(top, totals.values()):
        return None
    arguments.pop("order_by")
    arguments.pop("limit", None)
    return f"order_by: {name} 은 합계라 평균의 순서가 아니어서 뺌(평균은 averages 에 계산해 준다)"


def fix_count_direction(question: str, arguments: Any) -> str | None:
    """「가장 많은 · 적은」을 물었는데 합계의 정렬 방향이 없거나 반대면 질문의 방향으로 맞춘다.

    방향을 빠뜨리면 작은 값부터 나온다. 비율과 좋다 · 나쁘다는 방향이 지표의 뜻에 달려 있어 건드리지 않는다."""
    asked = query_check.asked_rank(question)
    order = arguments.get("order_by") if isinstance(arguments, dict) else None
    if asked is None or asked[1] or asked[2] is not None or not isinstance(order, list) or not order or not isinstance(order[0], dict):
        return None
    name = str(order[0].get("column") or "")
    if name not in {str(a.get("alias")) for a in _aggregations(arguments) if a.get("function") in ("sum", "count", "count_distinct")}:
        return None
    if str(order[0].get("direction") or "asc").lower() == asked[0]:
        return None
    order[0]["direction"] = asked[0]
    return f"order_by: 질문의 순위대로 {name} 을 {'작은' if asked[0] == 'asc' else '큰'} 값부터 놓음"


_LONGEST = re.compile(r"(?:가장|제일)\s*(?:긴|길|느린|느리)|最も(?:長|遅)|一番(?:長|遅)|\b(?:longest|slowest)\b", re.I)
_SHORTEST = re.compile(r"(?:가장|제일)\s*(?:짧|빠른|빠르)|最も(?:短|速)|一番(?:短|速)|\b(?:shortest|fastest)\b", re.I)
AVERAGES_NOTE = "averages 는 질문의 순위대로 놓았다. 순위는 줄의 순서가 아니라 averages 의 순서로 말하고, 그 값을 그대로 옮긴다"


def longest(question: str) -> str | None:
    """「가장 긴 · 느린」은 큰 값부터, 「가장 짧은 · 빠른」은 작은 값부터. 둘 다이거나 없으면 None."""
    long, short = bool(_LONGEST.search(question)), bool(_SHORTEST.search(question))
    return None if long == short else "desc" if long else "asc"


def learn_units(units: dict[str, set[str]], table: Any, columns: Any) -> None:
    """설명에 마이크로초라고 적힌 열을 모은다."""
    if table and isinstance(columns, list):
        units.setdefault(str(table), set()).update(str(c["name"]) for c in columns if isinstance(c, dict) and c.get("name") and _MICRO.search(str(c.get("comment") or "")))


def averages(arguments: dict[str, Any], payload: dict[str, Any], micro: set[str], rank: str | None = None) -> dict[str, Any]:
    """X_SUM 과 X_CNT 의 합계를 함께 받은 줄마다 그 평균. 마이크로초면 ms 로 바꿔 준다.

    ``rank``(asc · desc)를 주면 평균 순으로 놓는다 — 줄의 순서는 평균 순이 아니라, 맨 앞 줄을 가장 큰 곳으로 답했다."""
    totals = {_leaf(a.get("column")): str(a.get("alias")) for a in _aggregations(arguments) if a.get("function") == "sum" and not a.get("minus") and not a.get("where")}
    held = {str(a.get("alias")) for a in _aggregations(arguments)}
    out: dict[str, Any] = {}
    for top, alias in totals.items():
        count = _count_of(top, totals)
        if not count:
            continue
        def mean(row: dict[str, Any], alias: str = alias, count: str = count) -> float:
            a, b = row.get(alias), row.get(totals[count])
            return a / b if isinstance(a, (int, float)) and isinstance(b, (int, float)) and b > 0 else 0.0

        for row in sorted(_rows(payload), key=mean, reverse=rank == "desc") if rank else _rows(payload):
            a, b = row.get(alias), row.get(totals[count])
            if isinstance(a, (int, float)) and isinstance(b, (int, float)) and b > 0:
                value = f"{a / b / 1000:.2f} ms" if top in micro else round(a / b, 4)
                out.setdefault(f"{top} / {count}", {})[" · ".join(str(v) for k, v in row.items() if k not in held) or "all"] = value
    return out


def rank_by_average(arguments: dict[str, Any], payload: dict[str, Any], micro: set[str], rank: str | None) -> dict[str, Any] | None:
    """평균의 순위를 물었으면 줄마다 평균을 더해 그 순서로 놓은 {alias, keys, rows}. 받은 줄이 전부일 때만 한다.

    순위대로 놓은 `averages` 를 함께 줘도 줄에 보이는 합계가 가장 큰 곳을 답했다 — 줄 자체가 평균 순이어야 한다."""
    totals = {_leaf(a.get("column")): str(a.get("alias")) for a in _aggregations(arguments) if a.get("function") == "sum" and not a.get("minus") and not a.get("where")}
    pairs = [(top, count) for top in totals if (count := _count_of(top, totals))]
    rows, keys = _rows(payload), [_leaf(g) for g in arguments.get("group_by") or () if isinstance(g, str)]
    if not rank or len(pairs) != 1 or not keys or len(rows) < 2 or payload.get("row_count") != len(rows) or any(k not in r for r in rows for k in keys):
        return None
    top, count = pairs[0]
    alias, made = "AVG_" + re.sub(r"_?SUM$", "", top, flags=re.I) + ("_MS" if top in micro else ""), []
    for row in rows:
        a, b = row.get(totals[top]), row.get(totals[count])
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and b > 0:
            made.append({**{k: row[k] for k in keys}, alias: round(a / b / 1000, 2) if top in micro else round(a / b, 4), **row})
    # 건수가 0 인 줄은 평균이 없다 — 순위에 넣지 않는다
    return {"alias": alias, "keys": keys, "rows": sorted(made, key=lambda r: r[alias], reverse=rank == "desc")} if made else None


# ── 종류를 넘은 순위 ──────────────────────────────────────────────────────────

def rank_across_kinds(question: str, arguments: dict[str, Any], separates: dict[str, dict[str, list[str]]], labels: query_check.Labels) -> str | None:
    """대상과 종류로 함께 묶고 비율로 줄을 세운 조회. 종류마다 평소 비율이 달라 맨 앞은 늘 「원래 낮은 종류」다 — 대상이 나쁜 것이 아니다."""
    source, group_by, order = arguments.get("source"), arguments.get("group_by"), arguments.get("order_by")
    table = str(source.get("table")) if isinstance(source, dict) else ""
    if not isinstance(group_by, list) or not isinstance(order, list) or not order or not isinstance(order[0], dict) or query_check._ALL_KINDS.search(question):
        return None
    rates = {str(a.get("alias")) for a in _aggregations(arguments) if a.get("function") == "ratio_pct"}
    keys = [_leaf(g) for g in group_by if isinstance(g, str)]
    kinds = [k for k in keys if k in separates.get(table, {})]
    if str(order[0].get("column")) not in rates or len(kinds) != 1 or len(keys) < 2:
        return None
    filters = arguments.get("filters") if isinstance(arguments.get("filters"), dict) else {}
    if any(isinstance(c, dict) and _leaf(c.get("column")) == kinds[0] and c.get("operator") == "eq" for c in filters.get("all") or ()):
        return None
    names = ", ".join(f"{v}={n[0]}" for v, n in labels.get(table, {}).get(kinds[0], {}).items() if n)
    return (f"{kinds[0]} 종류마다 평소 비율이 다른데 종류를 넘어 비율 순으로 줄을 세웠다 — 원래 비율이 낮은 종류가 맨 앞에 와서 어느 대상이 나쁜지 알 수 없다. "
            f"filters.all 에 {kinds[0]} 한 값(eq)을 골라 넣고 group_by 에서 빼라{f'({names})' if names else ''}. 고른 종류를 답에 밝힌다")


# ── 기준을 정하지 않은 질문 ───────────────────────────────────────────────────

_VAGUE = re.compile(r"나쁜|나빴|나쁘|안\s*좋|좋지\s*않|문제\s*(?:가|는|인|있|많|없|되)|이상한|이상\s*있|심한|심했|심각|취약|상태가|붐비|바쁜|혼잡|좋은|좋았"
                    r"|悪い|悪か|良い|良か|問題(?:が|の|な)|おかしい|ひどい|ひどか|深刻|混雑|混んで|忙しい|調子|\b(?:worst|bad|best|busiest|problematic|poor)\b", re.I)
#: 지표를 말했으면 기준이 정해진 질문이다
_MEASURE = re.compile(r"속도|처리율|처리량|지연|응답|트래픽|데이터량|사용량|용량|가입자|이용자|사용자|시도|건수|횟수|시간이|재전송|기준|速度|スループット|遅延|応答|トラフィック|加入者|利用者"
                      r"|試行|件数|回数|再送|基準|\b(?:latency|throughput|traffic|users?|attempts?|delay)\b", re.I)
_BASIS_SAID = re.compile(r"기준|순으로|순서로|따라|으로\s*(?:보면|봤|판단|따졌)|基準|順に|順で|で見る|で見た|に基づ|based on|\bby\b", re.I)


def vague(question: str) -> bool:
    """무엇으로 견줄지 말하지 않고 좋고 나쁨만 물었나."""
    return bool(_VAGUE.search(question)) and not any(p.search(question) for p in (_MEASURE, query_check._RATE, query_check._COUNT, query_check._GOOD, query_check._BAD))


def chosen(arguments: dict[str, Any]) -> bool:
    """조회가 값으로 줄을 세웠거나 걸렀나 — 그때만 고른 기준이 있다."""
    names = {str(a.get("alias")) for a in _aggregations(arguments)}
    order = arguments.get("order_by") if isinstance(arguments.get("order_by"), list) else []
    return bool(arguments.get("having")) or any(isinstance(o, dict) and str(o.get("column")) in names for o in order)


BASIS_NOTE = ("질문은 무엇을 기준으로 볼지 정하지 않았다. 답의 첫 문장에 이번 조회가 쓴 기준(aggregation_meaning 의 값을 열 이름이 아닌 쉬운 말로)과 기간을 밝히고, "
              "다른 기준으로도 볼 수 있으면 끝에 한 문장으로 말한다")


def basis_missing(question: str, answer: str) -> bool:
    return vague(question) and not _BASIS_SAID.search(answer)


# ── 없는 열 ───────────────────────────────────────────────────────────────────

def absent_column(details: dict[str, Any], seen: dict[tuple[str, str], int]) -> str:
    """같은 표에서 같은 없는 열을 두 번째로 고른 조회에 붙일 말. 나머지 인자가 달라져도 같은 거절이다."""
    table, column, columns = details.get("table"), details.get("column"), details.get("columns")
    if not table or not column or not isinstance(columns, list):
        return ""
    key = (str(table), _leaf(column).lower())
    seen[key] = seen.get(key, 0) + 1
    if seen[key] < 2:
        return ""
    text = f" {table} 에는 {column} 이 없다고 {seen[key]}번 거절됐다. 이 열을 다시 쓰지 않는다. {table} 에 있는 열: {', '.join(map(str, columns))}."
    if details.get("tables_with_column"):
        return text + f" {column} 은 {', '.join(details['tables_with_column'])} 에 있다 — source.table 을 바꾸려면 그 표를 schema 로 먼저 본다."
    return text + f" 쓸 수 있는 다른 표에도 {column} 은 없다. 위 열 가운데 뜻이 가장 가까운 것으로 바꾸거나 그 조건을 빼고 조회한 뒤, 바꾼 것을 답에 밝힌다."
