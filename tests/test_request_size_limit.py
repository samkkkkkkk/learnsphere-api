# tests/test_request_size_limit.py
"""요청 본문 크기와 글자 수 제한."""
import asyncio

import pytest

from app.core.body_limit import MB, BodySizeLimitMiddleware
from app.models.models import ChatMessage, LearningGoal
from app.schemas.chat import MESSAGE_MAX_LENGTH

LOGIN = "/api/v1/auth/login"
DOCUMENTS = "/api/v1/admin/documents"
GOALS = "/api/v1/learning/goals"
JSON = {"Content-Type": "application/json"}


def chunks(size, piece=64 * 1024):
    """크기를 미리 알리지 않는 요청(chunked)을 만든다."""
    for start in range(0, size, piece):
        yield b"x" * min(piece, size - start)


# --- 본문 크기 ---

@pytest.mark.parametrize("body", [
    pytest.param(lambda: b"x" * (MB + 1), id="크기를 알린 요청"),
    pytest.param(lambda: chunks(MB + 1), id="크기를 알리지 않은 요청"),
])
def test_rejects_body_over_limit(client, body):
    response = client.post(LOGIN, content=body(), headers=JSON)

    assert response.status_code == 413
    assert response.json() == {"detail": "요청이 너무 큽니다. 최대 1MB."}


@pytest.mark.parametrize("body", [lambda: b"x" * MB, lambda: chunks(MB)])
def test_body_at_limit_reaches_the_api(client, body):
    # JSON이 아니므로 422가 나온다. 크기로는 막히지 않았다는 뜻이다.
    assert client.post(LOGIN, content=body(), headers=JSON).status_code == 422


def test_rejection_keeps_cors_headers(client):
    """이 헤더가 없으면 브라우저가 413을 네트워크 오류로 보여준다."""
    response = client.post(
        LOGIN, content=b"x" * (MB + 1), headers={**JSON, "Origin": "http://localhost:5173"})

    assert response.status_code == 413
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_declared_oversize_is_rejected_without_reading():
    async def app(*_):
        pytest.fail("앱까지 전달됐다")

    async def receive():
        pytest.fail("본문을 읽었다")

    sent = []

    async def send(event):
        sent.append(event)

    scope = {"type": "http", "path": LOGIN,
             "headers": [(b"content-length", str(200 * MB).encode())]}
    asyncio.run(BodySizeLimitMiddleware(app)(scope, receive, send))

    assert sent[0]["status"] == 413


def test_document_upload_has_its_own_limit(client, monkeypatch):
    from app.services import document_service
    monkeypatch.setattr(document_service, "process_document", lambda *a, **k: None)

    def upload(size, headers):
        return client.post(DOCUMENTS, headers=headers,
                           files={"file": ("guide.md", b"x" * size, "text/markdown")})

    admin = {"X-Admin-API-Key": "test-admin-key"}
    assert upload(20 * MB, admin).status_code == 202
    # 파일 제한은 관리자 키를 확인한 뒤, 요청 제한은 확인하기 전에 걸린다. 안내 문구는 같다.
    too_large = {"detail": "파일이 너무 큽니다. 최대 20MB."}
    assert upload(20 * MB + 1, admin).json() == too_large
    rejected = upload(22 * MB, {})
    assert (rejected.status_code, rejected.json()) == (413, too_large)


# --- 글자 수 ---

@pytest.mark.parametrize("path", ["messages", "stream"])
def test_message_over_limit_is_not_saved(client, auth_headers, db_session, path):
    session_id = client.post(
        "/api/v1/chat/sessions", json={}, headers=auth_headers).json()["id"]

    response = client.post(f"/api/v1/chat/sessions/{session_id}/{path}",
                           json={"message": "가" * (MESSAGE_MAX_LENGTH + 1)}, headers=auth_headers)

    assert response.status_code == 422
    assert db_session.query(ChatMessage).count() == 0


def test_message_at_limit_is_answered(client, auth_headers, monkeypatch):
    from app.agents import tutor_agent
    monkeypatch.setattr(tutor_agent, "run_tutor", lambda *a, **k: ("답변", []))
    session_id = client.post(
        "/api/v1/chat/sessions", json={}, headers=auth_headers).json()["id"]

    response = client.post(f"/api/v1/chat/sessions/{session_id}/messages",
                           json={"message": "가" * MESSAGE_MAX_LENGTH}, headers=auth_headers)

    assert response.status_code == 200


def test_goal_description_limit(client, auth_headers, db_session):
    goal = {"title": "목표", "category": "programming", "deadline": "2027-01-31",
            "daily_study_time": 60}
    at_limit, over = "가" * 2000, "가" * 2001

    created = client.post(GOALS, json={**goal, "description": at_limit}, headers=auth_headers)
    assert created.status_code == 201
    assert client.post(
        GOALS, json={**goal, "description": over}, headers=auth_headers).status_code == 422
    assert client.patch(f"{GOALS}/{created.json()['id']}",
                        json={"description": over}, headers=auth_headers).status_code == 422
    assert client.post("/api/v1/learning/import", json={
        "goals": [{**goal, "local_id": 1, "description": over}]},
        headers=auth_headers).status_code == 422
    assert [row.description for row in db_session.query(LearningGoal)] == [at_limit]
