# tests/test_pipeline_db.py
"""생성 파이프라인 DB 전환 테스트 (qdrant/openai 모킹 e2e)."""
from contextlib import nullcontext

import pytest

from app.crud import crud_documents
from app.crud import crud_lessons as crud
from app.models.models import LessonVersion
from app.services import content_pipeline_service as pipeline
from app.services.openai_service import LessonGenerationError


def make_content(title, level="초급"):
    return {
        "title": title,
        "level": level,
        "core_concepts": "핵심 개념",
        "code_examples": [{"description": "예시", "code": "code"}],
        "quizzes": [{"question": "q", "answer": "a"}],
    }


@pytest.fixture()
def pipeline_db(db_session, monkeypatch):
    """파이프라인이 BackgroundTask에서 여는 세션을 테스트 세션으로 고정."""
    monkeypatch.setattr(pipeline, "SessionLocal", lambda: db_session)
    return db_session


def mock_qdrant(monkeypatch, topics_by_level):
    monkeypatch.setattr(pipeline.qdrant_service, "get_contexts_by_level",
                        lambda level: topics_by_level.get(level, {}))


def seed_previous_generation(db, topics):
    generation = crud.create_generation(db, source="import")
    for i, (level, topic, title) in enumerate(topics, 1):
        lesson = crud.upsert_lesson(db, level, crud.slugify(topic), topic)
        crud.insert_version(db, lesson, generation.id, make_content(title, level), position=i)
    db.commit()
    crud.finalize_generation(db, generation.id)


def test_pipeline_success_switches_generation(pipeline_db, monkeypatch):
    seed_previous_generation(pipeline_db, [("초급", "Topic A", "A v1")])
    mock_qdrant(monkeypatch, {"초급": {"Topic A": "ctx"}})
    monkeypatch.setattr(pipeline.openai_service, "generate_lesson_with_llm",
                        lambda level, topic, ctx: make_content(f"{topic} v2", level))

    generation = crud.create_generation(pipeline_db, source="pipeline")
    pipeline.run_full_content_generation(generation.id)

    assert crud.get_generation(pipeline_db, generation.id).status == "completed"
    index = crud.get_lesson_index(pipeline_db)
    assert [l["title"] for l in index["초급"]] == ["Topic A v2"]


def test_pipeline_partial_failure_keeps_old_version(pipeline_db, monkeypatch):
    seed_previous_generation(pipeline_db, [
        ("초급", "Good Topic", "Good v1"),
        ("초급", "Bad Topic", "Bad v1"),
    ])
    mock_qdrant(monkeypatch, {"초급": {"Good Topic": "ctx", "Bad Topic": "ctx"}})

    def fake_llm(level, topic, ctx):
        if topic == "Bad Topic":
            raise LessonGenerationError("스키마 불일치")
        return make_content(f"{topic} v2", level)

    monkeypatch.setattr(pipeline.openai_service, "generate_lesson_with_llm", fake_llm)

    generation = crud.create_generation(pipeline_db, source="pipeline")
    pipeline.run_full_content_generation(generation.id)

    result = crud.get_generation(pipeline_db, generation.id)
    assert result.status == "completed"
    assert result.succeeded == 1
    assert result.failed_topics == [
        {"level": "초급", "topic": "Bad Topic", "error": "스키마 불일치"}]
    # 실패 토픽은 구버전 유지, 성공 토픽은 신버전
    titles = {l["title"] for l in crud.get_lesson_index(pipeline_db)["초급"]}
    assert titles == {"Good Topic v2", "Bad v1"}
    # 실패 토픽의 버전이 저장되지 않았는지 (에러 삼킴 회귀 방지)
    assert pipeline_db.query(LessonVersion).filter(
        LessonVersion.generation_id == generation.id).count() == 1


def test_pipeline_total_failure_marks_failed_and_keeps_current(pipeline_db, monkeypatch):
    seed_previous_generation(pipeline_db, [("초급", "Stable", "V1")])

    def broken_qdrant(level):
        raise RuntimeError("Qdrant 연결 실패")

    monkeypatch.setattr(pipeline.qdrant_service, "get_contexts_by_level", broken_qdrant)

    generation_id = crud.create_generation(pipeline_db, source="pipeline").id
    pipeline.run_full_content_generation(generation_id)

    assert crud.get_generation(pipeline_db, generation_id).status == "failed"
    assert [l["title"] for l in crud.get_lesson_index(pipeline_db)["초급"]] == ["V1"]


