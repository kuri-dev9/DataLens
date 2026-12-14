"""ADR-041 — 대화 이력: 지난 질문은 질문만, 창은 글자 예산, 넘친 앞부분은 줄 요약 · display_question."""
from __future__ import annotations

import sqlite3
from dataclasses import replace

from starlette.testclient import TestClient

from datalens.application.agent import BoundedAgent
from datalens.application.runtime_config import HISTORY_STORE_LIMIT, Profile, RuntimeConfig
from datalens.config import Settings
from datalens.infrastructure.session_store import InMemorySessionStore
from datalens.infrastructure.sqlite_conversations import SqliteConversationStore
from datalens.application.sessions import SessionService

from test_conversation_persistence import HEADERS, create, wire

RULES = "[답 언어]\n" + "回答は日本語で書いてください。" * 40


def graphio(question: str) -> str:
    """graphio 일반 질의 모양 — 화면 맥락·규칙 뒤 맨 끝에 [質問]."""
    return "[지금 보고 있는 화면]\n장애 시작 17:09\n\n" + RULES + "\n\n[質問]\n" + question


def agent(conversations=None) -> BoundedAgent:
    class P:
        async def complete(self, *a, **k):  # pragma: no cover
            return None

    class Q:
        async def discover_tools(self, timeout_seconds=None):
            return ()

    return BoundedAgent(P(), Q(), max_tool_calls=2, recovery_budget=1, conversations=conversations)


def profile(mode: str = "agent", **kw) -> Profile:
    base = dict(mode=mode, system_prompt=False, session_context=False, memory=False, tools="off",
                history_items=HISTORY_STORE_LIMIT, params={}, history_chars=8000)
    base.update(kw)
    return Profile(**base)


def session_with(turns: list[tuple[str, str]], conversations=None, locale: str = "ja"):
    sessions = SessionService(InMemorySessionStore(60), None, conversations)
    s = sessions.create(locale=locale)
    state = []
    for q, a in turns:
        state += [{"role": "user", "content": graphio(q)}, {"role": "assistant", "content": a}]
    return sessions, replace(s, turn_state=tuple(state))


def history_of(messages):
    return [(m.role, m.content) for m in messages if m.role in ("user", "assistant")][:-1]


# ── HIS-AC-1 ────────────────────────────────────────────────────────────────
def test_his_ac1_past_user_items_are_questions_only() -> None:
    _, s = session_with([("最初の質問です。", "答え1"), ("二つ目の質問", "答え2")])
    messages = agent()._context(s, graphio("今の質問"), None, profile())
    assert history_of(messages) == [("user", "最初の質問です。"), ("assistant", "答え1"),
                                     ("user", "二つ目の質問"), ("assistant", "答え2")]
    assert messages[-1].content == graphio("今の質問")      # 지금 메시지는 원문 그대로


def test_his_ac1_display_question_wins_and_plain_question_is_unchanged() -> None:
    _, s = session_with([])
    s = replace(s, turn_state=(
        {"role": "user", "content": graphio("規則の中の[質問]に騙された"), "question": "本当の質問"},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": "표지 없는 직접 질문"},
        {"role": "assistant", "content": "b"},
    ))
    got = history_of(agent()._context(s, "q", None, profile()))
    assert got[0] == ("user", "本当の質問") and got[2] == ("user", "표지 없는 직접 질문")


# ── HIS-AC-2 ────────────────────────────────────────────────────────────────
def test_his_ac2_char_budget_keeps_newest_whole_items_and_no_orphan_answer() -> None:
    turns = [(f"質問{i}", "答" * 100) for i in range(10)]
    _, s = session_with(turns)
    got = history_of(agent()._context(s, "q", None, profile(history_chars=330)))
    # 최신부터 거꾸로: 답 100 + 질문 3 = 103자씩 → 3턴(309자)까지
    assert [c for r, c in got if r == "user"] == ["質問7", "質問8", "質問9"]
    assert got[0][0] == "user" and all(len(c) in (3, 100) for _, c in got)


def test_his_ac2_ten_turns_fit_the_default_budget() -> None:
    turns = [(f"質問{i}は何ですか", "答え" * 60) for i in range(10)]
    _, s = session_with(turns)
    messages = agent()._context(s, "q", None, profile())
    assert len(history_of(messages)) == 20
    assert not any(m.role == "system" for m in messages)          # 밀린 턴이 없으면 요약도 없다


