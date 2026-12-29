# tests/test_usage_limits.py
"""로그인·가입·관리자 키·LLM 사용 횟수 제한."""
import asyncio
from datetime import datetime, timedelta

import pytest
from starlette.requests import Request

from app.core import auth, rate_limit
from app.crud import crud_learning, crud_users
from app.models.models import ChatMessage, LearningGoal, LlmRequest
from app.services import llm_usage_service

LOGIN = "/api/v1/auth/login"
SIGNUP = "/api/v1/auth/signup"
ADMIN = "/api/v1/admin/documents"
EMAIL = "learner@example.com"


@pytest.fixture()
def fast_bcrypt(monkeypatch):
    """횟수만 확인하는 테스트에서 bcrypt를 건너뛴다."""
    monkeypatch.setattr(auth.bcrypt, "checkpw", lambda password, _: password == b"password123")


def login(client, email=EMAIL, password="wrong-password"):
    return client.post(LOGIN, json={"email": email, "password": password})


# --- 로그인 ---

def test_login_is_blocked_after_failures(client, auth_user, fast_bcrypt):
    assert [login(client).status_code for _ in range(10)] == [401] * 10

    blocked = login(client, password="password123")  # 막힌 동안에는 맞는 비밀번호도 거절한다
    assert blocked.status_code == 429
    assert blocked.json() == {"detail": "로그인에 여러 번 실패했습니다. 15분 뒤에 다시 시도해주세요."}
    assert 0 < int(blocked.headers["Retry-After"]) <= 900
    assert login(client, email=EMAIL.upper()).status_code == 429  # 대소문자를 바꿔도 같은 계정
    assert login(client, email="other@example.com").status_code == 401


def test_success_clears_failures(client, auth_user, fast_bcrypt):
    for _ in range(3):
        for _ in range(9):
            assert login(client).status_code == 401
        assert login(client, password="password123").status_code == 200


def test_login_total_per_ip(client, fast_bcrypt):
    codes = [login(client, email=f"user{i}@example.com").status_code for i in range(51)]
    assert codes == [401] * 50 + [429]


def test_unknown_email_takes_a_password_check(client, auth_user, monkeypatch):
    """응답 시간으로 가입된 이메일인지 알 수 없어야 한다."""
    checked = []
    monkeypatch.setattr(auth.bcrypt, "checkpw", lambda _, hashed: checked.append(hashed) or True)

    # 임시 해시와 우연히 맞더라도 없는 계정으로는 로그인할 수 없다
    assert login(client, email="nobody@example.com").status_code == 401
    assert len(checked) == 1
    # 비용(rounds)이 같아야 걸리는 시간도 같다
    assert checked[0][:7] == auth.hash_password("password123").encode()[:7]


def test_signup_per_ip(client, monkeypatch):
    monkeypatch.setattr(crud_users, "hash_password", lambda _: "hash")

    def signup(i):
        return client.post(SIGNUP, json={
            "email": f"user{i}@example.com", "password": "password123", "nickname": "학습자"})

    assert [signup(i).status_code for i in range(11)] == [201] * 10 + [429]


def test_password_checks_wait_for_a_slot(monkeypatch):
    monkeypatch.setenv("PASSWORD_CHECK_CONCURRENCY", "2")
    monkeypatch.setattr(rate_limit, "SLOT_WAIT_SECONDS", 0.05)
    running, peak = 0, 0

    async def work(seconds):
        nonlocal running, peak
        slot = rate_limit.password_slot()
        await anext(slot)
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(seconds)
        running -= 1
        await slot.aclose()

    async def run(seconds, count):
        return await asyncio.gather(
            *(work(seconds) for _ in range(count)), return_exceptions=True)

    async def scenario():
        assert await run(0.01, 6) == [None] * 6  # 짧게 기다리면 차례가 온다
        assert peak == 2
        results = await run(0.2, 3)  # 차례가 오지 않으면 429
        assert [getattr(r, "status_code", None) for r in results] == [None, None, 429]
        assert await run(0.01, 2) == [None, None]  # 거절한 뒤에도 자리가 돌아온다

    asyncio.run(scenario())


# --- 관리자 키 ---

def test_admin_key_is_blocked_after_failures(client):
    def call(key):
        return client.get(ADMIN, headers={"X-Admin-API-Key": key} if key else {})

    assert [call(None).status_code for _ in range(20)] == [401] * 20  # 키가 없으면 세지 않는다
    assert [call("test-admin-key").status_code for _ in range(20)] == [200] * 20
    assert [call(f"wrong-{i}").status_code for i in range(10)] == [401] * 10
    assert call("test-admin-key").status_code == 429


def test_non_ascii_admin_key_is_unauthorized(client):
    response = client.get(ADMIN, headers={"X-Admin-API-Key": "관리자".encode()})
    assert response.status_code == 401


# --- LLM 사용량 ---

