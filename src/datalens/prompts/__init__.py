from __future__ import annotations

from functools import lru_cache
from importlib.resources import files
from typing import Literal


@lru_cache
def load_system_prompt(locale: Literal["ko", "ja"], kind: Literal["system", "evidence"] = "system") -> str:
    """`system` 은 QueryForge 데이터 에이전트 지침, `evidence` 는 증거 전용 모드 지침(2026-11-04)."""
    return files(__package__).joinpath(locale, f"{kind}.txt").read_text(encoding="utf-8").strip()


# ── agent 지시문 나누기(ADR-042) ─────────────────────────────────────────────
# system.txt 는 DataLens 고유 규칙만 갖는다(QueryForge 사용 규칙은 tool_guide 모듈이 QueryForge 에서 받는다).
# [기억 활용] 절은 회상 힌트가 있을 때만 그 힌트와 함께 싣는다.
_MEMORY_SECTION = {"ko": "기억 활용", "ja": "記憶の活用"}


@lru_cache
def _split_memory(locale: str) -> tuple[str, str]:
    text = load_system_prompt(locale if locale in _MEMORY_SECTION else "ko", "system")  # type: ignore[arg-type]
    title = f"[{_MEMORY_SECTION.get(locale, _MEMORY_SECTION['ko'])}]"
    kept, memory = [], ""
    for block in text.split("\n\n"):
        if block.startswith(title):
            memory = block
        else:
            kept.append(block)
    return "\n\n".join(kept), memory


def core_prompt(locale: str) -> str:
    """매 요청 싣는 DataLens 고유 지시(기억 활용 절 제외)."""
    return _split_memory(locale)[0]


def memory_guide(locale: str) -> str:
    """회상 힌트와 함께 싣는 [기억 활용] 절."""
    return _split_memory(locale)[1]
