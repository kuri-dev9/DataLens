"""ADR-042 — agent 프롬프트 다이어트: DataLens 고유 규칙 + QueryForge 안내(index) + 용어 사전, 규칙은 요청하게."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import httpx

from datalens.application.agent import BoundedAgent, TOOL_SPEC_NAME, _compact_messages
from datalens.application.runtime_config import HISTORY_STORE_LIMIT, Profile, RuntimeConfig
from datalens.config import Settings
from datalens.infrastructure.tool_guide import QueryForgeToolGuide, load_bundled_snapshot, merge_responses
from datalens.ports.llm import ProviderMessage
from datalens.ports.queryforge import QueryForgeToolDefinition
from datalens.prompts import core_prompt, memory_guide

from test_history_window import session_with

GUIDE = merge_responses(
    {
        "ko": {"tools": [
            {"name": "schema", "summary": "표 찾기", "rules": "describe_table 먼저", "essential": True},
            {"name": "query", "summary": "조회", "rules": "partition_scope 필수", "essential": True},
            {"name": "describe", "summary": "통계", "rules": "dataset_id", "essential": False},
        ], "glossary": [{"term": "호 시도", "means": "SUM(ATTEMPT)", "not": "핸드오버가 아니다"}]},
        "ja": {"tools": [], "glossary": [{"term": "呼試行", "means": "SUM(ATTEMPT)"}]},
    },
    {"guide_version": "v1", "tools": [
        {"name": "schema", "rules": "describe_table 먼저\n긴 규칙 S"},
        {"name": "query", "rules": "partition_scope 필수\n긴 규칙 Q EMPTY_TIME_RANGE"},
        {"name": "describe", "rules": "dataset_id\n긴 규칙 D"},
    ]},
)


class FixedGuide(QueryForgeToolGuide):
    def __init__(self, data=GUIDE) -> None:
        super().__init__(None, "")
        self._data = data


def tool(name: str) -> QueryForgeToolDefinition:
    return QueryForgeToolDefinition(
        name=name,
        description=f"{name} summary. Rules: guide level=full.\n(a) example",
        input_schema={"type": "object", "required": ["x"], "properties": {"x": {"type": "string", "description": "deep", "title": "X"}}},
    )


def agent(guide=None) -> BoundedAgent:
    class P:
        async def complete(self, *a, **k):  # pragma: no cover
            return None

    class Q:
        async def discover_tools(self, timeout_seconds=None):
            return (tool("schema"), tool("query"))

    return BoundedAgent(P(), Q(), max_tool_calls=2, recovery_budget=1, tool_guide=guide or FixedGuide())


def profile(**kw) -> Profile:
    base = dict(mode="agent", system_prompt=True, session_context=True, memory=False, tools="lazy",
                history_items=HISTORY_STORE_LIMIT, params={}, history_chars=8000)
    base.update(kw)
    return Profile(**base)


# ── DIET-AC-1: 지시문 = DataLens 핵심 + guide index + glossary, QF 규칙 문구는 모듈 밖에 없다 ─────────────
def test_diet_ac1_system_prompt_is_core_index_and_glossary() -> None:
    _, s = session_with([], locale="ko")
    system = agent()._context(s, "질문", None, profile())[0].content
    assert system.startswith(core_prompt("ko"))
    assert "- schema: 표 찾기" in system and "- query: 조회" in system
    assert "호 시도 = SUM(ATTEMPT) (핸드오버가 아니다)" in system
    assert "partition_scope 필수" not in system          # 규칙은 get_tool_spec 으로
    assert "[기억 활용]" not in system                    # 회상 힌트가 있을 때만
    _, ja = session_with([], locale="ja")
    assert "呼試行 = SUM(ATTEMPT)" in agent()._context(ja, "q", None, profile())[0].content


def test_diet_ac1_system_txt_has_no_queryforge_rule_sections() -> None:
    for locale, banned in (("ko", ("[파티션]", "[query 인자 작성]", "[결과 읽기]", "[스키마 탐색]", "[데이터가 없을 때]")),
                           ("ja", ("[パーティション]", "[query 引数の書き方]", "[結果の読み方]", "[スキーマ探索]", "[データが無い場合]"))):
        text = core_prompt(locale) + memory_guide(locale)
        assert not [section for section in banned if section in text]
    assert "[결론]" in core_prompt("ko") and "[結論]" in core_prompt("ja")


def test_diet_ac1_brief_setting_adds_essential_rules_and_memory_section_rides_with_hints() -> None:
    _, s = session_with([], locale="ko")
    system = agent()._context(s, "q", None, profile(guide_always="brief"))[0].content
    assert "- schema: describe_table 먼저" in system and "- query: partition_scope 필수" in system
    assert "dataset_id" not in system.split("[꼭 지킬 도구 규칙]")[1].split("[데이터 용어")[0]
    memory = [m.content for m in agent()._context(s, "q", "힌트", profile(memory=True)) if "DataLens memory" in m.content][0]
    assert memory.startswith(memory_guide("ko"))


def test_diet_ac1b_bundled_snapshot_and_unreachable_queryforge() -> None:
    bundled = load_bundled_snapshot()
    assert {"schema", "query"} <= set(bundled["tools"]) and bundled["glossary"] == {}
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params.get("level"))
        raise httpx.ConnectError("down")

    guide = QueryForgeToolGuide("http://qf", "k", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), refresh_seconds=60)
    asyncio.run(guide.ensure_fresh())
    asyncio.run(guide.ensure_fresh())  # 실패 직후에는 다시 두드리지 않는다
    assert len(calls) == 1 and guide.index("ko").count("\n- ") >= 4


def test_diet_ac1b_fetch_merges_locales_and_caches_file(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "k"
        params = request.url.params
        if params["level"] == "full":
            return httpx.Response(200, json={"ok": True, "guide_version": "v9", "tools": [{"name": "query", "rules": "B\nF", "summary": "s"}]})
        return httpx.Response(200, json={"ok": True, "guide_version": "v9", "tools": [{"name": "query", "summary": "s", "rules": "B", "essential": True}],
                                         "glossary": [{"term": params["locale"], "means": "M"}]})

    path = tmp_path / "guide.json"
    guide = QueryForgeToolGuide("http://qf", "k", cache_path=str(path), client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), refresh_seconds=0.0001)
    asyncio.run(guide.ensure_fresh())
    assert guide.version == "v9" and guide.rules("query", "full") == "B\nF" and guide.rules("query", "brief") == "B"
    assert "ja = M" in guide.glossary("ja") and "ko = M" in guide.glossary("ko")
    # 파일 캐시 — QueryForge 없이 새로 떠도 같은 안내
    assert QueryForgeToolGuide(None, "", cache_path=str(path)).version == "v9"


# ── DIET-AC-2: get_tool_spec 뒤에도 도구 목록은 요약본 · 정의에 깊은 설명 없음 · 규칙 동봉 ─────────────
def test_diet_ac2_spec_reply_carries_full_rules_and_slim_schema_without_expanding_tool_list() -> None:
    a = agent()
    tools = (tool("schema"), tool("query"))
    expanded: list[str] = []
    reply = json.loads(a._tool_spec_message({"name": "query"}, {t.name: t for t in tools}, expanded).content)
    assert reply["usage_rules"] == "partition_scope 필수\n긴 규칙 Q EMPTY_TIME_RANGE"
    assert "Rules: guide" not in reply["description"]
    assert reply["input_schema"]["properties"]["x"] == {"type": "string"}
    sent = a._sent_tools(tools, "lazy", expanded)
    assert [t.name for t in sent] == ["schema", "query", TOOL_SPEC_NAME]
    assert sent[1].description.startswith("조회 (a) example (요약본")
    assert "properties" not in sent[1].input_schema["properties"]["x"]


def test_diet_ac2_rejected_call_gets_full_rules() -> None:
    message = ProviderMessage("tool", json.dumps({"ok": False}), tool_name="query")
    body = json.loads(agent()._with_definition(message, tool("query")).content)
    assert body["usage_rules"] == "partition_scope 필수\n긴 규칙 Q EMPTY_TIME_RANGE"
    assert body["tool_definition"]["input_schema"]["properties"]["x"] == {"type": "string"}


# ── DIET-AC-3: 마지막이 아닌 schema 결과는 요약본, 나머지는 원문 ───────────────────────────────
def test_diet_ac3_older_schema_results_are_compacted() -> None:
    describe = json.dumps({"ok": True, "action": "describe_table", "table": "T", "partitioned": True,
                           "partition": {"keys": ["DT"], "data_range": {"from": "a", "to": "b"}, "extra": 1},
                           "columns": [{"name": "A", "type": "int", "comment": "긴 설명" * 50}]})
    query = json.dumps({"ok": True, "preview": [[1]]})
    messages = [ProviderMessage("user", "q"), ProviderMessage("tool", describe, tool_name="schema"),
                ProviderMessage("tool", query, tool_name="query"), ProviderMessage("tool", describe, tool_name="schema")]
    out = _compact_messages(messages, "ko")
    first = json.loads(out[1].content)
    assert first["columns"] == ["A:int"] and first["partition"] == {"keys": ["DT"], "data_range": {"from": "a", "to": "b"}}
    assert out[2].content == query and out[3].content == describe


# ── DIET-AC-4: session context 는 마지막 user 메시지 바로 앞 ───────────────────────────────────
def test_diet_ac4_session_context_sits_right_before_question() -> None:
    _, s = session_with([("앞 질문", "앞 답")], locale="ko")
    messages = agent()._context(s, "지금 질문", None, profile())
    assert messages[-1].role == "user" and messages[-2].content.startswith("DataLens session context:")
    assert not any(m.content.startswith("DataLens session context:") for m in messages[:-2])


def test_guide_always_setting_is_validated() -> None:
    runtime = RuntimeConfig(Settings(_env_file=None, api_key="k", queryforge_api_key="q"), None)
    assert runtime.profile("agent").guide_always == "brief"
    runtime.update("agent", {"guide_always": "index"}, {})
    assert runtime.profile("agent").guide_always == "index"
    try:
        runtime.update("agent", {"guide_always": "full"}, {})
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("full 은 매 요청 싣는 단계가 아니다")


def test_ratios_for_single_row_totals() -> None:
    from datalens.application.agent import _ratios

    args = {"aggregations": [{"function": "sum", "column": "ATTEMPT", "alias": "A"}, {"function": "sum", "column": "SUCCESS", "alias": "S"}]}
    assert _ratios(args, {"preview": [{"A": 475921, "S": 471557}]}) == {"S / A": "99.08%"}
    assert _ratios({**args, "group_by": ["X"]}, {"preview": [{"A": 1, "S": 1}]}) == {}
    assert _ratios(args, {"preview": [{"A": 1, "S": 1}, {"A": 2, "S": 1}]}) == {}


def test_partial_group_hint_only_when_grouped_rows_are_cut() -> None:
    """로컬 12b D5 Q4·Q5 — 묶음 결과 일부(20/210)로 추이·순위를 답했다."""
    from datalens.application.agent import _partial_group_hint

    args = {"aggregations": [{"alias": "s", "column": "X", "function": "sum"}], "group_by": ["EVENT_TIME"]}
    hint = _partial_group_hint(args, {"row_count": 210, "preview": [{}] * 20})
    assert hint and "20 of 210" in hint and "bucket" in hint
    assert _partial_group_hint(args, {"row_count": 4, "preview": [{}] * 4}) is None
    assert _partial_group_hint({"aggregations": args["aggregations"]}, {"row_count": 210, "preview": [{}] * 20}) is None


def test_partial_day_hint_for_cross_midnight_day_buckets() -> None:
    """서버 배포본 재측정 Q3 — 12-13 16:00 ~ 12-14 16:59 를 day 로 묶어 서로 다른 시간대를 비교했다."""
    from datalens.application.agent import _partial_day_hint

    day = {"group_by": [{"column": "EVENT_TIME", "bucket": "day", "alias": "d"}]}
    cut = _partial_day_hint({**day, "partition_scope": {"kind": "time_range", "from": "2026-12-13T16:00:00", "to": "2026-12-14T16:59:59"}})
    assert cut and "separately" in cut
    assert _partial_day_hint({**day, "partition_scope": {"kind": "time_range", "from": "2026-12-13 00:00:00", "to": "2026-12-14 23:59:59"}}) is None
    assert _partial_day_hint({**day, "partition_scope": {"kind": "time_range", "from": "2026-12-13 16:00:00", "to": "2026-12-13 16:59:59"}}) is None


def test_table_typo_is_recoverable_only_with_a_similar_table() -> None:
    """CF_APP_CODE → CM_APP_CODE (2026-12-15) — 비슷한 표가 있으면 고쳐 다시 부르고, 없으면 그대로 끝낸다."""
    from datalens.application.agent import BoundedAgent
    from datalens.ports.queryforge import QueryForgeFailure

    assert BoundedAgent._recoverable(QueryForgeFailure("TABLE_NOT_ALLOWED", "x", False, candidates=("CM_APP_CODE",)))
    assert not BoundedAgent._recoverable(QueryForgeFailure("TABLE_NOT_ALLOWED", "x", False))
