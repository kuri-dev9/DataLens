"""대화 영속화 — memory.sqlite3 의 conversations · conversation_turns (ADR-038, 2026-12-14).

세션은 두 층이다. **대화**(session_id·locale·client_ref·만든 시각·턴들)는 이 표에 남고, **실행 상태**
(QueryForge 세션·데이터셋 계보·active_*·진행 중 턴)는 지금처럼 프로세스 메모리 + 유휴 TTL 이다.
유휴 만료·재시작은 실행 상태만 거둔다. 같은 session_id 로 질문이 오면 이 표에서 이력을 다시 채운다.

턴 한 행에 두 갈래를 둔다.
  화면 복원용  question(표시용 질문 — graphio 포장에서 뽑은 것) · answer(사용자에게 간 최종 답, evidence 는
               graphio 판정 final 로 갱신) · mode · warnings(코드) · datasets(id·row_count)
  이력 재구성용 user_content(모델에 보낸 원문) · model_answer(모델이 낸 답 — 실행 상태 turn_state 와 같은 값)

기존 표(evidence_turns·agent_traces·lab_runs·recipes·glossary)는 건드리지 않는다. 같은 파일을 쓰되 연결은 따로다.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

RETENTION_DAYS = 30
MAX_CONVERSATIONS = 2000
#: 목록에 싣는 첫 질문 앞부분 길이
FIRST_QUESTION_CHARS = 120

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    session_id TEXT PRIMARY KEY,
    locale TEXT NOT NULL,
    client_ref TEXT,
    created_at TEXT NOT NULL,
    last_turn_at TEXT,
    turn_count INTEGER NOT NULL DEFAULT 0,
    first_question TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS conversations_client_ref ON conversations(client_ref, created_at);
CREATE INDEX IF NOT EXISTS conversations_recent ON conversations(last_turn_at, created_at);
CREATE TABLE IF NOT EXISTS conversation_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    at TEXT NOT NULL,
    request_id TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL,
    locale TEXT,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    warnings TEXT NOT NULL DEFAULT '[]',
    datasets TEXT NOT NULL DEFAULT '[]',
    user_content TEXT NOT NULL,
    model_answer TEXT NOT NULL,
    verdict_at TEXT,
    UNIQUE(session_id, seq)
);
"""


