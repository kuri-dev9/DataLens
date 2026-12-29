"""질문과 조회가 어긋났는지, 답의 표가 결과와 어긋났는지 보는 검사 (ADR-044 · 2026-12-29).

세 가지 오답이 오류 없이 나갔다 — 콜 유형을 말한 질문에 유형 조건이 빠짐, 성공률이 가장 낮은 곳을 물었는데 시도가
많은 순으로 고름, 답의 표에서 시도와 성공 칸이 바뀜. 셋 다 도구 결과는 정상이라 기존 검사(인자 모양·근거 없는
수치)에 걸리지 않는다.

여기에는 특정 표·열·질문이 없다. 아는 것은 넷뿐이다.

* QueryForge 가 schema 결과에 실어 준 열 값의 이름(`labels`) — 질문이 그 이름을 말하면 그 값을 골라야 한다
* 「가장 낮은」「상위」 같은 순위 말과 「성공률」 같은 지표 말 — 정렬 방향·대상이 맞아야 한다
* 질문이 말한 시각 구간 — 「18시부터 19시」를 물으면 그 한 시간만 더해야 한다(ADR-045)
* 이번 턴에 받은 결과 행 — 답의 표에서 같은 행의 값이 다른 이름의 칸에 있으면 안 된다

판단할 근거가 모자라면(두 방향을 다 말함·지표를 모름) 아무것도 하지 않는다. 틀린 되묻기는 시간만 쓴다.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

#: 표 → 열 → 값 → 이름들
Labels = dict[str, dict[str, dict[str, list[str]]]]

_LOW = re.compile(r"가장\s*(?:낮|적|작)|제일\s*(?:낮|적|작)|최저|하위|(?:낮|적|작)은\s*(?:순|차례)|最も(?:低|少)|一番(?:低|少)|最低|最少|下位"
                  r"|(?:低い|少ない)順|\b(?:lowest|fewest|bottom)\b"
                  # 「낮은 기지국 3곳」「低いSGWを下から3台」 — 몇 개를 고르라는 말이 붙으면 순위다
                  r"|(?:낮|적|작)(?:은|았던|던)\s[^\n,.?]{0,20}?\d+\s*(?:곳|개|대|명)|(?:低い|少ない|低かった|少なかった)[^\n。、?？]{0,16}?\d+\s*(?:つ|台|箇所|か所|カ所|局)", re.I)
_HIGH = re.compile(r"가장\s*(?:높|많|큰|크)|제일\s*(?:높|많|큰|크)|최고|상위|(?:높|많|큰)은?\s*(?:순|차례)|最も(?:高|多)|一番(?:高|多)|最高|最多"
                   r"|上位|(?:高い|多い)順|\b(?:highest|most|top)\b"
                   r"|(?:높|많|큰|컸)(?:은|았던|던)?\s[^\n,.?]{0,20}?\d+\s*(?:곳|개|대|명)|(?:高い|多い|高かった|多かった)[^\n。、?？]{0,16}?\d+\s*(?:つ|台|箇所|か所|カ所|局)", re.I)
_RATE = re.compile(r"률|[가-힣]율|퍼센트|率|割合|%|\brates?\b|\bratio\b|percent", re.I)
_COUNT = re.compile(r"시도|건수|횟수|인원|콜\s*수|試行|件数|回数|人数|呼数|attempts?|count", re.I)
_GOOD = re.compile(r"성공|소통|成功|疎通|succ", re.I)
_BAD = re.compile(r"실패|거절|절단|손실|오류|失敗|拒否|切断|損失|エラー|fail|reject|drop|loss|err|timeout", re.I)
# 「나쁜 것」의 종류 — 절단은 붙은 콜이 끊긴 것이고 실패는 붙지 못한 것이다. 둘을 같은 순위로 보면 맞는 조회를 틀린 조회로 바꾼다
_DROP = re.compile(r"절단|切断|drop", re.I)
_FAIL = re.compile(r"실패|거절|失敗|拒否|fail|reject", re.I)
_ALL_KINDS = re.compile(r"유형별|종류별|모든\s*유형|전체\s*유형|다른\s*유형|유형마다|種別ごと|種別別|全種別|すべての種別|by type|all types", re.I)
_RATE_NAME = re.compile(r"rat(?:e|io)|pct|percent|률|율$|率", re.I)

RATIO_EXAMPLE = ('{"function":"ratio_pct","numerator":"<분자 열>","denominator":"<분모 열>","alias":"RATE"} '
                 '(실패율처럼 뺀 값의 비율은 "numerator_minus" 에 뺄 열을 준다)')


def _leaf(name: Any) -> str:
    return str(name or "").rsplit(".", 1)[-1]


def _aggregations(arguments: dict[str, Any]) -> list[dict[str, Any]]:
    return [a for a in arguments.get("aggregations") or () if isinstance(a, dict)]


# ── 열 값의 이름 ───────────────────────────────────────────────────────────────

def learn_labels(labels: Labels, table: Any, columns: Any) -> None:
    """schema describe_table 결과의 열에서 `labels` 를 모은다."""
    if not table or not isinstance(columns, list):
        return
    for column in columns:
        if isinstance(column, dict) and column.get("name") and isinstance(column.get("labels"), dict):
            labels.setdefault(str(table), {})[str(column["name"])] = {
                str(value): [str(n) for n in (names if isinstance(names, list) else [names])]
                for value, names in column["labels"].items()
            }


def named_values(question: str, labels: dict[str, list[str]]) -> dict[str, str]:
    """질문이 이름으로 말한 값 → 그 이름. 긴 이름부터 찾고 찾은 자리는 지운다(「확장 서비스 발신」이 「서비스 발신」으로 읽히지 않게)."""
    text = re.sub(r"\s+", "", question).lower()
    names = sorted(((re.sub(r"\s+", "", name).lower(), value, name) for value, all_names in labels.items() for name in all_names),
                   key=lambda item: -len(item[0]))
    found: dict[str, str] = {}
    for key, value, name in names:
        if len(key) < 2:
            continue
        # 영문 약어는 다른 낱말의 일부일 수 있다(TAU ⊂ status) — 영문·숫자가 이어지지 않는 자리만
        pattern = re.escape(key)
        if key[0].isascii() and key[0].isalnum():
            pattern = r"(?<![a-z0-9])" + pattern
        if key[-1].isascii() and key[-1].isalnum():
            pattern += r"(?![a-z0-9])"
        text, hits = re.subn(pattern, "\0", text)
        if hits:
            found.setdefault(value, name)
    return found


def _picked(arguments: dict[str, Any], column: str) -> set[str] | None:
    """조회가 그 열에서 고른 값들. 그 열로 묶었으면 None(값마다 따로 나온다), 고르지 않았으면 빈 집합."""
    if any(_leaf(g.get("column") if isinstance(g, dict) else g) == column for g in arguments.get("group_by") or ()):
        return None
    filters = arguments.get("filters")
    conditions: list[Any] = []
    if isinstance(filters, dict):
        conditions += [c for c in filters.get("all") or ()]
        for group in filters.get("any_groups") or ():
            conditions += group if isinstance(group, list) else []
    conditions += [a["where"] for a in _aggregations(arguments) if isinstance(a.get("where"), dict)]
    out: set[str] = set()
    for c in conditions:
        if isinstance(c, dict) and _leaf(c.get("column")) == column and c.get("operator") in ("eq", "in"):
            out |= {str(v) for v in (c["values"] if isinstance(c.get("values"), list) else [c.get("value")]) if v is not None}
    return out


def label_problem(question: str, arguments: dict[str, Any], labels: Labels) -> str | None:
    """질문이 이름으로 말한 값을 조회가 고르지 않았으면 고칠 말."""
    source = arguments.get("source")
    table = str(source.get("table")) if isinstance(source, dict) else ""
    if not arguments.get("aggregations") or _ALL_KINDS.search(question):
        return None
    for column, values in labels.get(table, {}).items():
        named = named_values(question, values)
        if not named:
            continue
        picked = _picked(arguments, column)
        if picked is None or (picked and picked <= set(named)):
            continue
        said = ", ".join(f"「{name}」 = {column} {value}" for value, name in named.items())
        condition = ({"column": column, "operator": "eq", "value": next(iter(named))} if len(named) == 1
                     else {"column": column, "operator": "in", "values": list(named)})
        now = f"지금 조회는 {column} {sorted(picked)} 을 골랐다" if picked else f"지금 조회는 {column} 을 고르지 않아 다른 종류까지 더한다"
        tail = "" if len(named) == 1 else f" 값마다 따로 보려면 group_by 에도 {column} 을 넣어라."
        return f"질문이 말한 {said}. {now}. filters.all 에 {json.dumps(condition, ensure_ascii=False)} 을 넣어라.{tail}"
    return None


def fix_label(question: str, arguments: dict[str, Any], labels: Labels) -> str | None:
    """질문이 말한 값이 하나이고 조회가 그 열에 아무 조건도 두지 않았으면 조건을 넣는다. 다른 값을 고른 조회는 뜻이 있을 수 있어 두고 본다."""
    source = arguments.get("source")
    filters = arguments.get("filters") if isinstance(arguments.get("filters"), dict) else {}
    for column, values in labels.get(str(source.get("table")) if isinstance(source, dict) else "", {}).items():
        named = named_values(question, values)
        if len(named) == 1 and _picked(arguments, column) == set() and column not in json.dumps(filters, default=str):
            value, name = next(iter(named.items()))
            arguments["filters"] = {**filters, "all": [*(filters.get("all") or ()), {"column": column, "operator": "eq", "value": value}]}
            return f"filters: 질문이 말한 「{name}」 = {column} {value} 조건을 넣음"
    return None


def narrow_kinds(question: str, arguments: Any, labels: Labels) -> str | None:
    """질문이 말한 종류가 있는데 모든 종류를 줄로 받는 조회를 그 종류로 좁힌다 — 옆 줄(다른 종류)의 값을 답으로 읽었다."""
    if not isinstance(arguments, dict) or _ALL_KINDS.search(question) or not _aggregations(arguments):
        return None
    source = arguments.get("source")
    filters = arguments.get("filters") if isinstance(arguments.get("filters"), dict) else {}
    for column, values in labels.get(str(source.get("table")) if isinstance(source, dict) else "", {}).items():
        named = named_values(question, values)
        if named and _picked(arguments, column) is None and column not in json.dumps(filters, default=str):
            condition = {"column": column, "operator": "in", "values": list(named)}
            arguments["filters"] = {**filters, "all": [*(filters.get("all") or ()), condition]}
            return f"filters: 질문이 말한 {', '.join(f'「{n}」 = {column} {v}' for v, n in named.items())} 만 남김"
    return None


# ── 기간 ──────────────────────────────────────────────────────────────────────

_H = r"(\d{1,2})\s*(?:시|時)(?!\s*(?:간|間))\s*(?:(\d{1,2})\s*(?:분|分))?\s*(대|台)?"
_C = r"(?<![\d:])(\d{1,2}):(\d{2})(?::\d{2})?()"
_TO = r"\s*(?:부터|에서|から|~|～|〜|-|–|to)\s*"
_SPANS = (re.compile(_H + _TO + _H), re.compile(_C + _TO + _C, re.I))
_HOUR = re.compile(r"(?<!\d)(\d{1,2})\s*(?:시대|時台)")
#: 하루 안의 한 구간으로 읽을 수 없는 말 — 12시간제이거나 여러 날의 같은 시각이다. 그때는 검사하지 않는다
_NOT_ONE_SPAN = re.compile(r"오전|오후|저녁|밤|새벽|午前|午後|夜|\b[ap]\.?m\b|매일|일별|날짜별|며칠|최근|일간|毎日|日別|日ごと|直近|every day|daily", re.I)


def asked_hours(question: str) -> tuple[int, int, bool] | None:
    """질문이 말한 하루 안의 구간 — (시작 분, 끝 분, 끝을 「N시까지」로 말했나). 하나로 읽히지 않으면 None."""
    if _NOT_ONE_SPAN.search(question):
        return None
    found: list[tuple[int, int, bool]] = []
    for pattern in _SPANS:
        for m in pattern.finditer(question):
            h1, m1, _, h2, m2, band = m.groups()
            start, end = int(h1) * 60 + int(m1 or 0), int(h2) * 60 + int(m2 or 0) + (60 if band else 0)
            found.append((start, end, not band and not int(m2 or 0)))
    if not found:
        found = [(int(m.group(1)) * 60, int(m.group(1)) * 60 + 60, False) for m in _HOUR.finditer(question)]
    spans = set(found)
    if len(spans) != 1:
        return None
    start, end, loose = spans.pop()
    return (start, end, loose) if 0 <= start < end <= 1440 else None


def asked_spans(question: str) -> list[tuple[int, int]]:
    """질문이 말한 서로 다른 시각 구간이 둘 이상이면 그 목록(분), 아니면 빈 목록."""
    if _NOT_ONE_SPAN.search(question):
        return []
    spans, rest = set(), question
    for pattern in _SPANS:
        for m in pattern.finditer(rest):
            h1, m1, _, h2, m2, band = m.groups()
            spans.add((int(h1) * 60 + int(m1 or 0), int(h2) * 60 + int(m2 or 0) + (60 if band else 0)))
        rest = pattern.sub(" ", rest)
    spans |= {(int(m.group(1)) * 60, int(m.group(1)) * 60 + 60) for m in _HOUR.finditer(rest)}
    good = sorted(s for s in spans if 0 <= s[0] < s[1] <= 1440)
    return good if len(good) > 1 else []


def unread_spans(question: str, windows: list[tuple[datetime, datetime]]) -> list[str]:
    """질문이 말한 여러 구간 가운데 이번 턴에 한 번도 조회하지 않은 것."""
    def read(first: int, last: int) -> bool:
        for start, end in windows:
            day = datetime(start.year, start.month, start.day)
            while day <= end:
                if start <= day + timedelta(minutes=first) and end >= day + timedelta(minutes=last) - timedelta(seconds=60):
                    return True
                day += timedelta(days=1)
        return False
    return [f"{a // 60:02d}:{a % 60:02d}~{b // 60:02d}:{b % 60:02d}" for a, b in asked_spans(question) if not read(a, b)]


def _moment(text: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "")).replace(tzinfo=None)
    except ValueError:
        return None


def _scope(arguments: dict[str, Any]) -> tuple[dict[str, Any], datetime, datetime] | None:
    scope = arguments.get("partition_scope")
    if not isinstance(scope, dict) or scope.get("kind") != "time_range":
        return None
    start, end = _moment(scope.get("from")), _moment(scope.get("to"))
    if start is None or end is None:
        return None
    if len(str(scope.get("to"))) == 10:
        end = end + timedelta(days=1) - timedelta(seconds=1)
    return scope, start, end


def trim_end(question: str, arguments: Any) -> str | None:
    """「19시까지」를 to 19:00:00 으로 적으면 19:00 의 1분이 더 들어간다(to 는 끝을 포함한다). 그 1분만 뺀다. 고쳤으면 고친 내역."""
    asked, found = asked_hours(question), _scope(arguments) if isinstance(arguments, dict) else None
    if asked is None or found is None or found[0].get("inclusive_end") is False:
        return None
    scope, start, end = found
    day = datetime(start.year, start.month, start.day)
    if end != day + timedelta(minutes=asked[1]) or start >= end:
        return None
    scope["to"] = (end - timedelta(seconds=1)).isoformat()
    return f"partition_scope/to: 정각의 1분을 빼 {scope['to']} 까지"


def period_problem(question: str, arguments: dict[str, Any]) -> str | None:
    """질문이 말한 시각 구간과 조회한 구간이 다르면 고칠 말. 시간으로 묶은 조회는 그 구간을 품기만 하면 된다(줄마다 시각이 보인다)."""
    asked, found = asked_hours(question), _scope(arguments)
    if asked is None or found is None or not arguments.get("aggregations"):
        return None
    scope, start, end = found
    filters = arguments.get("filters")
    if isinstance(filters, dict) and str(scope.get("column")) in json.dumps(filters, default=str):
        return None  # 시각 조건을 따로 걸었다
    day = datetime(start.year, start.month, start.day)
    first, last = day + timedelta(minutes=asked[0]), day + timedelta(minutes=asked[1])
    bucketed = any(isinstance(g, dict) and g.get("bucket") in ("minute", "hour") for g in arguments.get("group_by") or ())
    if bucketed and start <= first and end >= last - timedelta(seconds=60):
        return None
    if start == first and last - timedelta(seconds=60) <= end <= last:
        return None
    right = {"from": first.isoformat(), "to": (last - timedelta(seconds=1)).isoformat()}
    return (f"질문의 시각은 {asked[0] // 60:02d}:{asked[0] % 60:02d}~{asked[1] // 60:02d}:{asked[1] % 60:02d} 인데 조회 기간은 "
            f"{start.isoformat()} ~ {end.isoformat()} 이다. partition_scope 의 from·to 를 {json.dumps(right)} 로 하라"
            "(다른 날과 견주려면 날마다 같은 시각으로 따로 조회한다).")


def narrow_buckets(question: str, arguments: Any) -> str | None:
    """시간으로 묶은 하루치 조회를 질문의 시각으로 좁힌다 — 남는 줄은 같고 읽는 양만 준다(하루 전체를 읽다 시간이 넘었다)."""
    asked, found = asked_hours(question), _scope(arguments) if isinstance(arguments, dict) else None
    if asked is None or found is None or found[1].date() != found[2].date() or not arguments.get("aggregations"):
        return None
    if not any(isinstance(g, dict) and g.get("bucket") in ("minute", "hour") for g in arguments.get("group_by") or ()):
        return None
    _, start, end = found
    day = datetime(start.year, start.month, start.day)
    first, last = day + timedelta(minutes=asked[0]), day + timedelta(minutes=asked[1])
    if not (start <= first and end >= last - timedelta(seconds=60)) or (start == first and end <= last):
        return None
    return fix_period(question, arguments)


def fix_period(question: str, arguments: dict[str, Any]) -> str | None:
    """조회 구간을 질문의 시각으로 맞춘다(날짜는 조회가 고른 첫날 그대로). 고쳤으면 고친 내역."""
    asked, found = asked_hours(question), _scope(arguments)
    if asked is None or found is None:
        return None
    scope, start, _ = found
    day = datetime(start.year, start.month, start.day)
    scope["from"] = (day + timedelta(minutes=asked[0])).isoformat()
    scope["to"] = (day + timedelta(minutes=asked[1]) - timedelta(seconds=1)).isoformat()
    scope.pop("inclusive_end", None)
    return f"partition_scope: 질문의 시각대로 {scope['from']} ~ {scope['to']}"


def fix_values(arguments: Any, labels: Labels) -> list[str]:
    """이름이 있는 값을 숫자로 적은 조건 → 문자열. 코드 열이 문자열이라 TYPE_MISMATCH 로 한 번씩 더 돌았다."""
    if not isinstance(arguments, dict) or not isinstance(arguments.get("filters"), dict):
        return []
    source = arguments.get("source")
    known = labels.get(str(source.get("table")) if isinstance(source, dict) else "", {})
    conditions = list(arguments["filters"].get("all") or ())
    for group in arguments["filters"].get("any_groups") or ():
        conditions += group if isinstance(group, list) else ()
    notes = []
    for condition in conditions:
        if not isinstance(condition, dict) or _leaf(condition.get("column")) not in known:
            continue
        key = "values" if isinstance(condition.get("values"), list) else "value"
        names, value = known[_leaf(condition["column"])], condition.get(key)
        items = value if isinstance(value, list) else [value]
        # 값 대신 그 이름을 적은 조건(「Attach 발신」) — 오류 없이 0행이 된다
        by_name = {re.sub(r"\s+", "", n).lower(): v for v, all_names in names.items() for n in all_names}
        coded = [by_name.get(re.sub(r"\s+", "", v).lower(), v) if isinstance(v, str) and v not in names else v for v in items]
        if coded != items:
            condition[key] = coded if isinstance(value, list) else coded[0]
            notes.append(f"filters: {condition['column']} 이름 {value} → 값 {condition[key]}")
            items = coded
        if any(isinstance(v, int) and not isinstance(v, bool) and str(v) in names for v in items):
            fixed = [str(v) if isinstance(v, int) and not isinstance(v, bool) else v for v in items]
            condition[key] = fixed if isinstance(value, list) else fixed[0]
            notes.append(f"filters: {condition['column']} 값 {value} → 문자열")
    return notes


# ── 종류를 말하지 않은 질문 ───────────────────────────────────────────────────

_TOTAL_NAME = re.compile(r"합계|전체|合計|total", re.I)


def learn_separates(separates: dict[str, dict[str, list[str]]], table: Any, columns: Any) -> None:
    if table and isinstance(columns, list):
        for c in columns:
            if isinstance(c, dict) and c.get("name") and isinstance(c.get("separates"), list):
                separates.setdefault(str(table), {})[str(c["name"])] = [str(n) for n in c["separates"]]


def split_kinds(question: str, arguments: Any, labels: Labels, separates: dict[str, dict[str, list[str]]]) -> str | None:
    """종류를 말하지 않은 합계를 종류별로 나눈다 — 섞인 비율은 뜻이 없고, 거절만 하면 답을 못 한다. 나눈 열 이름을 돌려준다.

    표가 「모든 종류 합계」 행을 따로 가지면 나누지 않고 그 행을 고른다(나눠서 더하면 두 번 세어진다).
    다른 열로 묶었거나 순위로 자르는 조회는 건드리지 않는다 — 줄의 뜻이 바뀐다."""
    if not isinstance(arguments, dict):
        return None
    source = arguments.get("source")
    table = str(source.get("table")) if isinstance(source, dict) else ""
    group_by = arguments.get("group_by") or []
    if not isinstance(group_by, list) or any(not (isinstance(g, dict) and g.get("bucket")) for g in group_by) or arguments.get("joins"):
        return None
    used = {_leaf(a.get(k)) for a in _aggregations(arguments) if a.get("function") in ("sum", "mean", "ratio_pct")
            for k in ("column", "minus", "numerator", "numerator_minus", "denominator") if a.get(k)}
    opened = [c for c, measures in separates.get(table, {}).items() if used & set(measures) and _picked(arguments, c) == set()]
    if len(opened) != 1 or named_values(question, labels.get(table, {}).get(opened[0], {})):
        return None
    column = opened[0]
    total = next((v for v, names in labels.get(table, {}).get(column, {}).items() if any(_TOTAL_NAME.search(n) for n in names)), None)
    if total is not None and not _ALL_KINDS.search(question):
        filters = arguments.get("filters") if isinstance(arguments.get("filters"), dict) else {}
        arguments["filters"] = {**filters, "all": [*(filters.get("all") or ()), {"column": column, "operator": "eq", "value": total}]}
        return None
    arguments["group_by"] = [*group_by, column]
    select = arguments.get("select") if isinstance(arguments.get("select"), list) else []
    if not any(isinstance(c, dict) and _leaf(c.get("column")) == column for c in select):
        arguments["select"] = [*select, {"column": column}]
    if not group_by:
        arguments.pop("limit", None)
    return column


def split_groups(question: str, arguments: Any, labels: Labels, separates: dict[str, dict[str, list[str]]]) -> str | None:
    """다른 열로 묶은 조회가 종류를 섞어 비율이나 여러 합계를 내면 종류도 묶음에 더한다 (ADR-049).

    QueryForge 는 이 모양을 반드시 거절하고, 모델은 한 번 더 불려 와 같은 것을 했다. 순위나 줄 수 제한이 있으면 두고 거절에 맡긴다 —
    줄이 늘면 「상위 N」의 뜻이 달라진다. 「모든 종류 합계」 행이 따로 있는 표도 둔다."""
    if not isinstance(arguments, dict) or arguments.get("limit") or arguments.get("joins") or asked_rank(question) or _rank_words(question):
        return None
    source, group_by = arguments.get("source"), arguments.get("group_by")
    table = str(source.get("table")) if isinstance(source, dict) else ""
    if not isinstance(group_by, list) or not any(isinstance(g, str) for g in group_by):
        return None
    totals = [a for a in _aggregations(arguments) if a.get("function") in ("sum", "mean", "ratio_pct") and not a.get("where")]
    parts = [(a["function"], {_leaf(a.get(k)) for k in ("column", "minus", "numerator", "numerator_minus", "denominator") if a.get(k)}) for a in totals]
    opened = []
    for column, measures in separates.get(table, {}).items():
        mixed = [(function, used & set(measures)) for function, used in parts if used & set(measures)]
        if _picked(arguments, column) == set() and mixed and (any(f == "ratio_pct" for f, _ in mixed) or len(set().union(*(u for _, u in mixed))) > 1):
            opened.append(column)
    values = labels.get(table, {}).get(opened[0], {}) if len(opened) == 1 else {}
    if len(opened) != 1 or named_values(question, values) or any(_TOTAL_NAME.search(n) for names in values.values() for n in names):
        return None
    column = opened[0]
    arguments["group_by"] = [*group_by, column]
    select = arguments.get("select") if isinstance(arguments.get("select"), list) else []
    if not any(_leaf(c.get("column") if isinstance(c, dict) else c) == column for c in select):
        arguments["select"] = [*select, {"column": column}]
    return f"group_by: {column} 를 섞은 합계는 뜻이 없어 값마다 나눔"


def kind_totals(arguments: dict[str, Any], payload: dict[str, Any], column: str, labels: Labels, repeats: bool = False) -> dict[str, Any]:
    """종류별로 나눈 결과 옆에 실을 것 — 값의 이름과, 모든 줄이 왔을 때의 건수 합계. 비율은 합치지 않는다.

    ``repeats`` 면 같은 기록이 종류마다 되풀이된 줄이라 합계를 내지 않는다 — 여기서 낸 3배 합계를 모델이 그대로 답했다(ADR-051)."""
    table = str((arguments.get("source") or {}).get("table"))
    rows = [r for r in payload.get("preview") or () if isinstance(r, dict)]
    names = {v: n[0] for v, n in labels.get(table, {}).get(column, {}).items() if n and v in {str(r.get(column)) for r in rows}}
    out: dict[str, Any] = {"by": column, "names": names}
    if not repeats and len(arguments.get("group_by") or ()) == 1 and rows and payload.get("row_count") == len(rows):
        for a in _aggregations(arguments):
            values = [r.get(str(a.get("alias"))) for r in rows]
            if a.get("function") in ("sum", "count") and a.get("alias"):
                numbers = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
                if numbers:
                    out.setdefault("total_of_all_rows", {})[str(a["alias"])] = sum(numbers)
    return out


# ── 순위 ──────────────────────────────────────────────────────────────────────

def _rank_words(question: str) -> tuple[bool, str] | None:
    """(낮은 쪽인가, 순위 말 옆의 지표 말). 두 방향을 다 말하거나 순위 말이 없으면 None."""
    low, high = _LOW.search(question), _HIGH.search(question)
    if bool(low) == bool(high):
        return None
    match = low or high
    assert match is not None
    before, after = question[max(0, match.start() - 14):match.start()], question[match.end():match.end() + (14 if match.group().isascii() else 8)]
    # 지표 말은 순위 말 바로 앞(「성공률이 가장 낮은」)에 있고, 없을 때만 바로 뒤(「가장 낮은 성공률」)를 본다
    near = before if _RATE.search(before) or _COUNT.search(before) or _GOOD.search(before) or _BAD.search(before) else after
    return bool(low), near


def asked_rank(question: str) -> tuple[str, bool, str | None] | None:
    """질문이 묻는 순위 — (asc/desc, 비율인가, good/bad/None). 두 방향을 다 말하거나 순위 말이 없으면 None."""
    words = _rank_words(question)
    if words is None:
        return None
    low, near = words
    rates, counts = list(_RATE.finditer(near)), list(_COUNT.finditer(near))
    rate = bool(rates) and (not counts or rates[-1].start() > counts[-1].start())
    return "asc" if low else "desc", rate, _tone(near)


def _tone(text: str) -> str | None:
    good, bad = bool(_GOOD.search(text)), bool(_BAD.search(text))
    return None if good == bad else "good" if good else "bad"


def _bad_kind(text: str) -> str | None:
    """「절단」이면 drop, 「실패」면 fail. 둘 다이거나 다른 나쁜 것(손실 · 오류)이면 None."""
    drop, fail = bool(_DROP.search(text)), bool(_FAIL.search(text))
    return None if drop == fail else "drop" if drop else "fail"


def asked_bad_kind(question: str) -> str | None:
    words = _rank_words(question)
    return _bad_kind(words[1]) if words else None


def _aggregation_kind(item: dict[str, Any]) -> str | None:
    top, minus = _leaf(item.get("numerator") or item.get("column")), _leaf(item.get("numerator_minus") or item.get("minus"))
    if _concept(top) == "attempt" and _concept(minus) == "success":
        return "fail"
    return _bad_kind(top)


def _difference_tone(top: str, minus: str) -> str | None:
    """뺀 값의 뜻. 바탕 열이 이미 나쁜 것(절단 − 정상 해제)이면 그대로 나쁜 것이고, 시도 − 성공일 때만 뜻이 뒤집힌다."""
    if _concept(top) == "attempt":
        return {"good": "bad", "bad": "good"}.get(_tone(minus) or "")
    return _tone(top)


def _aggregation_tone(item: dict[str, Any]) -> str | None:
    if item.get("function") == "ratio_pct":
        if item.get("numerator_minus"):
            return _difference_tone(_leaf(item.get("numerator")), _leaf(item["numerator_minus"]))
        return _tone(_leaf(item.get("numerator")))
    if item.get("minus"):
        return _difference_tone(_leaf(item.get("column")), _leaf(item["minus"]))
    leaf = _leaf(item.get("column"))
    # 시도 열의 합계에 「실패」라는 이름을 붙여도 실패 건수가 아니다
    return _tone(leaf) or (None if _concept(leaf) == "attempt" and not item.get("where") else _tone(str(item.get("alias") or "")))


def rank_problem(question: str, arguments: dict[str, Any], ratio_supported: bool) -> tuple[str, str] | None:
    """정렬이 질문의 순위와 어긋나면 (종류, 고칠 말). 종류는 `order_name`(없는 이름)·`order`(대상·방향)."""
    aggregations = _aggregations(arguments)
    order_by = arguments.get("order_by")
    first = order_by[0] if isinstance(order_by, list) and order_by and isinstance(order_by[0], dict) else None
    if not aggregations or first is None:
        return None
    target = str(first.get("column") or "")
    by_alias = {str(a.get("alias")): a for a in aggregations if a.get("alias")}
    grouped = {_leaf(g.get("alias") or g.get("column")) if isinstance(g, dict) else _leaf(g) for g in arguments.get("group_by") or ()}
    if ratio_supported and target not in by_alias and _leaf(target) not in grouped and _RATE_NAME.search(target):
        return "order_name", (f"order_by 의 {target} 는 정의하지 않은 이름이다. 비율은 aggregations 에 먼저 만든다: {RATIO_EXAMPLE}. "
                              "그 alias 를 order_by 와 having 에 쓴다")
    asked = asked_rank(question)
    item = by_alias.get(target)
    # limit 이 없으면 전체가 오므로 순서가 달라도 답할 수 있다 — 자를 때만 막는다
    if asked is None or item is None or not arguments.get("limit"):
        return None
    direction, rate, tone = asked
    if rate and ratio_supported and item.get("function") in ("sum", "count"):
        return "order", (f"질문은 비율의 순위인데 {target}(합계·건수) 순으로 {arguments['limit']}개를 잘랐다 — 비율이 "
                         f"{'낮은' if direction == 'asc' else '높은'} 곳이 빠진다. aggregations 에 {RATIO_EXAMPLE} 를 넣고 "
                         f'order_by 를 [{{"column":"RATE","direction":"{direction}"}}] 로 하라. 표본이 적은 묶음은 having 으로 뺀다')
    wanted, held = asked_bad_kind(question), _aggregation_kind(item)
    if wanted and held and wanted != held:
        names = {"drop": "절단(붙은 콜이 끊긴 것)", "fail": "실패(시도 − 성공)"}
        return "order", (f"질문은 {names[wanted]}의 순위인데 {target} 은 {names[held]}이다. 둘은 다른 값이다. "
                         f"표에서 {names[wanted]}에 맞는 열로 aggregations 를 만들고 그 alias 를 order_by 에 쓴다")
    own = _aggregation_tone(item)
    if (tone is None) != (own is None):
        return None  # 한쪽 뜻을 모른다 — 방향을 말할 수 없다
    if tone != own:
        direction = "desc" if direction == "asc" else "asc"  # 성공률이 가장 낮은 곳 = 실패율이 가장 높은 곳
    if str(first.get("direction") or "asc").lower() == direction:
        return None
    return "order", (f"질문의 순위와 정렬 방향이 반대다. order_by 를 "
                     f'[{{"column":"{target}","direction":"{direction}"}}] 로 하라')


def problems(question: str, arguments: Any, labels: Labels, ratio_supported: bool) -> dict[str, str]:
    """종류 → 고칠 말. 검사가 실패해도 조회를 막지 않게 부르는 쪽이 감싼다."""
    if not isinstance(arguments, dict) or not question:
        return {}
    out: dict[str, str] = {}
    label = label_problem(question, arguments, labels)
    if label:
        out["label"] = label
    period = period_problem(question, arguments)
    if period:
        out["period"] = period
    rank = rank_problem(question, arguments, ratio_supported)
    if rank:
        out[rank[0]] = rank[1]
    return out


# ── 답의 표 ────────────────────────────────────────────────────────────────────

_CONCEPTS = (("attempt", re.compile(r"attempt|시도|試行", re.I)), ("success", re.compile(r"succ|성공|成功", re.I)),
             ("fail", re.compile(r"fail|실패|失敗", re.I)))
_CONCEPTS_BY_NAME = dict(_CONCEPTS)
_PEOPLE = re.compile(r"subs(?:$|_|criber)|users?|가입자|사용자|인원|加入者|利用者|人数", re.I)
_NUMBER = re.compile(r"^-?\d[\d,]*(?:\.\d+)?$")


def _concept(name: str) -> str | None:
    if _RATE.search(name) or _RATE_NAME.search(name) or _PEOPLE.search(name):
        return None  # 실패 「가입자」는 사람 수다 — 실패 건수가 아니다
    hits = [key for key, pattern in _CONCEPTS if pattern.search(name)]
    return hits[0] if len(hits) == 1 else None


def _cell(value: Any) -> str:
    text = re.sub(r"[*`]", "", str(value)).strip()
    text = re.sub(r"(?<=\d)\s*(?:건|명|콜|回|件|人|呼)$", "", text)
    if _NUMBER.match(text):
        number = float(text.replace(",", ""))
        return str(int(number)) if number.is_integer() else str(number)
    return text


def _tables(answer: str) -> list[list[list[str]]]:
    tables: list[list[list[str]]] = []
    rows: list[list[str]] = []
    for line in [*answer.splitlines(), ""]:
        if line.strip().startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if not all(re.fullmatch(r":?-+:?", c) for c in cells):
                rows.append(cells)
        elif rows:
            tables.append(rows)
            rows = []
    return tables


_WORDS = {"attempt": r"시도|試行|attempts?", "success": r"성공|成功|success(?:es)?", "fail": r"실패|失敗|failures?"}
_VALUE = r"\**(-?\d[\d,]*(?:\.\d+)?)(?![\d.]*\s*(?:%|％|퍼센트|パーセント))\**"
_BEFORE = {c: re.compile(rf"(?:{w})\s*(?:콜\s*)?(?:건수|횟수|수|件数|回数|数)?\**\s*(?:[은는이가:：=(]|は|が)?\s*{_VALUE}", re.I) for c, w in _WORDS.items()}
_AFTER = {c: re.compile(rf"{_VALUE}\s*(?:건|콜|회|번|件|回|呼)?\**\s*(?:[이가을를]|が|を)?\s*(?:{w})(?!\s*(?:률|율|率))", re.I) for c, w in _WORDS.items()}


def _said(sentence: str) -> dict[str, str]:
    """문장에서 「시도 100건」「100건 성공」처럼 이름과 붙은 수. 이름이 앞에 온 짝이 먼저다. 같은 이름이 두 번이면 버린다."""
    found: dict[str, str] = {}
    used: set[int] = set()
    repeated: set[str] = set()
    for patterns in (_BEFORE, _AFTER):
        fresh: dict[str, str] = {}
        for concept, pattern in patterns.items():
            for m in pattern.finditer(sentence):
                if m.start(1) in used or concept in found:
                    continue
                used.add(m.start(1))
                if concept in fresh:
                    repeated.add(concept)
                fresh[concept] = _cell(m.group(1))
        found.update(fresh)
    return {c: v for c, v in found.items() if c not in repeated}


def _exchanged(shown: dict[str, str], truth: dict[str, str]) -> bool:
    """두 이름의 값이 서로 맞바뀌었나 — 행을 짚는 열쇠가 없으므로 양쪽이 다 어긋날 때만 그렇다고 본다."""
    names = [c for c in shown if c in truth]
    return any(shown[a] == truth[b] and shown[b] == truth[a] and truth[a] != truth[b]
               for i, a in enumerate(names) for b in names[i + 1:])


def _exchanged_rows(groups: list[dict[str, str]], results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for result in results:
        aliases = {_concept(a): a for a in result["aliases"] if _concept(a)}
        truths = [(row, {c: _cell(row.get(a)) for c, a in aliases.items()}) for row in result["rows"]]
        for shown in groups:
            # 맞게 적은 행이 하나라도 있으면 그 행을 말한 것이다(우연히 거울처럼 맞는 다른 행과 가린다)
            if len(shown) < 2 or any(all(t.get(c) == v for c, v in shown.items()) for _, t in truths):
                continue
            out += [row for row, truth in truths if _exchanged(shown, truth) and row not in out]
    return out


def swapped_rows(answer: str, results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """답의 표나 문장에서 값이 다른 이름으로 적힌 결과 행. ``results`` = [{"keys": [...], "aliases": [...], "rows": [...]}]"""
    out: list[dict[str, Any]] = []
    for table in _tables(answer):
        if len(table) < 2:
            continue
        concepts = [_concept(h) for h in table[0]]
        for cells in table[1:]:
            values = [_cell(c) for c in cells]
            for result in results:
                aliases = {_concept(a): a for a in result["aliases"] if _concept(a)}
                matched = [r for r in result["rows"] if result["keys"]
                           and all(r.get(k) is not None and _cell(r[k]) in values for k in result["keys"])]
                if len(matched) != 1 or len(aliases) < 2:
                    continue
                row = matched[0]
                truth = {concept: _cell(row.get(alias)) for concept, alias in aliases.items()}
                shown = {c: v for c, v in zip(concepts, values, strict=False) if c in truth}
                wrong = [c for c, v in shown.items() if v != truth[c] and v in {t for k, t in truth.items() if k != c}]
                if wrong and row not in out:
                    out.append(row)
    # 문장 속 수와, 행을 짚을 열이 없는 표
    prose = "\n".join(line for line in answer.splitlines() if not line.strip().startswith("|"))
    groups = [_said(part) for part in re.split(r"[\n。]|(?<=[가-힣])\.\s", prose)]
    for table in _tables(answer):
        concepts = [_concept(h) for h in table[0]]
        groups += [{c: _cell(v) for c, v in zip(concepts, cells, strict=False) if c} for cells in table[1:]]
    out += [row for row in _exchanged_rows(groups, results) if row not in out]
    return out


def result_rows(arguments: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
    """`swapped_rows` 가 볼 집계 결과 하나(묶음이 없는 합계도 포함). 집계가 둘보다 적으면 None."""
    keys = [str(g.get("alias") or g.get("column")) if isinstance(g, dict) else _leaf(g) for g in arguments.get("group_by") or ()]
    aliases = [str(a["alias"]) for a in _aggregations(arguments) if a.get("alias")]
    rows = [r for r in payload.get("preview") or () if isinstance(r, dict)]
    return {"keys": keys, "aliases": aliases, "rows": rows} if len(aliases) > 1 and rows else None
