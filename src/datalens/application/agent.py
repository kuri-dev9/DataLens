from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from jsonschema import Draft202012Validator
from jsonschema.exceptions import relevance

from datalens.domain.session import Session
from datalens.prompts import core_prompt, load_system_prompt, memory_guide
from datalens.ports.tool_guide import ToolGuidePort
from datalens.application.runtime_config import HISTORY_STORE_LIMIT, Mode, Profile, RuntimeConfig
from datalens.ports.llm import (
    AssistantTurn,
    LLMEmptyResponse,
    LLMInvalidResponse,
    LLMProvider,
    LLMTimeout,
    LLMUnavailable,
    OutputPolicy,
    ProviderMessage,
    TokenUsage,
    ToolCall,
)
from datalens.ports.queryforge import (
    QueryForgeClient,
    QueryForgeFailure,
    QueryForgeResult,
    QueryForgeToolDefinition,
    QueryForgeUnavailable,
)
from datalens.application import answer_scope, answer_values, query_answer, query_args, query_check
from datalens.application.grounding import collect_facts, safe_measure
from datalens.application.question import has_question_marker, question_of
from datalens.observability import current_request_id, safe_log_value

#: INFO 로그의 조회 조건 요약 상한(글자)
QUERY_ARGS_LOG_MAX_CHARS = 500
_QUERY_ARGS_SECRET = frozenset({"password", "secret", "api_key", "authorization", "dsn",
                                "connection_string", "confirmation_token", "sql"})