# ── HIS-AC-3 ────────────────────────────────────────────────────────────────
def test_his_ac3_turns_out_of_budget_become_a_digest_in_order() -> None:
    turns = [(f"質問{i}", f"答え{i}" + "x" * 200) for i in range(6)]
    _, s = session_with(turns)
    messages = agent()._context(s, "q", None, profile(history_chars=450))
    digest = [m.content for m in messages if m.role == "system"]
    assert len(digest) == 1
    lines = digest[0].splitlines()
    assert lines[0].startswith("[この会話の前のやり取り")
    assert lines[1].startswith("1. Q: 質問0 / A: 答え0") and lines[1].endswith("…")
    kept = [c for r, c in history_of(messages) if r == "user"]
    assert len(lines) - 1 + len(kept) == 6                          # 요약 + 창 = 전체 6턴, 빠짐·겹침 없음


def test_his_ac3_turns_older_than_run_state_come_from_the_store(tmp_path) -> None:
    conv = SqliteConversationStore(tmp_path / "m.sqlite3")
    sessions = SessionService(InMemorySessionStore(60), None, conv)
    s = sessions.create(locale="ko")
    for i in range(30):
        sessions.record_turn(s, request_id=f"r{i}", mode="agent", locale="ko", question=f"q{i}", answer=f"a{i}",
                             warnings=[], datasets=[], user_content=graphio(f"q{i}"), model_answer=f"a{i}")
    # 실행 상태에는 최근 4턴만 남아 있다
    state = []
    for i in range(26, 30):
        state += [{"role": "user", "content": graphio(f"q{i}")}, {"role": "assistant", "content": f"a{i}"}]
    s = replace(s, turn_state=tuple(state))
    messages = agent(conv)._context(s, "q", None, profile())
    digest = next(m.content for m in messages if m.role == "system").splitlines()
    assert digest[0].startswith("[이 대화의 앞부분")
    assert digest[1] == "1. Q: q0 / A: a0"
    assert digest[-1] == "26. Q: q25 / A: a25"
    assert len(digest) == 1 + 20 + 1                               # 머리 + 20줄 + 생략 줄
    assert any("중간 6턴 생략" in line for line in digest)
    assert [c for r, c in history_of(messages) if r == "user"] == ["q26", "q27", "q28", "q29"]


def test_his_ac3_store_errors_do_not_block_the_turn() -> None:
    class Broken:
        def turns(self, *a, **k):
            raise sqlite3.OperationalError("locked")

    _, s = session_with([("q", "a")])
    messages = agent(Broken())._context(s, "now", None, profile())
    assert history_of(messages) == [("user", "q"), ("assistant", "a")]


# ── HIS-AC-4 ────────────────────────────────────────────────────────────────
def test_his_ac4_evidence_mode_history_is_unchanged() -> None:
    _, s = session_with([(f"質問{i}", "答え") for i in range(5)])
    ev = profile("evidence", history_items=6, history_chars=0)
    got = history_of(agent()._context(s, "q", None, ev))
    assert len(got) == 6 and got[0][1] == graphio("質問2")          # 원문 그대로 · 최근 6항목
    assert not any(m.role == "system" for m in agent()._context(s, "q", None, ev))


def test_his_defaults_agent_budget_evidence_count(tmp_path) -> None:
    runtime = RuntimeConfig(Settings(_env_file=None, api_key="k", queryforge_api_key="q"), str(tmp_path / "r.json"))
    assert runtime.profile("agent").history_chars == 8000
    assert runtime.profile("agent").history_items == HISTORY_STORE_LIMIT == 40
    assert runtime.profile("evidence").history_chars == 0 and runtime.profile("evidence").history_items == 6
    runtime.update("agent", {"history_chars": 20000}, {})
    assert runtime.profile("agent").history_chars == 20000


# ── display_question (API) ──────────────────────────────────────────────────
def test_display_question_is_recorded_and_used_as_the_past_question(settings, tmp_path) -> None:
    db = tmp_path / "memory.sqlite3"
    app, sessions, store, recorder, _ = wire(settings, db)
    with TestClient(app) as client:
        sid = create(client)
        wrapped = graphio("規則文の「[質問]」") + "\n\n[質問]\n本当の質問は？"
        r = client.post(f"/v1/sessions/{sid}/messages", headers=HEADERS,
                        json={"message": wrapped, "display_question": "画面に出した質問"})
        assert r.status_code == 200
        turns = client.get(f"/v1/sessions/{sid}/turns", headers=HEADERS).json()
        assert [t["question"] for t in turns["turns"]] == ["画面に出した質問"]
        assert store.get(sid).turn_state[0]["question"] == "画面に出した質問"
        # 주지 않으면 지금처럼 표지에서 찾는다
        client.post(f"/v1/sessions/{sid}/messages", headers=HEADERS, json={"message": graphio("二つ目")})
        assert client.get(f"/v1/sessions/{sid}/turns", headers=HEADERS).json()["turns"][1]["question"] == "二つ目"
        too_long = client.post(f"/v1/sessions/{sid}/messages", headers=HEADERS,
                               json={"message": "x", "display_question": "q" * 2001})
        assert too_long.status_code == 400