def _iso(value: datetime) -> str:
    # 자릿수를 고정한다 — 문자열 비교로 시각 순서를 가린다(보존 정리·최근 순)
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class SqliteConversationStore:
    def __init__(
        self,
        path: str | Path,
        *,
        retention_days: int = RETENTION_DAYS,
        max_conversations: int = MAX_CONVERSATIONS,
    ) -> None:
        if retention_days <= 0 or max_conversations <= 0:
            raise ValueError("retention_days and max_conversations must be positive")
        self._retention = timedelta(days=retention_days)
        self._max = max_conversations
        self._path = Path(path)
        if str(self._path) != ":memory:":
            self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._connection = sqlite3.connect(str(self._path), check_same_thread=False, timeout=5.0)
        self._connection.row_factory = sqlite3.Row
        # 같은 파일을 SqliteTurnStore·SqliteMemoryStore 도 연다 — WAL 이면 읽기가 쓰기를 막지 않는다
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.executescript(SCHEMA)
        self._connection.commit()

    def __repr__(self) -> str:
        return f"SqliteConversationStore(path={str(self._path)!r})"

    # ── 대화 ──────────────────────────────────────────────────────────────
    def create(self, session_id: str, locale: str, created_at: datetime, client_ref: str | None = None) -> None:
        with self._lock:
            self._connection.execute(
                "INSERT OR IGNORE INTO conversations (session_id, locale, client_ref, created_at) VALUES (?, ?, ?, ?)",
                (session_id, locale, client_ref, _iso(created_at)),
            )
            self._connection.commit()

    def get(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute("SELECT * FROM conversations WHERE session_id = ?", (session_id,)).fetchone()
        return None if row is None else self._public(row)

    def list(self, client_ref: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """최근 순(마지막 턴 시각, 턴이 없으면 만든 시각). client_ref 를 주면 그 값과 정확히 같은 것만."""
        sql = "SELECT * FROM conversations"
        args: list[Any] = []
        if client_ref is not None:
            sql += " WHERE client_ref = ?"
            args.append(client_ref)
        sql += " ORDER BY COALESCE(last_turn_at, created_at) DESC, rowid DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._connection.execute(sql, args).fetchall()
        return [self._public(row) for row in rows]

    def delete(self, session_id: str) -> bool:
        with self._lock:
            cursor = self._connection.execute("DELETE FROM conversations WHERE session_id = ?", (session_id,))
            self._connection.execute("DELETE FROM conversation_turns WHERE session_id = ?", (session_id,))
            self._connection.commit()
        return cursor.rowcount > 0

    # ── 턴 ────────────────────────────────────────────────────────────────
    def append_turn(
        self,
        session_id: str,
        *,
        at: datetime,
        request_id: str,
        mode: str,
        locale: str | None,
        question: str,
        answer: str,
        warnings: list[str],
        datasets: list[dict[str, Any]],
        user_content: str,
        model_answer: str,
        conversation: dict[str, Any],
    ) -> int:
        """턴 한 개를 덧붙이고 seq 를 돌려준다. 대화 행이 없으면(보존 정리로 지워진 뒤 실행 상태만 남은 경우 등)
        ``conversation``(locale·created_at·client_ref)으로 다시 만든다."""
        stamp = _iso(at)
        with self._lock:
            self._connection.execute(
                "INSERT OR IGNORE INTO conversations (session_id, locale, client_ref, created_at) VALUES (?, ?, ?, ?)",
                (session_id, conversation["locale"], conversation.get("client_ref"), _iso(conversation["created_at"])),
            )
            seq = self._connection.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM conversation_turns WHERE session_id = ?", (session_id,)
            ).fetchone()[0]
            self._connection.execute(
                "INSERT INTO conversation_turns (session_id, seq, at, request_id, mode, locale, question, answer,"
                " warnings, datasets, user_content, model_answer) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, seq, stamp, request_id, mode, locale, question, answer,
                 json.dumps(warnings, ensure_ascii=False), json.dumps(datasets, ensure_ascii=False),
                 user_content, model_answer),
            )
            self._connection.execute(
                "UPDATE conversations SET last_turn_at = ?, turn_count = turn_count + 1,"
                " first_question = CASE WHEN first_question = '' THEN ? ELSE first_question END"
                " WHERE session_id = ?",
                (stamp, question[:FIRST_QUESTION_CHARS], session_id),
            )
            self._connection.commit()
        return int(seq)

    def turns(self, session_id: str, after: int = 0, limit: int = 50) -> list[dict[str, Any]]:
        """화면 복원용 턴 — 모델 원문(user_content·model_answer)은 싣지 않는다."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT seq, at, request_id, mode, locale, question, answer, warnings, datasets, verdict_at"
                " FROM conversation_turns WHERE session_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                (session_id, after, limit),
            ).fetchall()
        return [
            {**dict(row), "warnings": json.loads(row["warnings"]), "datasets": json.loads(row["datasets"])}
            for row in rows
        ]

    def history(self, session_id: str, limit: int) -> tuple[dict[str, str], ...]:
        """실행 상태 turn_state 모양({role, content}) — 최근 ``limit`` 항목(오래된 것부터).

        user 항목에는 표시용 질문(``question``)도 단다 — 되살린 뒤 이력에 질문만 싣는다(ADR-041)."""
        if limit <= 0:
            return ()
        turns = (limit + 1) // 2
        with self._lock:
            rows = self._connection.execute(
                "SELECT user_content, model_answer, question FROM conversation_turns WHERE session_id = ?"
                " ORDER BY seq DESC LIMIT ?",
                (session_id, turns),
            ).fetchall()
        items: list[dict[str, str]] = []
        for row in reversed(rows):
            user = {"role": "user", "content": row["user_content"]}
            if row["question"]:
                user["question"] = row["question"]
            items.append(user)
            items.append({"role": "assistant", "content": row["model_answer"]})
        return tuple(items[-limit:])

    def attach_verdict(self, session_id: str, final: str, at: datetime) -> int | None:
        """graphio 판정의 final 을 그 대화의 가장 최근 evidence 턴 답으로 둔다. 그런 턴이 없으면 None."""
        with self._lock:
            row = self._connection.execute(
                "SELECT id, seq FROM conversation_turns WHERE session_id = ? AND mode = 'evidence'"
                " ORDER BY seq DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            self._connection.execute(
                "UPDATE conversation_turns SET answer = ?, verdict_at = ? WHERE id = ?", (final, _iso(at), row["id"])
            )
            self._connection.commit()
        return int(row["seq"])

    # ── 보존 ──────────────────────────────────────────────────────────────
    def prune(self, now: datetime, keep: set[str] | frozenset[str] = frozenset()) -> int:
        """보존 기간이 지난 것과 개수 상한을 넘는 오래된 것을 지운다. ``keep``(지금 실행 상태가 있는 대화)은 남긴다."""
        cutoff = _iso(now - self._retention)
        with self._lock:
            rows = self._connection.execute(
                "SELECT session_id, COALESCE(last_turn_at, created_at) AS last FROM conversations"
                " ORDER BY last DESC, rowid DESC"
            ).fetchall()
            doomed = [
                row["session_id"]
                for index, row in enumerate(rows)
                if row["session_id"] not in keep and (index >= self._max or row["last"] < cutoff)
            ]
            for session_id in doomed:
                self._connection.execute("DELETE FROM conversations WHERE session_id = ?", (session_id,))
                self._connection.execute("DELETE FROM conversation_turns WHERE session_id = ?", (session_id,))
            if doomed:
                self._connection.commit()
        return len(doomed)

    @staticmethod
    def _public(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "session_id": row["session_id"],
            "client_ref": row["client_ref"],
            "locale": row["locale"],
            "created_at": row["created_at"],
            "last_turn_at": row["last_turn_at"],
            "turn_count": row["turn_count"],
            "first_question": row["first_question"],
        }

    @staticmethod
    def created_at_of(conversation: dict[str, Any]) -> datetime:
        return _parse(conversation["created_at"])

    def close(self) -> None:
        self._connection.close()
