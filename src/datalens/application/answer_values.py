"""겹쳐 센 줄 · 다른 것까지 센 수치 · 옮겨 적은 비율 (ADR-051 · 2026-12-29).

셋 다 조회는 맞았는데 답의 수가 틀린 것이다. 같은 기록이 장비 종류마다 한 번씩 든 표의 줄을 다시 더해 3배로 말했고(그 합계를
서버가 계산해 주기도 했다), 절단 수치에 함께 세어진 정상 해제를 빼지 않았고, 99.77% 를 99.79% 로 옮겨 적었다.

여기에도 특정 표 · 열은 없다. 아는 것은 QueryForge 가 schema 결과에 실어 준 `repeats`(같은 기록이 값마다 한 번씩 든 구분 열)와
`net_of`(이 수치에 함께 세어진 다른 열), 그리고 이번 턴에 받은 결과 행이다. 더해도 되는 묶음인지는 그 선언으로만 정한다.
"""
from __future__ import annotations

import re
from itertools import permutations
from typing import Any

from datalens.application.query_check import _RATE, Labels, _aggregation_tone, _aggregations, _concept, _leaf, _tables, _tone

#: 표 → 같은 기록이 값마다 되풀이되는 열
Repeats = dict[str, set[str]]
#: 표 → 수치 열 → 함께 세어진 열
NetOf = dict[str, dict[str, str]]
Results = list[tuple[dict[str, Any], dict[str, Any]]]


def learn(repeats: Repeats, net_of: NetOf, table: Any, columns: Any) -> None:
    if table and isinstance(columns, list):
        for c in columns:
            if isinstance(c, dict) and c.get("name"):
                if c.get("repeats") is True:
                    repeats.setdefault(str(table), set()).add(str(c["name"]))
                if c.get("net_of"):
                    net_of.setdefault(str(table), {})[str(c["name"])] = str(c["net_of"])


def _table(arguments: dict[str, Any]) -> str:
    source = arguments.get("source")
    return str(source.get("table")) if isinstance(source, dict) else ""


# ── 다른 것까지 센 수치 ───────────────────────────────────────────────────────

_BOTH_WANTED = re.compile(r"정상\s*(?:해제|종료)|正常\s*(?:解放|終了)|normal release|포함|含", re.I)


def fix_net(question: str, arguments: Any, net_of: NetOf) -> str | None:
    """표 설명이 「이 수치에는 저 열도 세어져 있다」고 한 수치를 빼지 않고 더했으면 뺀다.

    질문이 그 열의 이름을 그대로 적었거나, 함께 센 것을 말했거나, 조회가 두 열을 다 가져오면 두고 본다."""
    if not isinstance(arguments, dict):
        return None
    known = net_of.get(_table(arguments), {})
    used = {_leaf(a.get(k)) for a in _aggregations(arguments) for k in ("column", "minus", "numerator", "numerator_minus", "denominator") if a.get(k)}
    notes = []
    for a in _aggregations(arguments):
        key, minus = {"sum": ("column", "minus"), "ratio_pct": ("numerator", "numerator_minus")}.get(str(a.get("function")), ("", ""))
        name = _leaf(a.get(key)) if key else ""
        other = known.get(name)
        if not other or a.get(minus) or other in used or name.lower() in question.lower() or _BOTH_WANTED.search(question):
            continue
        a[minus] = other
        notes.append(f"aggregations: {name} 에는 {other} 도 세어져 있어 뺌({a.get('alias')} = {name} - {other})")
    return " · ".join(notes) or None


# ── 겹쳐 센 줄 ────────────────────────────────────────────────────────────────

def repeated_groups(arguments: dict[str, Any], repeats: Repeats) -> list[str]:
    """이 조회가 묶은 열 가운데 같은 기록이 값마다 되풀이되는 열."""
    known = repeats.get(_table(arguments), set())
    return [_leaf(g) for g in arguments.get("group_by") or () if isinstance(g, str) and _leaf(g) in known]


def overall(arguments: dict[str, Any], payload: dict[str, Any], column: str) -> dict[str, Any]:
    """되풀이되는 열 하나로만 묶었고 모든 줄의 값이 같으면 그 값이 전체다. 다르면 빈 값 — 어느 줄이 전체인지는 표만 보고 모른다."""
    rows = [r for r in payload.get("preview") or () if isinstance(r, dict)]
    if len(arguments.get("group_by") or ()) != 1 or len(rows) < 2 or payload.get("row_count") != len(rows):
        return {}
    out = {}
    for a in _aggregations(arguments):
        values = [r.get(str(a.get("alias"))) for r in rows]
        if a.get("alias") and isinstance(values[0], (int, float)) and all(v == values[0] for v in values):
            out[str(a["alias"])] = values[0]
    return out


