"""graphio 포장에서 운영자 질문만 떼기 — 대화 기록(ADR-038)·이력(ADR-041)·lab 이 함께 쓴다.

graphio 가 질문 앞에 붙이는 표지(rca/llm.py) — 첫 질의·이어 묻기·일반 경로. 뒤에 붙는 「반드시 지킬 것」 꼬리는 뗀다.
"""
from __future__ import annotations

_QUESTION_MARKERS = ("운영자 추가 질문:", "운영자 질문:", "[질문]", "[質問]")
_QUESTION_TAILS = ("\n\n", "반드시 지킬 것", "必ず守ること")


def has_question_marker(message: str) -> bool:
    return any(marker in (message or "") for marker in _QUESTION_MARKERS)


def question_of(message: str) -> str:
    """실제 운영자 질문만 — graphio 의 지시·증거팩·꼬리 문구를 뗀다. 표지가 없으면(직접 질문) 원문 그대로."""
    found = [(message.rfind(m), m) for m in _QUESTION_MARKERS]
    at, marker = max(found)
    if at < 0:
        return " ".join((message or "").split())
    tail = message[at + len(marker):].lstrip()
    for stop in _QUESTION_TAILS:
        cut = tail.find(stop)
        if cut > 0:
            tail = tail[:cut]
    return " ".join(tail.split())
