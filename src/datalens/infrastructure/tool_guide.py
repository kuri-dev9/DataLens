"""QueryForge 도구 사용 안내를 받아 캐시하는 공통 모듈 (ADR-042, QF ADR-035).

QueryForge 규칙 문구는 이 모듈 밖에 두지 않는다. agent·lab·설정 화면이 모두 여기서 받는다.

받는 순서: QueryForge `GET /guide` → 마지막으로 받은 파일(`cache_path`) → 이미지에 묶인 스냅샷.
QueryForge 가 응답하지 않아도 답을 막지 않는다 — 안내가 조금 낡을 뿐이다.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from importlib.resources import files
from pathlib import Path
from typing import Any

import httpx

from datalens.infrastructure.queryforge_mcp import auth_headers
from datalens.ports.tool_guide import GuideLevel

log = logging.getLogger("datalens.tool_guide")

LOCALES = ("ko", "ja")
_SNAPSHOT = "tool_guide.snapshot.json"

_INDEX_HEAD = {
    "ko": "[QueryForge 도구] 사용 규칙은 여기 없다. 도구를 처음 부르기 전에 get_tool_spec(name)으로 정의와 사용 규칙을 받아라.",
    "ja": "[QueryForge ツール] 利用規則はここにはありません。ツールを最初に呼ぶ前に get_tool_spec(name) で定義と利用規則を受け取ってください。",
}
_BRIEF_HEAD = {
    "ko": "[꼭 지킬 도구 규칙]",
    "ja": "[必ず守るツール規則]",
}
# 표 이름을 이미 알려 주는데도 list_tables 로 표를 찾아 헤맸다(재실측 2026-12-14 Q4 — 도구 12회 한도) — 찾지 말라고 적는다
_GLOSSARY_HEAD = {
    "ko": "[데이터 용어 → 표·컬럼] 질문의 업무 용어는 아래 표·컬럼·계산식으로 조회한다. 여기 있는 표는 list_tables 로 찾지 말고 "
          "바로 schema describe_table 로 파티션 키와 보유 구간을 확인한 뒤 query 하라.",
    "ja": "[データ用語 → 表・カラム] 質問の業務用語は以下の表・カラム・計算式で照会します。ここにある表は list_tables で探さず、"
          "すぐに schema describe_table でパーティションキーと保有区間を確認してから query してください。",
}
_NOT = {"ko": "아님", "ja": "ではない"}


def _empty() -> dict[str, Any]:
    return {"guide_version": "", "tools": {}, "glossary": {}}


def load_bundled_snapshot() -> dict[str, Any]:
    """이미지에 묶인 스냅샷 — QueryForge 와 처음부터 연결되지 않을 때의 마지막 대비(용어 사전은 없다)."""
    try:
        return json.loads(files("datalens.prompts").joinpath(_SNAPSHOT).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return _empty()


def merge_responses(brief_by_locale: dict[str, dict[str, Any]], full: dict[str, Any]) -> dict[str, Any]:
    """`GET /guide` 응답 여러 개(locale 별 brief+glossary, full)를 캐시 한 벌로 합친다."""
    tools: dict[str, dict[str, Any]] = {}
    any_brief = next(iter(brief_by_locale.values()), {"tools": []})
    for item in any_brief.get("tools", []):
        tools[item["name"]] = {"summary": item.get("summary", ""), "brief": item.get("rules", ""), "essential": bool(item.get("essential"))}
    for item in full.get("tools", []):
        tools.setdefault(item["name"], {"summary": item.get("summary", ""), "brief": "", "essential": bool(item.get("essential"))})
        tools[item["name"]]["full"] = item.get("rules", "")
    glossary = {locale: response.get("glossary") or [] for locale, response in brief_by_locale.items()}
    return {"guide_version": full.get("guide_version", ""), "tools": tools, "glossary": glossary}


class QueryForgeToolGuide:
    """`ToolGuidePort` 구현. 메모리 캐시 + 파일 캐시 + 묶인 스냅샷."""

    def __init__(
        self,
        base_url: str | None,
        api_key: str,
        *,
        cache_path: str | None = None,
        refresh_seconds: float = 300.0,
        timeout_seconds: float = 3.0,
        client: httpx.AsyncClient | None = None,
        hidden_tools: frozenset[str] = frozenset({"guide"}),
    ) -> None:
        self._base_url = base_url.rstrip("/") if base_url else None
        self._auth = auth_headers(api_key)
        self._cache_path = Path(cache_path) if cache_path else None
        self._refresh_seconds = refresh_seconds
        self._timeout = timeout_seconds
        self._client = client
        self._hidden = hidden_tools
        self._lock = asyncio.Lock()
        self._checked_at = 0.0
        self._data = self._load_cached() or load_bundled_snapshot()

    # ── 받기 ──────────────────────────────────────────────────────────────
    @property
    def version(self) -> str:
        return str(self._data.get("guide_version", ""))

    async def ensure_fresh(self) -> None:
        if self._base_url is None or time.monotonic() - self._checked_at < self._refresh_seconds:
            return
        async with self._lock:
            if time.monotonic() - self._checked_at < self._refresh_seconds:
                return
            # 실패해도 시각은 남긴다 — 꺼진 QueryForge 를 매 요청 두드리지 않게
            self._checked_at = time.monotonic()
            try:
                fresh = await self._fetch()
            except Exception as exc:  # noqa: BLE001 — 안내를 못 받아도 답은 계속한다
                log.warning("tool guide refresh failed; keeping version %s: %s", self.version or "-", type(exc).__name__)
                return
            if fresh.get("tools"):
                changed = fresh.get("guide_version") != self.version
                self._data = fresh
                if changed:
                    log.info("tool guide updated to version %s", self.version)
                    self._save_cached(fresh)

    async def _fetch(self) -> dict[str, Any]:
        client = self._client or httpx.AsyncClient()
        try:
            async def get(params: dict[str, str]) -> dict[str, Any]:
                response = await client.get(
                    f"{self._base_url}/guide", params=params, headers=self._auth, timeout=self._timeout,
                )
                response.raise_for_status()
                body = response.json()
                if not isinstance(body, dict) or not body.get("ok"):
                    raise ValueError("guide response is not ok")
                return body

            briefs = {}
            for locale in LOCALES:
                briefs[locale] = await get({"level": "brief", "tools": "all", "include": "glossary", "locale": locale})
            full = await get({"level": "full", "tools": "all"})
        finally:
            if self._client is None:
                await client.aclose()
        return merge_responses(briefs, full)

    def _load_cached(self) -> dict[str, Any] | None:
        if self._cache_path is None or not self._cache_path.exists():
            return None
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) and data.get("tools") else None
        except (OSError, ValueError):
            return None

    def _save_cached(self, data: dict[str, Any]) -> None:
        if self._cache_path is None:
            return
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._cache_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            temporary.replace(self._cache_path)
        except OSError as exc:
            log.warning("tool guide cache not written: %s", exc)

    # ── 싣기 ──────────────────────────────────────────────────────────────
    def _tools(self) -> dict[str, dict[str, Any]]:
        return {name: tool for name, tool in self._data.get("tools", {}).items() if name not in self._hidden}

    def index(self, locale: str) -> str:
        tools = self._tools()
        if not tools:
            return ""
        lines = [_INDEX_HEAD.get(locale, _INDEX_HEAD["ko"])]
        lines += [f"- {name}: {tool.get('summary', '')}" for name, tool in tools.items()]
        return "\n".join(lines)

    def essential_brief(self, locale: str) -> str:
        """설정 `guide_level_always=brief` 일 때 매 요청 싣는 핵심 도구(schema·query) 규칙."""
        tools = {name: tool for name, tool in self._tools().items() if tool.get("essential") and tool.get("brief")}
        if not tools:
            return ""
        return "\n".join([_BRIEF_HEAD.get(locale, _BRIEF_HEAD["ko"]), *(f"- {name}: {tool['brief']}" for name, tool in tools.items())])

    def rules(self, tool: str, level: GuideLevel) -> str:
        entry = self._tools().get(tool) or {}
        if level == "index":
            return str(entry.get("summary", ""))
        if level == "brief":
            return str(entry.get("brief", ""))
        return str(entry.get("full") or entry.get("brief") or "")

    def glossary(self, locale: str) -> str:
        entries = (self._data.get("glossary") or {}).get(locale) or []
        if not entries:
            return ""
        lines = [_GLOSSARY_HEAD.get(locale, _GLOSSARY_HEAD["ko"])]
        for entry in entries:
            line = f"- {entry.get('term')} = {entry.get('means')}"
            if entry.get("not"):
                line += f" ({entry['not']})"
            lines.append(line)
        return "\n".join(lines)
