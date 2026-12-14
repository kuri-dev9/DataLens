from __future__ import annotations

import asyncio
from collections import deque
import time
from datetime import UTC, datetime
import logging
from typing import Any, Literal, Protocol

from datalens.application.runtime_config import HISTORY_STORE_LIMIT
from datalens.domain.session import Session
from datalens.ports.conversation_store import ConversationStore
from datalens.ports.session_store import SessionStore

LOG = logging.getLogger("datalens.session")
#: 보존 정리(대화 표)는 reap_expired 주기에 얹되 이 간격보다 자주 돌지 않는다 — reap_expired 는 요청마다 불린다
PRUNE_INTERVAL_SECONDS = 60.0


class SessionNotFound(LookupError):
    pass


class SessionBusy(RuntimeError):
    pass


class AgentNotReady(RuntimeError):
    pass


class SessionCleanup(Protocol):
    async def cleanup(self, session: Session) -> None: ...


class SessionService:
    """세션 = 대화(영속, ``conversations``) + 실행 상태(메모리·유휴 TTL, ``store``) — ADR-038.

    ``conversations`` 가 None 이면(DATALENS_CONVERSATION_STORE=memory) 예전 동작과 같다: 만료·재시작에 대화까지 사라진다.
    """

    def __init__(
        self,
        store: SessionStore,
        cleanup: SessionCleanup | None = None,
        conversations: ConversationStore | None = None,
    ) -> None:
        self._store = store
        self._cleanup = cleanup
        self._conversations = conversations
        self._shutdown = False
        self._pruned_at: float | None = None
        # DELETE 된 id — 진행 중이던 턴이 끝나며 대화를 다시 기록하지 않게 한다(id 는 다시 쓰이지 않는다)
        self._deleted: deque[str] = deque(maxlen=1024)

    @property
    def conversations(self) -> ConversationStore | None:
        return self._conversations

    def create(
        self,
        now: datetime | None = None,
        *,
        locale: Literal["ko", "ja"] | None = None,
        client_ref: str | None = None,
    ) -> Session:
        conversations = self._conversations
        if conversations is None:
            if client_ref is None:
                return self._store.create(now, locale=locale)
            return self._store.create(now, locale=locale, client_ref=client_ref)
        session = self._store.create(
            now, locale=locale, client_ref=client_ref, taken=self._taken
        )
        try:
            conversations.create(session.session_id, session.locale, session.created_at, client_ref)
        except Exception:  # noqa: BLE001 — 대화 기록 실패가 세션 생성을 막지 않는다(턴 저장 때 다시 만든다)
            LOG.warning("conversation_store_failed", extra={"session_id": session.session_id,
                                                            "operation": "conversation_create", "status": "failed"})
        return session

    def _taken(self, session_id: str) -> bool:
        """대화 기록에 이미 있는 id 인가 — 기록을 못 읽으면 없는 것으로 본다(세션 생성을 막지 않는다)."""
        try:
            return self._conversations is not None and self._conversations.get(session_id) is not None
        except Exception:  # noqa: BLE001
            LOG.warning("conversation_store_failed", extra={"session_id": session_id,
                                                            "operation": "conversation_taken", "status": "failed"})
            return False

    def require(self, session_id: str, now: datetime | None = None) -> Session:
        # 되살리지 않는다 — dataset·미리보기 GET 이 되살리면 다음 질문의 metadata.resumed 가 빠진다(리뷰 2026-12-14).
        # 되살리기는 질문 경로(`resume_if_needed` → `begin_turn`)만 한다.
        session = self._store.get(session_id, now)
        if session is None:
            raise SessionNotFound(session_id)
        return session

    def resume_if_needed(self, session_id: str, now: datetime | None = None) -> bool:
        """실행 상태가 없고 대화가 있으면 되살린다. 이번 호출이 되살렸으면 True(응답 ``metadata.resumed``)."""
        if self._store.get(session_id, now) is not None:
            return False
        return self._resume(session_id, now) is not None

    def _resume(self, session_id: str, now: datetime | None = None) -> Session | None:
        if self._conversations is None:
            return None
        try:
            conversation = self._conversations.get(session_id)
            if conversation is None:
                return None
            history = self._conversations.history(session_id, HISTORY_STORE_LIMIT)
            created_at = self._conversations.created_at_of(conversation)
        except Exception:  # noqa: BLE001 — 기록을 못 읽으면 예전처럼 없는 세션이다
            LOG.warning("conversation_store_failed", extra={"session_id": session_id,
                                                            "operation": "conversation_resume", "status": "failed"})
            return None
        locale = conversation["locale"] if conversation["locale"] in ("ko", "ja") else "ko"
        session = self._store.restore(
            session_id,
            created_at=created_at,
            locale=locale,
            client_ref=conversation.get("client_ref"),
            turn_state=history,
            now=now,
        )
        if session is not None:
            LOG.info("session_resumed", extra={"session_id": session_id, "operation": "session_resume",
                                               "status": "completed", "history_items": len(history)})
        return session

    def is_live(self, session_id: str, now: datetime | None = None) -> bool:
        """실행 상태가 메모리에 살아 있나 — 대화 목록의 status(active/idle)."""
        return self._store.get(session_id, now) is not None

    def record_turn(
        self,
        session: Session,
        *,
        request_id: str,
        mode: str,
        locale: str | None,
        question: str,
        answer: str,
        warnings: list[str],
        datasets: list[dict[str, Any]],
        user_content: str,
        model_answer: str,
        now: datetime | None = None,
    ) -> int | None:
        """끝난 턴을 대화에 남긴다. 대화 저장이 꺼져 있거나 실패하면 None — 턴 응답은 막지 않는다."""
        if self._conversations is None or session.session_id in self._deleted:
            return None
        try:
            return self._conversations.append_turn(
                session.session_id,
                at=now or datetime.now(UTC),
                request_id=request_id,
                mode=mode,
                locale=locale,
                question=question,
                answer=answer,
                warnings=warnings,
                datasets=datasets,
                user_content=user_content,
                model_answer=model_answer,
                conversation={"locale": session.locale, "created_at": session.created_at,
                              "client_ref": session.client_ref},
            )
        except Exception:  # noqa: BLE001
            LOG.warning("conversation_store_failed", extra={"session_id": session.session_id,
                                                            "operation": "conversation_turn", "status": "failed"})
            return None

    def attach_verdict(self, session_id: str, final: str, now: datetime | None = None) -> int | None:
        if self._conversations is None:
            return None
        return self._conversations.attach_verdict(session_id, final, now or datetime.now(UTC))

    def begin_turn(self, session_id: str, now: datetime | None = None) -> Session:
        if self._store.get(session_id, now) is None:
            self._resume(session_id, now)       # 보통은 앞서 resume_if_needed 가 했다 — 여기선 안전망
        self.require(session_id, now)
        session = self._store.try_begin_turn(session_id, now)
        if session is None:
            raise SessionBusy(session_id)
        return session

    def end_turn(self, session_id: str) -> None:
        self._store.end_turn(session_id)

    def touch(self, session_id: str, now: datetime | None = None) -> Session:
        session = self._store.touch(session_id, now)
        if session is None:
            raise SessionNotFound(session_id)
        return session

    def bind_queryforge_session(self, session_id: str, queryforge_session_id: str) -> Session:
        session = self.require(session_id).with_queryforge_session(queryforge_session_id)
        return self._store.update(session)

    def commit(self, session: Session) -> Session:
        return self._store.update(session)

    async def delete(self, session_id: str) -> None:
        # 명시적 삭제는 대화 행까지 지운다(ADR-038) — 실행 상태 정리보다 먼저, 실패해도 이어서.
        # 반납을 기다리는 사이 끝난 진행 중 턴이 append_turn 으로 대화 행을 다시 만들지 않게 먼저 표시한다(리뷰 2026-12-14).
        self._deleted.append(session_id)
        if self._conversations is not None:
            try:
                self._conversations.delete(session_id)
            except Exception:  # noqa: BLE001
                LOG.warning("conversation_store_failed", extra={"session_id": session_id,
                                                                "operation": "conversation_delete", "status": "failed"})
        session = self._store.get(session_id)
        if session is None:
            session = next(
                (item for item in self._store.expired() if item.session_id == session_id), None
            )
            if session is None:
                self._store.delete(session_id)
                return
        await self._cleanup_then_delete(session)

    async def reap_expired(self, now: datetime | None = None) -> int:
        # 유휴 만료는 실행 상태(QueryForge 세션·메모리)만 거둔다. 대화 행은 남는다(ADR-038)
        expired = self._store.expired(now)
        for session in expired:
            await self._cleanup_then_delete(session)
        self._prune_conversations(now)
        return len(expired)

    def _prune_conversations(self, now: datetime | None = None, *, force: bool = False) -> int:
        if self._conversations is None:
            return 0
        tick = time.monotonic()
        if not force and self._pruned_at is not None and tick - self._pruned_at < PRUNE_INTERVAL_SECONDS:
            return 0
        self._pruned_at = tick
        try:
            keep = {session.session_id for session in self._store.all()}
            removed = self._conversations.prune(now or datetime.now(UTC), keep)
        except Exception:  # noqa: BLE001
            LOG.warning("conversation_store_failed", extra={"operation": "conversation_prune", "status": "failed"})
            return 0
        if removed:
            LOG.info("conversations_pruned", extra={"operation": "conversation_prune", "status": "completed",
                                                    "removed": removed})
        return removed

    async def shutdown_cleanup(self) -> int:
        if self._shutdown:
            return 0
        self._shutdown = True
        sessions = self._store.all()
        await asyncio.gather(*(self._cleanup_then_delete(session) for session in sessions))
        return len(sessions)

    async def _cleanup_then_delete(self, session: Session) -> None:
        try:
            if self._cleanup is not None:
                await self._cleanup.cleanup(session)
        except Exception:
            LOG.warning(
                "session_cleanup_failed",
                extra={
                    "session_id": session.session_id,
                    "operation": "queryforge_session_release",
                    "status": "failed",
                    "error_code": "DL_SESSION_CLEANUP_FAILED",
                },
            )
        finally:
            self._store.delete(session.session_id)


class UnavailableMessageHandler:
    async def handle(self, session: Session, message: str, request_id: str, deadline: float) -> dict:
        raise AgentNotReady("Agent dependency is not available in Foundation stage")