def repeat_note(columns: list[str], whole: dict[str, Any]) -> str:
    text = (f"같은 기록이 {', '.join(columns)} 값마다 한 번씩 세어져 있다. 이 줄들을 {', '.join(columns)} 를 넘어 더하면 몇 배로 부풀려진 틀린 값이다 — "
            "합계를 적지 않는다")
    if whole:
        text += ". 모든 줄의 값이 같으므로 전체 값은 " + ", ".join(f"{k} {v}" for k, v in whole.items()) + " 이다. 전체를 물었으면 이 값 하나로 답한다"
    return text


def added_up(answer: str, results: Results, repeats: Repeats, known: set[int]) -> list[int]:
    """답에 적힌, 되풀이되는 줄을 더해 만든 수. 다른 조회 결과에 그대로 있는 수는 뺀다."""
    said = {int(m.group().replace(",", "")) for m in re.finditer(r"(?<![\d.,])\d[\d,]*\d(?![\d,]*\.\d)", answer)}
    wrong: set[int] = set()
    for arguments, payload in results:
        columns = repeated_groups(arguments, repeats)
        rows = [r for r in payload.get("preview") or () if isinstance(r, dict)]
        aliases = [str(a["alias"]) for a in _aggregations(arguments) if a.get("alias") and a.get("function") in ("sum", "count")]
        if not columns:
            continue
        for alias in aliases:
            groups: dict[tuple[str, ...], list[int]] = {}
            for r in rows:
                if isinstance(r.get(alias), int) and not isinstance(r.get(alias), bool):
                    groups.setdefault(tuple(str(v) for k, v in r.items() if k not in columns and k not in aliases), []).append(r[alias])
            sums = [sum(v) for v in groups.values() if len(v) > 1 and sum(v) > max(v)]
            wrong |= {s for s in [*sums, sum(sum(v) for v in groups.values()) if sums else -1] if s >= 100}
    return sorted((wrong & said) - known)


# ── 옮겨 적은 비율 ────────────────────────────────────────────────────────────

_SHARE = re.compile(r"비중|구성|점유|차이|증감|변화|대비|構成|占|差|増減|比較|share|diff|change", re.I)
_RANK_HEAD = re.compile(r"순위|순번|번호|順位|順番|^#$|^no\.?$|rank", re.I)
_CELL_RATE = re.compile(r"^\W*(\d{1,3}(?:\.\d+)?)\s*(?:%|％)?\W*$")
#: 문장 속 비율 — 지표 이름 가까이에 있고 소수점까지 적은 것만. 「95.0% 이상」 같은 기준은 값이 아니다
_SAID_RATE = re.compile(r"(?<![\d.])(\d{1,3}\.\d+)\s*(?:%|％)(?!\s*(?:p\b|포인트|ポイント|이상|이하|미만|초과|以上|以下|未満|超))", re.I)
_TOKEN = re.compile(r"[A-Za-z0-9_.]+|[가-힣]+|[一-龥ァ-ヶー]+")


def _rates(arguments: dict[str, Any], row: dict[str, Any]) -> list[tuple[str | None, float]]:
    """그 줄에서 말할 수 있는 비율과 그 뜻(good/bad/모름). 성공률이 있으면 실패율도 말할 수 있다."""
    out: list[tuple[str | None, float]] = []
    flip = {"good": "bad", "bad": "good", None: None}
    sums: dict[str, tuple[str | None, float]] = {}
    for a in _aggregations(arguments):
        value = row.get(str(a.get("alias")))
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        if a.get("function") == "ratio_pct":
            tone = _aggregation_tone(a)
            out += [(tone, float(value)), (flip[tone], 100 - value)]
        elif a.get("function") in ("sum", "count") and not a.get("minus"):
            sums[str(a["alias"])] = (_concept(_leaf(a.get("column"))), float(value))
    for concept, low in sums.values():
        for other, top in sums.values():
            if 0 <= low <= top and top > 0 and (concept, low) != (other, top):
                tone = {"success": "good", "fail": "bad"}.get(concept or "") if other == "attempt" else None
                out += [(tone, low / top * 100), (flip[tone], 100 - low / top * 100)]
    return out


def _same(said: str, truth: float) -> bool:
    """적은 자릿수에서 반올림이나 버림으로 같은 값인가."""
    digits = len(said.split(".")[1]) if "." in said else 0
    return abs(float(said) - truth) < 10 ** -digits


def _names(cell: str, value: Any, names: list[str]) -> bool:
    text = re.sub(r"[*`\s]", "", cell).lower()
    tokens = {t.lower() for t in _TOKEN.findall(cell)}
    return any((n := re.sub(r"\s+", "", str(name)).lower()) == text or n in tokens for name in (value, *names))