@pytest.fixture()
def tutor(monkeypatch):
    from app.agents import feedback_agent, tutor_agent

    async def stream(*_, **__):
        yield {"type": "token", "content": "답변"}
        yield {"type": "sources", "sources": []}

    monkeypatch.setattr(tutor_agent, "run_tutor", lambda *a, **k: ("답변", []))
    monkeypatch.setattr(tutor_agent, "astream_tutor", stream)
    monkeypatch.setattr(feedback_agent, "run_feedback", lambda *a, **k: "피드백")


@pytest.fixture()
def ask(client, auth_headers, tutor):
    session_id = client.post(
        "/api/v1/chat/sessions", json={}, headers=auth_headers).json()["id"]

    def _ask(kind="messages"):
        if kind == "feedback":
            return client.post("/api/v1/learning/feedback",
                               json={"feedback_type": "progress"}, headers=auth_headers)
        return client.post(f"/api/v1/chat/sessions/{session_id}/{kind}",
                           json={"message": "질문"}, headers=auth_headers)

    _ask.session_id = session_id
    return _ask


def add_requests(db, user_id, count, ago):
    db.add_all([LlmRequest(user_id=user_id, created_at=datetime.now() - ago) for _ in range(count)])
    db.commit()


def test_minute_limit_is_shared_by_every_llm_route(ask, db_session):
    kinds = ["messages", "stream", "feedback", "messages", "stream"]
    assert [ask(kind).status_code for kind in kinds] == [200] * 5

    for kind in ("messages", "stream", "feedback"):
        blocked = ask(kind)
        assert blocked.status_code == 429
        assert blocked.json()["detail"].startswith("요청이 너무 빠릅니다.")
        assert 0 < int(blocked.headers["Retry-After"]) <= 60
    # 거절된 질문은 대화에도 사용량에도 남지 않는다
    assert db_session.query(ChatMessage).filter_by(role="user").count() == 4
    assert db_session.query(LlmRequest).count() == 5


def test_daily_limit_survives_deleting_chats(client, ask, auth_user, auth_headers, db_session):
    add_requests(db_session, auth_user.id, 49, timedelta(hours=22, minutes=30))
    assert ask().status_code == 200
    client.delete(f"/api/v1/chat/sessions/{ask.session_id}", headers=auth_headers)

    blocked = ask("feedback")

    assert blocked.status_code == 429
    assert blocked.json()["detail"] == \
        "하루에 쓸 수 있는 AI 답변을 모두 썼습니다. 2시간 뒤에 다시 시도해주세요."


@pytest.fixture()
def broken_llm(ask, monkeypatch):
    """답변을 시작하지 못하는 LLM. before를 바꾸면 그만큼 보낸 뒤 실패한다."""
    from app.agents import feedback_agent, tutor_agent
    before = []

    def fail(*_, **__):
        raise tutor_agent.TutorError("503", kind="overloaded")

    async def stream(*_, **__):
        for content in before:
            yield {"type": "token", "content": content}
        fail()

    def fail_feedback(*_, **__):
        raise feedback_agent.FeedbackError("503")

    monkeypatch.setattr(tutor_agent, "run_tutor", fail)
    monkeypatch.setattr(tutor_agent, "astream_tutor", stream)
    monkeypatch.setattr(feedback_agent, "run_feedback", fail_feedback)
    return before


@pytest.mark.parametrize("kind, status", [("messages", 502), ("stream", 200), ("feedback", 502)])
def test_failed_request_is_returned_to_the_user(ask, broken_llm, auth_user, db_session, kind, status):
    add_requests(db_session, auth_user.id, 49, timedelta(hours=1))

    # 실패가 하루 횟수를 쓰지 않으므로 50번째 자리가 계속 남는다
    assert [ask(kind).status_code for _ in range(3)] == [status] * 3
    assert db_session.query(LlmRequest).filter_by(failed=True).count() == 3


def test_failed_requests_still_count_for_other_limits(ask, broken_llm, monkeypatch):
    """돌려받은 횟수로 실패를 끝없이 반복할 수 없어야 한다."""
    assert [ask().status_code for _ in range(6)] == [502] * 5 + [429]

    monkeypatch.setenv("LLM_USER_MINUTE_LIMIT", "100")
    monkeypatch.setenv("LLM_TOTAL_DAILY_LIMIT", "7")
    assert [ask().status_code for _ in range(3)] == [502, 502, 429]


def test_partial_answer_is_counted(ask, broken_llm, db_session):
    broken_llm.append("답변 일부")
    assert '"error"' in ask("stream").text
    assert db_session.query(LlmRequest).one().failed is False


