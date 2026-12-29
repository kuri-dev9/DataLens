from __future__ import annotations

import time
from dataclasses import replace
import logging
from typing import Any, Awaitable, Callable, Protocol

from datalens.application import answer_style
from datalens.application.agent import QUERYFORGE_SESSION_EVENT, AgentResult
from datalens.application.question import question_of
from datalens.application.memory import MemoryService, plan_from_events, render_hints
from datalens.application.runtime_config import Mode, RuntimeConfig
from datalens.application.trace import TurnLog, blocks
from datalens.application.sessions import SessionService
from datalens.domain.memory import Recall
from datalens.domain.session import Session


def _turn_session(session: Session, locale: str | None) -> tuple[str | None, Session]:
    """이 턴의 언어로 바꾼 세션 사본 — ``(세션 기본 언어, 사본)``. ``locale`` 이 없거나 같으면 그대로다.

    **답 언어는 턴마다 질문 언어를 따른다**(2026-11-11 사용자 결정 · `question_locale`). 시스템 프롬프트·재시도
    안내·이력 자르기 문구·메모리 조회가 모두 `session.locale` 을 읽으므로 사본 하나로 이 턴 전체가 바뀐다.
    세션 `locale` 은 **기본값으로만** 남는다 — 커밋할 때 되돌린다(`_keep_locale`)"""
    if locale not in ("ko", "ja") or locale == session.locale:
        return None, session
    return session.locale, replace(session, locale=locale)


def _with_question(updated: Session, question: str) -> Session:
    """방금 들어간 user 이력 항목에 표시용 질문을 단다 — 다음 턴 이력은 원문 대신 이 질문을 싣는다(ADR-041)."""
    state = list(updated.turn_state)
    for index in range(len(state) - 1, -1, -1):
        if state[index].get("role") == "user":
            state[index] = {**state[index], "question": question}
            return replace(updated, turn_state=tuple(state))
    return updated


def _keep_locale(updated: Session, base: str | None) -> Session:
    """턴 언어로 바꾼 사본을 커밋할 때 세션 기본 언어로 되돌린다 — 다음 턴이 이 턴의 말에 끌려가지 않게."""
    return updated if base is None or updated.locale == base else replace(updated, locale=base)
from datalens.observability import bind_request_id, reset_request_id


class Agent(Protocol):
    async def run(
        self,
        session: Session,
        message: str,
        deadline: float,
        event_sink: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        hints: str | None = None,
        mode: Mode = "agent",
    ) -> AgentResult: ...


def _think_of(result: Any) -> dict[str, Any]:
    """질문이 think 를 정한 턴만 — 켰는지 · 생각한 시간과 글자 수 · 끄고 다시 답했는지(ADR-048)."""
    record = getattr(result, "think", None)
    return {"think": record} if record else {}