def _row_finder(body: list[list[str]], columns: list[int], rows: list[dict[str, Any]], keys: list[str],
                labels: dict[str, dict[str, list[str]]]) -> dict[int, dict[str, Any]]:
    """답의 줄 번호 → 조회 결과의 줄. 묶은 열이 답의 어느 칸인지는 가장 많은 줄이 맞는 배치로 정한다 —
    번호끼리(장비 1 · 유형 3)는 칸을 가리지 않으면 거꾸로도 맞는다."""
    best: dict[int, dict[str, Any]] = {}
    if not keys or len(keys) > 3:
        return best
    for places in permutations(columns[:8], len(keys)):
        found = {}
        for index, cells in enumerate(body):
            if max(places) >= len(cells):
                continue
            hits = [r for r in rows if all(r.get(k) is not None and _names(cells[p], r[k], labels.get(k, {}).get(str(r[k]), []))
                                           for k, p in zip(keys, places, strict=True))]
            if len(hits) == 1:
                found[index] = hits[0]
        if len(found) > len(best):
            best = found
    return best


def _wrong_cells(answer: str, results: Results, labels: Labels) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for table in _tables(answer):
        head = table[0]
        named = [i for i, h in enumerate(head) if not _RANK_HEAD.search(h) and not _RATE.search(h)]
        placed = []
        for arguments, payload in results:
            keys = [_leaf(g) for g in arguments.get("group_by") or () if isinstance(g, str)]
            if len(keys) == len(arguments.get("group_by") or ()):  # 시각으로 묶은 줄은 답이 시각을 다르게 적어 짚을 수 없다
                rows = [r for r in payload.get("preview") or () if isinstance(r, dict)]
                placed.append((arguments, keys, _row_finder(table[1:], named, rows, keys, labels.get(_table(arguments), {}))))
        for column, title in enumerate(head):
            if not _RATE.search(title) or _SHARE.search(title):
                continue
            tone, right, wrong = _tone(title), 0, []
            for index, cells in enumerate(table[1:]):
                shown = _CELL_RATE.match(re.sub(r"[*`]", "", cells[column])) if column < len(cells) else None
                if not shown:
                    continue
                truths: list[tuple[str | None, float]] = []
                where: dict[str, Any] = {}
                for arguments, keys, found_rows in placed:
                    row = found_rows.get(index)
                    found = [(t, v) for t, v in _rates(arguments, row) if tone is None or t in (None, tone)] if row else []
                    truths += found
                    where = where or ({k: row[k] for k in keys} if row and found else {})
                if not truths:
                    continue
                if any(_same(shown.group(1), v) for _, v in truths):
                    right += 1
                    continue
                best = min((v for t, v in truths if t == tone), key=lambda v: abs(v - float(shown.group(1))), default=None)
                if best is not None:
                    wrong.append((abs(best - float(shown.group(1))), {**where, title: f"{best:.2f}%", "답에 적은 값": f"{shown.group(1)}%"}))
            # 맞는 줄이 하나도 없고 차이도 크면 그 칸은 다른 비율이다(틀린 되묻기는 시간만 쓴다)
            out += [item for gap, item in wrong if right or gap <= 1.0]
    return out


def _wrong_in_text(answer: str, results: Results, given: str) -> list[dict[str, Any]]:
    truths = [v for arguments, payload in results for r in payload.get("preview") or () if isinstance(r, dict) for _, v in _rates(arguments, r)]
    told = set(re.findall(r"\d{1,3}(?:\.\d+)?(?=\s*(?:%|％))", given))
    out: list[dict[str, Any]] = []
    for line in answer.splitlines():
        if line.strip().startswith("|") or _SHARE.search(line):
            continue
        for m in _SAID_RATE.finditer(line):
            said = m.group(1)
            near = min(truths, key=lambda v: abs(v - float(said)), default=None)
            if near is None or said in told or _same(said, near) or abs(near - float(said)) > 0.5 or not _RATE.search(line[:m.start()]):
                continue
            out.append({"답에 적은 값": f"{said}%", "조회 결과에서 가장 가까운 비율": f"{near:.2f}%"})
    return out


def wrong_rates(answer: str, results: Results, labels: Labels, given: str = "") -> list[dict[str, Any]]:
    """조회 결과의 비율과 다르게 적힌 값. ``results`` = [(조회 인자, {"preview": 줄})], ``given`` = 사용자가 보낸 글."""
    out = _wrong_cells(answer, results, labels)
    return out + ([] if out else _wrong_in_text(answer, results, given))