def test_leaving_before_the_answer_is_counted(ask, auth_user, db_session, monkeypatch):
    """질문을 보내고 바로 창을 닫으면 LLM은 이미 불렀으므로 횟수를 돌려주지 않는다."""
    from contextlib import contextmanager

    from app.agents import tutor_agent
    from app.api import chat_api

    async def never_answers(*_, **__):
        await asyncio.sleep(60)
        yield

    @contextmanager
    def scope():
        yield db_session

    monkeypatch.setattr(tutor_agent, "astream_tutor", never_answers)
    request_id = llm_usage_service.reserve(db_session, auth_user.id)

    async def leave():
        answer = asyncio.create_task(anext(chat_api.answer_stream(
            "질문", [], None, ask.session_id, auth_user.id, scope, request_id)))
        await asyncio.sleep(0.01)
        answer.cancel()
        await asyncio.gather(answer, return_exceptions=True)

    asyncio.run(leave())
    assert db_session.query(LlmRequest).one().failed is False


def test_requests_older_than_a_day_do_not_count(ask, auth_user, db_session):
    add_requests(db_session, auth_user.id, 500, timedelta(hours=24, minutes=1))
    assert ask().status_code == 200


def test_total_limit_counts_everyone(ask, auth_user, db_session):
    other = crud_users.create_user(
        db_session, email="other@example.com", password="password123", nickname="다른 사람")
    add_requests(db_session, other.id, 399, timedelta(hours=1))

    assert ask().status_code == 200
    blocked = ask()
    assert blocked.status_code == 429
    assert blocked.json()["detail"].startswith("오늘 서비스 전체의 AI 사용량이 모두 찼습니다.")


def test_other_users_session_is_not_counted(client, ask, db_session):
    from app.core.auth import create_access_token
    other = crud_users.create_user(
        db_session, email="other@example.com", password="password123", nickname="다른 사람")
    response = client.post(
        f"/api/v1/chat/sessions/{ask.session_id}/messages", json={"message": "질문"},
        headers={"Authorization": f"Bearer {create_access_token(other.id)}"})

    assert response.status_code == 403
    assert db_session.query(LlmRequest).count() == 0


def test_connection_is_released_while_waiting_for_the_llm(ask, db_session, monkeypatch):
    """답변을 기다리며 DB 연결을 붙잡으면, 질문 몇 개로 연결이 모두 차서 서버가 멈춘다."""
    from app.agents import feedback_agent, tutor_agent
    held = []

    async def stream(*_, **__):
        held.append(db_session.in_transaction())
        yield {"type": "token", "content": "답변"}
        yield {"type": "sources", "sources": []}

    monkeypatch.setattr(tutor_agent, "astream_tutor", stream)
    monkeypatch.setattr(
        tutor_agent, "run_tutor", lambda *a, **k: held.append(db_session.in_transaction()) or ("답변", []))
    monkeypatch.setattr(
        feedback_agent, "run_feedback", lambda *a, **k: held.append(db_session.in_transaction()) or "피드백")

    assert [ask(kind).status_code for kind in ("messages", "stream", "feedback")] == [200] * 3
    assert held == [False] * 3


def test_feedback_snapshot_lists_a_limited_number_of_goals(db_session, auth_user):
    today = datetime.now().date()
    db_session.add_all([LearningGoal(
        user_id=auth_user.id, title=f"목표-{i:03}", category="other", deadline=today,
        daily_study_time=60) for i in range(100)])
    db_session.commit()

    snapshot = crud_learning.build_feedback_snapshot(db_session, auth_user.id, today)

    assert snapshot.count("- 목표-") == 20
    assert "목표-099" in snapshot  # 최근에 만든 목표부터 남긴다
    assert "총 100개" in snapshot and "이전 목표 80개 생략" in snapshot


# --- 공통 ---

@pytest.mark.parametrize("value", ["0", "-1", "abc", "1.5"])
def test_rejects_invalid_setting(monkeypatch, value):
    monkeypatch.setenv("LOGIN_IP_LIMIT", value)
    with pytest.raises(ValueError, match="LOGIN_IP_LIMIT"):
        rate_limit.check_settings()


def test_window_passes_and_memory_is_released(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: now[0])
    monkeypatch.setenv("SIGNUP_IP_LIMIT", "2")
    limiter = rate_limit.WindowLimiter("SIGNUP_IP_LIMIT", 60, "많습니다.")
    limiter.hit("a")
    now[0] += 30
    limiter.hit("a")
    with pytest.raises(rate_limit.HTTPException) as error:
        limiter.hit("a")
    assert error.value.headers["Retry-After"] == "30"  # 가장 오래된 시도가 풀릴 때까지

    now[0] += 30
    limiter.hit("a")
    now[0] += 120
    limiter.hit("b")
    assert list(limiter._hits) == ["b"]


@pytest.mark.parametrize("host, expected", [
    ("203.0.113.7", "203.0.113.7"),
    ("::ffff:203.0.113.7", "203.0.113.7"),
    ("2001:db8:1:2:aaaa::1", "2001:db8:1:2::/64"),
    ("fe80::1%en0", "fe80::/64"),
    ("testclient", "testclient"),
    (None, "unknown"),
])
def test_client_ip(host, expected):
    scope = {"type": "http", "client": (host, 1234) if host else None}
    assert rate_limit.client_ip(Request(scope)) == expected