def run_pipeline(db):
    generation_id = crud.create_generation(db, source="pipeline").id
    pipeline.run_full_content_generation(generation_id)
    return crud.get_generation(db, generation_id)


def test_qdrant_error_keeps_current_lessons(pipeline_db, monkeypatch):
    """Qdrant가 꺼져 있으면 실패로 끝나야 한다 (예전에는 '토픽 0개'로 보고 레슨을 모두 숨겼다)."""
    seed_previous_generation(pipeline_db, [("초급", "Stable", "V1")])

    def refuse(**kwargs):
        raise ConnectionError("Connection refused")

    monkeypatch.setattr(pipeline.qdrant_service.qdrant_client, "scroll", refuse)
    generation = run_pipeline(pipeline_db)

    assert generation.status == "failed"
    assert generation.failed_topics == [{"error": "Connection refused"}]
    assert [l["title"] for l in crud.get_lesson_index(pipeline_db)["초급"]] == ["V1"]


def test_no_topics_keeps_current_lessons(pipeline_db, monkeypatch):
    """컬렉션이 비어 있는 경우. 조회는 성공하지만 만들 레슨이 없다."""
    seed_previous_generation(pipeline_db, [("초급", "Stable", "V1")])
    mock_qdrant(monkeypatch, {})

    assert run_pipeline(pipeline_db).status == "failed"
    assert [l["title"] for l in crud.get_lesson_index(pipeline_db)["초급"]] == ["V1"]


def test_all_topics_failed_keeps_current_lessons_and_reasons(pipeline_db, monkeypatch):
    seed_previous_generation(pipeline_db, [("초급", "Stable", "V1"), ("초급", "Other", "V1")])
    mock_qdrant(monkeypatch, {"초급": {"Stable": "ctx"}})

    def broken_llm(level, topic, ctx):
        raise LessonGenerationError("LLM 연결 실패")

    monkeypatch.setattr(pipeline.openai_service, "generate_lesson_with_llm", broken_llm)
    generation = run_pipeline(pipeline_db)

    assert generation.status == "failed"
    assert generation.failed_topics[0] == {
        "level": "초급", "topic": "Stable", "error": "LLM 연결 실패"}
    assert len(crud.get_lesson_index(pipeline_db)["초급"]) == 2


def test_error_midway_keeps_current_lessons(pipeline_db, monkeypatch):
    """앞 레벨을 만든 뒤 다음 레벨 조회에서 실패해도 새 버전이 노출되지 않는다."""
    seed_previous_generation(pipeline_db, [("초급", "Stable", "V1"), ("중급", "Mid", "V1")])

    def contexts(level):
        if level == "중급":
            raise ConnectionError("Connection refused")
        return {"Stable": "ctx"}

    monkeypatch.setattr(pipeline.qdrant_service, "get_contexts_by_level", contexts)
    monkeypatch.setattr(pipeline.openai_service, "generate_lesson_with_llm",
                        lambda level, topic, ctx: make_content("V2", level))

    assert run_pipeline(pipeline_db).status == "failed"
    index = crud.get_lesson_index(pipeline_db)
    assert [index[level][0]["title"] for level in ("초급", "중급")] == ["V1", "V1"]


# --- API 트리거 ---

ADMIN_HEADERS = {"X-Admin-API-Key": "test-admin-key"}


def test_generate_endpoint_returns_generation_id(client, db_session, monkeypatch):
    calls = []
    monkeypatch.setattr(pipeline, "run_full_content_generation",
                        lambda generation_id: calls.append(generation_id))

    response = client.post("/api/v1/admin/generate-all-content", headers=ADMIN_HEADERS)
    assert response.status_code == 200
    generation_id = response.json()["generation_id"]
    assert calls == [generation_id]