def _query_args_summary(arguments: dict[str, Any]) -> str:
    """query 도구 인자에서 원인 추적에 필요한 칸만 — 테이블·거름(값 포함)·시간 범위·집계·묶음·선택 열.

    `safe_log_value` 는 거름 값(`value`·`from`·`to`)까지 가린다. 그 값이 바로 "어떤 조건이 갔나"라서
    여기서는 비밀 키만 가린다. 행·미리보기는 인자에 없다. 길면 `QUERY_ARGS_LOG_MAX_CHARS` 에서 자른다
    """
    def scrub(v: Any, key: str | None = None) -> Any:
        if key in _QUERY_ARGS_SECRET:
            return "***"
        if isinstance(v, dict):
            return {str(k): scrub(x, str(k).lower()) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [scrub(x) for x in v]
        return v

    source = arguments.get("source")
    picked = {
        "table": source.get("table") if isinstance(source, dict) else source,
        "filters": arguments.get("filters"),
        "partition_scope": arguments.get("partition_scope"),
        "aggregations": [
            {k: a.get(k) for k in ("function", "column", "minus", "numerator", "numerator_minus", "denominator", "alias", "where") if a.get(k) is not None}
            for a in arguments.get("aggregations") or () if isinstance(a, dict)
        ] or None,
        "group_by": arguments.get("group_by"),
        "select": [x.get("column") if isinstance(x, dict) else x for x in arguments.get("select") or ()] or None,
    }
    text = json.dumps(scrub({k: v for k, v in picked.items() if v is not None}),
                      ensure_ascii=False, default=str, separators=(",", ":"))
    return text if len(text) <= QUERY_ARGS_LOG_MAX_CHARS else text[:QUERY_ARGS_LOG_MAX_CHARS] + "…"


LOG = logging.getLogger("datalens.agent")
# 애플리케이션 계층이 가로채는 내부 이벤트. SSE로 내보내지 않는다.
QUERYFORGE_SESSION_EVENT = "_queryforge_session"
# 세션 컨텍스트로 노출하는 데이터셋 계보 상한. 컨텍스트는 매 턴 모델 입력에 들어가므로
# 무한정 키우지 않고, 오래된 항목부터 떨어뜨린다.
_LINEAGE_LIMIT = 8
# 도구 결과 중 데이터가 아닌 안내용 필드. 모델에는 주고 근거 집합에서는 뺀다.
# notice의 응답 크기 추정치("~120 KB")나 next_page의 페이징 인자(count/offset)를
# 근거로 인정하면 ADR-034 계측이 느슨해진다.
_NON_FACT_KEYS = frozenset({"notice", "next_page"})
# 집계 결과 열의 실제 계산식(2026-11-10). 모델은 자기가 붙인 별칭으로 값의 뜻을 짐작한다 — graphio 23번에서
# `count` 를 `fail_cnt` 로 받고 행 수 4,257 을 "MME 접속 실패 4,257건"이라 답했다(실제 실패 0).
# 별칭이 아니라 무엇을 셌는지를 결과 옆에 적는다. 표·사건과 무관한 일반 문구만 둔다.
_AGG_MEANING = {
    "count": "COUNT({c}) — number of rows with non-null {c}",
    "count_distinct": "COUNT(DISTINCT {c}) — number of distinct {c} values",
    "sum": "SUM({c}) — total of column {c}",
    "mean": "AVG({c}) — average of {c} over rows (not a ratio of sums)",
    "min": "MIN({c})",
    "max": "MAX({c})",
    "stddev": "STDDEV({c})",
    "variance": "VARIANCE({c})",
}


def _ratio_meaning(item: dict[str, Any]) -> str:
    top = f"SUM({item.get('numerator')})"
    if item.get("numerator_minus"):
        top = f"({top} - SUM({item['numerator_minus']}))"
    return f"{top} / SUM({item.get('denominator')}) x 100, already a percentage"


_COUNT_ROWS = ("COUNT(*) — number of rows matching the filters (a row count, not an event/failure count; "
               "for event totals sum the count column)")


def _group_key(item: Any) -> str:
    """`group_by` 원소 하나를 읽을 이름으로. 문자열 열 이름과 시간 버킷 사전(`{"alias","bucket","column"}`)이
    섞여 온다 — 사전을 그대로 `join` 하다 `TypeError` 로 턴 전체가 500 이 됐다(2026-11-10 graphio 4번 F-260)."""
    if not isinstance(item, dict):
        return str(item)
    name = item.get("alias") or item.get("column")
    if item.get("bucket"):
        return f"{name} = time({item.get('column')}, {item['bucket']})"
    return str(name)


#: 비율을 미리 계산해 싣는 한도 — 한 행 결과(그룹 없음)의 합계·건수 집계가 이 개수 이하일 때만
RATIO_MAX_AGGREGATES = 4


def _group_ratios(arguments: dict[str, Any], payload: dict[str, Any], aliases: list[str]) -> dict[str, Any]:
    """묶음 집계의 줄마다 두 합계의 비율 — 종류별 성공률을 모델이 손으로 나눠 99.34% 를 99.31% 로 적었다(ADR-045).

    합계가 둘이고, 보이는 모든 줄에서 한쪽이 다른 쪽 이하일 때만 준다. 줄이 잘렸어도 보이는 줄의 비율은 맞는 값이다 —
    그때 비우면 모델이 손으로 나눠 99.77% 를 99.79% 로 적었다(ADR-051)."""
    rows = [row for row in payload.get("preview") or () if isinstance(row, dict)]
    if len(aliases) != 2 or not rows or len(rows) > GROUPED_PREVIEW_ROWS:
        return {}
    keys = [str(g.get("alias") or f"{g.get('column')}_{g.get('bucket')}") if isinstance(g, dict) else str(g).split(".")[-1]
            for g in arguments["group_by"]]
    if any(not isinstance(row.get(name), (int, float)) for row in rows for name in aliases) or any(key not in row for row in rows for key in keys):
        return {}
    for a, b in (aliases, aliases[::-1]):
        if all(0 <= row[a] <= row[b] for row in rows):
            return {f"{a} / {b}": {" · ".join(str(row[key]) for key in keys): f"{row[a] / row[b] * 100:.2f}%" for row in rows if row[b]}}
    return {}


def _ratios(arguments: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """한 행 집계 결과의 합계·건수 둘씩의 비율(작은 값 ÷ 큰 값 × 100, 소수 둘째 자리).

    모델이 손으로 나눈 성공률이 매번 틀렸다(471,557 ÷ 475,921 → 98.8%, 실제 99.08% · 재실측 2026-12-14 Q1·Q2·Q7).
    QueryForge 집계에는 나눗셈이 없다 — 데이터를 다 주고 판단만 하게, 비율도 계산해서 준다(ADR-042)."""
    aliases = [str(item.get("alias")) for item in arguments.get("aggregations") or ()
               if isinstance(item, dict) and item.get("function") in ("sum", "count") and item.get("alias")]
    if arguments.get("group_by"):
        return _group_ratios(arguments, payload, aliases)
    if not 2 <= len(aliases) <= RATIO_MAX_AGGREGATES:
        return {}
    preview = payload.get("preview")
    if not isinstance(preview, list) or len(preview) != 1 or not isinstance(preview[0], dict):
        return {}
    row = preview[0]
    values = {alias: row.get(alias) for alias in aliases}
    out: dict[str, str] = {}
    for a in aliases:
        for b in aliases:
            va, vb = values[a], values[b]
            if a == b or not isinstance(va, (int, float)) or not isinstance(vb, (int, float)) or isinstance(va, bool):
                continue
            if 0 <= va <= vb and vb > 0:
                out[f"{a} / {b}"] = f"{va / vb * 100:.2f}%"
    return out


def _partial_group_hint(arguments: dict[str, Any], payload: dict[str, Any]) -> str | None:
    """묶음 집계 결과가 preview 에 다 안 들어왔으면, 그 일부로 답하지 말고 다시 조회하라는 한 줄.

    로컬 12b 실측 D5(2026-12-14): Q4 는 분 단위로 묶어 210행 중 100행만 보고 16·17시대를 「データなし」,
    Q5 는 정렬 없는 1000+ 행 중 앞 100행에서 상위 3을 골랐다. notice 의 "showing 100 of 210" 만으로는 멈추지 않았다."""
    if not arguments.get("aggregations") or not arguments.get("group_by"):
        return None
    total, preview = payload.get("row_count"), payload.get("preview")
    if not isinstance(total, int) or not isinstance(preview, list) or total <= len(preview):
        return None
    return (f"PARTIAL: only {len(preview)} of {total}{'+' if total >= 1000 else ''} grouped rows are shown. "
            "Do not total, rank or describe a trend from these rows — re-query so the whole answer fits: "
            "top N → order_by the aggregation alias (desc for highest, asc for lowest) + limit N; per hour/day → "
            "group_by {\"column\":T,\"bucket\":\"hour\"|\"day\",\"alias\":A} instead of the raw time column.")


def _partial_day_hint(arguments: dict[str, Any]) -> str | None:
    """day 버킷인데 시간 창이 자정에서 시작·끝나지 않으면 — 첫날·끝날은 하루의 일부만 담긴다.

    서버 배포본 실측(2026-12-14) Q3: 「12-13 과 12-14 의 16시대 비교」를 from 12-13 16:00 to 12-14 16:59 + day 버킷으로
    한 번에 조회해 12-13 16~24시 대 12-14 0~17시를 비교했다(오류 없이 틀린 답 「2.08배」)."""
    days = [g for g in arguments.get("group_by") or () if isinstance(g, dict) and g.get("bucket") in ("day", "month")]
    scope = arguments.get("partition_scope")
    if not days or not isinstance(scope, dict) or scope.get("kind") != "time_range":
        return None
    start, end = str(scope.get("from") or ""), str(scope.get("to") or "")
    if start[:10] == end[:10] or (start[11:19] in ("", "00:00:00") and end[11:19] in ("", "23:59:59")):
        return None
    return (f"PARTIAL DAYS: the window {start} ~ {end} does not start and end at midnight, so the first and last "
            f"{days[0]['bucket']} buckets hold only part of a day and are not comparable. To compare the same hours on "
            "different days, query each day's window separately (one query per day with the same hours).")


def _aggregation_meaning(arguments: dict[str, Any]) -> list[str]:
    """query 인자의 집계마다 `별칭 = 계산식` 한 줄. 집계가 없으면 빈 목록."""
    lines: list[str] = []
    for item in arguments.get("aggregations") or ():
        if not isinstance(item, dict) or not item.get("function"):
            continue
        fn, col = str(item["function"]), item.get("column")
        if fn == "count" and not col:
            text = _COUNT_ROWS
        elif fn == "ratio_pct":
            text = _ratio_meaning(item)
        elif item.get("minus"):
            text = f"SUM({col}) - SUM({item['minus']}), a difference of totals"
        else:
            text = _AGG_MEANING.get(fn, f"{fn.upper()}({{c}})").format(c=col or "*")
        where = item.get("where")
        if isinstance(where, dict) and where.get("column"):
            text += f"; only rows where {where['column']} {where.get('operator', '')} {json.dumps(where.get('value'), ensure_ascii=False, default=str)}"
        alias = item.get("alias") or f"{fn}_{col or 'rows'}"
        lines.append(f"{alias} = {text}")
    group_by = arguments.get("group_by")
    if lines and group_by:
        keys = ", ".join(_group_key(g) for g in (group_by if isinstance(group_by, list) else [group_by]))
        lines.append(f"one value per group of ({keys})")
    return lines
# 도구 정의 lazy 모드의 메타 도구(2026-11-04). QueryForge 도구가 아니다 — DataLens 가 직접 답한다.
TOOL_SPEC_NAME = "get_tool_spec"
# 빈 출력이 재시도 뒤에도 이어질 때 도구 없이 한 번 더 부르며 붙이는 지시(2026-11-08).
# 사용자 차례로 넣는다 — 대화 중간의 system 은 gemma 템플릿에서 첫 system 과 합쳐지지 않는다.
# 실행하지 않은 조회를 "실행했지만 얻지 못했다"고 쓰지 않게 한 문장을 더했다(2026-11-09 · graphio 5번 F-222 ·
# query 호출 0회인데 "クエリを実行しましたが…取得できなかった"로 답했다)
_FINAL_WITHOUT_TOOLS = {
    "ko": "[DataLens 안내] 도구를 더 부를 수 없습니다. 지금까지의 도구 결과와 위 맥락만으로 질문에 답하세요. "
          "조회하지 못한 것은 조회하지 못했다고 말하고, 받지 않은 수치는 쓰지 마세요. "
          "실행하지 못한 조회를 실행했다고 쓰지 마세요 — 결과를 받은 조회만 실행한 것입니다.",
    "ja": "[DataLens 案内] これ以上ツールは呼べません。これまでのツール結果と上の文脈だけで質問に答えてください。"
          "照会できなかったものは照会できなかったと述べ、受け取っていない数値は書かないでください。"
          "実行できなかった照会を実行したと書かないでください — 結果を受け取った照会だけが実行したものです。",
}
#: 묶음 집계의 줄은 표본이 아니라 답이다 — preview 설정이 작아도 이만큼은 모델에 준다(하루 24시간 · 콜 유형 11종)
GROUPED_PREVIEW_ROWS = 24
# 끝내 조회하지 못했을 때의 답(ADR-045). 오류 코드·열 이름 대신 무엇을 못 했는지와 다시 물을 방법을 말한다. 수치는 쓰지 않는다
_FAILED_ANSWER = {
    "ko": "질문하신 내용을 조회하지 못했습니다.{period} {reason}\n{advice}",
    "ja": "ご質問の内容を照会できませんでした。{period}{reason}\n{advice}",
}
_FAILED_PERIOD = {"ko": " {start}부터 {end}까지의 자료를 찾으려 했습니다.", "ja": "{start}から{end}までのデータを照会しようとしました。"}
_FAILED_REASONS = {
    "denied": ("그 자료는 이 화면에서 조회할 수 없게 되어 있습니다.", "このデータは、この画面からは照会できない設定になっています。"),
    "large": ("한 번에 읽을 수 있는 양을 넘었습니다.", "一度に読み取れる量を超えました。"),
    "time": ("정해진 시간 안에 조회가 끝나지 않았습니다.", "制限時間内に照会が終わりませんでした。"),
    "shape": ("조회 조건을 여러 번 고쳐 봤지만 맞는 조건을 만들지 못했습니다.", "照会条件を何度か直しましたが、正しい条件を作れませんでした。"),
}
_FAILED_ADVICE = {
    "denied": ("다른 자료로 볼 수 있는 내용인지 관리자에게 확인해 주세요.", "他のデータで確認できるか、管理者にお問い合わせください。"),
    "large": ("기간을 줄이거나 기지국·장비를 하나로 정해 다시 물어봐 주세요.", "期間を短くするか、基地局・装置を一つに絞って、もう一度お尋ねください。"),
    "time": ("기간을 줄이거나 잠시 뒤에 다시 물어봐 주세요.", "期間を短くするか、しばらくしてからもう一度お尋ねください。"),
    "shape": ("날짜와 시각, 콜 종류, 보고 싶은 값(건수·성공률 등)을 하나씩 적어 다시 물어봐 주세요.",
              "日付と時刻、呼の種類、見たい値(件数・成功率など)を一つずつ書いて、もう一度お尋ねください。"),
}
_FAILED_KIND = {"TABLE_NOT_ALLOWED": "denied", "UNAUTHORIZED": "denied", "CAPABILITY_NOT_ENABLED": "denied",
                "RESULT_TOO_LARGE": "large", "PARTITION_SCOPE_TOO_WIDE": "large", "QUERY_COST_EXCEEDED": "large",
                "CONFIRMATION_REQUIRED": "large", "QUERY_TIMEOUT": "time", "RESOURCE_LIMIT_EXCEEDED": "time"}


def _failed_answer(exc: Exception, step: dict[str, Any], locale: str | None) -> str:
    lang = "ja" if locale == "ja" else "ko"
    side = 1 if lang == "ja" else 0
    kind = "time" if isinstance(exc, AgentTimeoutError) else _FAILED_KIND.get(str(step.get("upstream_code") or ""), "shape")
    scope = (step.get("intent") or {}).get("partition_scope") or {}
    start, end = (str(scope.get(k) or "").replace("T", " ")[:16] for k in ("from", "to"))
    period = _FAILED_PERIOD[lang].format(start=start, end=end) if start and end else ""
    return _FAILED_ANSWER[lang].format(period=period, reason=_FAILED_REASONS[kind][side], advice=_FAILED_ADVICE[kind][side])


# 답의 표에서 값이 다른 이름의 칸에 들어갔을 때 한 번 더 쓰게 하는 지시(ADR-044). 맞는 행을 그대로 준다
_TABLE_RETRY = {
    "ko": "[DataLens 안내] 방금 답에 값이 다른 이름으로 적힌 곳이 있습니다(예: 시도와 성공이 바뀜). 조회 결과의 해당 행은 다음과 같습니다: {rows}\n"
          "열 이름과 값을 이 결과대로 맞춰 답 전체를 다시 쓰세요. 도구는 다시 부르지 말고, 고쳤다는 말은 쓰지 마세요.",
    "ja": "[DataLens 案内] 直前の回答に、値が別の名前で書かれている箇所があります(例: 試行と成功が逆)。照会結果の該当行は次のとおりです: {rows}\n"
          "列名と値をこの結果どおりに合わせ、回答全体を書き直してください。ツールは呼ばず、修正した旨は書かないでください。",
}
# 순위를 물었는데 그 순위의 기준 값이 답에 없을 때 한 번 더 쓰게 하는 지시(ADR-046)
_RANK_VALUE_RETRY = {
    "ko": "[DataLens 안내] 방금 답에 순위를 정한 값이 빠졌습니다. 조회 결과: {rows}\n{name} 이(가) 순위의 기준입니다({meaning}). "
          "말한 대상마다 이 값을 함께 적어 답 전체를 다시 쓰세요. 도구는 다시 부르지 말고, 고쳤다는 말은 쓰지 마세요.",
    "ja": "[DataLens 案内] 直前の回答に、順位を決めた値がありません。照会結果: {rows}\n{name} が順位の基準です({meaning})。"
          "挙げた対象ごとにこの値を添えて、回答全体を書き直してください。ツールは呼ばず、修正した旨は書かないでください。",
}
# 질문이 달라고 한 지표가 조회 결과에 있는데 답에 없을 때(ADR-050). 순위의 기준 값이 빠진 것과 같은 한 번을 나눠 쓴다
_METRIC_RETRY = {
    "ko": "[DataLens 안내] 질문은 {name} 을(를) 물었는데 방금 답에 그 값이 없습니다. 조회 결과로 계산해 둔 값: {rows}\n"
          "답에 말한 대상마다 이 값을 함께 적어 답 전체를 다시 쓰세요. 도구는 다시 부르지 말고, 고쳤다는 말은 쓰지 마세요.",
    "ja": "[DataLens 案内] 質問は {name} を尋ねていますが、直前の回答にその値がありません。照会結果から計算した値: {rows}\n"
          "回答で挙げた対象ごとにこの値を添えて、回答全体を書き直してください。ツールは呼ばず、修正した旨は書かないでください。",
}
_RANK_VALUE_LINE = {"ko": "\n\n순위의 기준 값: {rows}", "ja": "\n\n順位の基準値: {rows}"}
# 조회는 했는데 그 결과에 없는 수를 답에 적었을 때 한 번 더 쓰게 하는 지시(ADR-046)
_WRONG_NUMBER_RETRY = {
    "ko": "[DataLens 안내] 방금 답의 {v} 은(는) 조회 결과에 없는 수입니다. 조회 결과의 값을 그대로 옮겨 답 전체를 다시 쓰세요. 시도와 성공의 차는 "
          "failures 의 값을 쓰고, 오늘은 {today} 이니 연도는 그에 맞춥니다. 필요한 값이 결과에 없으면 그 값을 조회하세요. 고쳤다는 말은 쓰지 마세요.",
    "ja": "[DataLens 案内] 直前の回答の {v} は、照会結果にない数値です。照会結果の値をそのまま写して、回答全体を書き直してください。試行と成功の差は "
          "failures の値を使い、今日は {today} なので年はそれに合わせます。必要な値が結果になければ照会してください。修正した旨は書かないでください。",
}
# 되풀이되는 줄을 더한 수 · 다르게 옮겨 적은 비율(ADR-051). 틀린 수의 되묻기와 합쳐 한 턴에 한 번이다
_ADDED_RETRY = {
    "ko": "[DataLens 안내] 방금 답의 {v} 은(는) 같은 기록을 여러 번 더한 값이라 틀렸습니다. {column} 값마다 같은 기록이 한 번씩 세어져 있으므로 합계를 내지 말고, "
          "전체는 한 줄의 값으로 답 전체를 다시 쓰세요. 도구는 다시 부르지 말고, 고쳤다는 말은 쓰지 마세요.",
    "ja": "[DataLens 案内] 直前の回答の {v} は、同じ記録を何度も足した値なので誤りです。{column} の値ごとに同じ記録が一度ずつ数えられているため合計は出さず、"
          "全体は一行分の値で回答全体を書き直してください。ツールは呼ばず、修正した旨は書かないでください。",
}
_RATE_RETRY = {
    "ko": "[DataLens 안내] 방금 답에 조회 결과와 다르게 적힌 비율이 있습니다. 맞는 값: {rows}\n이 값으로 바꾸고 나머지 비율도 조회 결과와 맞는지 본 뒤 답 전체를 다시 "
          "쓰세요. 도구는 다시 부르지 말고, 고쳤다는 말은 쓰지 마세요.",
    "ja": "[DataLens 案内] 直前の回答に、照会結果と異なる割合があります。正しい値: {rows}\nこの値に直し、ほかの割合も照会結果と合っているか確かめて、回答全体を"
          "書き直してください。ツールは呼ばず、修正した旨は書かないでください。",
}
# 보인 줄 수를 전체 곳수로 말했을 때 · 기준을 밝히지 않았을 때(ADR-052)
_COUNT_RETRY = {
    "ko": "[DataLens 안내] 방금 답의 {v} 은(는) 화면에 보인 줄 수이고 전체 {key} 수가 아닙니다. 조건에 맞는 전체 수는 {total} 입니다. 이 수로 고쳐 답 전체를 다시 쓰세요. "
          "도구는 다시 부르지 말고, 고쳤다는 말은 쓰지 마세요.",
    "ja": "[DataLens 案内] 直前の回答の {v} は表示された行数であり、{key} 全体の数ではありません。条件に合う全体の数は {total} です。この数に直して回答全体を書き直してください。"
          "ツールは呼ばず、修正した旨は書かないでください。",
}
_RECOUNT_RETRY = {
    "ko": "[DataLens 안내] 방금 답의 {v} 은(는) 잘린 줄 수라 전체 {key} 수가 아닙니다. 같은 조건으로 {key} 를 count_distinct 로 세어(집계값 조건 having 이 있으면 limit 을 빼고 "
          "다시 조회해 row_count 로) 전체 수를 구한 뒤 답 전체를 다시 쓰세요. 고쳤다는 말은 쓰지 마세요.",
    "ja": "[DataLens 案内] 直前の回答の {v} は途中で切れた行数であり、{key} 全体の数ではありません。同じ条件で {key} を count_distinct で数え(集計値の条件 having があれば limit を外して"
          "照会し直し row_count を使い)、全体の数を求めてから回答全体を書き直してください。修正した旨は書かないでください。",
}
_BASIS_RETRY = {
    "ko": "[DataLens 안내] 질문은 무엇을 기준으로 볼지 정하지 않았는데 방금 답에 쓴 기준이 없습니다. 첫 문장에 「…을 기준으로 보면」처럼 쓴 기준과 기간을 쉬운 말로 밝혀 답 전체를 다시 "
          "쓰세요. 도구는 다시 부르지 말고, 고쳤다는 말은 쓰지 마세요.",
    "ja": "[DataLens 案内] 質問は何を基準に見るかを決めていませんが、直前の回答に使った基準が書かれていません。最初の文で「…を基準に見ると」のように、使った基準と期間を分かりやすい言葉で"
          "示して回答全体を書き直してください。ツールは呼ばず、修正した旨は書かないでください。",
}
# 답에 이 화면이 쓰지 않는 글자가 섞였을 때 한 번 더 쓰게 하는 지시(ADR-049)
_FOREIGN_RETRY = {
    "ko": "[DataLens 안내] 방금 답의 {v} 은(는) 한국어가 아닌 글자입니다. 내용과 수치는 그대로 두고 그 낱말만 한국어로 고쳐 답 전체를 다시 쓰세요. "
          "도구는 다시 부르지 말고, 고쳤다는 말은 쓰지 마세요.",
    "ja": "[DataLens 案内] 直前の回答の {v} は日本語ではない文字です。内容と数値はそのままにし、その語だけを日本語に直して回答全体を書き直してください。"
          "ツールは呼ばず、修正した旨は書かないでください。",
}
# 고쳐 쓸 시간이 모자라 첫 답을 보여 줄 때, 확인하지 못한 부분을 답 앞에 밝힌다(ADR-049)
_UNSURE = {
    "number": {"ko": "아래 답의 {v} 은(는) 조회 결과에서 확인하지 못한 수입니다. 이 값은 쓰지 말고 다시 조회해 주세요.",
               "ja": "以下の回答の {v} は、照会結果で確認できていない数値です。この値は使わず、もう一度照会してください。"},
    "table": {"ko": "아래 답에는 값이 다른 이름으로 적힌 곳이 있을 수 있습니다. 조회 결과의 값은 {v} 입니다.",
              "ja": "以下の回答には、値が別の名前で書かれている箇所がある可能性があります。照会結果の値は {v} です。"},
    "added": {"ko": "아래 답의 {v} 은(는) 같은 기록을 여러 번 더한 값입니다. 이 값은 쓰지 마세요.",
              "ja": "以下の回答の {v} は、同じ記録を何度も足した値です。この値は使わないでください。"},
    "rate": {"ko": "아래 답에는 조회 결과와 다르게 적힌 비율이 있습니다. 조회 결과는 {v} 입니다.",
             "ja": "以下の回答には、照会結果と異なる割合があります。照会結果は {v} です。"},
    "count": {"ko": "아래 답의 {v} 은(는) 화면에 보인 줄 수이며 전체 수가 아닙니다.",
              "ja": "以下の回答の {v} は表示された行数であり、全体の数ではありません。"},
    "span": {"ko": "질문하신 시각 가운데 {v} 은(는) 시간이 모자라 조회하지 못했습니다.",
             "ja": "ご質問の時間帯のうち {v} は、時間が足りず照会できませんでした。"},
    "metric": {"ko": "물어보신 {v} 값이 아래 답에 빠져 있습니다.", "ja": "お尋ねの {v} の値が、以下の回答に含まれていません。"},
    "foreign": {"ko": "아래 답에 다른 나라 글자로 잘못 적힌 낱말이 있습니다: {v}", "ja": "以下の回答に、別の言語の文字で誤って書かれた語があります: {v}"},
}


def _with_unsure(answer: str, notes: list[str]) -> str:
    return "\n".join(notes) + "\n\n" + answer if notes else answer


# 질문이 시각 구간을 둘 말했는데 한쪽만 조회하고 답했을 때 한 번 더 조회하게 하는 지시
_UNREAD_SPAN_RETRY = {
    "ko": "[DataLens 안내] 질문이 말한 시각 가운데 {v} 은(는) 아직 조회하지 않았습니다. 같은 조건으로 partition_scope 만 바꿔 조회한 뒤, "
          "두 구간의 값을 함께 적어 답 전체를 다시 쓰세요. 고쳤다는 말은 쓰지 마세요.",
    "ja": "[DataLens 案内] 質問にある時間帯のうち {v} は、まだ照会していません。同じ条件で partition_scope だけを変えて照会し、"
          "両方の時間帯の値を添えて回答全体を書き直してください。修正した旨は書かないでください。",
}
# 첫 빈 응답 뒤 다시 부를 때 붙이는 안내(2026-11-09). 전에는 **같은 입력**으로 다시 불러 같은 출력이 나왔다
# (graphio 5번 · 토큰 149·145 · 청크 1 · 원문 0자 — Ollama 가 읽지 못한 도구 호출). 입력을 바꿔 다른 생성을 받는다
_EMPTY_RETRY_NUDGE = {
    "ko": "[DataLens 안내] 직전 출력을 읽지 못했습니다(본문도 도구 호출도 없음). 도구를 부르려던 것이면 도구를 다시 "
          "호출하세요 — 인자는 사용자 메시지의 조회 안내대로, 한 번에 하나의 도구만 부릅니다. 도구가 필요 없으면 답을 쓰세요.",
    "ja": "[DataLens 案内] 直前の出力を読み取れませんでした(本文もツール呼び出しもありません)。ツールを呼ぶつもりだったなら、"
          "もう一度ツールを呼んでください — 引数はユーザーメッセージの照会案内どおりに、一度に一つのツールだけを呼びます。"
          "ツールが不要なら回答を書いてください。",
}
# 도구를 한 번도 부르지 않은 답에 근거 없는 수치가 있을 때 한 번 더 부르며 붙이는 지시(2026-11-09 · graphio
# 5·18번). 이어진 대화에서 모델이 앞 턴(도구 없이 답한 결론·상황 답)의 모양을 따라 도구 호출 0회로
# 2,358/1,460·1,800/1,632 를 지어냈다(21~28초). 같은 질문을 새 대화로 보내면 도구 3회로 맞았다.
_UNBACKED_RETRY = {
    "ko": "[DataLens 안내] 방금 답에 도구로 조회하지 않은 수치({v})가 있습니다. 데이터 수치는 도구로 조회한 결과만 "
          "씁니다. 질문이 데이터를 묻는다면 지금 query 도구를 호출해 조회한 뒤 답하세요. 사용자가 보낸 맥락에 있는 "
          "수치만으로 답할 수 있는 질문이면 그 수치만 쓰고, 조회하지 못한 값은 0 이 아니라 '확인하지 못했다'고 쓰세요.",
    "ja": "[DataLens 案内] 直前の回答に、ツールで照会していない数値({v})があります。データの数値はツールで照会した結果だけを"
          "書きます。質問がデータを尋ねているなら、今 query ツールを呼んで照会してから答えてください。ユーザーが送った文脈に"
          "ある数値だけで答えられる質問ならその数値だけを使い、照会できなかった値は 0 ではなく「確認できなかった」と書いてください。",
}


# query 를 한 번도 부르지 않고 "확인하지 못했다"로 끝낸 답에 한 번 더 부르며 붙이는 지시(2026-11-10 · graphio
# 25번). 셀 질문에서 schema 만 한 번 보고 "条件に合致するデータを確認できませんでした"로 답했다(원시 39건).
# 같은 틀의 다른 셀은 query 3회로 조회했다 — 시도 자체가 빠진 경우만 되묻는다(두 번째 답은 그대로 낸다)
_NO_QUERY_RETRY = {
    "ko": "[DataLens 안내] 방금 답은 query 도구를 한 번도 부르지 않고 '확인하지 못했다'고 했습니다. 질문이 데이터를 "
          "묻는다면 사용자 메시지의 조회 안내대로 지금 query 도구를 호출해 조회한 뒤 답하세요. 조회해도 행이 없으면 "
          "그때 '확인하지 못했다'고 쓰세요.",
    "ja": "[DataLens 案内] 直前の回答は query ツールを一度も呼ばずに「確認できなかった」としています。質問がデータを"
          "尋ねているなら、ユーザーメッセージの照会案内どおりに今 query ツールを呼んで照会してから答えてください。照会しても"
          "行がなければ、そのとき「確認できなかった」と書いてください。",
}
#: "조회하지 못했다" 계열 표현 — 조회 없이 포기한 답을 가린다(초기값)
_GAVE_UP_PHRASES = (
    "확인하지 못", "확인할 수 없", "조회하지 못", "조회할 수 없", "확인되지 않",
    "確認できません", "確認できなかった", "確認できませんでした", "確認することができません",
    "照会できません", "照会することができません", "照会できなかった", "取得できません",
    "取得することができません", "取得できなかった",
    "取得できていない", "取得できていません", "照会結果が取得",
)


# 빈 출력이 query 호출 크기였을 때 ``format``(JSON 스키마)으로 한 번 더 받으며 붙이는 지시(2026-11-10 · graphio
# 16·3·14번). 빈 출력은 gemma4 가 긴 query 호출을 쓰다 따옴표 표기를 섞어 Ollama 도구 파서가 버린 것이다(맥스 원문
# 재현). 안내 문구로 다시 부르면 같은 표기가 또 깨진다 — 제약 디코딩으로 인자 JSON 만 받아 정상 도구 경로로 보낸다.
# 이 문장은 그 한 번의 요청에만 붙이고 대화 기록에는 남기지 않는다
_STRUCTURED_RETRY = {
    "ko": "[DataLens 안내] 직전 query 도구 호출을 읽지 못했습니다. 같은 query 의 인자를 JSON 으로만 내세요. 사용자 "
          "메시지의 조회 안내대로, 질문이 가리키는 대상(셀·장비 등)의 조건은 filters 에, 시간 창은 partition_scope 에, "
          "집계는 aggregations 에 빠짐없이 넣습니다.",
    "ja": "[DataLens 案内] 直前の query ツール呼び出しを読み取れませんでした。同じ query の引数を JSON だけで出してください。"
          "ユーザーメッセージの照会案内どおりに、質問が指す対象(セル・装置など)の条件を filters に、時間窓を partition_scope "
          "に、集計を aggregations に漏れなく入れます。",
}
#: 강제 조회 스키마에서 빼는 키 — 세션·DB·확인 토큰은 DataLens 가 다루고, 모델에게 맡기면 자리표시 값을 지어낸다
#: (재현: `"session_id": "current_session_id_placeholder"`). 미리보기 키는 답과 무관하다
_STRUCTURED_DROP = ("session_id", "database", "confirmation_token", "preview_rows", "preview_format")


def _structured_query_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """query 입력 스키마의 강제 조회판 — 위 키를 빼고 ``source``·``partition_scope`` 를 필수로 둔다.

    재현(16번 실패 세션 · gemma4:12b): 원래 스키마 그대로면 JSON 은 4/4 바르게 나와도 거름·시간 창이 3/4 빠졌다.
    이 판과 위 지시로는 6/6 이 셀 거름·시간 창·집계까지 맞았다. 시간 창이 빠지면 QueryForge 가 거부하지만
    (`MISSING_PARTITION_SCOPE`) 거름이 빠지면 **틀린 합계**가 나오므로 지시가 거름을 명시한다
    """
    props = {k: v for k, v in (schema.get("properties") or {}).items() if k not in _STRUCTURED_DROP}
    required = [r for r in ("source", "partition_scope") if r in props]
    return {**schema, "properties": props, "required": required}


#: 질문이 가리키는 대상 — 노드 이름(`MME-2`)과 셀 키(`143010-0`). graphio 맥락의 노드·셀 규칙(`llm.cell_rule_line`)과
#: 같은 꼴이다. 강제 조회의 거름 확인(`_missing_targets`)에만 쓴다
_TARGET_NODE_RE = re.compile(r"(?<![A-Za-z0-9])(MME|SGW|PGW)-(\d{1,4})(?!\d)", re.IGNORECASE)
_TARGET_CELL_RE = re.compile(r"(?<![\d-])(\d{3,8})-(\d{1,3})(?![\d-])")
#: graphio 메시지의 질문 칸 머리. 맥락 칸에는 규칙 설명의 예("SGW-5 는 SGW_ID '5'")가 있어 질문 칸만 본다
_QUESTION_HEADS = ("[질문]", "[質問]", "[Question]")


def _question_text(message: str) -> str:
    """메시지에서 질문 칸만 — 머리가 없으면 메시지 전체(다른 호출자는 질문만 보낸다)."""
    for head in _QUESTION_HEADS:
        at = message.rfind(head)
        if at >= 0:
            body = message[at + len(head):]
            nxt = body.find("\n[")
            return body[:nxt] if nxt >= 0 else body
    return message


def _filter_conditions(filters: Any) -> list[tuple[str, list[str]]]:
    """``filters``(all · any_groups) 의 긍정 조건을 (열 이름 대문자, 값 문자열 목록)으로 편다."""
    out: list[tuple[str, list[str]]] = []
    if not isinstance(filters, dict):
        return out
    conds = list(filters.get("all") or ())
    for group in filters.get("any_groups") or ():
        conds.extend(group if isinstance(group, list) else ())
    for c in conds:
        if not isinstance(c, dict) or c.get("operator") in ("ne", "not_in", "is_null", "is_not_null"):
            continue
        raw = c.get("values") if isinstance(c.get("values"), list) else [c.get("value")]
        vals = []
        for v in raw:
            if isinstance(v, bool) or v is None:
                continue
            s = str(v).strip()
            vals.append(str(int(float(s))) if isinstance(v, float) and float(s).is_integer() else s)
        out.append((str(c.get("column") or "").upper(), vals))
    return out


def _missing_targets(message: str, arguments: Any) -> list[str]:
    """질문이 가리키는 대상 중 강제 조회 인자의 ``filters`` 에 거름이 없는 것(2026-11-10 · graphio 4번 F-246).

    강제 조회가 `PM_COR_EPC_1M` 을 MME_ID 거름 없이 조회해 전 노드 합계(시도 51,309)를 MME-2 값(원시 3,144)처럼
    답했다. 틀린 값은 "확인 못 함"보다 나쁘므로, 질문 칸에 노드·셀 키가 있는데 그 거름이 없으면 이 결과를 쓰지
    않는다. 노드는 열 이름에 그 종류(MME 등)나 NODE 가 든 조건의 값이 번호와 같아야 하고, 셀은 ENB 열 값과 CELL 열
    값이 둘 다 맞아야 한다. 대상이 없는 질문(전체 합계)은 그대로 둔다 — `filters` 를 필수로 하지 않는 이유다
    """
    q = _question_text(message or "")
    conds = _filter_conditions((arguments or {}).get("filters") if isinstance(arguments, dict) else None)

    def has(col_keys: tuple[str, ...], value: str) -> bool:
        return any(any(k in col for k in col_keys) and value in vals for col, vals in conds)

    missing: list[str] = []
    for typ, num in dict.fromkeys((t.upper(), str(int(n))) for t, n in _TARGET_NODE_RE.findall(q)):
        if not has((typ, "NODE"), num):
            missing.append(f"{typ}-{num}")
    for enb, cell in dict.fromkeys((e, str(int(c))) for e, c in _TARGET_CELL_RE.findall(q)):
        if not (has(("ENB",), enb) and has(("CELL",), cell)):
            missing.append(f"{enb}-{cell}")
    return missing


# graphio 사건 맥락의 「조회 범위(이 판정 단위): 시각 창 T0 ~ T1(끝 포함) · Core 노드 SGW-5 · eNB 123, 456」 줄
# (graphio rca/llm.py `context_lines`). eNB 가 많으면 「eNB 45곳(목록이 길어 싣지 않음)」으로 개수만 온다
_SCOPE_LINE_RE = re.compile(r"조회 범위\(이 판정 단위\):\s*([^\n]+)")
_SCOPE_WINDOW_RE = re.compile(r"시각 창 (\S+) ~ (\S+?)\(끝 포함\)")
_SCOPE_ENBS_RE = re.compile(r"eNB ((?:\d+)(?:,\s*\d+)*)(?=\s*(?:·|$))")
#: 조회 창이 사건 창에서 이만큼(분) 넘게 벗어나면 적는다 — 초기값. 사건 창은 분 단위로 잘려 있어 몇 분 차는 같은 창이다
SCOPE_WINDOW_SLACK_MINUTES = 5


#: 축 사건 범위 키(graphio `context_lines` 「조회 범위」의 ` · ` 조각) → (표시 이름, 거름 열)(2026-11-11 · graphio 8번
#: F-264 · 기종 사건에서 기종 거름 없이 전국 합계를 냈다). 노드·eNB 는 따로 본다. 값은 대소문자를 그대로 비교한다 —
#: APN 은 대소문자만 다른 값이 공존한다(graphio 불변규칙 14). 지역은 `AREA_CD` 만 본다 — 단위(`AREA_LEVEL`) 표를
#: 여기 또 두면 graphio `_XP_AREA_LEVEL` 과 두 벌이 된다
_SCOPE_AXES = {"기종 ": ("device model", ("VENDOR", "MODEL")), "APN ": ("APN", ("APN",)),
               "도메인 ": ("domain", ("HOST_SITE",)), "지역 ": ("area", ("AREA_CD",))}


def _scope_axes(line: str) -> dict[str, list[str]]:
    """범위 줄의 축 키 → ID 목록. 지역 키는 「지역 MESH500 a, b」 — 단위 낱말 뒤가 코드 목록이다."""
    out: dict[str, list[str]] = {}
    for key in (k.strip() for k in line.split(" · ")):
        for head in _SCOPE_AXES:
            if key.startswith(head):
                rest = key[len(head):].strip()
                if head == "지역 ":
                    ids = [i.strip() for i in rest.partition(" ")[2].split(",") if i.strip()]
                else:
                    ids = [rest] if rest else []
                out.setdefault(head, []).extend(ids)
    return out


def _incident_scope(message: str) -> dict[str, Any] | None:
    """메시지의 사건 조회 범위 — 없으면 None(사건을 보지 않는 질문)."""
    found = _SCOPE_LINE_RE.findall(message or "")
    if not found:
        return None
    line = found[-1]
    window = _SCOPE_WINDOW_RE.search(line)
    enbs = _SCOPE_ENBS_RE.search(line)
    return {
        "window": (window.group(1), window.group(2)) if window else None,
        "nodes": list(dict.fromkeys((t.upper(), str(int(n))) for t, n in _TARGET_NODE_RE.findall(line))),
        # None 이면 개수만 왔다 — 어떤 eNB 거름이든 "사건 쪽으로 좁혔다"로 본다(목록을 모르므로 값은 대조하지 못한다)
        "enbs": [e.strip() for e in enbs.group(1).split(",")] if enbs else None,
        "has_enb": "eNB " in line,
        "axes": _scope_axes(line),
    }


def _local_naive(text: Any, timezone: str | None) -> datetime:
    """조회·사건 시각을 같은 기준으로 — 오프셋이 붙은 값(`+09:00`·`Z`)은 로컬 시각으로 바꾸고 tzinfo 를 지운다.
    사건 창은 graphio 가 로컬 시각(오프셋 없음)으로 보낸다. 섞인 채 비교하면 TypeError 다(2026-11-10 에스터)."""
    value = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    if value.tzinfo is not None:
        value = value.astimezone(ZoneInfo(timezone) if timezone else None).replace(tzinfo=None)
    return value


def _scope_note(message: str, arguments: Any, timezone: str | None = None) -> str | None:
    """표시는 보조 정보다 — 어떤 입력에서도 예외로 조회 턴을 막지 않는다(실패하면 표시 없이 넘어간다)."""
    try:
        return _scope_note_inner(message, arguments, timezone)
    except Exception:  # noqa: BLE001
        LOG.warning("scope_note_failed", exc_info=True)
        return None


def _scope_note_inner(message: str, arguments: Any, timezone: str | None = None) -> str | None:
    """사건을 보며 한 조회가 사건 범위로 걸러지지 않았으면 그 사실 한 줄(2026-11-10 · graphio 2번 F-253).

    모델이 사건 셀(59개) 대신 `PM_COR_LTE_CALL_1M` 전 지역 합계를 내고 「影響セル 1,866個」라고 답했다. 결과 옆에
    "이 값은 사건 범위가 아니다"를 적어 모델이 조회 값을 사건 값으로 옮기지 않게 한다. 결과는 그대로 둔다 — 전체
    값이 필요한 질문도 있다. 표·사건과 무관한 일반 문구만 쓴다. 질문이 대상을 짚었는데 그 거름이 없는 경우는
    강제 조회의 `_missing_targets` 판단을 그대로 쓴다.
    """
    scope = _incident_scope(message)
    if scope is None or not isinstance(arguments, dict):
        return None
    conds = _filter_conditions(arguments.get("filters"))
    notes: list[str] = []

    def vals(name: str) -> set[str]:
        return {v for col, vs in conds if name in col for v in vs}

    # 축 사건(기종·APN·도메인·지역) — 그 축의 거름 열로 사건 ID 를 걸렀나. 노드·eNB 와 같은 일반 문구, ID 는 싣지 않는다
    axis_hit = False
    for head, ids in scope["axes"].items():
        label, cols = _SCOPE_AXES[head]
        # **엄격하다** — 거름 값이 모두 사건 ID 안일 때만 맞은 것으로 본다. `in` 에 다른 값이 섞이면 여러 값의
        # 합계라 사건 값이 아니다(2026-11-11 케이). 노드·eNB 판정(아래 `hits`)은 겹침만 본다 — 바꾸지 않았다
        if head == "기종 ":   # 「100OA/A55Y」 → VENDOR '100OA' 이고 MODEL 'A55Y'. 한 열만이면 제조사·모델 전체 합계다
            pairs = {(v, m) for v, _, m in (i.partition("/") for i in ids if "/" in i)}
            vs, ms = vals("VENDOR"), vals("MODEL")
            # 쌍으로 본다 — VENDOR in (A, B) · MODEL in (x, y) 는 A/y 같은 사건 밖 조합까지 더한다
            hit = bool(vs and ms) and all((v, m) in pairs for v in vs for m in ms)
        elif head == "도메인 ":
            # http 행은 `0101` 꼴, dns 행은 `.0101.co.jp` 꼴로 같은 사이트를 적는다(창고 실측 · graphio 안내 줄). dns 를
            # 바르게 걸러도 "다른 값"이 되지 않게 `.<d>.` 를 품으면 같은 도메인으로 본다. 대소문자는 구분한다
            got = vals(cols[0])
            hit = bool(got) and all(any(v == d or f".{d}." in v for d in ids) for v in got)
        else:
            got = vals(cols[0])
            hit = bool(got) and got <= set(ids)
        axis_hit = axis_hit or hit
        if not hit:
            notes.append(
                f"filters restrict to other {label} values than the incident's query scope — not the incident's value"
                if any(any(c in col for c in cols) for col, _ in conds) else
                f"filters do not restrict to the incident's {label} — this is a value not filtered to the "
                "incident's scope, not the incident's")
    # 축 사건에도 셀이 있으면 범위 줄에 eNB 가 함께 실린다 — 축으로 바르게 걸렀으면 eNB·노드 표시는 건너뛴다
    keyed = (bool(scope["nodes"]) or scope["has_enb"]) and not axis_hit
    if keyed:
        def hits(col_keys: tuple[str, ...], values: list[str] | None) -> bool:
            return any(any(k in col for k in col_keys) and (values is None or set(vals) & set(values))
                       for col, vals in conds)

        node_hit = any(hits((typ, "NODE"), [num]) for typ, num in scope["nodes"])
        enb_hit = scope["has_enb"] and hits(("ENB",), scope["enbs"])
        if not (node_hit or enb_hit):
            targeted = any(any(k in col for k in ("ENB", "CELL", "MME", "SGW", "PGW", "NODE")) for col, _ in conds)
            notes.append(
                "filters restrict to other cells/eNBs/nodes than the incident's query scope — not the incident's value"
                if targeted else
                "filters do not restrict to the incident's cells/eNBs/nodes — this is a whole-network value, "
                "not the incident's"
            )
    missing = _missing_targets(message, arguments)
    if missing:
        notes.append("filters lack the target named in the question: " + ", ".join(missing))
    window = scope["window"]
    ps = arguments.get("partition_scope")
    if window and isinstance(ps, dict) and ps.get("from") and ps.get("to"):
        try:
            t0, t1 = (_local_naive(x, timezone) for x in window)
            q0, q1 = (_local_naive(ps[k], timezone) for k in ("from", "to"))
            # 날짜만 준 to 는 그날 끝까지다
            if len(str(ps["to"])) <= 10:
                q1 = q1.replace(hour=23, minute=59)
            slack = timedelta(minutes=SCOPE_WINDOW_SLACK_MINUTES)
            if q0 < t0 - slack or q1 > t1 + slack or q1 < t0 or q0 > t1:
                notes.append(f"time window {ps['from']}~{ps['to']} differs from the incident window {window[0]}~{window[1]}")
        except Exception:  # noqa: BLE001 — 시각 형식·시간대(ZoneInfoNotFoundError) 무엇이든 창 표시만 건너뛴다
            pass  # 대상 표시는 그대로 낸다
    return "; ".join(notes) or None


def _gave_up_without_query(answer: str) -> bool:
    return any(p in answer for p in _GAVE_UP_PHRASES)


def _unbacked_numbers(answer: str, facts: set[str], user_texts: list[str]) -> list[str]:
    """도구 없이 쓴 답의 수치 중 **어디에도 근거가 없는 것** — 이전 답·세션 상태(`facts`)와 사용자가 보낸 글
    (맥락·질문)에 없는 수치. 날짜·작은 정수(목록 번호 등)는 세지 않는다. 계측이 실패하면 빈 목록이다."""
    known = set(facts)
    collect_facts(user_texts, known)
    g = safe_measure(answer, known) or {}
    out: list[str] = []
    for u in g.get("ungrounded") or ():
        if u.get("date") or u.get("small_int"):
            continue
        v = str(u.get("value", "")).strip()
        if v and v not in out:
            out.append(v)
    return out


#: 조회 모드 이력에 싣는 **사용자 메시지 한 건의 상한(글자)** — 초기값(2026-11-09 · graphio 18번 F-218).
#: 증거 모드로 시작한 세션을 조회 모드로 이어 물으면 첫 증거팩(15,360자)이 이력에 그대로 실려 컨텍스트가
#: 16,384 토큰 중 15,683(`tight`)이 됐고, 모델이 도구를 부르지 않은 채 "照会結果は以下の通り"만 썼다. 다음
#: 공지문 질의는 18,340 토큰(`truncated`)으로 앞이 잘려 근거 없는 약속("全力で対応")이 다시 나왔다.
#: 호출부(graphio)는 이어 묻는 메시지마다 화면 맥락을 다시 싣는다 — 이력의 긴 원문은 중복이다.
#: 넘는 사용자 메시지는 **끝부분**(질문이 있는 자리)만 남긴다. 증거 모드 이력은 자르지 않는다(이어 묻기가
#: 앞 증거팩을 근거로 쓴다 · `ask_check`)
HISTORY_USER_MAX_CHARS = 1200
HISTORY_USER_TAIL_CHARS = 600
_HISTORY_CUT = {
    "ko": "[앞 질문 — 본문 {n}자 중 끝 {k}자만 싣는다. 증거·화면 맥락은 지금 메시지에 다시 있다]\n…",
    "ja": "[前の質問 — 本文 {n}字のうち末尾 {k}字だけを載せる。証拠・画面の文脈は今のメッセージに改めてある]\n…",
}


#: 창 밖 앞 턴 요약(ADR-041) — 줄 수·글자 상한. 실측 V2(질문 80자·답 120자 7줄)가 전체 이력과 같은 정답률이었다
DIGEST_MAX_LINES = 20
DIGEST_Q_CHARS = 80
DIGEST_A_CHARS = 120
_DIGEST_HEAD = {
    "ko": "[이 대화의 앞부분 — 오래된 순 요약. 번호는 이 대화에서 몇 번째 질문인지다]",
    "ja": "[この会話の前のやり取り — 古い順の要約。番号はこの会話で何番目の質問かを表します]",
}
_DIGEST_SKIP = {"ko": "…(중간 {n}턴 생략)…", "ja": "…(途中 {n} 往復を省略)…"}


def _clip(text: str, limit: int) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _past_question(item: dict[str, Any]) -> str:
    """지난 user 항목에서 실을 질문 — 호출자가 준 표시용 질문 > graphio 표지로 찾은 질문 > 원문."""
    shown = item.get("question")
    if isinstance(shown, str) and shown.strip():
        return shown.strip()
    content = item.get("content") or ""
    return question_of(content) if has_question_marker(content) else content


def _history_content(role: str, content: str, mode: str, locale: str) -> str:
    """이력 항목 하나를 싣는 모양 — 조회 모드의 긴 사용자 메시지만 끝부분으로 줄인다(`HISTORY_USER_MAX_CHARS`)."""
    if mode == "evidence" or role != "user" or len(content) <= HISTORY_USER_MAX_CHARS:
        return content
    head = _HISTORY_CUT.get(locale, _HISTORY_CUT["ko"]).format(n=len(content), k=HISTORY_USER_TAIL_CHARS)
    return head + content[-HISTORY_USER_TAIL_CHARS:]


#: 되살린 세션의 컨텍스트 안내(ADR-038). 만료·재시작 뒤 대화 기록에서 실행 상태를 다시 만들면 이력은 있으나
#: 데이터셋 계보는 비어 있다 — 반납된 QueryForge 세션의 dataset_id 를 다시 쓰면 DATASET_NOT_FOUND 로 헛돈다
_RESUMED_NOTICE = {
    "ko": "이 대화는 쉬었다가 다시 이어진 것이다. 앞 대화에서 나온 조회 결과(dataset_id 포함)는 더 이상 남아 있지 않다. "
          "앞 대화의 수치나 표가 필요하면 다시 조회하라. datasets 목록에 있는 dataset_id 만 쓸 수 있다.",
    "ja": "この会話は中断の後に再開されたものです。前の会話で得た照会結果(dataset_id を含む)はもう残っていません。"
          "前の会話の数値や表が必要なら改めて照会してください。使えるのは datasets 一覧にある dataset_id だけです。",
}


def _slim_schema(node: Any, depth: int = 0) -> Any:
    """get_tool_spec 응답의 인자 스키마에서 깊은 설명·제목을 뺀다(구조·enum·required 는 그대로) — ADR-042 결정 3."""
    if isinstance(node, dict):
        return {key: _slim_schema(value, depth + 1) for key, value in node.items()
                if not (key in ("description", "title", "examples", "$schema", "$id") and depth > 0)}
    if isinstance(node, list):
        return [_slim_schema(value, depth + 1) for value in node]
    return node


#: QueryForge tools/list 설명 첫 줄의 안내 — DataLens 는 guide 도구를 모델에 주지 않으므로 지운다
_QF_GUIDE_POINTER = " Rules: guide level=full."

_COMPACT_NOTE = {
    "ko": "앞 단계 결과의 요약본 — 컬럼 설명이 더 필요하면 schema 를 name_pattern 으로 다시 부른다",
    "ja": "前の段階の結果の要約版 — カラム説明がさらに必要なら schema を name_pattern 付きで再度呼ぶ",
}


def _compact_schema_result(content: str, locale: str) -> str:
    """지난 단계 schema 결과의 요약본(컬럼 이름:타입, 파티션 키·보유 구간) — ADR-042 결정 4."""
    try:
        body = json.loads(content)
    except ValueError:
        return content
    if not isinstance(body, dict) or "action" not in body:
        return content
    out: dict[str, Any] = {key: body[key] for key in ("ok", "action", "table", "partitioned", "older_data", "error") if key in body}
    if isinstance(body.get("partition"), dict):
        out["partition"] = {key: body["partition"][key] for key in ("keys", "data_range", "max_range_days") if key in body["partition"]}
    if isinstance(body.get("columns"), list):
        out["columns"] = [
            f"{column.get('name')}:{column.get('type')}" if "table" not in column
            else f"{column.get('table')}.{column.get('column') or column.get('name')}"
            for column in body["columns"] if isinstance(column, dict)
        ]
        # 값의 이름은 다음 단계의 조건에 쓰인다 — 대표 이름만 남긴다(ADR-044)
        labels = {column["name"]: {value: names[0] if isinstance(names, list) and names else names
                                   for value, names in column["labels"].items()}
                  for column in body["columns"]
                  if isinstance(column, dict) and column.get("name") and isinstance(column.get("labels"), dict)}
        if labels:
            out["labels"] = labels
        traits = {column["name"]: {k: column[k] for k in ("repeats", "net_of") if column.get(k)} for column in body["columns"]
                  if isinstance(column, dict) and column.get("name") and (column.get("repeats") or column.get("net_of"))}
        if traits:
            out["column_traits"] = traits
        # 섞으면 안 되는 구분 열은 뜻과 평소 수준이 설명에 있다 — 답을 쓰는 단계까지 남긴다(ADR-045)
        meanings = {column["name"]: str(column["comment"])[:600] for column in body["columns"]
                    if isinstance(column, dict) and column.get("name") and column.get("separates") and column.get("comment")}
        if meanings:
            out["column_notes"] = meanings
    if isinstance(body.get("tables"), list):
        out["tables"] = [table.get("name") for table in body["tables"] if isinstance(table, dict)]
    out["note"] = _COMPACT_NOTE.get(locale, _COMPACT_NOTE["ko"])
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def _compact_messages(messages: list[ProviderMessage], locale: str) -> list[ProviderMessage]:
    """마지막 도구 결과를 뺀 앞 단계 schema 결과를 요약본으로 — 단계마다 다시 읽는 글자를 줄인다.

    실측(2026-12-14): describe_table 한 번(70개 컬럼·설명 약 1.2만 자)이 이후 모든 단계에서 다시 읽혔다."""
    last_tool = max((index for index, item in enumerate(messages) if item.role == "tool"), default=-1)
    return [
        replace(item, content=_compact_schema_result(item.content, locale))
        if item.role == "tool" and index != last_tool and item.tool_name == "schema" else item
        for index, item in enumerate(messages)
    ]


class AgentError(RuntimeError):
    def __init__(self, message: str, *, tool_calls: int = 0, recovery_count: int = 0) -> None:
        super().__init__(message)
        self.tool_calls = tool_calls
        self.recovery_count = recovery_count
        # 실패해도 그때까지 확보한 결과는 버리지 않는다.
        self.datasets: tuple[DatasetReference, ...] = ()
        self.warnings: tuple[Any, ...] = ()
        self.failed_step: dict[str, Any] | None = None


class AgentLimitError(AgentError):
    pass


class AgentTimeoutError(AgentError):
    pass


class AgentUpstreamUnavailable(AgentError):
    pass


class AgentInvalidUpstreamResponse(AgentError):
    pass


class AgentPolicyError(AgentError):
    pass


class AgentQueryRejected(AgentError):
    def __init__(self, failure: QueryForgeFailure | str | None = None, *, tool_calls: int = 0, recovery_count: int = 0) -> None:
        normalized = failure if isinstance(failure, QueryForgeFailure) else None
        super().__init__(normalized.code if normalized else str(failure or "QUERYFORGE_REJECTED"), tool_calls=tool_calls, recovery_count=recovery_count)
        self.failure = normalized


class AgentInternalError(AgentError):
    pass


@dataclass(frozen=True, slots=True)
class DatasetReference:
    dataset_id: str
    role: str = "primary"
    row_count: int | None = None
    columns: tuple[dict[str, Any], ...] = ()
    preview: tuple[dict[str, Any], ...] = ()

    def public(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "role": self.role,
            "row_count": self.row_count,
            "columns": list(self.columns),
            "preview": list(self.preview),
        }


@dataclass(frozen=True, slots=True)
class AgentResult:
    answer: str
    datasets: tuple[DatasetReference, ...]
    warnings: tuple[Any, ...]
    tool_calls: int
    recovery_count: int
    updated_session: Session
    # 성공한 도구 호출만 담는다. 다음 번 같은 질문에서 탐색을 건너뛰기 위한 재료다.
    plan: tuple[dict[str, Any], ...] = ()
    # 답변 수치가 도구 결과에 있었는지 재기만 한 결과. 답변은 바꾸지 않는다 (ADR-034).
    grounding: dict[str, Any] | None = None
    # 이번 턴에서 프롬프트가 컨텍스트 창을 얼마나 먹었는지. 절단은 에러가 아니라
    # 침묵으로 나타나므로, 잘렸는지를 사후에 알 수 있는 유일한 통로다.
    context: dict[str, Any] | None = None
    # 이번 턴에 무엇을 실었나(모드·맥락 구성·파라미터·도구 수). 호출부가 "무엇을 보냈는지"를
    # 사후에 확인하는 통로다 — 설정 화면 값은 바뀔 수 있으므로 턴마다 남긴다.
    profile: dict[str, Any] | None = None
    # 질문이 think 를 정했을 때만 — 켰는지 · 생각한 시간과 글자 수 · 끄고 다시 답했는지(ADR-048). 내용은 담지 않는다
    think: dict[str, Any] | None = None
    # 마지막 LLM 호출에 실제로 실린 메시지·도구·응답(application/trace.py 가 블록으로 나눈다).
    # 메모리에만 보관되는 진단용 값이고 API 응답 본문에는 싣지 않는다.
    trace: dict[str, Any] | None = None


class BoundedAgent:
    # 모델이 인자를 고쳐도 결과가 달라지지 않는 실패. 그 외는 도구 결과로 되돌려 자기수정시킨다.
    _SUMMARY_KEYS = {
        "schema": ("action", "table", "name_pattern", "limit"),
        "relationship": ("from_table", "to_table", "max_depth"),
        "describe": ("dataset_id", "level"),
        "transform": ("dataset_id",),
    }
    _TERMINAL_CODES = frozenset(
        {
            "UNAUTHORIZED",
            "INVALID_SESSION",
            "TABLE_NOT_ALLOWED",
            "CAPABILITY_NOT_ENABLED",
            "NOT_IMPLEMENTED",
            "DB_CONNECTION_ERROR",
            "CATALOG_NOT_INITIALIZED",
            "UPSTREAM_UNSTRUCTURED_ERROR",
        }
    )

    def __init__(
        self,
        provider: LLMProvider,
        queryforge: QueryForgeClient,
        *,
        max_tool_calls: int,
        recovery_budget: int,
        preview_rows: int = 5,
        timezone: str = "Asia/Seoul",
        runtime: RuntimeConfig | None = None,
        structured_retry_min_eval: int = 100,
        think_num_predict: int = 8192,
        reply_reserve_seconds: float = 0.0,
        conversations: Any = None,
        tool_guide: ToolGuidePort | None = None,
        explain_failure: bool = False,
    ) -> None:
        self._provider = provider
        # True 면 끝내 조회하지 못한 턴을 오류 대신 사람이 읽을 답으로 끝낸다(ADR-045 · main 이 켠다)
        self._explain_failure = explain_failure
        if tool_guide is None:
            # 주입이 없으면(시험·단독 실행) 이미지에 묶인 스냅샷만 쓴다 — QueryForge 에 묻지 않는다
            from datalens.infrastructure.tool_guide import QueryForgeToolGuide

            tool_guide = QueryForgeToolGuide(None, "")
        # QueryForge 도구 사용 안내(ADR-042). 문구 정본은 QueryForge guide — 여기서는 싣는 시점만 정한다
        self._tool_guide = tool_guide
        # 대화 저장소(ADR-038) — 이력 창 밖 앞 턴 요약의 출처(ADR-041). None 이면 실행 상태 이력만 쓴다
        self._conversations = conversations
        # 빈 출력의 생성 토큰이 이 값 이상이면 query 호출이 깨진 것으로 보고 강제 조회(`format`)로 한 번 받는다.
        # 실측 schema 호출 29~39 · query 호출 162~172 · 빈 출력 134~164 토큰. 0 이면 끈다. **초기값이다**
        self._structured_min_eval = structured_retry_min_eval
        self._think_num_predict = think_num_predict
        # 고쳐 쓸 때 답을 저장하고 돌려주는 데 남겨 두는 시간. 부르는 쪽도 같은 시각에 끊으므로 마감에 딱 맞추면 답이 닿지 않는다
        self._reply_reserve = reply_reserve_seconds
        self._queryforge = queryforge
        self._max_tool_calls = max_tool_calls
        self._recovery_budget = recovery_budget
        self._preview_rows = preview_rows
        self._timezone = timezone
        # None 이면 모드 설정이 없는 예전 동작(agent 기본값 · 기동 설정 파라미터)이다.
        self._runtime = runtime

    async def run(
        self,
        session: Session,
        message: str,
        deadline: float,
        event_sink: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        hints: str | None = None,
        mode: Mode = "agent",
        profile: Profile | None = None,
        think: bool | None = None,
    ) -> AgentResult:
        self._remaining(deadline)
        # 프롬프트 실험(lab)만 실효 설정을 직접 준다 — 저장하지 않은 화면 값으로 한 번 돌린다
        profile = profile or self.profile(mode)
        if profile.tools == "off":
            # 증거 전용 모드는 QueryForge 를 부르지도 않는다 — QueryForge 가 내려가 있어도 답한다.
            tools: tuple[QueryForgeToolDefinition, ...] = ()
        else:
            try:
                tools = tuple(await self._queryforge.discover_tools(self._remaining(deadline)))
            except (TimeoutError, QueryForgeUnavailable) as exc:
                raise AgentUpstreamUnavailable("QueryForge capability discovery failed") from exc
        if tools:
            await self._tool_guide.ensure_fresh()
        tool_map = {tool.name: tool for tool in tools}
        # lazy 모드에서 전체 정의를 받은 도구. ADR-042 부터 도구 목록에 펼치지 않는다(그 턴 대화에만 남는다).
        expanded: list[str] = [name for name in session.expanded_tools if name in tool_map]
        sent_tools = self._sent_tools(tools, profile.tools, expanded)
        spec_calls = 0
        messages = self._context(session, message, hints if profile.memory else None, profile)
        # 여기까지가 조립된 입력이다. 뒤에 붙는 것은 도구 호출 루프가 만든 메시지다.
        base_len = len(messages)
        policy = self._output_policy(profile)
        # 질문이 정한 think(ADR-048). 켰을 때만 출력 상한을 넓힌다. num_ctx 는 건드리지 않는다 — 바꾸면 모델을 다시 올린다
        plain = replace(policy, think=False)
        think_record: dict[str, Any] | None = None
        if think is not None:
            policy = replace(policy, think=True, max_output_tokens=self._think_num_predict) if think else plain
            think_record = {"requested": think, "thinking_ms": 0, "thinking_chars": 0, "model_ms": 0, "load_ms": 0, "retried": False}
            profile = replace(profile, params={**profile.params, "think": think})
        sent = {
            **profile.public(),
            "tool_count": len(sent_tools),
            "tool_chars": sum(len(tool.description) + len(json.dumps(tool.input_schema, ensure_ascii=False)) for tool in sent_tools),
            "history_used": sum(1 for item in messages if item.role in {"user", "assistant"}) - 1,
        }
        plan: list[dict[str, Any]] = []
        tool_count = 0
        recovery_count = 0
        qf_session_id = session.queryforge_session_id
        datasets: dict[str, DatasetReference] = {}
        # 이번 턴에 만들어진 데이터셋의 계보 항목. 세션에 병합되어 다음 턴 컨텍스트가 된다.
        lineage: dict[str, dict[str, Any]] = {}
        warnings: list[Any] = []
        # 모델이 실제로 받은 수치만 모은다. 여기 없는 수치는 모델이 지어낸 것이다.
        facts: set[str] = set()
        # 세션 상태(now/today/active_period)와 회상 힌트, 이전 턴 답변까지가 모델이 본 사실이다.
        # 시스템 프롬프트 본문은 제외한다 — 예시 수치까지 근거로 인정하면 계측이 무의미해진다.
        collect_facts(
            [
                item.content
                for item in messages
                if item.role == "assistant"
                or (item.role == "system" and item.content.startswith("DataLens "))
                # 증거 전용 모드에서는 사용자가 보낸 자료가 곧 사실이다. 이전 턴의 자료도 같다.
                or (profile.mode == "evidence" and item.role == "user")
            ],
            facts,
        )
        active_table = session.active_table
        active_period = deepcopy(session.active_period)
        step: dict[str, Any] = {}
        # 한 턴은 LLM을 여러 번 부른다. 도구 결과가 쌓일수록 프롬프트가 커지므로
        # 가장 압박이 심했던 호출을 들고 간다 — 평균을 내면 절단이 묻힌다.
        worst_usage: TokenUsage | None = None
        # 본문도 도구 호출도 없는 생성은 한 턴에 한 번만 다시 보낸다(LLMEmptyResponse · 2026-11-08).
        empty_retried = False
        # 재시도도 비면 도구 없이 마지막 답을 한 번 더 받는다 — 빈손으로 502 를 내지 않는다.
        final_without_tools = False
        # 빈 응답마다 프로바이더가 남긴 진단(`LLMEmptyResponse.diagnostics`) — trace 에만 싣는다(2026-11-09)
        empty_outputs: list[dict[str, Any]] = []
        # 근거 없는 수치 되묻기(`_UNBACKED_RETRY`)는 한 턴에 한 번 — 두 번째 답은 그대로 내보낸다
        unbacked_retry: dict[str, Any] | None = None
        # 조회 없이 "확인하지 못했다"로 끝난 답 되묻기(`_NO_QUERY_RETRY`) — 한 턴에 한 번
        no_query_retry: dict[str, Any] | None = None
        # 깨진 query 호출의 강제 조회(`complete_structured`) — 한 턴에 한 번. `pending` 이면 다음 생성을 그것으로 한다
        structured_retry: dict[str, Any] | None = None
        pending_structured = False
        query_calls = 0
        partition_keys: dict[str, list[str]] = {}
        table_columns: dict[str, dict[str, str]] = {}  # 열 → 형식. 표 정의 순서를 지킨다(`select *` 펼치기)
        # 질문과 조회의 어긋남(ADR-044) — 종류마다 한 턴에 한 번 되묻고, 그다음은 실행하되 결과 옆에 적는다
        question = question_of(message)
        labels: query_check.Labels = {}
        separates: dict[str, dict[str, list[str]]] = {}
        repeats: answer_values.Repeats = {}
        net_of: answer_values.NetOf = {}
        ratio_supported = "query" in tool_map and "ratio_pct" in json.dumps(tool_map["query"].input_schema)
        asked_rank = query_check.asked_rank(question)
        checked: dict[str, dict[str, Any]] = {}
        grouped_results: list[dict[str, Any]] = []
        metric_results: list[tuple[dict[str, Any], dict[str, Any]]] = []  # 행이 있는 집계 조회의 (인자, 결과)
        table_retry: dict[str, Any] | None = None
        # 답에 근거를 남긴다(ADR-046) — 순위의 기준 값 · 실제 조회 기간 · 질문이 콕 집은, 여기서 쓸 수 없는 표
        today = datetime.now(ZoneInfo(self._timezone)).date()
        query_schema = json.dumps(tool_map["query"].input_schema) if "query" in tool_map else ""
        ranked: dict[str, Any] | None = None
        rank_meaning = ""
        rank_retry: dict[str, Any] | None = None
        number_retry: dict[str, Any] | None = None
        received = query_answer.whole_numbers([m.content for m in messages])
        seen_years = query_answer.asked_years(question, today) | query_answer.years([m.content for m in messages if m.role == "user"])
        windows: list[tuple[datetime, datetime]] = []
        unusable: list[str] = []
        looked: list[tuple[datetime, datetime]] = []  # 0행이었던 것까지, 실행한 조회의 기간
        span_retry: dict[str, Any] | None = None
        # 검사에 걸린 첫 답(ADR-049) — 고쳐 쓰다가 시간이 다하거나 실패하면 확인하지 못한 부분을 밝히고 이것을 보여 준다
        draft: dict[str, Any] | None = None
        unsure: list[str] = []
        foreign_retry: dict[str, Any] | None = None
        spent = 0.0  # 마지막 생성에 든 시간

        def again(kind: str, said: str, values: str = "") -> bool:
            """고쳐 쓰게 할 것인가. 시간이 모자라면 False — 첫 답에 까닭을 붙여 그대로 낸다. 고쳐 쓸 때는 깊게 생각하지 않는다."""
            nonlocal policy, draft, deadline
            note = _UNSURE[kind].get(session.locale, _UNSURE[kind]["ko"]).format(v=values) if kind in _UNSURE else ""
            if deadline - (0 if draft else self._reply_reserve) - time.monotonic() <= spent:
                unsure.extend([note] if note else [])
                warnings.append({"code": "DATALENS_REWRITE_SKIPPED", "action": "answered_with_note",
                                 "detail": f"not enough time left to rewrite the answer ({kind})"})
                return False
            if draft is None:
                deadline -= self._reply_reserve
            draft = {"answer": said, "notes": [note] if note else [], "kind": kind}
            policy = plain
            return True

        rejected: dict[str, int] = {}  # 거절된 조회(고친 뒤의 인자) → 횟수
        no_column: dict[tuple[str, str], int] = {}  # (표, 없는 열) → 거절된 횟수
        # 조회가 담은 범위와 답의 범위(ADR-052)
        place_counts: list[dict[str, Any]] = []
        compared: list[dict[str, Any]] = []
        percents: set[str] = answer_scope.percents("\n".join(m.content for m in messages if m.role == "user"))
        basis_open = False
        long_rank = answer_scope.longest(question)
        micro: dict[str, set[str]] = {}
        older: set[str] = set()  # 더 오래된 행을 가졌다고 QueryForge 가 알려 준 표
        read_older: set[str] = set()
        if profile.mode != "evidence" and "schema" in tool_map:
            for name, parts in query_answer.named_tables(question):
                if not await self._any_table(parts, qf_session_id, deadline):
                    unusable.append(name)
            if unusable:
                messages.append(ProviderMessage("user", query_answer.unusable_note(unusable, session.locale)))

        try:
            while True:
                # deadline은 신규 작업 마감이다: 여기(호출 사이)서만 검사하고,
                # 진행 중인 생성은 프로바이더의 유휴 워치독만 끊을 수 있다(ADR-033).
                self._remaining(deadline)
                # LLM 호출 도중 끊기면 어느 단계에서 멈췄는지 failed_step으로 남는다.
                step.clear()
                step.update({"index": tool_count + 1, "tool": "llm"})
                sent_tools = () if final_without_tools else self._sent_tools(tools, profile.tools, expanded)
                sending = _compact_messages(messages, session.locale) if profile.tools == "lazy" else messages
                deep = policy.think is True and think is True
                held: list[str] = []  # 깊게 생각한 답은 상한에서 잘렸는지 본 뒤에 내보낸다 — 다시 답하면 글이 겹친다
                generation_started = time.monotonic()

                async def show(text: str) -> None:
                    if deep:
                        held.append(text)
                    elif event_sink is not None:
                        await event_sink("token", {"text": text})

                try:
                    if pending_structured:
                        pending_structured = False
                        if event_sink is not None:
                            await event_sink("progress", {"stage": "structured_retry"})
                        writing = self._structured_turn(messages, tool_map["query"], deadline, policy, session.locale,
                                                        structured_retry, message)
                    elif event_sink is not None and hasattr(self._provider, "complete_stream"):
                        writing = self._provider.complete_stream(
                            sending,
                            sent_tools,
                            deadline,
                            policy,
                            show,
                            lambda data: event_sink("progress", data),
                        )
                    else:
                        writing = self._provider.complete(sending, sent_tools, deadline, policy)
                    # 생성은 도는 중에 마감으로 끊지 않지만(ADR-033), 보여 줄 첫 답이 있으면 끊고 그것을 낸다
                    turn = await (asyncio.wait_for(writing, self._remaining(deadline)) if draft else writing)
                    spent = time.monotonic() - generation_started
                except LLMTimeout as exc:
                    step["upstream_code"] = "LLM_IDLE_TIMEOUT"
                    step["detail"] = str(exc)
                    raise AgentTimeoutError("LLM deadline exceeded") from exc
                except TimeoutError as exc:
                    step["upstream_code"] = "REWRITE_TIMEOUT"
                    raise AgentTimeoutError("no time left to rewrite the answer") from exc
                except LLMUnavailable as exc:
                    step["upstream_code"] = "LLM_UNAVAILABLE"
                    step["detail"] = str(exc)
                    raise AgentUpstreamUnavailable("LLM provider failed") from exc
                except LLMEmptyResponse as exc:
                    if deep:
                        # 생각만 하다 끝났다 — 끄고 한 번 다시 답한다. 아래 빈 출력 처리의 몫(안내 · 강제 조회)은 쓰지 않는다
                        diagnostics = getattr(exc, "diagnostics", None) or {}
                        policy = self._stop_thinking(plain, think_record, "empty", generation_started, diagnostics, warnings)
                        if event_sink is not None:
                            await event_sink("progress", {"stage": "think_off_retry"})
                        continue
                    empty_outputs.append({"step": tool_count + 1, **(getattr(exc, "diagnostics", None) or {})})
                    if structured_retry is not None and structured_retry.get("ok") is False:
                        # 강제 조회를 실행하지 못했다(실패·대상 거름 없음) — 경고를 "조회를 거쳤다"로 남기면 graphio 가
                        # 답 아래에 "그 조회를 거친 답"이라고 적는다(불변규칙 18). 다른 코드로 바꿔 사실대로 둔다
                        for w in warnings:
                            if w.get("code") == "DATALENS_STRUCTURED_RETRY":
                                w.update({"code": "DATALENS_STRUCTURED_RETRY_DROPPED", "action": "structured_query_dropped",
                                          "detail": "asked once for the query arguments as constrained JSON but did not "
                                                    "run them (" + str(structured_retry.get("error") or "failed") + ")"})
                    # 생성 토큰이 query 호출 크기면 깨진 query 호출이다 — 안내 재시도보다 먼저 강제 조회로 한 번 받는다.
                    # 실패하면(`_structured_turn` 이 빈 출력으로 바꿔 낸다) 아래 예전 경로를 그대로 탄다
                    eval_count = empty_outputs[-1].get("eval_count")
                    if (structured_retry is None and self._structured_min_eval > 0 and profile.mode != "evidence"
                            and "query" in tool_map and hasattr(self._provider, "complete_structured")
                            and isinstance(eval_count, int) and eval_count >= self._structured_min_eval):
                        structured_retry = {"step": tool_count + 1, "eval_count": eval_count}
                        empty_outputs[-1]["retry"] = "structured"
                        pending_structured = True
                        warnings.append({
                            "code": "DATALENS_STRUCTURED_RETRY",
                            "action": "structured_query_once",
                            "detail": "the model's query call could not be parsed; asked once for the query arguments "
                                      "as constrained JSON and ran them",
                        })
                        LOG.warning("agent_structured_retry",
                                    extra={"request_id": current_request_id(), "session_id": session.session_id,
                                           "step": tool_count + 1, "eval_count": eval_count})
                        continue
                    # gemma4 의 도구 호출을 Ollama 가 읽지 못하면 아무것도 없이 끝난다. 흘린 토큰이
                    # 없으니 안내 한 줄(`_EMPTY_RETRY_NUDGE`)을 붙여 한 번 더 부른다. 두 번째도 비면 도구를 빼고 지금까지 받은 것으로
                    # 답하게 한 번 더 부른다. 그것도 비면 예전처럼 실패로 끝낸다.
                    if final_without_tools:
                        step["upstream_code"] = "LLM_INVALID_RESPONSE"
                        step["detail"] = str(exc)
                        raise AgentInvalidUpstreamResponse("LLM provider returned an invalid response") from exc
                    if empty_retried:
                        final_without_tools = True
                        messages.append(
                            ProviderMessage("user", _FINAL_WITHOUT_TOOLS.get(session.locale, _FINAL_WITHOUT_TOOLS["ko"]))
                        )
                        warnings.append(
                            {
                                "code": "DATALENS_FINAL_WITHOUT_TOOLS",
                                "action": "answered_without_tools",
                                "detail": "the model returned empty output twice; answered from tool results gathered so far",
                            }
                        )
                        LOG.warning(
                            "llm_final_without_tools",
                            extra={"request_id": current_request_id(), "session_id": session.session_id, "step": tool_count + 1, "tool_calls": tool_count},
                        )
                        continue
                    empty_retried = True
                    # 같은 입력이면 같은 출력이 나온다 — 안내 한 줄로 입력을 바꾼다. trace 의 `empty_outputs` 에
                    # `retry: "nudged"` 로 남고, 안내 문장 자체도 보낸 메시지(`agent_step`)에 보인다
                    empty_outputs[-1]["retry"] = "nudged"
                    messages.append(ProviderMessage("user", _EMPTY_RETRY_NUDGE.get(session.locale, _EMPTY_RETRY_NUDGE["ko"])))
                    LOG.warning(
                        "llm_empty_retry",
                        extra={"request_id": current_request_id(), "session_id": session.session_id, "step": tool_count + 1,
                               "nudged": True},
                    )
                    continue
                except LLMInvalidResponse as exc:
                    step["upstream_code"] = "LLM_INVALID_RESPONSE"
                    step["detail"] = str(exc)
                    raise AgentInvalidUpstreamResponse("LLM provider returned an invalid response") from exc
                step.clear()
                worst_usage = self._worst_usage(worst_usage, turn.usage)
                if deep and not turn.tool_calls and (turn.stop_reason == "length" or not (turn.content or "").strip()):
                    policy = self._stop_thinking(plain, think_record, "length" if turn.stop_reason == "length" else "empty",
                                                 generation_started, turn.usage, warnings)
                    if event_sink is not None:
                        await event_sink("progress", {"stage": "think_off_retry"})
                    continue
                if think_record is not None:
                    self._count_thinking(think_record, generation_started, turn.usage)
                if held and event_sink is not None:
                    await event_sink("token", {"text": "".join(held)})

                if final_without_tools and turn.tool_calls and turn.stop_reason != "structured":
                    # 도구 목록을 비웠는데도 호출을 냈다 — 본문이 있으면 그것을 답으로 쓰고 호출은 버린다.
                    if not (turn.content or "").strip():
                        step["upstream_code"] = "LLM_INVALID_RESPONSE"
                        step["detail"] = "tool call after tools were withdrawn"
                        raise AgentInvalidUpstreamResponse("LLM provider returned an invalid response")
                    turn = replace(turn, tool_calls=())
                if not turn.tool_calls:
                    answer = (turn.content or "").strip()
                    if not answer:
                        raise AgentInternalError("LLM returned an empty final answer")
                    # 조건은 "도구 0회"가 아니라 "query 0회"다(2026-11-12 · graphio 11번 재질의). schema 만 한 번 부르고
                    # 맥락의 서버 합계 줄과 다른 값을 지어낸 답이 `tool_count` 1 이라 빠져나갔다 — schema·describe
                    # 결과는 데이터 값이 아니다. 빈 출력 두 번 뒤 도구를 뺀 답(`final_without_tools`)도 같은 이유로
                    # 대상이고, 그때는 아래 `_NO_QUERY_RETRY` 처럼 도구를 되돌린다. "확인하지 못했다"로 끝낸 답은
                    # 그쪽 되묻기가 맡는다. 두 되묻기를 합쳐 한 턴에 한 번이다
                    if (profile.mode != "evidence" and query_calls == 0 and unbacked_retry is None
                            and no_query_retry is None and "query" in tool_map
                            and (sent_tools or final_without_tools) and not _gave_up_without_query(answer)):
                        unbacked = _unbacked_numbers(
                            answer, facts, [m.content for m in messages if m.role == "user"])
                        if unbacked and again("number", answer, ", ".join(unbacked[:5])):
                            unbacked_retry = {"step": tool_count + 1, "values": unbacked[:10],
                                              "first_answer_head": answer[:300],
                                              **({"tools_restored": True} if final_without_tools else {})}
                            final_without_tools = False
                            warnings.append({
                                "code": "DATALENS_UNBACKED_NUMBERS_RETRY",
                                "action": "regenerated_once",
                                "detail": "numbers not found in tool results or the provided context were answered "
                                          "without any query call; asked the model once to query",
                                "values": unbacked[:10],
                            })
                            LOG.warning("agent_unbacked_numbers_retry",
                                        extra={"request_id": current_request_id(), "session_id": session.session_id,
                                               "values": unbacked[:10]})
                            # 첫 답은 대화에 넣지 않는다 — 지어낸 수치가 다음 생성의 근거처럼 보이지 않게
                            notice = _UNBACKED_RETRY.get(session.locale, _UNBACKED_RETRY["ko"])
                            messages.append(ProviderMessage("user", notice.format(v=", ".join(unbacked[:5]))))
                            continue
                    # `final_without_tools`(빈 출력 두 번 → 도구를 빼고 답하게 한 경로)도 대상이다(2026-11-10 · graphio
                    # 16번). 처음엔 도구가 빠진 요청에 "query 를 불러라"가 무의미해 뺐는데, 바로 그 경로가 "조회 없이
                    # 포기"였다. 그때는 도구를 되돌려 한 번 더 부른다. 되묻기는 한 턴에 한 번이고, 다시 빈 출력이면
                    # 빈 출력 처리(`empty_retried` 이미 참)가 곧바로 도구 없는 답으로 보내므로 끝없이 돌지 않는다
                    if (profile.mode != "evidence" and query_calls == 0 and no_query_retry is None
                            and unbacked_retry is None and "query" in tool_map and (sent_tools or final_without_tools)
                            and _gave_up_without_query(answer) and again("no_query", answer)):
                        no_query_retry = {"step": tool_count + 1, "first_answer_head": answer[:300],
                                          **({"tools_restored": True} if final_without_tools else {})}
                        final_without_tools = False
                        warnings.append({
                            "code": "DATALENS_NO_QUERY_RETRY",
                            "action": "regenerated_once",
                            "detail": "answered 'could not confirm' without any query call; asked the model once to query",
                        })
                        LOG.warning("agent_no_query_retry",
                                    extra={"request_id": current_request_id(), "session_id": session.session_id,
                                           "tool_calls": tool_count})
                        messages.append(ProviderMessage("user", _NO_QUERY_RETRY.get(session.locale, _NO_QUERY_RETRY["ko"])))
                        continue
                    swapped: list[dict[str, Any]] = []
                    if grouped_results:
                        try:
                            swapped = query_check.swapped_rows(answer, grouped_results)
                        except Exception:  # noqa: BLE001 — 검사는 보조다. 실패해도 답을 버리지 않는다
                            LOG.warning("answer_table_check_failed", exc_info=True)
                    if swapped:
                        shown = json.dumps(swapped[:10], ensure_ascii=False, default=str)
                        if table_retry is None and again("table", answer, json.dumps(swapped[:3], ensure_ascii=False, default=str)):
                            table_retry = {"step": tool_count + 1, "rows": len(swapped), "first_answer_head": answer[:300]}
                            warnings.append({"code": "DATALENS_TABLE_MISMATCH_RETRY", "action": "regenerated_once",
                                             "detail": "values in the answer were given under the wrong name; asked once to rewrite"})
                            LOG.warning("agent_table_mismatch_retry", extra={
                                "request_id": current_request_id(), "session_id": session.session_id, "rows": len(swapped)})
                            messages.append(ProviderMessage(
                                "user", _TABLE_RETRY.get(session.locale, _TABLE_RETRY["ko"]).format(rows=shown)))
                            continue
                        warnings.append({"code": "DATALENS_TABLE_MISMATCH", "action": "none",
                                         "detail": f"values in the answer are still under the wrong name: {shown}"})
                    if profile.mode != "evidence":
                        added: list[int] = []
                        rates: list[dict[str, Any]] = []
                        try:
                            added = answer_values.added_up(answer, metric_results, repeats, received)
                            rates = answer_values.wrong_rates(answer, metric_results, labels, "\n".join(m.content for m in messages if m.role == "user"))
                        except Exception:  # noqa: BLE001 — 검사는 보조다. 실패해도 답을 버리지 않는다
                            LOG.warning("answer_value_check_failed", exc_info=True)
                        try:
                            rates = rates or answer_scope.wrong_changes(question, answer, compared or answer_scope.said_changes(answer, metric_results), percents)
                        except Exception:  # noqa: BLE001
                            LOG.warning("answer_change_check_failed", exc_info=True)
                        if added or rates:
                            kind_of = "added" if added else "rate"
                            shown = ", ".join(f"{n:,}" for n in added[:5]) if added else json.dumps(rates[:10], ensure_ascii=False, default=str)
                            if number_retry is None and again(kind_of, answer, shown):
                                number_retry = {"step": tool_count + 1, "values": [shown], "first_answer_head": answer[:300]}
                                warnings.append({"code": "DATALENS_ADDED_REPEATS_RETRY" if added else "DATALENS_WRONG_RATE_RETRY", "action": "regenerated_once",
                                                 "detail": f"the answer had {'a sum over repeated rows' if added else 'rates that differ from the query result'}; "
                                                           "asked once to rewrite", "values": [shown]})
                                told_kind = _ADDED_RETRY if added else _RATE_RETRY
                                messages.append(ProviderMessage("user", told_kind.get(session.locale, told_kind["ko"]).format(
                                    v=shown, rows=shown, column=", ".join(sorted(set().union(*repeats.values()))) if repeats else "")))
                                continue
                            if number_retry is not None:  # 고쳐 쓴 답에도 남아 있다 — 틀린 값임을 답 앞에 밝힌다
                                unsure.append(_UNSURE[kind_of].get(session.locale, _UNSURE[kind_of]["ko"]).format(v=shown))
                        miscounted = answer_scope.wrong_count(question, answer, place_counts) if number_retry is None and place_counts else None
                        if miscounted:
                            # 전체를 모르면 다시 세어야 한다 — 부를 도구가 남았을 때만 고쳐 쓰게 한다
                            known = miscounted["total"]
                            shown = f"{known:,}" if known is not None else "?"
                            if (known is not None or (sent_tools and tool_count < self._max_tool_calls)) and again("count", answer, f"{miscounted['said']:,}"):
                                number_retry = {"step": tool_count + 1, "values": [str(miscounted["said"])], "first_answer_head": answer[:300]}
                                warnings.append({"code": "DATALENS_PREVIEW_COUNT_RETRY", "action": "regenerated_once", "values": [miscounted["said"]],
                                                 "detail": "the number of preview rows was given as the number of groups; asked once to rewrite"})
                                told_count = _COUNT_RETRY if known is not None else _RECOUNT_RETRY
                                messages.append(ProviderMessage("user", told_count.get(session.locale, told_count["ko"]).format(
                                    v=f"{miscounted['said']:,}", total=shown, key=miscounted["key"])))
                                continue
                        wrong = ([] if number_retry is not None else
                                 ([f"{n:,}" for n in query_answer.made_up(answer, received)] if query_calls else [])
                                 + sorted(query_answer.years(answer) - seen_years))
                        if wrong and again("number", answer, ", ".join(wrong[:5])):
                            number_retry = {"step": tool_count + 1, "values": wrong[:5], "first_answer_head": answer[:300]}
                            warnings.append({"code": "DATALENS_WRONG_NUMBER_RETRY", "action": "regenerated_once",
                                             "detail": "numbers in the answer were not in any query result; asked once to rewrite", "values": wrong[:5]})
                            messages.append(ProviderMessage("user", _WRONG_NUMBER_RETRY.get(session.locale, _WRONG_NUMBER_RETRY["ko"]).format(
                                v=", ".join(wrong[:5]), today=today.isoformat())))
                            continue
                        unread = query_check.unread_spans(question, looked) if looked and span_retry is None and sent_tools and tool_count < self._max_tool_calls else []
                        if unread and again("span", answer, ", ".join(unread)):
                            span_retry = {"step": tool_count + 1, "spans": unread, "first_answer_head": answer[:300]}
                            warnings.append({"code": "DATALENS_UNREAD_PERIOD_RETRY", "action": "regenerated_once",
                                             "detail": "a time span named in the question was never queried; asked once to query it", "values": unread})
                            messages.append(ProviderMessage("user", _UNREAD_SPAN_RETRY.get(session.locale, _UNREAD_SPAN_RETRY["ko"]).format(v=", ".join(unread))))
                            continue
                        strange = [] if foreign_retry is not None else query_answer.foreign_words(
                            answer, [m.content for m in messages if m.role in ("user", "tool")])
                        if strange and again("foreign", answer, ", ".join(strange[:5])):
                            foreign_retry = {"step": tool_count + 1, "values": strange[:5], "first_answer_head": answer[:300]}
                            warnings.append({"code": "DATALENS_FOREIGN_WORD_RETRY", "action": "regenerated_once",
                                             "detail": "the answer had words in another script; asked once to rewrite", "values": strange[:5]})
                            messages.append(ProviderMessage("user", _FOREIGN_RETRY.get(session.locale, _FOREIGN_RETRY["ko"]).format(v=", ".join(strange[:5]))))
                            continue
                        absent = query_answer.missing_rank_values(answer, ranked)
                        lacking: dict[str, list[dict[str, Any]]] = {}
                        # 물은 표를 못 읽었다고 답한 것과, 수가 틀려 이미 고쳐 쓰게 한 것은 다시 묻지 않는다
                        if rank_retry is None and number_retry is None and metric_results and not unusable:
                            try:
                                lacking = query_answer.missing_metrics(question, answer, metric_results)
                            except Exception:  # noqa: BLE001 — 검사는 보조다. 실패해도 답을 버리지 않는다
                                LOG.warning("answer_metric_check_failed", exc_info=True)
                        if absent and ranked:  # 순위의 기준 값이 곧 물은 지표면 같은 말을 두 번 하지 않는다
                            top = ranked["rows"][0][ranked["alias"]]
                            lacking = {name: rows for name, rows in lacking.items() if rows[0][name] not in (top, f"{top:g}%")}
                        # 빠진 값은 한 번에 말한다 — 종류를 하나 더 두면 모델을 부르는 횟수의 상한이 는다
                        unsaid = basis_open and rank_retry is None and answer_scope.basis_missing(question, answer)
                        if (absent or lacking or unsaid) and rank_retry is None and again("metric" if lacking else "rank", answer, ", ".join(lacking)):
                            rank_retry = {"step": tool_count + 1, "rows": len(absent), "first_answer_head": answer[:300],
                                          **({"metrics": list(lacking)} if lacking else {})}
                            told = []
                            if unsaid:
                                warnings.append({"code": "DATALENS_BASIS_RETRY", "action": "regenerated_once",
                                                 "detail": "the question left the criterion open and the answer did not say which one was used; asked once to rewrite"})
                                told.append(_BASIS_RETRY.get(session.locale, _BASIS_RETRY["ko"]))
                            if absent:
                                warnings.append({"code": "DATALENS_RANK_VALUE_RETRY", "action": "regenerated_once",
                                                 "detail": "the value that decides the ranking was missing; asked once to rewrite"})
                                told.append(_RANK_VALUE_RETRY.get(session.locale, _RANK_VALUE_RETRY["ko"]).format(
                                    rows=json.dumps(absent[:10], ensure_ascii=False, default=str), name=ranked["alias"], meaning=rank_meaning))
                            for name, rows in lacking.items():
                                warnings.append({"code": "DATALENS_METRIC_RETRY", "action": "regenerated_once", "values": [name],
                                                 "detail": "a metric named in the question was in the query result but not in the answer; asked once to rewrite"})
                                told.append(_METRIC_RETRY.get(session.locale, _METRIC_RETRY["ko"]).format(
                                    name=name, rows=json.dumps(rows[:GROUPED_PREVIEW_ROWS], ensure_ascii=False, default=str)))
                            messages.append(ProviderMessage("user", "\n\n".join(told)))
                            continue
                        if absent:
                            answer += _RANK_VALUE_LINE.get(session.locale, _RANK_VALUE_LINE["ko"]).format(
                                rows=" / ".join(", ".join(f"{k} {v}" for k, v in row.items()) for row in absent[:10]))
                        answer = query_answer.true_period(answer, windows)
                        answer = query_answer.say_older(answer, read_older, session.locale)
                        answer = query_answer.say_unusable(answer, unusable, active_table if query_calls else None, session.locale)
                    answer = _with_unsure(answer, unsure)
                    updated = self._updated_session(
                        session,
                        message,
                        answer,
                        qf_session_id,
                        tuple(lineage.values()),
                        active_table,
                        active_period,
                        tuple(expanded),
                    )
                    if (structured_retry is not None and structured_retry.get("ok") is True
                            and not structured_retry.get("queries_ok")):
                        # 강제 조회는 실행됐지만(거름 확인 통과) 그 뒤 query 가 하나도 성공하지 못했다(2026-11-10 ·
                        # graphio 22번 「영향 받은 앱」 `dlr_uJOPK8…` — UNKNOWN_COLUMN 두 번). 경고가 `STRUCTURED_RETRY`
                        # 그대로면 graphio 가 "위 답은 그 조회를 거쳐 나온 것"이라고 적는다(불변규칙 18). 실행하지 않은
                        # `_DROPPED` 와 구분해 사실대로 둔다 — 답은 조회 결과가 아니다
                        for w in warnings:
                            if w.get("code") == "DATALENS_STRUCTURED_RETRY":
                                w.update({"code": "DATALENS_STRUCTURED_RETRY_FAILED", "action": "structured_query_failed",
                                          "detail": "asked once for the query arguments as constrained JSON and ran them, "
                                                    "but no query after that succeeded "
                                                    f"(failed {int(structured_retry.get('queries_failed') or 0)})"})
                        structured_retry["result"] = "failed"
                    return AgentResult(
                        answer=answer,
                        grounding=safe_measure(answer, facts),
                        datasets=tuple(datasets.values()),
                        warnings=tuple(warnings),
                        tool_calls=tool_count,
                        recovery_count=recovery_count,
                        updated_session=updated,
                        plan=tuple(plan),
                        context=worst_usage.public() if worst_usage else None,
                        profile=sent,
                        think=think_record,
                        trace={
                            "messages": list(messages),
                            "tools": sent_tools,
                            "base_len": base_len,
                            "usage": turn.usage,
                            "stop_reason": turn.stop_reason,
                            **({"empty_outputs": empty_outputs} if empty_outputs else {}),
                            **({"unbacked_retry": unbacked_retry} if unbacked_retry else {}),
                            **({"no_query_retry": no_query_retry} if no_query_retry else {}),
                            **({"structured_retry": structured_retry} if structured_retry else {}),
                            **({"query_check": checked} if checked else {}),
                            **({"table_retry": table_retry} if table_retry else {}),
                            **({"rank_retry": rank_retry} if rank_retry else {}),
                            **({"number_retry": number_retry} if number_retry else {}),
                            **({"foreign_retry": foreign_retry} if foreign_retry else {}),
                            **({"span_retry": span_retry} if span_retry else {}),
                        },
                    )

                messages.append(ProviderMessage("assistant", turn.content or "", turn.tool_calls))
                should_retry = False
                for call in turn.tool_calls:
                    if profile.tools == "lazy" and call.name == TOOL_SPEC_NAME:
                        # QueryForge 호출이 아니므로 도구 예산을 쓰지 않는다. 대신 도구 수만큼만 허용해 루프를 막는다.
                        spec_calls += 1
                        if spec_calls > len(tool_map) + 2:
                            raise AgentLimitError("Tool spec request budget exhausted")
                        messages.append(self._tool_spec_message(call.arguments, tool_map, expanded))
                        should_retry = True
                        continue
                    if tool_count >= self._max_tool_calls:
                        raise AgentLimitError("Tool call budget exhausted")
                    tool_count += 1
                    step.clear()
                    step.update({"index": tool_count, "tool": call.name})
                    arguments = call.arguments
                    fixes: list[str] = []
                    if call.name == "query":
                        # 뜻이 같은 모양 고침만 한다(query_args 머리말). 고친 인자가 검증·호출·계보에 쓰인다.
                        arguments, fixes = query_args.normalize(
                            arguments, partition_keys, table_columns, asked_rank[0] if asked_rank else "desc")
                        split_by = None
                        try:
                            fixes += answer_scope.fix_selected_totals(arguments)
                            fixes += query_args.fix_selected(question, arguments, partition_keys, bool(asked_rank or long_rank))
                            fixes += query_check.fix_values(arguments, labels)
                            named_columns = table_columns.get(str((arguments.get("source") or {}).get("table"))) if isinstance(arguments, dict) and isinstance(arguments.get("source"), dict) else None
                            fixes += filter(None, (query_answer.fix_year(question, arguments, today),
                                                   query_answer.fix_order_name(arguments, separates, named_columns, query_schema),
                                                   answer_values.fix_net(question, arguments, net_of if '"minus"' in query_schema else {}),
                                                   query_answer.fix_rank(question, arguments, separates, query_schema),
                                                   query_answer.fix_minimum(question, arguments, separates, query_schema),
                                                   answer_scope.fix_count_limit(question, arguments),
                                                   answer_scope.fix_average(arguments, named_columns),
                                                   answer_scope.fix_average_order(question, arguments),
                                                   answer_scope.fix_count_direction(question, arguments),
                                                   answer_scope.fix_time_unit(question, arguments, named_columns),
                                                   query_check.narrow_buckets(question, arguments)))
                            # 질문이 말한 종류가 하나이고 조회가 그 열에 아무 조건도 두지 않았으면 되묻지 않고 넣는다 —
                            # 답이 하나로 정해지는데 되묻기 한 번이 30~60초였다(ADR-046)
                            fixes += filter(None, (query_check.narrow_kinds(question, arguments, labels),))
                            if query_check.label_problem(question, arguments, labels):
                                fixes += filter(None, (query_check.fix_label(question, arguments, labels),))
                            trimmed = query_check.trim_end(question, arguments)
                            split_by = query_check.split_kinds(question, arguments, labels, separates)
                            fixes += [trimmed] if trimmed else []
                            fixes += filter(None, (None if split_by else query_check.split_groups(question, arguments, labels, separates),))
                            if split_by:
                                fixes.append(f"group_by: 질문이 {split_by} 를 정하지 않아 값마다 나눔")
                        except Exception:  # noqa: BLE001 — 보조다. 실패해도 조회를 막지 않는다
                            LOG.warning("query_adjust_failed", exc_info=True)
                        if fixes:
                            step["normalized"] = list(fixes)
                            LOG.info(
                                "tool_arguments_normalized",
                                extra={"request_id": current_request_id(), "session_id": session.session_id, "step": tool_count, "tool": call.name, "fixes": fixes},
                            )
                    # 무엇을 하려는 단계인지 먼저 알린다. 인자 검증에서 걸러지는 호출도
                    # 사용자 화면에서는 하나의 시도로 보여야 한다.
                    intent = self._call_summary(call.name, arguments)
                    if intent:
                        step["intent"] = deepcopy(intent)
                    if event_sink is not None:
                        await event_sink(
                            "tool_call",
                            {"index": tool_count, "tool": call.name, "status": "started", "intent": intent},
                        )
                    definition = tool_map.get(call.name)
                    if definition is None:
                        raise AgentPolicyError("LLM requested a tool outside the allowlist")
                    validation_error = self._validate(definition, arguments)
                    if validation_error is not None:
                        self._log_tool_call(session, tool_count, call.name, arguments, False, 0, recovery_count < self._recovery_budget, code="INVALID_TOOL_ARGUMENTS", details={"reason": "schema_validation_failed", "paths": self._invalid_paths(definition, arguments)})
                        step["upstream_code"] = "INVALID_TOOL_ARGUMENTS"
                        step["detail"] = validation_error
                        if event_sink is not None:
                            await event_sink(
                                "tool_call",
                                {
                                    "index": tool_count, "tool": call.name, "status": "rejected",
                                    "elapsed_ms": 0, "intent": intent,
                                    "error": {"code": "INVALID_TOOL_ARGUMENTS", "detail": validation_error},
                                    "recovery": self._recovery_state(recovery_count, True),
                                },
                            )
                        recovery_count = self._claim_recovery(recovery_count)
                        repeated = self._repeated(call.name, arguments, rejected, table_columns, partition_keys)
                        recovery = self._recovery_message(call.name, "INVALID_TOOL_ARGUMENTS", validation_error + repeated)
                        if profile.tools == "lazy" and call.name not in expanded:
                            # 요약본만 보고 인자를 틀렸다 — 전체 정의를 오류와 함께 주고 이후 펼쳐 둔다.
                            expanded.append(call.name)
                            recovery = self._with_definition(recovery, definition)
                        messages.append(recovery)
                        should_retry = True
                        break
                    mismatches: dict[str, str] = {}
                    if call.name == "query" and profile.mode != "evidence":
                        try:
                            mismatches = query_check.problems(question, arguments, labels, ratio_supported)
                            across = answer_scope.rank_across_kinds(question, arguments, separates, labels) if isinstance(arguments, dict) else None
                            if across:
                                mismatches["across_kinds"] = across
                        except Exception:  # noqa: BLE001 — 검사는 보조다. 실패해도 조회를 막지 않는다
                            LOG.warning("query_check_failed", exc_info=True)
                    fresh = {kind: text for kind, text in mismatches.items() if kind not in checked}
                    if fresh and tool_count < self._max_tool_calls:
                        # 실행하면 오류 없이 틀린 값이 온다 — 실행하지 않고 고칠 말을 준다. 복구 예산은 쓰지 않는다:
                        # 종류마다 한 번뿐이라 끝없이 돌지 않는다
                        detail = " / ".join(fresh.values())
                        for kind, text in fresh.items():
                            checked[kind] = {"step": tool_count, "detail": text}
                        self._log_tool_call(session, tool_count, call.name, arguments, False, 0, True,
                                            code="QUERY_QUESTION_MISMATCH", details={"reason": ",".join(fresh)})
                        warnings.append({"code": "DATALENS_QUERY_MISMATCH_RETRY", "action": "asked_to_fix_query",
                                         "detail": detail, "kinds": list(fresh)})
                        if event_sink is not None:
                            await event_sink(
                                "tool_call",
                                {
                                    "index": tool_count, "tool": call.name, "status": "rejected",
                                    "elapsed_ms": 0, "intent": intent,
                                    "error": {"code": "QUERY_QUESTION_MISMATCH", "detail": detail},
                                    "recovery": self._recovery_state(recovery_count, True),
                                },
                            )
                        messages.append(self._recovery_message(call.name, "QUERY_QUESTION_MISMATCH", detail))
                        should_retry = True
                        break
                    # 고칠 말을 줬는데도 그대로다 — 틀린 조회를 주의만 붙여 실행하면 모델이 같은 것을 다섯 번 되풀이했다.
                    # 뜻이 하나로 정해지는 것(질문의 시각 · 질문이 말한 값 하나)은 맞춰서 실행한다
                    for kind, repair in (("period", lambda: query_check.fix_period(question, arguments)),
                                         ("label", lambda: query_check.fix_label(question, arguments, labels))):
                        repaired = repair() if kind in mismatches else None
                        if repaired:
                            fixes.append(repaired)
                            mismatches.pop(kind)
                    tool_arguments = self._bounded_arguments(call.name, arguments)
                    tool_started = time.monotonic()
                    try:
                        result = await self._queryforge.call_tool(
                            call.name,
                            tool_arguments,
                            application_session_id=qf_session_id,
                            timeout_seconds=self._remaining(deadline),
                        )
                        moved = query_answer.on_older_table(tool_arguments, result) if call.name == "query" else None
                        if moved:
                            # 보유 구간보다 앞이다 — QueryForge 가 알려 준 과거 표에서 같은 조건으로 바로 다시 묻는다(ADR-046)
                            first_table, tool_arguments = tool_arguments["source"]["table"], moved
                            older.add(moved["source"]["table"])
                            query_answer.share_kinds(first_table, {moved["source"]["table"]}, labels, separates, partition_keys, repeats, net_of)
                            fixes.append(f"source: {first_table} 에는 없는 기간이라 과거 표 {moved['source']['table']} 에서 조회함")
                            result = await self._queryforge.call_tool(
                                call.name, tool_arguments, application_session_id=result.application_session_id or qf_session_id,
                                timeout_seconds=self._remaining(deadline))
                            if not result.ok and result.error is not None and result.error.safe_metadata.get("reason") == "outside_loaded_partition_range":
                                result = replace(result, error=replace(result.error, hint=(
                                    f"{first_table} 에도, 과거 표 {moved['source']['table']} 에도 이 기간의 자료가 없다. 두 표를 다 찾아봤고 없다고 답한다. "
                                    + (result.error.hint or ""))))
                    except TimeoutError as exc:
                        raise AgentTimeoutError("QueryForge call deadline exceeded") from exc
                    except QueryForgeUnavailable as exc:
                        raise AgentUpstreamUnavailable("QueryForge call failed") from exc
                    previous_qf_session_id = qf_session_id
                    qf_session_id = result.application_session_id or qf_session_id
                    if event_sink is not None and qf_session_id != previous_qf_session_id:
                        # 턴이 끝나기 전에도 dataset을 조회할 수 있도록 즉시 알린다.
                        await event_sink(QUERYFORGE_SESSION_EVENT, {"application_session_id": qf_session_id})
                    elapsed_ms = int((time.monotonic() - tool_started) * 1000)
                    if call.name == "query" and structured_retry is not None and structured_retry.get("ok") is True:
                        # 강제 조회 이후의 query 결과를 센다 — 하나도 성공하지 못하면 경고를 `_FAILED` 로 바꾼다(아래 반환 전)
                        key = "queries_ok" if result.ok else "queries_failed"
                        structured_retry[key] = int(structured_retry.get(key) or 0) + 1
                    if not result.ok:
                        failure = self._failure_of(result)
                        older |= query_answer.older_table(failure.safe_metadata)
                        query_answer.share_kinds((tool_arguments.get("source") or {}).get("table") if isinstance(tool_arguments.get("source"), dict) else None,
                                                 query_answer.older_table(failure.safe_metadata), labels, separates, partition_keys, repeats, net_of)
                        if call.name == "query" and isinstance(failure.safe_metadata.get("values"), dict):
                            # schema 를 거치지 않은 조회라도 거절문이 알려 준 값 이름으로 다음 조회를 확인한다
                            query_check.learn_labels(labels, (tool_arguments.get("source") or {}).get("table"), [
                                {"name": failure.safe_metadata.get("column"), "labels": failure.safe_metadata["values"]}])
                        if call.name == "query" and failure.safe_metadata.get("repeats") is True:
                            answer_values.learn(repeats, net_of, (tool_arguments.get("source") or {}).get("table"),
                                                [{"name": failure.safe_metadata.get("column"), "repeats": True}])
                        step["upstream_code"] = failure.code
                        step["detail"] = failure.hint or failure.message
                        will_recover = self._recoverable(failure) and recovery_count < self._recovery_budget
                        self._log_tool_call(session, tool_count, call.name, tool_arguments, False, elapsed_ms, will_recover, failure=failure)
                        if event_sink is not None:
                            await event_sink(
                                "tool_call",
                                {
                                    "index": tool_count, "tool": call.name, "status": "rejected",
                                    "elapsed_ms": elapsed_ms, "intent": intent,
                                    "error": {
                                        "code": failure.code,
                                        "detail": failure.hint or failure.message,
                                        "details": deepcopy(failure.safe_metadata),
                                    },
                                    "recovery": self._recovery_state(recovery_count, will_recover),
                                },
                            )
                        if self._recoverable(failure):
                            if recovery_count >= self._recovery_budget:
                                raise AgentQueryRejected(failure, tool_calls=tool_count, recovery_count=recovery_count)
                            recovery_count += 1
                            details = failure.safe_metadata
                            if failure.code == "UNKNOWN_COLUMN" and details.get("table") and isinstance(details.get("columns"), list) and "columns_total" not in details:
                                # 거절이 알려 준 열 목록을 배운다 — 본보기가 없는 열을 다시 싣지 않는다
                                table_columns.setdefault(str(details["table"]), {str(c): "" for c in details["columns"]})
                            repeated = "" if failure.code == "RESOURCE_LIMIT_EXCEEDED" else self._repeated(
                                call.name, arguments, rejected, table_columns, partition_keys)
                            repeated += answer_scope.absent_column(details, no_column) if failure.code == "UNKNOWN_COLUMN" else ""
                            recovery = self._queryforge_recovery_message(call.name, failure, repeated)
                            if profile.tools == "lazy" and call.name not in expanded:
                                expanded.append(call.name)
                                recovery = self._with_definition(recovery, definition)
                            messages.append(recovery)
                            should_retry = True
                            break
                        raise AgentQueryRejected(failure, tool_calls=tool_count, recovery_count=recovery_count)
                    self._log_tool_call(session, tool_count, call.name, tool_arguments, True, elapsed_ms, False)
                    step.clear()
                    plan.append({"tool": call.name, "intent": deepcopy(intent)})
                    bounded = self._bounded_tool_result(result, self._preview_limit(call.name, tool_arguments))
                    if call.name == "query":
                        # 근거 수집 **앞**에 붙인다 — 계산해 준 비율은 답에 써도 되는 근거다
                        ratios = _ratios(tool_arguments, bounded)
                        if ratios:
                            bounded["ratios"] = ratios
                        means = answer_scope.averages(tool_arguments, bounded, micro.get(str((tool_arguments.get("source") or {}).get("table")), set()),
                                                      asked_rank[0] if asked_rank else long_rank)
                        if means:
                            bounded["averages"] = means
                            bounded.pop("ratios", None)  # 합 ÷ 건수는 비율이 아니다
                        failed = query_answer.failures(tool_arguments, bounded)
                        if failed:
                            bounded["failures"] = failed
                        try:
                            moved = {} if _partial_day_hint(tool_arguments) else answer_scope.changes(tool_arguments, bounded, metric_results)
                        except Exception:  # noqa: BLE001 — 보조다. 실패해도 받은 결과를 버리지 않는다
                            LOG.warning("change_calculation_failed", exc_info=True)
                            moved = {}
                        if moved:
                            bounded["changes"] = moved
                            compared.append(moved)
                        percents |= answer_scope.percents({k: v for k, v in bounded.items() if k in ("preview", "ratios")})
                        if split_by:
                            bounded["kinds"] = query_check.kind_totals(
                                tool_arguments, bounded, split_by, labels, bool(answer_values.repeated_groups(tool_arguments, repeats)))
                    collect_facts(
                        {key: value for key, value in bounded.items() if key not in _NON_FACT_KEYS},
                        facts,
                    )
                    received |= query_answer.whole_numbers(bounded)
                    seen_years |= query_answer.years(bounded)
                    if fixes:
                        # 근거 수집 뒤에 붙인다 — 고친 자리의 색인 숫자가 근거로 잡히면 안 된다.
                        # 모델에 알려 다음 호출부터 바른 모양을 쓰게 한다.
                        bounded["arguments_normalized"] = list(fixes)
                    partial = " ".join(filter(None, (_partial_group_hint(tool_arguments, bounded),
                                                     _partial_day_hint(tool_arguments)))) if call.name == "query" else None
                    if partial:
                        # 근거 수집 뒤 — 행 수 숫자가 근거로 잡히면 안 된다
                        bounded["partial"] = partial
                    if call.name == "query":
                        # 근거 수집 뒤에 붙인다 — 조건 값(where)의 숫자가 근거로 잡히면 안 된다
                        # 설명은 보조 정보다 — 만들다 실패해도 받은 조회 결과를 버리지 않는다(`_scope_note` 와 같은 결)
                        try:
                            meaning = _aggregation_meaning(tool_arguments)
                        except Exception:  # noqa: BLE001
                            LOG.warning("aggregation_meaning_failed", exc_info=True)
                            meaning = []
                        if meaning:
                            bounded["aggregation_meaning"] = meaning
                        if means and (asked_rank or long_rank):
                            bounded["averages_note"] = answer_scope.AVERAGES_NOTE
                        if moved:
                            bounded["changes_note"] = answer_scope.CHANGES_NOTE
                        places = answer_scope.group_count(tool_arguments, bounded)
                        if places:
                            place_counts.append(places)
                            told_count = answer_scope.count_note(question, places)
                            if told_count:
                                bounded["count_note"] = told_count
                        doubled = answer_values.repeated_groups(tool_arguments, repeats)
                        if doubled:
                            bounded["repeat_note"] = answer_values.repeat_note(doubled, answer_values.overall(tool_arguments, bounded, doubled[0]))
                        elif split_by:
                            bounded["kinds_note"] = (
                                f"질문이 {split_by} 를 정하지 않아 값마다 나눠 조회했다. 종류마다 이름과 값을 답하고, 건수의 합계는 "
                                "total_of_all_rows 를 쓴다. 비율은 ratios 의 값을 그대로 옮기고, 종류마다 뜻이 달라 합쳐서 내지 않는다. 시도가 0 인 종류는 "
                                "한 줄로 묶는다. 열 설명에 평소에도 값이 낮다고 적힌 종류는 그 까닭을 한마디 붙인다")
                        # 사건을 보며 한 조회가 사건 범위로 걸러졌나 — 아니면 결과 옆에 적는다(근거 수집 뒤)
                        note = _scope_note(message, tool_arguments, self._timezone)
                        if note:
                            bounded["scope_note"] = note
                        if mismatches:
                            # 한 번 되물었는데도 그대로다 — 결과를 주되 질문의 답이 아닐 수 있음을 함께 준다
                            bounded["check_note"] = "이 결과는 질문과 어긋난다: " + " / ".join(mismatches.values())
                            warnings.append({"code": "DATALENS_QUERY_MISMATCH", "action": "answered_with_note",
                                             "detail": bounded["check_note"], "kinds": list(mismatches)})
                        ran = query_answer.window(tool_arguments)
                        looked += [ran] if ran else []
                        empty = query_answer.empty_note(tool_arguments, bounded, labels)
                        if empty:
                            bounded["empty_note"] = empty
                        else:
                            read = query_answer.window(tool_arguments)
                            windows += [read] if read else []
                            if tool_arguments.get("aggregations"):
                                metric_results.append((tool_arguments, {"preview": bounded.get("preview")}))
                            if answer_scope.vague(question) and answer_scope.chosen(tool_arguments):
                                basis_open = True
                                bounded["basis_note"] = answer_scope.BASIS_NOTE
                            read_older |= {str((tool_arguments.get("source") or {}).get("table"))} & older
                            ordered = query_answer.ranked_rows(question, tool_arguments, bounded)
                            by_average = None if ordered or not means else answer_scope.rank_by_average(
                                tool_arguments, bounded, micro.get(str((tool_arguments.get("source") or {}).get("table")), set()),
                                asked_rank[0] if asked_rank else long_rank)
                            if by_average:
                                ordered = by_average
                                bounded["preview"] = by_average["rows"]
                            if ordered:
                                ranked = ordered
                                rank_meaning = next((line.split(" = ", 1)[-1] for line in meaning if line.startswith(f"{ordered['alias']} = ")), "")
                                if isinstance(bounded.get("warnings"), list) and bounded.get("row_count") == tool_arguments.get("limit"):
                                    # 「상위 N」은 N 줄에서 자르라고 한 것이다 — 더 있다는 경고를 보고 같은 조회를 되풀이했다
                                    bounded["warnings"] = [w for w in bounded["warnings"] if w.get("code") != "RESULT_TRUNCATED"]
                                bounded["ranked_by"] = f"{ordered['alias']} 이 순위의 기준이다 — 답에 말하는 대상마다 이 값을 함께 적는다"
                        grouped = query_check.result_rows(tool_arguments, bounded)
                        if grouped:
                            grouped_results.append(grouped)
                    if event_sink is not None:
                        await event_sink(
                            "tool_call",
                            {
                                "index": tool_count, "tool": call.name, "status": "completed",
                                "elapsed_ms": elapsed_ms, "intent": intent,
                                "result": self._result_summary(bounded),
                            },
                        )
                    messages.append(
                        ProviderMessage(
                            "tool",
                            json.dumps(bounded, ensure_ascii=False, separators=(",", ":")),
                            tool_name=call.name,
                        )
                    )
                    warnings.extend(result.payload.get("warnings") or [])
                    reference = self._dataset_reference(result)
                    if reference is not None:
                        datasets[reference.dataset_id] = reference
                        lineage[reference.dataset_id] = self._lineage_entry(call.name, tool_arguments, result, reference)
                        if event_sink is not None:
                            await event_sink("dataset", reference.public())
                    if call.name == "schema" and isinstance(bounded.get("partition"), dict) and bounded.get("table"):
                        pkeys = bounded["partition"].get("keys")
                        if isinstance(pkeys, list):
                            partition_keys[str(bounded["table"])] = [str(k) for k in pkeys]
                    if call.name == "schema":
                        older |= query_answer.older_table(bounded)
                        query_check.learn_labels(labels, bounded.get("table"), bounded.get("columns"))
                        query_check.learn_separates(separates, bounded.get("table"), bounded.get("columns"))
                        answer_scope.learn_units(micro, bounded.get("table"), bounded.get("columns"))
                        answer_values.learn(repeats, net_of, bounded.get("table"), bounded.get("columns"))
                        query_answer.share_kinds(bounded.get("table"), query_answer.older_table(bounded), labels, separates, partition_keys, repeats, net_of)
                    if call.name == "schema" and bounded.get("table") and isinstance(bounded.get("columns"), list):
                        names = {str(c["name"]): str(c.get("type") or "") for c in bounded["columns"] if isinstance(c, dict) and c.get("name")}
                        if names:
                            table_columns[str(bounded["table"])] = names
                    if call.name == "query":
                        query_calls += 1
                        active_table = tool_arguments.get("source", {}).get("table", active_table)
                        scope = tool_arguments.get("partition_scope")
                        if isinstance(scope, dict) and scope.get("kind") == "time_range":
                            active_period = {key: str(scope[key]) for key in ("from", "to") if key in scope}
                if should_retry:
                    continue
        except AgentError as exc:
            # 실패 지점과 그때까지 확보한 결과를 예외에 실어 API 계층으로 넘긴다.
            exc.tool_calls = exc.tool_calls or tool_count
            exc.recovery_count = exc.recovery_count or recovery_count
            exc.datasets = tuple(datasets.values())
            exc.warnings = tuple(warnings)
            exc.failed_step = dict(step) or None
            # 「확인하지 못했다」로 끝난 첫 답은 시간이 다한 때만 쓴다 — 다른 실패는 실패로 알린다
            kept = draft if draft and (draft["kind"] != "no_query" or isinstance(exc, AgentTimeoutError)) else None
            shown = _with_unsure(kept["answer"], kept["notes"]) if kept else None
            if shown is None and not (self._explain_failure and profile.mode != "evidence" and tool_count
                    and isinstance(exc, (AgentQueryRejected, AgentLimitError, AgentTimeoutError))):
                raise
            # 오류 원문(코드·열 이름)이 그대로 화면에 나갔다 — 무엇을 못 했는지 말로 답한다. 까닭은 경고·로그에 남긴다
            # 고쳐 쓰다 멈췄으면 첫 답이 있다 — 확인하지 못한 부분을 밝히고 그것을 낸다(ADR-049)
            answer = shown or _failed_answer(exc, step, session.locale)
            warnings.append({"code": "DATALENS_FIRST_ANSWER_KEPT" if shown else "DATALENS_QUERY_GAVE_UP",
                             "action": "answered_with_note" if shown else "explained_failure",
                             "detail": f"{type(exc).__name__}: {step.get('upstream_code') or exc}", "failed_step": deepcopy(step)})
            LOG.warning("agent_query_gave_up", extra={
                "request_id": current_request_id(), "session_id": session.session_id, "step": tool_count,
                "error_code": step.get("upstream_code"), "tool_calls": tool_count})
            return AgentResult(
                answer=answer, datasets=tuple(datasets.values()), warnings=tuple(warnings), tool_calls=tool_count,
                recovery_count=exc.recovery_count,
                updated_session=self._updated_session(session, message, answer, qf_session_id, tuple(lineage.values()),
                                                      active_table, active_period, tuple(expanded)),
                context=worst_usage.public() if worst_usage else None, profile=sent,
                trace={"messages": list(messages), "tools": sent_tools, "base_len": base_len, "usage": worst_usage,
                       "stop_reason": "first_answer" if shown else "failed", **({"query_check": checked} if checked else {})},
            )

    async def _any_table(self, names: tuple[str, ...], qf_session_id: str | None, deadline: float) -> bool:
        """질문이 말한 이름 가운데 조회할 수 있는 표가 있나. 확인하지 못했으면 있다고 본다 — 틀린 「쓸 수 없다」가 더 나쁘다."""
        for name in names:
            try:
                result = await self._queryforge.call_tool(
                    "schema", {"action": "describe_table", "table": name}, application_session_id=qf_session_id,
                    timeout_seconds=min(5.0, self._remaining(deadline)))
            except (TimeoutError, QueryForgeUnavailable):
                return True
            if result.ok or result.error is None or result.error.code not in ("UNKNOWN_TABLE", "TABLE_NOT_ALLOWED"):
                return True
        return False

    @staticmethod
    def _log_tool_call(
        session: Session,
        step: int,
        tool: str,
        arguments: Any,
        ok: bool,
        elapsed_ms: int,
        recovery_attempt: bool,
        *,
        failure: QueryForgeFailure | None = None,
        code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        fields: dict[str, Any] = {
            "request_id": current_request_id(),
            "session_id": session.session_id,
            "step": step,
            "tool": tool,
            "argument_keys": sorted(arguments) if isinstance(arguments, dict) else [],
            "ok": ok,
            "error_code": failure.code if failure else code,
            "error_details": safe_log_value(failure.safe_metadata if failure else details),
            "hint": failure.hint if failure else None,
            "elapsed_ms": elapsed_ms,
            "recovery_attempt": recovery_attempt,
        }
        if LOG.isEnabledFor(logging.DEBUG):
            fields["arguments"] = safe_log_value(arguments)
        elif tool == "query" and isinstance(arguments, dict):
            # 조회 조건 요약 — 값까지 남긴다(2026-11-10 · graphio 25·16번). 셀 하나를 물은 조회가 "조회할 수
            # 없었다"로 끝났는데 키 이름만 남아 어떤 조건이 갔는지 알 수 없었다. 비밀 키는 가리고 500자에서 자른다
            fields["query_args"] = _query_args_summary(arguments)
        LOG.log(logging.INFO if ok else logging.WARNING, "tool_call", extra=fields)

    @staticmethod
    def _remaining(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AgentTimeoutError("Agent turn deadline exhausted")
        return remaining

    async def _structured_turn(
        self,
        messages: list[ProviderMessage],
        query_tool: QueryForgeToolDefinition,
        deadline: float,
        policy: OutputPolicy,
        locale: str,
        record: dict[str, Any] | None,
        question: str = "",
    ) -> AssistantTurn:
        """강제 조회 한 번 — 받은 인자를 query 도구 호출 하나로 바꿔 정상 도구 경로(정규화·검증·실행)로 보낸다.

        프로바이더가 실패하거나 JSON 객체가 아니면 `LLMEmptyResponse` 로 바꿔 낸다 — 호출부의 빈 출력 처리가
        예전 경로(안내 재시도 → 도구 없는 답)를 그대로 탄다. 시간 초과는 그대로 올린다
        """
        notice = _STRUCTURED_RETRY.get(locale, _STRUCTURED_RETRY["ko"])
        try:
            arguments, usage = await self._provider.complete_structured(  # type: ignore[attr-defined]
                [*messages, ProviderMessage("user", notice)],
                _structured_query_schema(query_tool.input_schema), deadline, policy)
        except (LLMInvalidResponse, LLMUnavailable) as exc:
            if record is not None:
                record.update({"ok": False, "error": str(exc)[:200]})
            raise LLMEmptyResponse("structured query retry failed", {"structured_failed": str(exc)[:200]}) from exc
        # 질문이 가리키는 대상의 거름이 빠진 인자는 실행하지 않는다 — 전체 합계를 그 대상 값처럼 답한다(4번 F-246)
        missing = _missing_targets(question, arguments)
        if missing:
            if record is not None:
                record.update({"ok": False, "error": "filters missing question target", "missing": missing,
                               "eval_count_structured": usage.completion_tokens})
            LOG.warning("agent_structured_retry_dropped",
                        extra={"request_id": current_request_id(), "missing": missing})
            raise LLMEmptyResponse("structured query lacked the target filter", {"structured_missing": missing})
        if record is not None:
            record.update({"ok": True, "eval_count_structured": usage.completion_tokens})
        return AssistantTurn(
            content="",
            tool_calls=(ToolCall(call_id=f"call_{uuid.uuid4().hex}", name="query", arguments=arguments),),
            stop_reason="structured",
            usage=usage,
        )

    @staticmethod
    def _validate(tool: QueryForgeToolDefinition, arguments: Any) -> str | None:
        if not isinstance(arguments, dict):
            return "arguments must be a JSON object"
        errors = sorted(Draft202012Validator(tool.input_schema).iter_errors(arguments), key=lambda error: list(error.path))
        if not errors:
            return None
        # oneOf/anyOf 스키마에서 최상위 오류는 "is not valid under any of the given schemas"
        # 수준이라 모델이 무엇을 고쳐야 하는지 알 수 없다. 판별자가 맞는 가지까지 내려가
        # 구체적인 오류를 앞세우고, 해당 위치의 기대 스키마를 함께 돌려준다.
        primary = BoundedAgent._most_specific(max(errors, key=relevance))
        ordered = [primary, *(item for item in errors if item is not primary)]
        reported = [f"{BoundedAgent._error_path(item)}: {item.message}" for item in ordered[:3]]
        detail = " | ".join(reported)
        if tool.name == "query":
            # anyOf 가지가 긴 자리(filters 등)는 아래 기대 스키마가 400자를 넘어 빠진다.
            # 그 자리의 바른 모양을 문장으로 붙인다(query_args 머리말 · 2026-11-08).
            hint = query_args.shape_hint([BoundedAgent._error_path(item) for item in ordered[:3]])
            if hint:
                detail = f"{detail} | fix: {hint}"
        expected = json.dumps(primary.schema, ensure_ascii=False, separators=(",", ":"))
        if len(expected) <= 400:
            detail = f"{detail} | expected at {BoundedAgent._error_path(primary)}: {expected}"
        return detail[:2048]

    @staticmethod
    def _count_thinking(record: dict[str, Any], started: float, seen: TokenUsage | dict[str, Any] | None) -> None:
        for key in ("thinking_ms", "thinking_chars", "load_ms"):
            value = seen.get(key) if isinstance(seen, dict) else getattr(seen, key, 0)
            record[key] += value if isinstance(value, int) else 0
        record["model_ms"] += int((time.monotonic() - started) * 1000)

    def _stop_thinking(self, plain: OutputPolicy, record: dict[str, Any] | None, reason: str, started: float,
                       seen: TokenUsage | dict[str, Any] | None, warnings: list[Any]) -> OutputPolicy:
        """깊게 생각하기를 끈다. 이 뒤로 이번 턴에서는 다시 켜지 않으므로 되풀이는 한 번뿐이다."""
        if record is not None:
            self._count_thinking(record, started, seen)
            record.update({"retried": True, "retry_reason": reason})
        warnings.append({"code": "DATALENS_THINK_OFF_RETRY", "action": "answered_without_thinking",
                         "detail": f"the answer was {'cut off' if reason == 'length' else 'empty'} while thinking; answered once more without it"})
        LOG.warning("agent_think_off_retry", extra={"request_id": current_request_id(), "reason": reason})
        return plain

    @staticmethod
    def _worst_usage(current: TokenUsage | None, candidate: TokenUsage | None) -> TokenUsage | None:
        if candidate is None:
            return current
        if current is None or (candidate.prompt_tokens or 0) > (current.prompt_tokens or 0):
            return candidate
        return current

    def _recovery_state(self, recovery_count: int, will_retry: bool) -> dict[str, Any]:
        return {"attempt": recovery_count + 1, "budget": self._recovery_budget, "will_retry": will_retry}

    @classmethod
    def _call_summary(cls, tool_name: str, arguments: Any) -> dict[str, Any]:
        """무엇을 하려는 호출인지 사용자에게 보여줄 최소 요약. 행 데이터는 담지 않는다."""
        if not isinstance(arguments, dict):
            return {}
        if tool_name == "query":
            return cls._query_summary(arguments)
        keys = cls._SUMMARY_KEYS.get(tool_name, ())
        return {key: arguments[key] for key in keys if isinstance(arguments.get(key), (str, int, bool))}

    @staticmethod
    def _query_summary(arguments: dict[str, Any]) -> dict[str, Any]:
        summary: dict[str, Any] = {}
        source = arguments.get("source")
        if isinstance(source, dict) and isinstance(source.get("table"), str):
            summary["table"] = source["table"]
        select = arguments.get("select")
        if isinstance(select, list):
            columns = [item["column"] for item in select if isinstance(item, dict) and isinstance(item.get("column"), str)]
            if columns:
                summary["select"] = columns[:10]
        aggregations = arguments.get("aggregations")
        if isinstance(aggregations, list):
            rendered = [
                f"{item.get('function')}({item.get('column')})" if item.get("column") else str(item.get("function"))
                for item in aggregations
                if isinstance(item, dict)
            ]
            if rendered:
                summary["aggregations"] = rendered[:10]
        group_by = arguments.get("group_by")
        if isinstance(group_by, list):
            grouped = [item for item in group_by if isinstance(item, str)]
            if grouped:
                summary["group_by"] = grouped[:10]
        scope = arguments.get("partition_scope")
        if isinstance(scope, dict):
            rendered_scope = {
                key: scope[key]
                for key in ("kind", "column", "from", "to")
                if isinstance(scope.get(key), (str, int))
            }
            if rendered_scope:
                summary["partition_scope"] = rendered_scope
        return summary

    @staticmethod
    def _result_summary(bounded: dict[str, Any]) -> dict[str, Any]:
        summary: dict[str, Any] = {}
        for key in ("action", "table", "dataset_id", "row_count"):
            if isinstance(bounded.get(key), (str, int)):
                summary[key] = bounded[key]
        for key in ("tables", "columns", "relationships"):
            value = bounded.get(key)
            if isinstance(value, list):
                summary[f"{key}_count"] = len(value)
        if bounded.get("partitioned") is not None:
            summary["partitioned"] = bool(bounded["partitioned"])
        if bounded.get("truncated"):
            summary["truncated"] = True
        # 행 데이터는 담지 않지만, 경고 코드는 "0행이 왜 0행인지"를 trace에서
        # 바로 보여주는 단서라 요약에 남긴다.
        codes = [
            item["code"]
            for item in bounded.get("warnings") or []
            if isinstance(item, dict) and isinstance(item.get("code"), str)
        ]
        if codes:
            summary["warning_codes"] = codes[:5]
        return summary

    @staticmethod
    def _invalid_paths(tool: QueryForgeToolDefinition, arguments: Any) -> list[str]:
        """거절된 인자의 자리와 어긴 규칙 이름 — 값은 남기지 않는다. 로그에 까닭이 없어 무엇이 자주 틀리는지 알 수 없었다(ADR-052)."""
        found = [BoundedAgent._most_specific(e) for e in Draft202012Validator(tool.input_schema).iter_errors(arguments)]
        return sorted({f"{BoundedAgent._error_path(e)}:{e.validator}" for e in found})[:5]

    @staticmethod
    def _error_path(error: Any) -> str:
        return "/".join(str(item) for item in error.absolute_path) or "$"

    @staticmethod
    def _most_specific(error: Any) -> Any:
        """판별자(const)가 어긋난 anyOf/oneOf 가지를 버리고 의도한 가지의 오류까지 내려간다."""
        while error.context:
            branches: dict[Any, list[Any]] = {}
            for item in error.context:
                branches.setdefault(item.schema_path[0] if item.schema_path else 0, []).append(item)
            viable = {
                key: items
                for key, items in branches.items()
                if not any(sub.validator in {"const", "enum"} for sub in items)
            }
            chosen = viable or branches
            error = min(chosen.values(), key=len)[0]
        return error

    def _claim_recovery(self, current: int) -> int:
        if current >= self._recovery_budget:
            raise AgentLimitError("Recovery budget exhausted")
        return current + 1

    @classmethod
    def _recoverable(cls, failure: QueryForgeFailure | None) -> bool:
        # retryable=False여도 인자를 고치면 통과할 수 있는 실패(UNKNOWN_COLUMN 등)가 많다.
        # 재시도로 결과가 달라질 수 없는 코드만 즉시 종료한다.
        if failure is not None and failure.code == "TABLE_NOT_ALLOWED" and failure.candidates:
            return True  # 표 이름 오타(CF_APP_CODE → CM_APP_CODE) — 쓸 수 있는 비슷한 표가 있으면 고쳐 다시 부른다
        return failure is not None and failure.code not in cls._TERMINAL_CODES

    @staticmethod
    def _failure_of(result: QueryForgeResult) -> QueryForgeFailure:
        if result.error is not None:
            return result.error
        # QueryForge가 structuredContent 없이 실패를 돌려준 경우에도 상류 코드를 남긴다.
        return QueryForgeFailure(
            code="UPSTREAM_UNSTRUCTURED_ERROR",
            message="QueryForge returned a failure without a structured error",
            retryable=False,
            hint="QueryForge tool response carried no error object",
        )

    @staticmethod
    def _recovery_message(tool_name: str, code: str, detail: str) -> ProviderMessage:
        return ProviderMessage(
            "tool",
            json.dumps({"ok": False, "error": {"code": code, "detail": detail}}, ensure_ascii=False),
            tool_name=tool_name,
        )

    @staticmethod
    def _repeated(tool_name: str, arguments: Any, rejected: dict[str, int], columns: dict[str, dict[str, None]],
                  keys: dict[str, list[str]]) -> str:
        """똑같은 조회가 두 번 거절됐을 때 덧붙일 말 — 말로 된 까닭만으로는 같은 것을 다섯 번 되풀이했다."""
        if tool_name != "query":
            return ""
        key = query_args.signature(arguments)
        rejected[key] = rejected.get(key, 0) + 1
        if rejected[key] < 2:
            return ""
        try:
            table = str(arguments["source"]["table"])
            example = query_args.sample(arguments, columns.get(table), keys.get(table))
        except Exception:  # noqa: BLE001 — 본보기는 보조다
            example = None
        text = f" 똑같은 조회가 {rejected[key]}번 거절됐다. 같은 인자를 다시 보내지 않는다."
        return text + (f" 이 모양으로 고쳐 부른다: {json.dumps(example, ensure_ascii=False, default=str)}" if example else
                       " 표 · 열 이름을 schema 로 다시 확인하고 다른 조회로 바꾼다.")

    @staticmethod
    def _queryforge_recovery_message(
        tool_name: str, failure: QueryForgeFailure, repeated: str = ""
    ) -> ProviderMessage:
        error = {
            "code": failure.code,
            # 무엇이 틀렸는지 한 줄("query requires select columns or aggregations")이 여기만 있다.
            # 빼고 보내면 모델은 path 만 보고 추측한다(dlr_rDTXUMnNJoKruy0q4b38rHCK · 2026-11-08).
            "message": failure.message,
            "retryable": failure.retryable,
            "hint": failure.hint,
            "details": deepcopy(failure.safe_metadata),
        }
        if tool_name == "query":
            # 스키마 검증을 지나 QueryForge 실행 단계에서 거절된 경우에도 그 자리의 바른 모양을 붙인다.
            path = failure.safe_metadata.get("path")
            if isinstance(path, list) and path:
                fix = query_args.shape_hint(["/".join(str(item) for item in path)])
                if fix:
                    error["fix"] = fix
        if repeated:
            error["repeated"] = repeated.strip()
        return ProviderMessage(
            "tool",
            json.dumps({"ok": False, "error": error}, ensure_ascii=False, separators=(",", ":")),
            tool_name=tool_name,
        )

    def _preview_limit(self, tool_name: str, arguments: Any) -> int:
        grouped = tool_name == "query" and isinstance(arguments, dict) and arguments.get("aggregations") and arguments.get("group_by")
        return max(self._preview_rows, GROUPED_PREVIEW_ROWS) if grouped else self._preview_rows

    def _bounded_tool_result(self, result: QueryForgeResult, rows: int | None = None) -> dict[str, Any]:
        allowed = {
            "ok", "action", "tables", "table", "columns", "relationships", "dataset_id",
            "row_count", "preview", "summary", "statistics", "warnings", "truncated",
            # query.partition_scope를 만들려면 반드시 필요한 필드들. 빼면 모델이 파티션 키를 추측한다.
            "partitioned", "partition", "primary_key", "comment", "entity_labels", "older_data",
            "parent_dataset_id",
            # QueryForge가 "showing 20 of 1000 rows"처럼 preview가 전부인지 일부인지 한 줄로 알린다.
            # 이 한 줄이 없으면 모델은 받은 몇 행을 전체 결과로 오인한다.
            # next_page는 나머지를 받는 transform 호출 인자이고, MCP만 쓰는 모델에게는
            # 유일한 페이징 경로다. 도구 설명도 둘을 보고 판단하라고 지시한다.
            "notice", "next_page",
        }
        bounded = {key: deepcopy(value) for key, value in result.payload.items() if key in allowed}
        if isinstance(bounded.get("preview"), list):
            bounded["preview"] = bounded["preview"][: rows or self._preview_rows]
        # 목록을 말없이 자르면 모델은 전부 봤다고 착각한다. 찾던 컬럼이 잘려나간 뒤에도
        # 같은 자리를 계속 뒤지게 되므로, 잘랐다는 사실과 좁히는 방법을 함께 알린다.
        notices: list[dict[str, Any]] = []
        for key, limit in {"tables": 200, "columns": 120, "relationships": 20}.items():
            value = bounded.get(key)
            if isinstance(value, list) and len(value) > limit:
                notices.append(
                    {
                        "code": "DATALENS_TRUNCATED",
                        "field": key,
                        "action": "truncated",
                        "original_items": len(value),
                        "returned_items": limit,
                        "hint": f"{key} is truncated; narrow with name_pattern and call the tool again",
                    }
                )
                bounded[key] = value[:limit]
        if notices:
            bounded["truncated"] = True
            bounded["warnings"] = [*(bounded.get("warnings") or []), *notices]
        return bounded

    def _bounded_arguments(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        bounded = deepcopy(arguments)
        # Session identity is owned by DataLens, never by model-generated arguments.
        bounded.pop("session_id", None)
        if tool_name in {"query", "transform"}:
            limit = self._preview_limit(tool_name, bounded)
            # 묶음 집계는 모델이 적게 달라고 해도 상한까지 받는다 — 일부 줄만 보고 전체를 말하지 않게
            bounded["preview_rows"] = limit if limit > self._preview_rows else min(bounded.get("preview_rows", limit), limit)
        return bounded

    @staticmethod
    def _lineage_entry(
        tool_name: str,
        arguments: dict[str, Any],
        result: QueryForgeResult,
        reference: DatasetReference,
    ) -> dict[str, Any]:
        """데이터셋이 어디서 왔는지 — 전부 도구 결과·인자에서 나온 사실이다."""
        entry: dict[str, Any] = {"dataset_id": reference.dataset_id, "action": tool_name}
        parent = result.payload.get("parent_dataset_id")
        if isinstance(parent, str):
            entry["parent_dataset_id"] = parent
        table = result.payload.get("table")
        if not isinstance(table, str):
            source = arguments.get("source") if isinstance(arguments, dict) else None
            table = source.get("table") if isinstance(source, dict) else None
        if isinstance(table, str):
            entry["table"] = table
        if isinstance(reference.row_count, int):
            entry["row_count"] = reference.row_count
        return entry

    def _dataset_reference(self, result: QueryForgeResult) -> DatasetReference | None:
        dataset_id = result.payload.get("dataset_id")
        if not isinstance(dataset_id, str):
            return None
        columns = result.payload.get("columns") or []
        preview = result.payload.get("preview") or []
        return DatasetReference(
            dataset_id=dataset_id,
            row_count=result.payload.get("row_count") if isinstance(result.payload.get("row_count"), int) else None,
            columns=tuple(item for item in columns if isinstance(item, dict)),
            preview=tuple(item for item in preview[: self._preview_rows] if isinstance(item, dict)),
        )

    async def preview(
        self, session: Session, message: str, profile: Profile, timeout_seconds: float = 5.0
    ) -> tuple[list[ProviderMessage], tuple[QueryForgeToolDefinition, ...], int, str | None]:
        """모델을 부르지 않고 이 설정으로 조립될 입력을 돌려준다(설정 화면 미리보기).

        회상 힌트는 실제 회상을 돌리지 않으므로 싣지 않는다 — 그 사실을 note 로 알린다.
        """
        note = None
        tools: tuple[QueryForgeToolDefinition, ...] = ()
        if profile.tools != "off":
            try:
                tools = tuple(await self._queryforge.discover_tools(timeout_seconds))
            except (TimeoutError, QueryForgeUnavailable):
                note = "QueryForge 도구 목록을 받지 못해 도구 정의를 0으로 셌다"
            names = {tool.name for tool in tools}
            tools = self._sent_tools(tools, profile.tools, [n for n in session.expanded_tools if n in names])
        messages = self._context(session, message, None, profile)
        if profile.memory:
            note = (note + " · " if note else "") + "회상 힌트는 질문마다 달라 미리보기에 싣지 않았다"
        return messages, tools, len(messages), note

    def profile(self, mode: Mode = "agent") -> Profile:
        if self._runtime is not None:
            return self._runtime.profile(mode)
        defaults = {"system_prompt": True, "session_context": True, "memory": True, "tools": "full", "history_items": 6}
        if mode == "evidence":
            defaults = {"system_prompt": True, "session_context": False, "memory": False, "tools": "off", "history_items": 6}
        return Profile(mode=mode, params={}, **defaults)

    @staticmethod
    def _output_policy(profile: Profile) -> OutputPolicy:
        params = profile.params
        if not params:
            return OutputPolicy()
        return OutputPolicy(
            options={key: params.get(key) for key in ("num_ctx", "temperature", "top_p", "top_k", "repeat_penalty", "num_predict")},
            think=params.get("think"),
            idle_timeout_seconds=params.get("idle_timeout_seconds"),
            keep_alive=params.get("keep_alive"),
        )

    def _sent_tools(
        self, tools: tuple[QueryForgeToolDefinition, ...], level: str, expanded: list[str]
    ) -> tuple[QueryForgeToolDefinition, ...]:
        if level == "summary":
            return tuple(self._summarize_tool(tool) for tool in tools)
        if level != "lazy" or not tools:
            return tools
        # ADR-042 결정 3: 받은 정의를 도구 목록에 펼쳐 두지 않는다 — 펼친 query 정의(약 1.25만 자)가 이후 모든
        # 단계에서 다시 읽혔다. 정의는 get_tool_spec 응답으로 그 턴 대화에만 남는다(expanded 는 기록만)
        sent = tuple(self._guided_lazy_tool(tool) for tool in tools)
        return (*sent, self._tool_spec_definition(tools))

    def _guided_lazy_tool(self, tool: QueryForgeToolDefinition) -> QueryForgeToolDefinition:
        lazy = self._lazy_tool(tool)
        summary = self._tool_guide.rules(tool.name, "index")
        if not summary:
            return lazy
        # QueryForge 설명의 첫 예시 줄을 함께 둔다 — 한 줄 용도만 남겼더니 schema list_tables 에 엉뚱한 인자를 넣어
        # 같은 호출을 10번 되풀이했다(재실측 2026-12-14 Q2). 예시 한 줄이 인자 모양을 알려 준다
        _, _, examples = tool.description.replace(_QF_GUIDE_POINTER, "").partition("\n")
        example = examples.strip().split("\n", 1)[0][:200]
        head = f"{summary} {example}".strip() if example else summary
        return replace(lazy, description=f"{head} (요약본 — 사용 규칙·전체 정의는 {TOOL_SPEC_NAME})")

    @staticmethod
    def _lazy_tool(tool: QueryForgeToolDefinition) -> QueryForgeToolDefinition:
        """lazy 요약 — 이름 · 설명 첫 줄(200자) · 최상위 인자의 type/enum/required 만.

        실측(2026-11-04): 도구 5개 32,058자 → 약 3,100자. 인자 검증은 여전히 전체 스키마로 한다
        (`tool_map`) — 요약은 모델에게 보여 주는 모양일 뿐 허용 범위를 넓히지 않는다.
        """

        def shallow(node: Any, depth: int) -> Any:
            if not isinstance(node, dict):
                return node
            out = {key: node[key] for key in ("type", "enum", "required") if key in node}
            if depth == 0 and isinstance(node.get("properties"), dict):
                out["properties"] = {name: shallow(value, depth + 1) for name, value in node["properties"].items()}
            return out

        first = tool.description.strip().split("\n", 1)[0][:200]
        description = f"{first} (요약본 — 전체 정의는 {TOOL_SPEC_NAME})"
        return QueryForgeToolDefinition(name=tool.name, description=description, input_schema=shallow(tool.input_schema, 0))

    @staticmethod
    def _tool_spec_definition(tools: tuple[QueryForgeToolDefinition, ...]) -> QueryForgeToolDefinition:
        return QueryForgeToolDefinition(
            name=TOOL_SPEC_NAME,
            description="도구의 전체 정의(설명·인자 스키마 전체)를 돌려준다. 요약본만으로 인자를 확신할 수 없을 때 그 도구를 부르기 전에 쓴다.",
            input_schema={
                "type": "object",
                "required": ["name"],
                "properties": {"name": {"type": "string", "enum": [tool.name for tool in tools]}},
            },
        )

    def _tool_spec_message(
        self, arguments: Any, tool_map: dict[str, QueryForgeToolDefinition], expanded: list[str]
    ) -> ProviderMessage:
        name = arguments.get("name") if isinstance(arguments, dict) else None
        tool = tool_map.get(name) if isinstance(name, str) else None
        if tool is None:
            body = {"ok": False, "error": {"code": "UNKNOWN_TOOL", "detail": f"available: {sorted(tool_map)}"}}
        else:
            if tool.name not in expanded:
                expanded.append(tool.name)
            body = {
                "ok": True,
                "tool": tool.name,
                "usage_rules": self._tool_guide.rules(tool.name, "full"),
                "description": tool.description.replace(_QF_GUIDE_POINTER, ""),
                "input_schema": _slim_schema(tool.input_schema),
                "note": "이 정의와 규칙은 이번 질문 동안 위에 남아 있다. 다음 질문에서 다시 필요하면 다시 요청한다",
            }
            if not body["usage_rules"]:
                del body["usage_rules"]
        return ProviderMessage("tool", json.dumps(body, ensure_ascii=False, separators=(",", ":")), tool_name=TOOL_SPEC_NAME)

    def _with_definition(self, message: ProviderMessage, tool: QueryForgeToolDefinition) -> ProviderMessage:
        body = json.loads(message.content)
        # 안전망(ADR-042 결정 2): 규칙을 받지 않고 바로 불러 거부되면 그 도구의 전체 규칙을 함께 준다.
        # 모델은 get_tool_spec 을 거의 부르지 않아 사실상 여기가 규칙이 전달되는 자리다 — brief 만 주자 같은 자리를
        # 거듭 틀려 복구 예산을 다 썼다(재실측 2026-12-14 Q4·Q7). 실험 L2 는 여기서 전체 규칙을 줬다
        rules = self._tool_guide.rules(tool.name, "full")
        if rules:
            body["usage_rules"] = rules
        body["tool_definition"] = {"description": tool.description.replace(_QF_GUIDE_POINTER, ""), "input_schema": _slim_schema(tool.input_schema)}
        body["note"] = "요약본만 보고 부른 호출이 거부됐다. 위 전체 정의를 보고 인자를 고쳐 다시 불러라"
        return replace(message, content=json.dumps(body, ensure_ascii=False, separators=(",", ":")))

    @staticmethod
    def _summarize_tool(tool: QueryForgeToolDefinition) -> QueryForgeToolDefinition:
        """스키마 "요약" — 도구 설명은 첫 문단만, 입력 스키마는 중첩 설명·예시를 걷는다.

        도구 정의 5개가 약 31,000자다(2026-11-04 실측 · query 10K · transform 12K). 대부분이
        중첩 필드의 description 과 examples 라 구조(type·enum·required)는 남기고 그것만 뺀다.
        구조를 지우면 모델이 인자를 맞출 수 없어 검증 실패 → 복구 루프가 된다.
        """

        def strip(node: Any, depth: int, names: bool = False) -> Any:
            # names=True 는 `properties` 아래 — 키가 필드 이름이라 "description" 필드도 지우면 안 된다.
            if isinstance(node, dict):
                return {
                    key: strip(value, depth + 1, not names and key in {"properties", "$defs", "definitions"})
                    for key, value in node.items()
                    if names or not (key in {"examples", "example"} or (key == "description" and depth > 0))
                }
            if isinstance(node, list):
                return [strip(item, depth + 1) for item in node]
            return node

        description = tool.description.strip().split("\n\n", 1)[0][:400]
        return QueryForgeToolDefinition(name=tool.name, description=description, input_schema=strip(tool.input_schema, 0))

    def _context(
        self, session: Session, message: str, hints: str | None = None, profile: Profile | None = None
    ) -> list[ProviderMessage]:
        profile = profile or self.profile("agent")
        now = datetime.now(ZoneInfo(self._timezone))
        state = {
            "now": now.isoformat(timespec="seconds"),
            "today": now.date().isoformat(),
            "timezone": self._timezone,
            "active_table": session.active_table,
            "active_period": session.active_period,
            "active_dataset_id": session.active_dataset_id,
            # 이 세션에서 만들어진 데이터셋 목록(오래된 것부터). 모델은 여기 있는
            # dataset_id만 재사용할 수 있고, 없는 id를 지어내면 안 된다.
            "datasets": list(session.dataset_lineage),
        }
        if getattr(session, "resumed", False):
            state["resumed"] = _RESUMED_NOTICE.get(session.locale, _RESUMED_NOTICE["ko"])
        if profile.mode == "evidence":
            # 데이터셋 계보·활성 테이블은 조회 에이전트의 상태다. 도구가 없는 모드에는 시각만 의미가 있다.
            state = {key: state[key] for key in ("now", "today", "timezone")}
        messages: list[ProviderMessage] = []
        agent_prompt = profile.system_prompt and profile.mode != "evidence"
        if profile.system_prompt:
            kind = "evidence" if profile.mode == "evidence" else "system"
            prompt = load_system_prompt(session.locale, kind) if kind == "evidence" else self._agent_prompt(session.locale, profile)
            extra = (profile.prompt_extra or {}).get(session.locale, "").strip()
            if extra:
                # 추가 지시는 기본 지시문 파일을 고치지 않고 끝에 붙인다 — 비우면 지금과 같다
                prompt = f"{prompt}\n\n{extra}"
            messages.append(ProviderMessage("system", prompt))
        session_line = f"DataLens session context: {json.dumps(state, ensure_ascii=False)}"
        if profile.session_context and not agent_prompt:
            messages.append(ProviderMessage("system", session_line))
        if hints:
            rule = memory_guide(session.locale) if agent_prompt else ""
            messages.append(ProviderMessage("system", f"{rule}\n\nDataLens memory:\n{hints}" if rule else f"DataLens memory:\n{hints}"))
        history, earlier = self._history_window(session, profile)
        digest = self._earlier_digest(session, earlier) if profile.history_chars > 0 else None
        if digest:
            messages.append(ProviderMessage("system", digest))
        messages.extend(history)
        if profile.session_context and agent_prompt:
            # ADR-042 결정 5: 매 요청 바뀌는 now 를 앞에 두면 프롬프트 캐시가 그 뒤 전부를 버린다 — 질문 바로 앞으로
            messages.append(ProviderMessage("system", session_line))
        messages.append(ProviderMessage("user", message))
        return messages

    def _agent_prompt(self, locale: str, profile: Profile) -> str:
        """agent 지시문(ADR-042) = DataLens 고유 규칙 + QueryForge 도구 안내 + 업무 용어 사전.

        lazy 는 도구 이름·한 줄 용도(index)만 싣고 규칙은 get_tool_spec 으로 받게 한다. guide_always=brief 면 핵심
        도구 규칙까지. 도구 정의를 통째로 싣는 summary·full 은 전체 규칙을 함께 싣는다(정의만으로는 규칙이 없다)."""
        guide = self._tool_guide
        parts = [core_prompt(locale)]
        if profile.tools == "lazy":
            parts.append(guide.index(locale))
            if profile.guide_always == "brief":
                parts.append(guide.essential_brief(locale))
        elif profile.tools in ("summary", "full"):
            parts += [f"[{name}] {guide.rules(name, 'full')}" for name in ("schema", "query", "transform", "describe", "relationship")
                      if guide.rules(name, "full")]
        parts.append(guide.glossary(locale))
        return "\n\n".join(part for part in parts if part)

    @staticmethod
    def _history_window(session: Session, profile: Profile) -> tuple[list[ProviderMessage], list[tuple[str, str]]]:
        """싣는 이력과 창에서 밀린 앞 턴(질문, 답).

        agent 모드(ADR-041): 지난 user 항목은 질문만 — 원문 꼬리 600자는 graphio 규칙문이었다. 최신부터 거꾸로
        ``history_chars`` 안에서 싣고 항목 중간을 자르지 않는다. 0 이면 예전처럼 ``history_items`` 개수만 본다."""
        items = [item for item in (session.turn_state[-profile.history_items:] if profile.history_items > 0 else ())
                 if item.get("role") in {"user", "assistant"} and isinstance(item.get("content"), str)]
        shaped: list[ProviderMessage] = []
        for item in items:
            role, content = item["role"], item["content"]
            if profile.history_chars > 0 and role == "user":
                content = _past_question(item)
            shaped.append(ProviderMessage(role, _history_content(role, content, profile.mode, session.locale)))
        if profile.history_chars <= 0:
            return shaped, []
        budget, start = profile.history_chars, len(shaped)
        while start > 0 and budget - len(shaped[start - 1].content) >= 0:
            budget -= len(shaped[start - 1].content)
            start -= 1
        # 답만 남고 그 질문이 잘린 꼴로 시작하지 않는다
        while start < len(shaped) and shaped[start].role == "assistant":
            start += 1
        cut = shaped[:start]
        earlier: list[tuple[str, str]] = []
        for index, message in enumerate(cut):
            if message.role == "user":
                answer = cut[index + 1].content if index + 1 < len(cut) and cut[index + 1].role == "assistant" else ""
                earlier.append((message.content, answer))
        return shaped[start:], earlier

    def _earlier_digest(self, session: Session, earlier: list[tuple[str, str]]) -> str | None:
        """창 밖 앞 턴의 줄 요약(ADR-041 결정 3) — LLM 호출 없이 "번호. Q / A".

        실행 상태 이력(``turn_state``)보다 오래된 턴은 대화 저장소에서 읽는다. 저장소가 없거나 읽지 못하면
        실행 상태에서 밀린 턴만 싣는다."""
        rows: list[tuple[str, str]] = []
        stored_pairs = sum(1 for item in session.turn_state if item.get("role") == "user")
        if self._conversations is not None:
            try:
                turns = self._conversations.turns(session.session_id, 0, 10_000)
            except Exception:  # noqa: BLE001 — 요약은 덤이다. 저장소 오류가 답을 막지 않는다
                turns = []
            older = turns[: max(0, len(turns) - stored_pairs)]
            rows = [(str(t.get("question") or ""), str(t.get("answer") or "")) for t in older]
        rows += earlier
        if not rows:
            return None
        head = _DIGEST_HEAD.get(session.locale, _DIGEST_HEAD["ko"])
        numbered = [(n, q, a) for n, (q, a) in enumerate(rows, 1)]
        if len(numbered) > DIGEST_MAX_LINES:
            first = DIGEST_MAX_LINES // 4
            skipped = len(numbered) - DIGEST_MAX_LINES
            numbered = [*numbered[:first], (0, "", str(skipped)), *numbered[-(DIGEST_MAX_LINES - first):]]
        lines = [head]
        for n, q, a in numbered:
            if n == 0:
                lines.append(_DIGEST_SKIP.get(session.locale, _DIGEST_SKIP["ko"]).format(n=a))
                continue
            lines.append(f"{n}. Q: {_clip(q, DIGEST_Q_CHARS)} / A: {_clip(a, DIGEST_A_CHARS)}")
        return "\n".join(lines)

    @staticmethod
    def _updated_session(
        session: Session,
        user_message: str,
        answer: str,
        qf_session_id: str | None,
        new_lineage: tuple[dict[str, Any], ...],
        active_table: str | None,
        active_period: dict[str, str] | None,
        expanded_tools: tuple[str, ...] | None = None,
    ) -> Session:
        # 저장 상한은 설정 화면이 고를 수 있는 history_items 의 최대치다(실을 수 있는 만큼은 남긴다).
        history = (*session.turn_state, {"role": "user", "content": user_message}, {"role": "assistant", "content": answer})[-HISTORY_STORE_LIMIT:]
        # 같은 데이터셋이 다시 쓰이면 최신 자리로 옮긴다. 상한을 자를 때
        # 방금 재사용한 항목이 먼저 떨어져 나가면 안 되기 때문이다.
        merged: dict[str, dict[str, Any]] = {}
        for item in (*session.dataset_lineage, *new_lineage):
            merged.pop(item["dataset_id"], None)
            merged[item["dataset_id"]] = item
        lineage = tuple(merged.values())[-_LINEAGE_LIMIT:]
        return replace(
            session,
            queryforge_session_id=qf_session_id,
            active_dataset_id=new_lineage[-1]["dataset_id"] if new_lineage else session.active_dataset_id,
            active_table=active_table,
            active_period=active_period,
            turn_state=tuple(history),
            dataset_lineage=lineage,
            expanded_tools=session.expanded_tools if expanded_tools is None else expanded_tools,
            # 되살림 안내는 되살린 그 턴에만 싣는다 — 그 뒤 턴에는 새로 만든 데이터셋이 있다(리뷰 2026-12-14)
            resumed=False,
        )
