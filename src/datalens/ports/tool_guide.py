from __future__ import annotations

from typing import Literal, Protocol

GuideLevel = Literal["index", "brief", "full"]


class ToolGuidePort(Protocol):
    """도구 사용 안내(ADR-042). 문구의 정본은 QueryForge `guide`(QF ADR-035) — DataLens 는 받아서 시점에 맞게 싣는다."""

    @property
    def version(self) -> str: ...

    async def ensure_fresh(self) -> None:
        """오래됐으면 다시 받는다. 실패해도 예외를 올리지 않는다 — 마지막 안내로 계속 답한다."""

    def index(self, locale: str) -> str:
        """매 요청에 싣는 도구 목록(이름·한 줄 용도)."""

    def essential_brief(self, locale: str) -> str:
        """핵심 도구(schema·query)의 꼭 지킬 규칙 — 설정 guide_always=brief 일 때 매 요청 싣는다."""

    def rules(self, tool: str, level: GuideLevel) -> str:
        """그 도구의 사용 규칙. brief 는 꼭 지킬 것만, full 은 전부."""

    def glossary(self, locale: str) -> str:
        """업무 용어 → 표·컬럼·계산식. 없으면 빈 문자열."""