class ChatApplicationService:
    def __init__(
        self,
        sessions: SessionService,
        agent: Agent,
        memory: MemoryService | None = None,
        runtime: RuntimeConfig | None = None,
        turn_log: TurnLog | None = None,
    ) -> None:
        self._sessions = sessions
        self._agent = agent
        self._memory = memory
        self._runtime = runtime
        self._turn_log = turn_log
        # 진행 중인 실제 턴(request_id → 시작 시각). 프롬프트 실험은 이것이 비었을 때만 모델을 쓴다(사용자 질의 우선)
        self._active: dict[str, tuple[float, str]] = {}

    def active_turns(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        return [{"request_id": rid, "mode": mode, "elapsed_s": round(now - began, 1)}
                for rid, (began, mode) in list(self._active.items())]

    async def handle(
        self, session: Session, message: str, request_id: str, deadline: float, mode: Mode = "agent",
        locale: str | None = None,
        display_question: str | None = None,
        think: bool | None = None,
    ) -> dict:
        started = time.monotonic()
        self._active[request_id] = (started, mode)
        try:
            base, session = _turn_session(session, locale)
            return await self._handle(session, message, request_id, deadline, mode, started, base, display_question, think)
        finally:
            self._active.pop(request_id, None)

    async def _handle(
        self, session: Session, message: str, request_id: str, deadline: float, mode: Mode, started: float,
        base_locale: str | None = None,
        display_question: str | None = None,
        think: bool | None = None,
    ) -> dict:
        context = bind_request_id(request_id)
        received, style = message, None
        if mode == "evidence" and self._runtime is not None:
            # graphio `[답변 형식]` 구역만 화면 설정으로 바꿔 끼운다. 기록의 받은 원문은 바꾸기 전 것이다
            message, style = answer_style.apply(message, self._runtime.answer_style())
        recall = await self._recall(session, message, mode)
        try:
            result = await self._agent.run(session, message, deadline, hints=render_hints(recall), **self._mode_kwargs(mode, think))
        except Exception:
            self._feedback(recall, succeeded=False)
            raise
        finally:
            reset_request_id(context)
        await self._remember(session, message, recall, result, mode)
        question = display_question or question_of(received)
        committed = self._sessions.commit(_with_question(_keep_locale(result.updated_session, base_locale), question))
        self._converse(committed, request_id, mode, session.locale, question, message, result)
        self._record(mode, result, started, committed.session_id, message, received, style, session.locale)
        logging.getLogger("datalens.agent").info(
            "agent_turn_completed",
            extra={
                "request_id": request_id,
                "session_id": committed.session_id,
                "operation": "agent_turn",
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "status": "completed",
                "tool_call_count": result.tool_calls,
            },
        )
        return {
            "request_id": request_id,
            "session_id": committed.session_id,
            "mode": mode,
            "status": "completed",
            "answer": result.answer,
            "datasets": [dataset.public() for dataset in result.datasets],
            "warnings": list(result.warnings),
            "metadata": {
                "duration_ms": int((time.monotonic() - started) * 1000),
                "tool_calls": result.tool_calls,
                "recovery_count": result.recovery_count,
                "stop_reason": "completed",
                "memory": recall.public() if recall else None,
                "grounding": result.grounding,
                # 프롬프트가 컨텍스트 창에 들어갔는지. status != "ok"면 모델이 증거의
                # 일부를 못 봤다는 뜻이고, 답변의 "확인할 수 없다"는 그 결과일 수 있다.
                "context": result.context,
                # 이번 턴에 실은 것(모드·맥락 구성·파라미터·도구 수·이력 항목 수).
                "profile": result.profile,
                **_think_of(result),
            },
            "error": None,
        }

    async def handle_stream(
        self,
        session: Session,
        message: str,
        request_id: str,
        deadline: float,
        event_sink: Callable[[str, dict[str, Any]], Awaitable[None]],
        mode: Mode = "agent",
        locale: str | None = None,
        display_question: str | None = None,
        think: bool | None = None,
    ) -> dict:
        started = time.monotonic()
        self._active[request_id] = (started, mode)
        try:
            base, session = _turn_session(session, locale)
            return await self._handle_stream(session, message, request_id, deadline, event_sink, mode, started, base,
                                             display_question, think)
        finally:
            self._active.pop(request_id, None)

    async def _handle_stream(
        self,
        session: Session,
        message: str,
        request_id: str,
        deadline: float,
        event_sink: Callable[[str, dict[str, Any]], Awaitable[None]],
        mode: Mode,
        started: float,
        base_locale: str | None = None,
        display_question: str | None = None,
        think: bool | None = None,
    ) -> dict:
        context = bind_request_id(request_id)

        async def sink(event: str, data: dict[str, Any]) -> None:
            # QueryForge 세션은 턴 커밋 전에 바인딩해야 dataset 조회가 404가 되지 않는다.
            if event == QUERYFORGE_SESSION_EVENT:
                application_session_id = data.get("application_session_id")
                if application_session_id:
                    self._sessions.bind_queryforge_session(session.session_id, application_session_id)
                return
            await event_sink(event, data)

        recall = await self._recall(session, message, mode)
        if recall:
            # 무엇을 근거로 지름길을 탔는지 사용자가 볼 수 있어야 한다.
            await event_sink("memory", recall.public())
        try:
            result = await self._agent.run(session, message, deadline, sink, render_hints(recall), **self._mode_kwargs(mode, think))
        except Exception:
            self._feedback(recall, succeeded=False)
            raise
        finally:
            reset_request_id(context)
        await self._remember(session, message, recall, result, mode)
        question = display_question or question_of(message)
        committed = self._sessions.commit(_with_question(_keep_locale(result.updated_session, base_locale), question))
        self._converse(committed, request_id, mode, session.locale, question, message, result)
        self._record(mode, result, started, committed.session_id, message, locale=session.locale)
        duration_ms = int((time.monotonic() - started) * 1000)
        logging.getLogger("datalens.agent").info(
            "agent_turn_completed",
            extra={
                "request_id": request_id,
                "session_id": committed.session_id,
                "operation": "agent_turn",
                "elapsed_ms": duration_ms,
                "status": "completed",
                "tool_call_count": result.tool_calls,
            },
        )
        return {
            "status": "completed",
            "session_id": committed.session_id,
            "mode": mode,
            # JSON 응답과 달리 스트림에는 최종 본문이 없다. QF_EMPTY_RANGE 같은
            # 상류 경고가 사용자에게 닿는 유일한 통로가 done 이벤트다.
            "warnings": list(result.warnings),
            "metadata": {
                "duration_ms": duration_ms,
                "tool_calls": result.tool_calls,
                "recovery_count": result.recovery_count,
                "stop_reason": "completed",
                "memory": recall.public() if recall else None,
                "grounding": result.grounding,
                # 프롬프트가 컨텍스트 창에 들어갔는지. status != "ok"면 모델이 증거의
                # 일부를 못 봤다는 뜻이고, 답변의 "확인할 수 없다"는 그 결과일 수 있다.
                "context": result.context,
                "profile": result.profile,
                **_think_of(result),
            },
        }

    def _converse(
        self, session: Session, request_id: str, mode: Mode, locale: str, question: str, sent: str, result: AgentResult
    ) -> None:
        """끝난 턴을 대화 기록에 남긴다(ADR-038). 화면에는 graphio 포장이 아니라 표시용 질문을 보인다.

        ``sent``(모델에 보낸 원문)와 ``result.answer`` 는 실행 상태 turn_state 에 들어간 값과 같다 — 되살릴 때 이력이 된다."""
        record = getattr(self._sessions, "record_turn", None)
        if record is None:
            return
        record(
            session,
            request_id=request_id,
            mode=mode,
            locale=locale,
            question=question,
            answer=result.answer,
            warnings=[str(w.get("code")) if isinstance(w, dict) else str(w) for w in result.warnings or ()],
            datasets=[{"dataset_id": d.dataset_id, "row_count": d.row_count} for d in result.datasets],
            user_content=sent,
            model_answer=result.answer,
        )

    @staticmethod
    def _mode_kwargs(mode: Mode, think: bool | None = None) -> dict[str, Any]:
        # agent 는 예전 호출 모양 그대로 부른다 — mode 인자를 모르는 Agent 구현도 그대로 돈다.
        return {**({} if mode == "agent" else {"mode": mode}), **({} if think is None else {"think": think})}

    def _record(
        self,
        mode: Mode,
        result: AgentResult,
        started: float,
        session_id: str = "",
        message: str = "",
        received: str | None = None,
        style: dict[str, Any] | None = None,
        locale: str | None = None,
    ) -> None:
        at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        duration_ms = int((time.monotonic() - started) * 1000)
        if self._runtime is not None:
            self._runtime.record_turn(
                mode,
                {
                    "at": at,
                    "duration_ms": duration_ms,
                    "tool_calls": result.tool_calls,
                    "answer_chars": len(result.answer),
                    "context": result.context,
                    "profile": result.profile,
                },
            )
        if self._turn_log is None:
            return
        raw = result.trace or {}
        usage = raw.get("usage")
        sent = None
        if raw:
            sent = blocks(raw["messages"], raw["tools"], raw["base_len"], getattr(usage, "prompt_tokens", None))
        profile = result.profile or {}
        context = profile.get("context") or {}
        params = profile.get("params") or {}
        context_info = result.context or {}
        row = {
            "at": at,
            "mode": mode,
            "session_id": session_id,
            # 효과 비교의 열 — 설정이 바뀐 지점을 화면이 이 묶음의 차이로 찾는다.
            "settings": {
                "system_prompt": context.get("system_prompt"),
                "tools": context.get("tools"),
                "history_items": context.get("history_items"),
                "temperature": params.get("temperature"),
                "repeat_penalty": params.get("repeat_penalty"),
                "num_predict": params.get("num_predict"),
                "num_ctx": params.get("num_ctx"),
                "think": params.get("think"),
                "keep_alive": params.get("keep_alive"),
            },
            "result": {
                "prompt_chars": sent["total_chars"] if sent else context_info.get("prompt_chars"),
                "prompt_tokens": context_info.get("prompt_tokens"),
                "completion_tokens": getattr(usage, "completion_tokens", None),
                "duration_ms": duration_ms,
                "tool_calls": result.tool_calls,
                "context_status": context_info.get("status"),
                "stop_reason": raw.get("stop_reason"),
                "answer_chars": len(result.answer),
                "history_used": profile.get("history_used"),
                **_think_of(result),
                # Ollama 단계별 시간 — load 가 크면 모델을 다시 올린 것이다(keep_alive 판단 근거).
                **(usage.timings() if usage is not None and hasattr(usage, "timings") else {"load_ms": None, "prompt_eval_ms": None, "eval_ms": None}),
            },
        }
        trace = None
        if sent is not None:
            trace = {
                "at": at,
                "mode": mode,
                "session_id": session_id,
                "question_chars": len(message),
                # 프롬프트 실험이 같은 언어로 다시 돌리려면 필요하다(지시문·단위가 언어별이다)
                "locale": locale,
                "sent": sent,
                "response": {
                    "answer": result.answer,
                    "completion_tokens": getattr(usage, "completion_tokens", None),
                    "stop_reason": raw.get("stop_reason"),
                    "duration_ms": duration_ms,
                    "tool_calls": result.tool_calls,
                    # 강제 조회·실패 같은 경고 — 실험 비교에서 "무엇이 달라졌나"의 한 칸이다
                    "warnings": list(result.warnings),
                    "load_ms": row["result"]["load_ms"],
                    "prompt_eval_ms": row["result"]["prompt_eval_ms"],
                    "eval_ms": row["result"]["eval_ms"],
                    # 본문도 도구 호출도 없던 생성의 진단(원문·사고 앞 500자 · 청크 수) — 있을 때만
                    **({"empty_outputs": raw["empty_outputs"]} if raw.get("empty_outputs") else {}),
                    # 도구 0회 답의 근거 없는 수치로 한 번 다시 생성했다(첫 답 앞부분 · 걸린 수치)
                    **({"unbacked_retry": raw["unbacked_retry"]} if raw.get("unbacked_retry") else {}),
                    # 질문과 어긋나 되물은 조회 · 표의 칸이 바뀌어 다시 쓴 답(ADR-044)
                    **({"query_check": raw["query_check"]} if raw.get("query_check") else {}),
                    **({"table_retry": raw["table_retry"]} if raw.get("table_retry") else {}),
                },
                "settings": row["settings"],
            }
            if mode == "evidence":
                trace["received"] = message if received is None else received
                trace["style"] = style
        self._turn_log.add(mode, trace, row)

    def _memory_on(self, mode: Mode) -> bool:
        if self._memory is None:
            return False
        if self._runtime is None:
            return mode == "agent"
        return self._runtime.profile(mode).memory

    async def _recall(self, session: Session, message: str, mode: Mode = "agent") -> Recall:
        if not self._memory_on(mode):
            return Recall()
        return await self._memory.recall(message, session.locale)

    async def _remember(
        self, session: Session, message: str, recall: Recall, result: AgentResult, mode: Mode = "agent"
    ) -> None:
        # 증거 전용 턴은 조회 계획이 없다. 빈 계획을 "성공한 레시피"로 학습시키면 안 된다.
        if not self._memory_on(mode):
            return
        self._feedback(recall, succeeded=True)
        await self._memory.record_success(message, session.locale, plan_from_events(result.plan))

    def _feedback(self, recall: Recall, *, succeeded: bool) -> None:
        if self._memory is not None:
            self._memory.record_reuse(recall, succeeded=succeeded)
