"""ADR-038 대화 영속화 — 인수 기준 CONV-AC-1~10.

대화(SQLite)와 실행 상태(메모리·유휴 TTL)의 수명을 나눈다. 유휴 만료·재시작은 실행 상태만 거두고, 같은
session_id 로 온 질문은 대화 기록에서 이력을 다시 채워 되살린다(데이터셋 계보는 비운다).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import anyio
import pytest
from starlette.testclient import TestClient

from conftest import ReadyProbe
from datalens.api.app import build_app
from datalens.application.agent import AgentResult, BoundedAgent, DatasetReference
from datalens.application.chat import ChatApplicationService
from datalens.application.sessions import SessionNotFound, SessionService
from datalens.domain.session import Session
from datalens.infrastructure.session_store import InMemorySessionStore
from datalens.application.runtime_config import HISTORY_STORE_LIMIT
from datalens.infrastructure.sqlite_conversations import SqliteConversationStore

HEADERS = {"x-api-key": "data-secret"}

#: graphio 포장 메시지 — 지시·증거팩 사이에 실제 질문이 있고 뒤에 꼬리 문구가 붙는다
WRAPPED = (
    "너는 장애 분석 보조다. 아래 증거만 근거로 답하라.\n"
    + "증거팩:\n" + json.dumps({"evidence": [{"id": f"EV-{i:02d}", "data": "x" * 200} for i in range(40)]})
    + "\n\n[질문] 어제 서울 접속 성공률이 왜 떨어졌나요?\n\n반드시 지킬 것: 증거에 없는 수치를 쓰지 마라."
)


class Cleanup:
    def __init__(self) -> None:
        self.released: list[str | None] = []

    async def cleanup(self, session) -> None:
        self.released.append(session.queryforge_session_id)


def _context_builder() -> BoundedAgent:
    class P:
        async def complete(self, *a, **k):  # pragma: no cover — 쓰지 않는다
            return None

    class Q:
        async def discover_tools(self, timeout_seconds=None):
            return ()

    return BoundedAgent(P(), Q(), max_tool_calls=2, recovery_budget=1)


class RecordingAgent:
    """실제 BoundedAgent 의 이력 갱신(_updated_session)·컨텍스트 조립(_context)을 그대로 쓰는 가짜 에이전트."""

    def __init__(self) -> None:
        self.seen: list = []  # (받은 세션, 모델에 실린 메시지들)
        self._builder = _context_builder()
        self.count = 0

    async def run(self, session, message, deadline, event_sink=None, hints=None, mode="agent"):
        self.count += 1
        messages = self._builder._context(session, message, None, self._builder.profile(mode))
        self.seen.append((session, messages))
        answer = f"답{self.count}: 성공률은 97.1% 입니다."
        dataset_id = f"ds_{self.count:09d}"
        updated = BoundedAgent._updated_session(
            session, message, answer, "Q" * 22,
            ({"dataset_id": dataset_id, "tool": "query", "row_count": 3},), "kpi_daily", None,
        )
        return AgentResult(
            answer,
            (DatasetReference(dataset_id, row_count=3),),
            ({"code": "QF_EMPTY_RANGE", "detail": "x"},) if self.count == 1 else (),
            1,
            0,
            updated,
        )


def wire(settings, db, *, conversations: bool = True, ttl: float = 60, max_conversations: int = 2000,
         retention_days: int = 30):
    store = InMemorySessionStore(ttl)
    conv = SqliteConversationStore(db, retention_days=retention_days, max_conversations=max_conversations) \
        if conversations else None
    cleanup = Cleanup()
    sessions = SessionService(store, cleanup, conv)
    agent = RecordingAgent()
    chat = ChatApplicationService(sessions, agent)
    app = build_app(settings, session_service=sessions, readiness=ReadyProbe(), message_handler=chat)
    return app, sessions, store, agent, cleanup


def create(client: TestClient, **body) -> str:
    response = client.post("/v1/sessions", headers=HEADERS, json=body)
    assert response.status_code == 201
    return response.json()["session_id"]


def ask(client: TestClient, session_id: str, message: str, headers: dict | None = None):
    return client.post(f"/v1/sessions/{session_id}/messages", headers=headers or HEADERS, json={"message": message})


def expire(sessions: SessionService) -> None:
    """유휴 TTL 이 지난 것처럼 실행 상태를 거둔다."""
    anyio.run(sessions.reap_expired, datetime.now(UTC) + timedelta(hours=2))


# ── CONV-AC-1 ────────────────────────────────────────────────────────────────
def test_conv_ac1_turn_leaves_conversation_and_turn_rows(settings, tmp_path) -> None:
    db = tmp_path / "memory.sqlite3"
    app, *_ = wire(settings, db)
    with TestClient(app) as client:
        sid = create(client)
        assert ask(client, sid, "어제 서울 접속 성공률은?").status_code == 200
    con = sqlite3.connect(db)
    conv = con.execute("SELECT session_id, turn_count, first_question, last_turn_at FROM conversations").fetchall()
    assert conv[0][0] == sid and conv[0][1] == 1 and conv[0][2] == "어제 서울 접속 성공률은?" and conv[0][3]
    turn = con.execute(
        "SELECT seq, mode, question, answer, warnings, datasets, user_content, model_answer, request_id"
        " FROM conversation_turns WHERE session_id = ?", (sid,)
    ).fetchone()
    assert turn[0] == 1 and turn[1] == "agent"
    assert turn[2] == "어제 서울 접속 성공률은?"
    assert turn[3] == "답1: 성공률은 97.1% 입니다." == turn[7]
    assert json.loads(turn[4]) == ["QF_EMPTY_RANGE"]
    assert json.loads(turn[5]) == [{"dataset_id": "ds_000000001", "row_count": 3}]
    assert turn[6] == "어제 서울 접속 성공률은?" and turn[8]
    # WAL 로 연다
    assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


# ── CONV-AC-2 ────────────────────────────────────────────────────────────────
def test_conv_ac2_idle_ttl_releases_queryforge_and_keeps_conversation(settings, tmp_path) -> None:
    app, sessions, store, _, cleanup = wire(settings, tmp_path / "m.sqlite3")
    with TestClient(app) as client:
        sid = create(client)
        ask(client, sid, "첫 질문")
        assert store.get(sid).queryforge_session_id == "Q" * 22
        assert client.get(f"/v1/sessions/{sid}", headers=HEADERS).json()["status"] == "active"
        expire(sessions)
        assert cleanup.released == ["Q" * 22]          # QueryForge 세션 반납
        assert store.all() == []                        # 실행 상태는 거뒀다
        meta = client.get(f"/v1/sessions/{sid}", headers=HEADERS)
        assert meta.status_code == 200
        assert meta.json()["status"] == "idle" and meta.json()["turn_count"] == 1
        turns = client.get(f"/v1/sessions/{sid}/turns", headers=HEADERS).json()["turns"]
        assert [t["question"] for t in turns] == ["첫 질문"]


# ── CONV-AC-3 · CONV-AC-4 ────────────────────────────────────────────────────
def test_conv_ac3_ac4_expired_session_resumes_with_history_and_empty_lineage(settings, tmp_path) -> None:
    app, sessions, store, agent, _ = wire(settings, tmp_path / "m.sqlite3")
    with TestClient(app) as client:
        sid = create(client)
        first = ask(client, sid, "첫 질문")
        assert "resumed" not in first.json()["metadata"]       # 되살리지 않은 턴은 예전 모양 그대로
        expire(sessions)
        response = ask(client, sid, "이어서 물어요")
        assert response.status_code == 200
        assert response.json()["metadata"]["resumed"] is True
        received, messages = agent.seen[-1]
        # CONV-AC-3: 이전 턴이 모델 이력에 실린다
        assert [item["content"] for item in received.turn_state] == ["첫 질문", "답1: 성공률은 97.1% 입니다."]
        history = [(m.role, m.content) for m in messages if m.role in ("user", "assistant")]
        assert history == [("user", "첫 질문"), ("assistant", "답1: 성공률은 97.1% 입니다."), ("user", "이어서 물어요")]
        # CONV-AC-4: 계보·active_*·QueryForge 세션은 비어 있고 컨텍스트에 다시 조회하라는 안내가 있다
        assert received.dataset_lineage == () and received.active_dataset_id is None
        assert received.active_table is None and received.queryforge_session_id is None
        context = next(m.content for m in messages if m.content.startswith("DataLens session context:"))
        state = json.loads(context.split(":", 1)[1])
        assert state["datasets"] == [] and "다시 조회" in state["resumed"]
        # 한 번 되살린 뒤 이어지는 턴에는 metadata.resumed 가 붙지 않는다
        assert "resumed" not in ask(client, sid, "또 물어요").json()["metadata"]
        assert len(client.get(f"/v1/sessions/{sid}/turns", headers=HEADERS).json()["turns"]) == 3


def test_conv_ac3_resumed_flag_in_sse_done_event(settings, tmp_path) -> None:
    app, sessions, *_ = wire(settings, tmp_path / "m.sqlite3")
    with TestClient(app) as client:
        sid = create(client)
        ask(client, sid, "첫 질문")
        expire(sessions)
        response = ask(client, sid, "이어서", headers={**HEADERS, "accept": "text/event-stream"})
    assert response.status_code == 200
    done = [block for block in response.text.split("\n\n") if block.startswith("event: done")]
    payload = json.loads(done[0].split("data: ", 1)[1])
    assert payload["metadata"]["resumed"] is True


def test_conv_ac3_resume_notice_in_japanese(tmp_path) -> None:
    builder = _context_builder()
    store = InMemorySessionStore(60)
    session = store.restore("dls_" + "j" * 24, created_at=datetime.now(UTC), locale="ja", client_ref=None,
                            turn_state=())
    context = next(m.content for m in builder._context(session, "続けて", None, builder.profile("agent"))
                   if m.content.startswith("DataLens session context:"))
    assert "改めて照会" in json.loads(context.split(":", 1)[1])["resumed"]


# ── CONV-AC-5 ────────────────────────────────────────────────────────────────
def test_conv_ac5_new_process_same_db_resumes(settings, tmp_path) -> None:
    db = tmp_path / "memory.sqlite3"
    app, *_ = wire(settings, db)
    with TestClient(app) as client:
        sid = create(client, client_ref="EVT-0abc12")
        ask(client, sid, "첫 질문")
        ask(client, sid, "두 번째 질문")
    # 새 앱 인스턴스(재시작) — 같은 DB 파일, 빈 메모리
    app2, _, store2, agent2, _ = wire(settings, db)
    with TestClient(app2) as client:
        assert store2.all() == []
        response = ask(client, sid, "재시작 뒤 질문")
        assert response.status_code == 200 and response.json()["metadata"]["resumed"] is True
        received, _ = agent2.seen[-1]
        assert [item["content"] for item in received.turn_state][::2] == ["첫 질문", "두 번째 질문"]
        assert received.dataset_lineage == () and received.queryforge_session_id is None
        assert received.client_ref == "EVT-0abc12"
        meta = client.get(f"/v1/sessions/{sid}", headers=HEADERS).json()
        assert meta["turn_count"] == 3 and meta["client_ref"] == "EVT-0abc12" and meta["status"] == "active"


def test_conv_ac5_resume_keeps_only_store_limit_items(settings, tmp_path) -> None:
    db = tmp_path / "m.sqlite3"
    conv = SqliteConversationStore(db)
    store = InMemorySessionStore(60)
    sessions = SessionService(store, None, conv)
    session = sessions.create()
    for i in range(30):
        sessions.record_turn(session, request_id=f"r{i}", mode="agent", locale="ko", question=f"q{i}",
                             answer=f"a{i}", warnings=[], datasets=[], user_content=f"q{i}", model_answer=f"a{i}")
    store.delete(session.session_id)
    assert sessions.resume_if_needed(session.session_id) is True
    resumed = sessions.require(session.session_id)
    assert len(resumed.turn_state) == HISTORY_STORE_LIMIT           # 40(ADR-041)
    assert resumed.turn_state[0]["content"] == "q10" and resumed.turn_state[-1]["content"] == "a29"
    assert resumed.turn_state[0]["question"] == "q10"               # 되살린 이력에도 표시용 질문(ADR-041)
    assert conv.get(session.session_id)["turn_count"] == 30        # 저장은 상한을 넘어도 남는다


# ── CONV-AC-6 ────────────────────────────────────────────────────────────────
def test_conv_ac6_delete_removes_conversation_everywhere(settings, tmp_path) -> None:
    app, sessions, *_ = wire(settings, tmp_path / "m.sqlite3")
    with TestClient(app) as client:
        sid = create(client, client_ref="IX0123456789abcd")
        ask(client, sid, "첫 질문")
        assert client.delete(f"/v1/sessions/{sid}", headers=HEADERS).status_code == 204
        listed = client.get("/v1/sessions", headers=HEADERS, params={"client_ref": "IX0123456789abcd"}).json()
        assert listed["sessions"] == []
        for path in (f"/v1/sessions/{sid}", f"/v1/sessions/{sid}/turns"):
            response = client.get(path, headers=HEADERS)
            assert response.status_code == 404 and response.json()["error"]["code"] == "DL_SESSION_NOT_FOUND"
        response = ask(client, sid, "다시")
        assert response.status_code == 404 and response.json()["error"]["code"] == "DL_SESSION_NOT_FOUND"


def test_conv_ac6_never_existed_is_not_found(settings, tmp_path) -> None:
    app, *_ = wire(settings, tmp_path / "m.sqlite3")
    with TestClient(app) as client:
        sid = "dls_" + "n" * 24
        assert ask(client, sid, "hi").json()["error"]["code"] == "DL_SESSION_NOT_FOUND"
        assert client.get(f"/v1/sessions/{sid}", headers=HEADERS).status_code == 404


# ── CONV-AC-7 ────────────────────────────────────────────────────────────────
def test_conv_ac7_list_by_client_ref_recent_first(settings, tmp_path) -> None:
    app, *_ = wire(settings, tmp_path / "m.sqlite3")
    with TestClient(app) as client:
        response = client.post("/v1/sessions", headers=HEADERS, json={"client_ref": "EVT-aaa111"})
        assert response.json()["client_ref"] == "EVT-aaa111"
        older = response.json()["session_id"]
        other = create(client, client_ref="EVT-bbb222")
        newer = create(client, client_ref="EVT-aaa111")
        plain = create(client)
        ask(client, older, "먼저 만든 대화의 질문")      # 마지막 턴이 가장 최근 → 맨 앞
        listed = client.get("/v1/sessions", headers=HEADERS, params={"client_ref": "EVT-aaa111"}).json()["sessions"]
        assert [row["session_id"] for row in listed] == [older, newer]
        assert listed[0]["first_question"] == "먼저 만든 대화의 질문" and listed[0]["turn_count"] == 1
        assert listed[0]["status"] == "active" and listed[0]["locale"] == "ko"
        everything = client.get("/v1/sessions", headers=HEADERS, params={"limit": 2}).json()["sessions"]
        assert len(everything) == 2 and everything[0]["session_id"] == older
        assert {other, plain} & {row["session_id"] for row in
                                 client.get("/v1/sessions", headers=HEADERS).json()["sessions"]} == {other, plain}
        too_long = client.post("/v1/sessions", headers=HEADERS, json={"client_ref": "x" * 129})
        assert too_long.status_code == 400 and too_long.json()["error"]["code"] == "DL_INVALID_REQUEST"
        bad_limit = client.get("/v1/sessions", headers=HEADERS, params={"limit": 0})
        assert bad_limit.status_code == 400
        assert client.get("/v1/sessions").status_code == 401


# ── CONV-AC-8 ────────────────────────────────────────────────────────────────
def test_conv_ac8_turns_show_display_question_not_wrapper(settings, tmp_path) -> None:
    app, *_ = wire(settings, tmp_path / "m.sqlite3")
    with TestClient(app) as client:
        sid = create(client)
        ask(client, sid, WRAPPED)
        page = client.get(f"/v1/sessions/{sid}/turns", headers=HEADERS).json()
    turn = page["turns"][0]
    assert turn["question"] == "어제 서울 접속 성공률이 왜 떨어졌나요?"
    assert "증거팩" not in json.dumps(page, ensure_ascii=False)
    assert set(turn) == {"seq", "at", "request_id", "mode", "locale", "question", "answer", "warnings",
                         "datasets", "verdict_at"}
    assert page["next_after"] is None


def test_conv_turns_pagination_and_verdict_final(settings, tmp_path) -> None:
    db = tmp_path / "m.sqlite3"
    conv = SqliteConversationStore(db)
    store = InMemorySessionStore(60)
    sessions = SessionService(store, None, conv)

    class Log:
        def attach_verdict(self, session_id, body, at):
            return None  # evidence 원문 기록이 밀려난 경우 — 대화 기록만 갱신된다

    app = build_app(settings, session_service=sessions, readiness=ReadyProbe(), turn_log=Log())
    session = sessions.create()
    for i, mode in enumerate(("agent", "evidence", "agent")):
        sessions.record_turn(session, request_id=f"r{i}", mode=mode, locale="ko", question=f"q{i}",
                             answer=f"raw{i}", warnings=[], datasets=[], user_content=f"q{i}", model_answer=f"raw{i}")
    with TestClient(app) as client:
        sid = session.session_id
        first = client.get(f"/v1/sessions/{sid}/turns", headers=HEADERS, params={"limit": 2}).json()
        assert [t["seq"] for t in first["turns"]] == [1, 2] and first["next_after"] == 2
        rest = client.get(f"/v1/sessions/{sid}/turns", headers=HEADERS, params={"after": 2}).json()
        assert [t["seq"] for t in rest["turns"]] == [3] and rest["next_after"] is None
        verdict = client.post(f"/v1/sessions/{sid}/verdict", headers=HEADERS,
                              json={"dropped": [{"text": "x", "reason": "y"}], "final": "판정 뒤 답"})
        assert verdict.status_code == 200 and verdict.json()["conversation_turn"] == 2
        turns = client.get(f"/v1/sessions/{sid}/turns", headers=HEADERS).json()["turns"]
    assert turns[1]["answer"] == "판정 뒤 답" and turns[1]["verdict_at"]
    assert turns[0]["answer"] == "raw0" and turns[2]["answer"] == "raw2"
    # 되살릴 때 이력은 모델이 낸 답 그대로다(실행 상태 turn_state 와 같은 값)
    assert conv.history(sid, 24)[3]["content"] == "raw1"


# ── CONV-AC-9 ────────────────────────────────────────────────────────────────
@pytest.mark.anyio
async def test_conv_ac9_retention_and_max_pruned_on_reap(tmp_path) -> None:
    now = datetime(2026, 12, 14, tzinfo=UTC)
    conv = SqliteConversationStore(tmp_path / "m.sqlite3", retention_days=30, max_conversations=3)
    store = InMemorySessionStore(60)
    sessions = SessionService(store, None, conv)
    old = sessions.create(now - timedelta(days=40))
    sessions.record_turn(old, request_id="r", mode="agent", locale="ko", question="옛 질문", answer="a",
                         warnings=[], datasets=[], user_content="옛 질문", model_answer="a", now=now - timedelta(days=31))
    ids = [sessions.create(now - timedelta(days=10 - i)).session_id for i in range(4)]
    store.expire(now + timedelta(days=1))     # 실행 상태는 모두 거둔 상태(유휴)
    await sessions.reap_expired(now)
    remaining = {row["session_id"] for row in conv.list(limit=100)}
    assert old.session_id not in remaining          # 보존 기간(30일) 초과
    assert remaining == set(ids[1:])                # 개수 상한 3 — 가장 오래된 것부터
    assert conv.turns(old.session_id) == []


@pytest.mark.anyio
async def test_conv_ac9_live_runtime_conversation_is_not_pruned(tmp_path) -> None:
    now = datetime.now(UTC)
    conv = SqliteConversationStore(tmp_path / "m.sqlite3", max_conversations=1)
    store = InMemorySessionStore(3600)
    sessions = SessionService(store, None, conv)
    live = sessions.create(now - timedelta(minutes=5))
    newer = sessions.create(now)
    store.delete(newer.session_id)
    await sessions.reap_expired(now)
    assert conv.get(live.session_id) is not None   # 실행 상태가 살아 있는 대화는 상한에 걸려도 남긴다


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# ── CONV-AC-10 ───────────────────────────────────────────────────────────────
def test_conv_ac10_memory_store_behaves_as_before(settings, tmp_path) -> None:
    app, sessions, store, agent, cleanup = wire(settings, tmp_path / "m.sqlite3", conversations=False)
    with TestClient(app) as client:
        created = client.post("/v1/sessions", headers=HEADERS, json={})
        assert set(created.json()) == {"session_id", "created_at", "expires_at", "locale"}
        sid = created.json()["session_id"]
        first = ask(client, sid, "첫 질문")
        assert first.status_code == 200 and "resumed" not in first.json()["metadata"]
        expire(sessions)
        assert cleanup.released == ["Q" * 22]
        gone = ask(client, sid, "이어서")
        assert gone.status_code == 404 and gone.json()["error"]["code"] == "DL_SESSION_NOT_FOUND"
        for path in ("/v1/sessions", f"/v1/sessions/{sid}", f"/v1/sessions/{sid}/turns"):
            response = client.get(path, headers=HEADERS)
            assert response.status_code == 503 and response.json()["error"]["code"] == "DL_CONVERSATION_DISABLED"
    assert not (tmp_path / "m.sqlite3").exists()
    assert sessions.conversations is None


def test_conv_ac10_settings_default_and_switch(monkeypatch) -> None:
    from datalens.config import Settings

    base = {"api_key": "k", "queryforge_api_key": "q"}
    default = Settings(**base)
    assert default.conversation_store == "sqlite"
    assert default.conversation_retention_days == 30 and default.conversation_max == 2000
    monkeypatch.setenv("DATALENS_CONVERSATION_STORE", "memory")
    monkeypatch.setenv("DATALENS_MEMORY_ENABLED", "false")
    switched = Settings(**base)
    assert switched.conversation_store == "memory" and switched.memory_enabled is False


# ── lab(프롬프트 실험) 임시 세션은 대화로 남지 않는다 ─────────────────────────
@pytest.mark.anyio
async def test_lab_style_create_then_delete_leaves_no_conversation(tmp_path) -> None:
    conv = SqliteConversationStore(tmp_path / "m.sqlite3")
    sessions = SessionService(InMemorySessionStore(60), Cleanup(), conv)
    session = sessions.create(locale="ja")
    sessions.commit(replace(session, turn_state=({"role": "user", "content": "x"},)))
    await sessions.delete(session.session_id)
    assert conv.list(limit=100) == []


# ── 리뷰 2026-12-14 회귀 ──────────────────────────────────────────────────────
def test_require_does_not_resume_so_the_next_question_still_reports_resumed(settings, tmp_path) -> None:
    """dataset·미리보기 GET(require)이 되살리면 다음 질문의 metadata.resumed 가 빠졌다."""
    conv = SqliteConversationStore(tmp_path / "m.sqlite3")
    store = InMemorySessionStore(60)
    sessions = SessionService(store, None, conv)
    session = sessions.create()
    sessions.record_turn(session, request_id="r", mode="agent", locale="ko", question="q", answer="a",
                         warnings=[], datasets=[], user_content="q", model_answer="a")
    store.delete(session.session_id)
    with pytest.raises(SessionNotFound):
        sessions.require(session.session_id)
    assert sessions.resume_if_needed(session.session_id) is True


def test_begin_turn_still_resumes_as_a_safety_net(settings, tmp_path) -> None:
    conv = SqliteConversationStore(tmp_path / "m.sqlite3")
    store = InMemorySessionStore(60)
    sessions = SessionService(store, None, conv)
    session = sessions.create()
    store.delete(session.session_id)
    assert sessions.begin_turn(session.session_id).resumed is True


def test_turn_finishing_after_delete_does_not_recreate_the_conversation(settings, tmp_path) -> None:
    """DELETE 가 QueryForge 반납을 기다리는 사이 진행 중 턴이 끝나도 대화 행이 되살아나지 않는다."""
    import asyncio
    conv = SqliteConversationStore(tmp_path / "m.sqlite3")
    store = InMemorySessionStore(60)
    gate = asyncio.Event()

    class SlowCleanup:
        async def cleanup(self, session):
            await gate.wait()

    sessions = SessionService(store, SlowCleanup(), conv)
    session = sessions.create()

    async def scenario():
        deleting = asyncio.create_task(sessions.delete(session.session_id))
        await asyncio.sleep(0)                                   # 대화 행 삭제 후 반납 대기 중
        sessions.record_turn(session, request_id="late", mode="agent", locale="ko", question="q", answer="a",
                             warnings=[], datasets=[], user_content="q", model_answer="a")
        gate.set()
        await deleting

    asyncio.run(scenario())
    assert conv.get(session.session_id) is None


def test_resumed_notice_is_cleared_after_the_resumed_turn() -> None:
    """되살림 안내는 되살린 그 턴에만 — 다음 턴 세션에는 resumed 가 남지 않는다."""
    now = datetime.now(UTC)
    s = Session("dls_x", now, now, now, resumed=True)
    updated = BoundedAgent._updated_session(s, "q", "a", None, (), None, None)
    assert updated.resumed is False and updated.turn_state[-1]["content"] == "a"