def test_generate_endpoint_conflict_while_running(client, db_session, monkeypatch):
    monkeypatch.setattr(pipeline, "run_full_content_generation", lambda generation_id: None)
    first = client.post("/api/v1/admin/generate-all-content", headers=ADMIN_HEADERS)
    assert first.status_code == 200
    # no-op 태스크라 세대가 running으로 남음 → 중복 트리거는 409
    second = client.post("/api/v1/admin/generate-all-content", headers=ADMIN_HEADERS)
    assert second.status_code == 409


def test_generate_endpoint_conflict_when_requests_race(client, db_session, monkeypatch):
    """두 요청이 함께 사전 조회를 통과해도 하나만 시작한다."""
    monkeypatch.setattr(pipeline, "run_full_content_generation", lambda generation_id: None)
    monkeypatch.setattr(crud, "get_running_generation", lambda db: None)

    statuses = [client.post("/api/v1/admin/generate-all-content",
                            headers=ADMIN_HEADERS).status_code for _ in range(2)]

    assert statuses == [200, 409]
    assert len(crud.get_generations(db_session)) == 1


def test_startup_fails_interrupted_jobs(client, db_session, monkeypatch):
    """서버가 꺼져 남은 작업을 기동할 때 정리해야 다시 재생성할 수 있다."""
    from app import main

    monkeypatch.setattr(pipeline, "run_full_content_generation", lambda generation_id: None)
    monkeypatch.setattr(main, "session_scope", lambda: nullcontext(db_session))
    seed_previous_generation(db_session, [("초급", "Stable", "V1")])
    url = "/api/v1/admin/generate-all-content"
    interrupted = client.post(url, headers=ADMIN_HEADERS).json()["generation_id"]
    document = crud_documents.create_document(db_session, "a.md", "md", 1)

    main.fail_interrupted_jobs()

    generation = crud.get_generation(db_session, interrupted)
    assert (generation.status, generation.failed_topics) == (
        "failed", [{"error": main.INTERRUPTED_MESSAGE}])
    assert (document.status, document.error) == ("failed", main.INTERRUPTED_MESSAGE)
    assert [l["title"] for l in crud.get_lesson_index(db_session)["초급"]] == ["V1"]
    assert client.post(url, headers=ADMIN_HEADERS).status_code == 200


def test_generate_endpoint_requires_admin_key(client):
    assert client.post("/api/v1/admin/generate-all-content").status_code == 401


@pytest.mark.parametrize("path", [
    "/api/v1/admin/generate-all-content", "/api/v1/webhooks/content-updated"])
def test_generation_records_prompt_and_params(client, monkeypatch, path):
    monkeypatch.setattr(pipeline, "run_full_content_generation", lambda generation_id: None)
    monkeypatch.setenv("CHAT_MODEL", "test-model")
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example.com/v1")
    monkeypatch.setenv("LLM_REASONING_EFFORT", "low")
    monkeypatch.setenv("LLM_API_KEY", "secret-key")

    generation_id = client.post(path, headers=ADMIN_HEADERS).json()["generation_id"]
    detail = client.get(f"/api/v1/admin/generations/{generation_id}", headers=ADMIN_HEADERS)

    assert detail.json()["params"] == {
        "model": "test-model",
        "base_url": "https://llm.example.com/v1",
        "max_completion_tokens": pipeline.openai_service.MAX_COMPLETION_TOKENS,
        "reasoning_effort": "low",
    }
    for text in ("You are a professional instructor", "{level}", "{topic}", "{context}"):
        assert text in detail.json()["prompt"]
    assert "secret-key" not in detail.text


def test_generate_endpoint_reports_invalid_llm_config(client, monkeypatch):
    """설정 오류는 세대를 만들기 전에 503으로 알린다 (모든 토픽이 실패하는 세대를 남기지 않는다)."""
    monkeypatch.setenv("LLM_REASONING_EFFORT", "xhigh")

    response = client.post("/api/v1/admin/generate-all-content", headers=ADMIN_HEADERS)

    assert response.status_code == 503
    assert "LLM_REASONING_EFFORT" in response.json()["detail"]
    assert client.get("/api/v1/admin/generations", headers=ADMIN_HEADERS).json() == []
