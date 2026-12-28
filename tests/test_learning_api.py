# tests/test_learning_api.py
"""학습 매니저 API 테스트 (목표/일정/진도율)."""
import pytest


GOAL_PAYLOAD = {
    "title": "React 마스터하기",
    "category": "programming",
    "deadline": "2026-12-31",
    "description": "훅과 상태 관리까지",
    "daily_study_time": 60,
}


def _create_goal(client, headers, **overrides):
    payload = {**GOAL_PAYLOAD, **overrides}
    response = client.post("/api/v1/learning/goals", json=payload,
                           headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


@pytest.fixture()
def other_headers(db_session):
    """다른 학습자 계정의 Authorization 헤더 (소유권 테스트용)."""
    from app.core.auth import create_access_token
    from app.crud import crud_users

    other = crud_users.create_user(
        db_session, email="other@example.com", password="password123",
        nickname="타인")
    return {"Authorization": f"Bearer {create_access_token(other.id)}"}


# --- P1: 목표 CRUD ---

def test_create_goal_returns_progress_zero(client, auth_headers):
    goal = _create_goal(client, auth_headers)

    assert goal["title"] == GOAL_PAYLOAD["title"]
    assert goal["progress"] == 0.0
    assert goal["progress_detail"] == {
        "schedule_done": 0, "schedule_total": 0,
        "lesson_done": 0, "lesson_total": 0,
    }


def test_goal_requires_auth(client):
    response = client.post("/api/v1/learning/goals", json=GOAL_PAYLOAD)
    assert response.status_code == 401

    response = client.get("/api/v1/learning/goals")
    assert response.status_code == 401


def test_goals_scoped_to_owner(client, auth_headers, other_headers):
    _create_goal(client, auth_headers)
    _create_goal(client, other_headers, title="타인의 목표")

    response = client.get("/api/v1/learning/goals", headers=auth_headers)
    assert response.status_code == 200
    titles = [g["title"] for g in response.json()]
    assert titles == [GOAL_PAYLOAD["title"]]


def test_patch_other_users_goal_returns_403(client, auth_headers, other_headers):
    goal = _create_goal(client, auth_headers)

    response = client.patch(f"/api/v1/learning/goals/{goal['id']}",
                            json={"title": "탈취 시도"}, headers=other_headers)
    assert response.status_code == 403

    response = client.delete(f"/api/v1/learning/goals/{goal['id']}",
                             headers=other_headers)
    assert response.status_code == 403


def test_delete_goal_returns_204_and_removes_row(client, auth_headers):
    goal = _create_goal(client, auth_headers)

    response = client.delete(f"/api/v1/learning/goals/{goal['id']}",
                             headers=auth_headers)
    assert response.status_code == 204

    response = client.get("/api/v1/learning/goals", headers=auth_headers)
    assert response.json() == []


def test_patch_goal_updates_partial_fields(client, auth_headers):
    goal = _create_goal(client, auth_headers)

    response = client.patch(f"/api/v1/learning/goals/{goal['id']}",
                            json={"title": "수정된 목표"},
                            headers=auth_headers)
    assert response.status_code == 200
    updated = response.json()
    assert updated["title"] == "수정된 목표"
    # 안 보낸 필드는 유지
    assert updated["category"] == GOAL_PAYLOAD["category"]
    assert updated["daily_study_time"] == GOAL_PAYLOAD["daily_study_time"]


# --- P2: 일정 CRUD + 진도율 ---

def _create_schedule(client, headers, goal_id, **overrides):
    payload = {
        "goal_id": goal_id,
        "date": "2026-08-01",
        "time": "09:00",
        "content": "React Hooks 학습",
        "duration_minutes": 60,
        **overrides,
    }
    response = client.post("/api/v1/learning/schedules", json=payload,
                           headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def test_schedule_rejects_foreign_goal(client, auth_headers, other_headers):
    goal = _create_goal(client, auth_headers)

    response = client.post("/api/v1/learning/schedules", json={
        "goal_id": goal["id"], "date": "2026-08-01", "time": "09:00",
        "content": "남의 목표에 일정 달기", "duration_minutes": 60,
    }, headers=other_headers)
    assert response.status_code == 403


def test_schedule_range_query(client, auth_headers):
    goal = _create_goal(client, auth_headers)
    _create_schedule(client, auth_headers, goal["id"], date="2026-08-01")
    _create_schedule(client, auth_headers, goal["id"], date="2026-08-05")
    _create_schedule(client, auth_headers, goal["id"], date="2026-08-20")

    response = client.get(
        "/api/v1/learning/schedules?start=2026-08-01&end=2026-08-07",
        headers=auth_headers)
    assert response.status_code == 200
    dates = [s["date"] for s in response.json()]
    assert dates == ["2026-08-01", "2026-08-05"]


def test_schedule_complete_toggle_sets_completed_at(client, auth_headers,
                                                    db_session):
    from app.models.models import LearningSchedule

    goal = _create_goal(client, auth_headers)
    schedule = _create_schedule(client, auth_headers, goal["id"])

    response = client.patch(f"/api/v1/learning/schedules/{schedule['id']}",
                            json={"completed": True}, headers=auth_headers)
    assert response.status_code == 200
    stored = db_session.get(LearningSchedule, schedule["id"])
    assert stored.completed is True
    assert stored.completed_at is not None

    response = client.patch(f"/api/v1/learning/schedules/{schedule['id']}",
                            json={"completed": False}, headers=auth_headers)
    assert response.status_code == 200
    db_session.refresh(stored)
    assert stored.completed is False
    assert stored.completed_at is None


def test_schedule_update_all_fields(client, auth_headers):
    """프론트 수정 모달이 보내는 payload 그대로 PATCH — 날짜 포함 전체 필드.

    회귀 방지: ScheduleUpdate의 date 필드가 Optional[None]으로 잘못 해석되어
    날짜 수정이 422로 거부되던 버그.
    """
    goal = _create_goal(client, auth_headers)
    schedule = _create_schedule(client, auth_headers, goal["id"])

    response = client.patch(f"/api/v1/learning/schedules/{schedule['id']}", json={
        "goal_id": goal["id"],  # 프론트가 함께 보내는 잉여 필드 (무시되어야 함)
        "date": "2026-08-15",
        "time": "14:30",
        "content": "수정된 일정",
        "duration_minutes": 90,
    }, headers=auth_headers)
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["date"] == "2026-08-15"
    assert updated["time"] == "14:30"
    assert updated["content"] == "수정된 일정"
    assert updated["duration_minutes"] == 90


def test_goal_delete_cascades_schedules(client, auth_headers, db_session):
    from app.models.models import LearningSchedule

    goal = _create_goal(client, auth_headers)
    _create_schedule(client, auth_headers, goal["id"])

    response = client.delete(f"/api/v1/learning/goals/{goal['id']}",
                             headers=auth_headers)
    assert response.status_code == 204
    assert db_session.query(LearningSchedule).count() == 0


# --- P8: 목표-레벨 연결 진도율 ---

def _seed_level_lessons(db, level, count, completed_user_id=None,
                        completed_count=0):
    """해당 레벨의 현행 레슨 count개를 만들고, 앞에서 completed_count개를
    completed_user_id의 완료로 기록한다."""
    from app.crud import crud_lessons, crud_learning

    generation = crud_lessons.create_generation(db, source="import")
    lessons = []
    for i in range(count):
        lesson = crud_lessons.upsert_lesson(db, level, f"lesson-{level}-{i}",
                                            f"레슨 {i}")
        crud_lessons.insert_version(db, lesson, generation.id, {
            "title": f"레슨 {i}", "level": level,
            "core_concepts": "내용", "code_examples": [], "quizzes": [],
        }, position=i + 1)
        lessons.append(lesson)
    db.commit()
    crud_lessons.finalize_generation(db, generation.id)

    for lesson in lessons[:completed_count]:
        crud_learning.upsert_lesson_progress(
            db, completed_user_id, lesson.id,
            done=1, correct=1, total=1, completed=True)
    return lessons


def test_goal_progress_includes_linked_level_lessons(client, auth_headers,
                                                     db_session, auth_user):
    _seed_level_lessons(db_session, "중급", 4,
                        completed_user_id=auth_user.id, completed_count=1)
    goal = _create_goal(client, auth_headers, linked_level="중급")
    schedule = _create_schedule(client, auth_headers, goal["id"])
    client.patch(f"/api/v1/learning/schedules/{schedule['id']}",
                 json={"completed": True}, headers=auth_headers)

    stored = client.get("/api/v1/learning/goals", headers=auth_headers).json()[0]
    # (일정 1 + 레슨 1) / (일정 1 + 레슨 4) = 40.0
    assert stored["progress"] == 40.0
    assert stored["progress_detail"] == {
        "schedule_done": 1, "schedule_total": 1,
        "lesson_done": 1, "lesson_total": 4,
    }


def test_goal_progress_without_linked_level_unchanged(client, auth_headers,
                                                      db_session, auth_user):
    # 레슨과 완료 기록이 있어도, 레벨을 연결하지 않은 목표에는 합산되지 않는다
    _seed_level_lessons(db_session, "초급", 3,
                        completed_user_id=auth_user.id, completed_count=2)
    goal = _create_goal(client, auth_headers)
    schedule = _create_schedule(client, auth_headers, goal["id"])
    client.patch(f"/api/v1/learning/schedules/{schedule['id']}",
                 json={"completed": True}, headers=auth_headers)

    stored = client.get("/api/v1/learning/goals", headers=auth_headers).json()[0]
    assert stored["progress"] == 100.0
    assert stored["progress_detail"]["lesson_total"] == 0


def test_linked_level_counts_only_current_lessons(client, auth_headers,
                                                  db_session, auth_user):
    from datetime import datetime

    lessons = _seed_level_lessons(db_session, "고급", 3,
                                  completed_user_id=auth_user.id,
                                  completed_count=0)
    # 한 개는 보관 처리 — 분모에서 빠져야 한다
    lessons[0].archived_at = datetime.now()
    db_session.commit()

    _create_goal(client, auth_headers, linked_level="고급")
    stored = client.get("/api/v1/learning/goals", headers=auth_headers).json()[0]
    assert stored["progress_detail"]["lesson_total"] == 2


# --- P9: 대시보드 ---

def _seed_completed_schedule(db, user_id, goal_id, schedule_date,
                             duration=60):
    from datetime import date as date_cls

    from app.crud import crud_learning

    return crud_learning.create_schedule(
        db, user_id, goal_id=goal_id,
        schedule_date=date_cls.fromisoformat(schedule_date), time="09:00",
        content="학습", duration_minutes=duration, completed=True)


def test_dashboard_best_streak_exceeds_current(client, auth_headers,
                                               db_session, auth_user):
    from datetime import date as date_cls

    from app.crud import crud_learning

    goal = _create_goal(client, auth_headers)
    # 과거 5연속 (7/10~7/14) + 현재 2연속 (7/27~7/28)
    for day in ["2026-07-10", "2026-07-11", "2026-07-12", "2026-07-13",
                "2026-07-14", "2026-07-27", "2026-07-28"]:
        _seed_completed_schedule(db_session, auth_user.id, goal["id"], day)

    stats = crud_learning.get_dashboard_stats(
        db_session, auth_user.id, today=date_cls(2026, 7, 28))
    assert stats["best_streak"] == 5
    assert stats["current_streak"] == 2


def test_dashboard_weekly_pattern_shape(client, auth_headers, db_session,
                                        auth_user):
    from datetime import date as date_cls

    from app.crud import crud_learning

    goal = _create_goal(client, auth_headers)
    # 2026-07-28은 화요일. 이번 주(일 7/26 ~ 토 8/1)의 완료 일정만 집계
    _seed_completed_schedule(db_session, auth_user.id, goal["id"],
                             "2026-07-27", duration=90)   # 월
    _seed_completed_schedule(db_session, auth_user.id, goal["id"],
                             "2026-07-19", duration=60)   # 지난주 — 제외

    stats = crud_learning.get_dashboard_stats(
        db_session, auth_user.id, today=date_cls(2026, 7, 28))
    assert len(stats["weekly_pattern"]) == 7
    assert stats["weekly_pattern"][1] == 1.5   # 월요일 칸
    assert sum(stats["weekly_pattern"]) == 1.5  # 지난주 미포함
    assert stats["weekly_hours"] == 1.5


def test_dashboard_empty_user_returns_zeros(client, auth_headers):
    response = client.get("/api/v1/learning/dashboard", headers=auth_headers)
    assert response.status_code == 200
    assert response.json() == {
        "overall_progress": 0.0, "completed_goals": 0, "total_goals": 0,
        "weekly_hours": 0.0, "weekly_pattern": [0.0] * 7,
        "current_streak": 0, "best_streak": 0,
    }


# --- P6: 로컬 데이터 이관 ---

def test_import_maps_local_goal_ids(client, auth_headers):
    response = client.post("/api/v1/learning/import", json={
        "goals": [
            {"local_id": 111, "title": "로컬 목표 A", "category": "programming",
             "deadline": "2026-12-31", "daily_study_time": 60},
            {"local_id": 222, "title": "로컬 목표 B", "category": "design",
             "deadline": "2026-12-31", "daily_study_time": 30},
        ],
        "schedules": [
            {"local_goal_id": 222, "date": "2026-08-01", "time": "09:00",
             "content": "B의 일정", "duration_minutes": 60},
        ],
    }, headers=auth_headers)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "goals_created": 2, "schedules_created": 1, "schedules_skipped": 0}

    # 일정이 올바른 목표(B)에 붙었는지 — B만 schedule_total 1
    goals = client.get("/api/v1/learning/goals", headers=auth_headers).json()
    by_title = {g["title"]: g for g in goals}
    assert by_title["로컬 목표 B"]["progress_detail"]["schedule_total"] == 1
    assert by_title["로컬 목표 A"]["progress_detail"]["schedule_total"] == 0


def test_import_skips_orphan_schedules(client, auth_headers):
    response = client.post("/api/v1/learning/import", json={
        "goals": [
            {"local_id": 1, "title": "목표", "category": "other",
             "deadline": "2026-12-31", "daily_study_time": 60},
        ],
        "schedules": [
            {"local_goal_id": 1, "date": "2026-08-01", "time": "09:00",
             "content": "연결됨", "duration_minutes": 60},
            {"local_goal_id": 999, "date": "2026-08-01", "time": "10:00",
             "content": "고아 일정", "duration_minutes": 60},
        ],
    }, headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["schedules_created"] == 1
    assert response.json()["schedules_skipped"] == 1


def test_import_rejects_oversized_payload(client, auth_headers):
    goals = [
        {"local_id": i, "title": f"목표 {i}", "category": "other",
         "deadline": "2026-12-31", "daily_study_time": 60}
        for i in range(501)
    ]
    response = client.post("/api/v1/learning/import",
                           json={"goals": goals, "schedules": []},
                           headers=auth_headers)
    assert response.status_code == 422


def test_import_preserves_completed_flag(client, auth_headers, db_session):
    from app.models.models import LearningSchedule

    response = client.post("/api/v1/learning/import", json={
        "goals": [
            {"local_id": 1, "title": "목표", "category": "other",
             "deadline": "2026-12-31", "daily_study_time": 60},
        ],
        "schedules": [
            {"local_goal_id": 1, "date": "2026-08-01", "time": "09:00",
             "content": "완료된 일정", "duration_minutes": 60,
             "completed": True},
        ],
    }, headers=auth_headers)
    assert response.status_code == 200

    stored = db_session.query(LearningSchedule).one()
    assert stored.completed is True
    assert stored.completed_at is not None


def test_goal_progress_counts_completed_schedules(client, auth_headers):
    goal = _create_goal(client, auth_headers)
    schedules = [_create_schedule(client, auth_headers, goal["id"],
                                  date=f"2026-08-0{i}") for i in range(1, 5)]
    for schedule in schedules[:2]:
        client.patch(f"/api/v1/learning/schedules/{schedule['id']}",
                     json={"completed": True}, headers=auth_headers)

    response = client.get("/api/v1/learning/goals", headers=auth_headers)
    assert response.status_code == 200
    stored = response.json()[0]
    assert stored["progress"] == 50.0
    assert stored["progress_detail"]["schedule_done"] == 2
    assert stored["progress_detail"]["schedule_total"] == 4


# --- 입력값 검증 ---

SCHEDULE_PAYLOAD = {
    "date": "2026-12-28", "time": "20:00", "content": "Effect 복습",
    "duration_minutes": 60,
}


@pytest.fixture()
def goal_url(client, auth_headers):
    goal = _create_goal(client, auth_headers, linked_level="초급")
    return f"/api/v1/learning/goals/{goal['id']}"


@pytest.fixture()
def schedule_url(client, auth_headers, goal_url):
    response = client.post("/api/v1/learning/schedules", headers=auth_headers, json={
        **SCHEDULE_PAYLOAD, "goal_id": int(goal_url.rsplit("/", 1)[1])})
    assert response.status_code == 201, response.text
    return f"/api/v1/learning/schedules/{response.json()['id']}"


@pytest.mark.parametrize("field", ["title", "category", "deadline", "daily_study_time"])
def test_patch_goal_rejects_null(client, auth_headers, goal_url, field):
    response = client.patch(goal_url, json={field: None}, headers=auth_headers)
    assert response.status_code == 422


def test_patch_goal_clears_optional_fields_with_null(client, auth_headers, goal_url):
    response = client.patch(goal_url, headers=auth_headers, json={
        "description": None, "linked_level": None})

    assert response.status_code == 200
    assert response.json()["description"] is None
    assert response.json()["linked_level"] is None
    assert response.json()["title"] == GOAL_PAYLOAD["title"]


@pytest.mark.parametrize("field", ["date", "time", "content", "duration_minutes"])
def test_patch_schedule_rejects_null(client, auth_headers, schedule_url, field):
    response = client.patch(schedule_url, json={field: None}, headers=auth_headers)
    assert response.status_code == 422


@pytest.mark.parametrize("time", ["99:99", "24:00", "23:60", "9:00"])
def test_schedule_rejects_invalid_time(client, auth_headers, goal_url, schedule_url, time):
    created = client.post("/api/v1/learning/schedules", headers=auth_headers, json={
        **SCHEDULE_PAYLOAD, "goal_id": int(goal_url.rsplit("/", 1)[1]), "time": time})
    patched = client.patch(schedule_url, json={"time": time}, headers=auth_headers)

    assert (created.status_code, patched.status_code) == (422, 422)


@pytest.mark.parametrize("time", ["00:00", "19:59", "23:59"])
def test_schedule_accepts_valid_time(client, auth_headers, schedule_url, time):
    response = client.patch(schedule_url, json={"time": time}, headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["time"] == time


@pytest.mark.parametrize("override", [
    {"category": "cooking"}, {"linked_level": "입문"}, {"linked_level": "x" * 21}])
def test_goal_rejects_unknown_category_and_level(client, auth_headers, goal_url, override):
    created = client.post("/api/v1/learning/goals", headers=auth_headers,
                          json={**GOAL_PAYLOAD, **override})
    patched = client.patch(goal_url, json=override, headers=auth_headers)

    assert (created.status_code, patched.status_code) == (422, 422)


@pytest.mark.parametrize("goal_override, schedule_override", [
    ({"category": "cooking"}, {}), ({}, {"time": "99:99"})])
def test_import_rejects_invalid_values(client, auth_headers, goal_override,
                                       schedule_override):
    response = client.post("/api/v1/learning/import", headers=auth_headers, json={
        "goals": [{**GOAL_PAYLOAD, "local_id": 1, **goal_override}],
        "schedules": [{**SCHEDULE_PAYLOAD, "local_goal_id": 1, **schedule_override}]})

    assert response.status_code == 422
    assert client.get("/api/v1/learning/goals", headers=auth_headers).json() == []
