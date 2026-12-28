# app/crud/crud_learning.py
"""학습 매니저(목표/일정) CRUD.

진도율은 저장하지 않는다 — get_goal_stats가 조회 시점에 완료 비율을 집계한다.
"""
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from ..models.models import LearningGoal, LearningSchedule, LessonProgress


# --- 목표 ---

def create_goal(db: Session, user_id: int, *, title: str, category: str,
                deadline, daily_study_time: int,
                description: Optional[str] = None,
                linked_level: Optional[str] = None) -> LearningGoal:
    goal = LearningGoal(
        user_id=user_id, title=title, category=category, deadline=deadline,
        daily_study_time=daily_study_time, description=description,
        linked_level=linked_level)
    db.add(goal)
    db.commit()
    db.refresh(goal)
    return goal


def list_goals(db: Session, user_id: int) -> List[LearningGoal]:
    """본인 목표만 최근 생성 순으로 반환한다."""
    return (db.query(LearningGoal)
            .filter(LearningGoal.user_id == user_id)
            .order_by(LearningGoal.id.desc())
            .all())


def get_owned_goal(db: Session, goal_id: int,
                   user_id: int) -> Optional[LearningGoal]:
    """소유자가 일치하는 목표만 돌려준다. 남의 목표는 None."""
    return (db.query(LearningGoal)
            .filter(LearningGoal.id == goal_id, LearningGoal.user_id == user_id)
            .first())


def update_goal(db: Session, goal: LearningGoal,
                fields: Dict) -> LearningGoal:
    """보낸 필드만 반영한다 (PATCH)."""
    for key, value in fields.items():
        setattr(goal, key, value)
    db.commit()
    db.refresh(goal)
    return goal


def delete_goal(db: Session, goal: LearningGoal) -> None:
    db.delete(goal)  # 일정은 cascade로 함께 삭제
    db.commit()


# --- 일정 ---

def create_schedule(db: Session, user_id: int, *, goal_id: int,
                    schedule_date: date, time: str, content: str,
                    duration_minutes: int,
                    completed: bool = False) -> LearningSchedule:
    schedule = LearningSchedule(
        user_id=user_id, goal_id=goal_id, date=schedule_date, time=time,
        content=content, duration_minutes=duration_minutes,
        completed=completed,
        completed_at=datetime.now() if completed else None)
    db.add(schedule)
    db.commit()
    db.refresh(schedule)
    return schedule


def list_schedules(db: Session, user_id: int, start: Optional[date] = None,
                   end: Optional[date] = None) -> List[LearningSchedule]:
    """본인 일정을 날짜 범위로 조회한다 (주간/월간 공용)."""
    query = (db.query(LearningSchedule)
             .filter(LearningSchedule.user_id == user_id))
    if start is not None:
        query = query.filter(LearningSchedule.date >= start)
    if end is not None:
        query = query.filter(LearningSchedule.date <= end)
    return query.order_by(LearningSchedule.date,
                          LearningSchedule.time,
                          LearningSchedule.id).all()


def get_owned_schedule(db: Session, schedule_id: int,
                       user_id: int) -> Optional[LearningSchedule]:
    """소유자가 일치하는 일정만 돌려준다. 남의 일정은 None."""
    return (db.query(LearningSchedule)
            .filter(LearningSchedule.id == schedule_id,
                    LearningSchedule.user_id == user_id)
            .first())


def update_schedule(db: Session, schedule: LearningSchedule,
                    fields: Dict) -> LearningSchedule:
    """보낸 필드만 반영한다. completed 전환 시 completed_at을 함께 관리한다."""
    completed = fields.pop("completed", None)
    if completed is not None and completed != schedule.completed:
        schedule.completed = completed
        schedule.completed_at = datetime.now() if completed else None

    for key, value in fields.items():
        setattr(schedule, key, value)
    db.commit()
    db.refresh(schedule)
    return schedule


def delete_schedule(db: Session, schedule: LearningSchedule) -> None:
    db.delete(schedule)
    db.commit()


# --- 레슨 퀴즈 진도 ---

def _apply_progress(row: LessonProgress, *, done: int, correct: int,
                    total: int, completed: bool) -> None:
    """진도 값을 반영한다. 완료가 풀리면 completed_at도 비운다."""
    row.done = done
    row.correct = correct
    row.total = total
    if completed and not row.completed:
        row.completed_at = datetime.now()
    elif not completed:
        row.completed_at = None
    row.completed = completed


def upsert_lesson_progress(db: Session, user_id: int, lesson_id: int, *,
                           done: int, correct: int, total: int,
                           completed: bool) -> LessonProgress:
    """(user, lesson)당 1행 유지 — 있으면 갱신, 없으면 생성."""
    row = (db.query(LessonProgress)
           .filter(LessonProgress.user_id == user_id,
                   LessonProgress.lesson_id == lesson_id)
           .first())
    if row is None:
        row = LessonProgress(user_id=user_id, lesson_id=lesson_id)
        db.add(row)
    _apply_progress(row, done=done, correct=correct, total=total,
                    completed=completed)
    db.commit()
    db.refresh(row)
    return row


def list_lesson_progress(db: Session, user_id: int) -> List[LessonProgress]:
    return (db.query(LessonProgress)
            .filter(LessonProgress.user_id == user_id)
            .order_by(LessonProgress.lesson_id)
            .all())


def import_lesson_progress(db: Session, user_id: int, items,
                           valid_lesson_ids) -> Dict[str, int]:
    """로컬 퀴즈 기록을 한 트랜잭션으로 이관한다.

    없는(보관 포함) 레슨은 건너뛴다. 이미 서버 기록이 있으면 갱신한다.
    """
    existing = {row.lesson_id: row for row in list_lesson_progress(db, user_id)}
    created = updated = skipped = 0

    for item in items:
        if item.lesson_id not in valid_lesson_ids:
            skipped += 1
            continue
        row = existing.get(item.lesson_id)
        if row is None:
            row = LessonProgress(user_id=user_id, lesson_id=item.lesson_id)
            db.add(row)
            existing[item.lesson_id] = row
            created += 1
        else:
            updated += 1
        _apply_progress(row, done=item.done, correct=item.correct,
                        total=item.total, completed=item.completed)

    db.commit()
    return {"created": created, "updated": updated, "skipped": skipped}


# --- 로컬 데이터 이관 ---

def import_local_data(db: Session, user_id: int, goals, schedules
                      ) -> Dict[str, int]:
    """localStorage 데이터를 한 트랜잭션으로 이관한다.

    goals의 local_id → 신규 id 매핑으로 일정을 연결하고, 매핑이 없는
    일정은 건너뛴 수만 보고한다. 커밋은 마지막에 1회 — 중간 실패 시
    아무것도 남지 않아 재시도가 안전하다.
    """
    id_map: Dict[int, int] = {}
    for item in goals:
        goal = LearningGoal(
            user_id=user_id, title=item.title, category=item.category,
            deadline=item.deadline, daily_study_time=item.daily_study_time,
            description=item.description)
        db.add(goal)
        db.flush()  # 신규 id 확보 (커밋 아님)
        id_map[item.local_id] = goal.id

    schedules_created = 0
    schedules_skipped = 0
    for item in schedules:
        goal_id = id_map.get(item.local_goal_id)
        if goal_id is None:
            schedules_skipped += 1
            continue
        db.add(LearningSchedule(
            user_id=user_id, goal_id=goal_id, date=item.date, time=item.time,
            content=item.content, duration_minutes=item.duration_minutes,
            completed=item.completed,
            completed_at=datetime.now() if item.completed else None))
        schedules_created += 1

    db.commit()
    return {
        "goals_created": len(goals),
        "schedules_created": schedules_created,
        "schedules_skipped": schedules_skipped,
    }


# --- 진도율 집계 ---

def _level_lesson_stats(db: Session, user_id: int,
                        levels) -> Dict[str, Dict[str, int]]:
    """레벨별 (현행 레슨 수, 완료 레슨 수)를 사용자당 1회 집계한다.

    분모는 항상 현행(is_current, 미보관) 레슨 기준 — 세대 교체 후에도
    get_lesson_index와 자동으로 일관된다.
    """
    from . import crud_lessons

    index = crud_lessons.get_lesson_index(db)
    completed_ids = {
        row.lesson_id
        for row in (db.query(LessonProgress.lesson_id)
                    .filter(LessonProgress.user_id == user_id,
                            LessonProgress.completed.is_(True))
                    .all())
    }

    stats: Dict[str, Dict[str, int]] = {}
    for level in levels:
        lessons = index.get(level, [])
        stats[level] = {
            "total": len(lessons),
            "done": sum(1 for lesson in lessons
                        if lesson["id"] in completed_ids),
        }
    return stats


def get_goal_stats(db: Session, user_id: int) -> Dict[int, Dict[str, int]]:
    """goal_id별 진도 근거 수치를 한 번에 집계한다 (N+1 방지).

    반환: {goal_id: {schedule_done, schedule_total, lesson_done, lesson_total}}
    일정은 group by 1쿼리, 연결 레벨 레슨은 레벨별 1회 집계 후 분배한다.
    """
    rows = (db.query(
                LearningSchedule.goal_id,
                func.count(LearningSchedule.id),
                func.sum(case((LearningSchedule.completed, 1), else_=0)))
            .filter(LearningSchedule.user_id == user_id)
            .group_by(LearningSchedule.goal_id)
            .all())
    by_goal = {goal_id: (total, int(done or 0)) for goal_id, total, done in rows}

    goals = list_goals(db, user_id)
    linked_levels = {goal.linked_level for goal in goals if goal.linked_level}
    by_level = (_level_lesson_stats(db, user_id, linked_levels)
                if linked_levels else {})

    stats: Dict[int, Dict[str, int]] = {}
    for goal in goals:
        total, done = by_goal.get(goal.id, (0, 0))
        level_stat = by_level.get(goal.linked_level, {"total": 0, "done": 0})
        stats[goal.id] = {
            "schedule_done": done, "schedule_total": total,
            "lesson_done": level_stat["done"],
            "lesson_total": level_stat["total"],
        }
    return stats


# --- 대시보드 통계 ---

def _sunday_of(day: date) -> date:
    """해당 날짜가 속한 주의 일요일 (주간 통계는 일~토 기준 — 프론트 캘린더와 동일)."""
    return day - timedelta(days=(day.weekday() + 1) % 7)


def _streaks(completed_dates, today: date) -> Dict[str, int]:
    """완료 일정이 있는 날짜 집합에서 (현재 연속일, 역대 최장 연속일)을 계산한다.

    현재 연속일은 오늘부터 거슬러 세되, 오늘이 비어 있으면 어제까지의
    연속을 인정한다 (아직 오늘 학습 전일 수 있으므로 — 기존 화면 동작과 동일).
    """
    if not completed_dates:
        return {"current": 0, "best": 0}

    current = 0
    offset = 0
    while True:
        day = today - timedelta(days=offset)
        if day in completed_dates:
            current += 1
        elif offset > 0:
            break
        offset += 1
        if offset > (today - min(completed_dates)).days + 1:
            break

    best = run = 1
    ordered = sorted(completed_dates)
    for previous, current_day in zip(ordered, ordered[1:]):
        run = run + 1 if (current_day - previous).days == 1 else 1
        best = max(best, run)

    return {"current": current, "best": best}


def get_dashboard_stats(db: Session, user_id: int, today: date) -> Dict:
    """진도현황 탭의 통계 일괄. today를 인자로 받아 테스트 가능하게 한다."""
    stats = get_goal_stats(db, user_id)
    progresses = [calc_progress(detail) for detail in stats.values()]
    overall = round(sum(progresses) / len(progresses), 1) if progresses else 0.0

    completed_rows = (db.query(LearningSchedule)
                      .filter(LearningSchedule.user_id == user_id,
                              LearningSchedule.completed.is_(True))
                      .all())

    week_start = _sunday_of(today)
    week_end = week_start + timedelta(days=6)
    weekly_pattern = [0.0] * 7  # 일~토
    weekly_minutes = 0
    for row in completed_rows:
        if week_start <= row.date <= week_end:
            weekly_pattern[(row.date.weekday() + 1) % 7] += \
                row.duration_minutes / 60
            weekly_minutes += row.duration_minutes

    streaks = _streaks({row.date for row in completed_rows}, today)

    return {
        "overall_progress": overall,
        "completed_goals": sum(1 for value in progresses if value >= 100),
        "total_goals": len(progresses),
        "weekly_hours": round(weekly_minutes / 60, 1),
        "weekly_pattern": [round(value, 2) for value in weekly_pattern],
        "current_streak": streaks["current"],
        "best_streak": streaks["best"],
    }


def calc_progress(detail: Dict[str, int]) -> float:
    """완료 비율 기반 진도율. 분모 0이면 0.0."""
    total = detail["schedule_total"] + detail["lesson_total"]
    if total == 0:
        return 0.0
    done = detail["schedule_done"] + detail["lesson_done"]
    return round(done / total * 100, 1)


# --- AI 피드백 스냅샷 ---

# 스냅샷에 담을 최근 일정 기간 (토큰 절약)
FEEDBACK_WINDOW_DAYS = 14
# 스냅샷에 나열할 목표와 오늘 일정의 최대 개수. 목표가 수백 개여도 LLM 입력이 커지지 않게 한다.
FEEDBACK_MAX_ROWS = 20


def build_feedback_snapshot(db: Session, user_id: int, today: date) -> str:
    """AI 피드백의 근거가 될 학습 현황을 사람이 읽는 텍스트로 조립한다."""
    lines: List[str] = []

    goals = list_goals(db, user_id)
    stats = get_goal_stats(db, user_id)
    lines.append(f"[학습 목표] 총 {len(goals)}개")
    for goal in goals[:FEEDBACK_MAX_ROWS]:
        detail = stats.get(goal.id, {})
        progress = calc_progress(detail) if detail else 0.0
        parts = [
            f"- {goal.title} (카테고리 {goal.category}, 마감 {goal.deadline}, "
            f"일일 목표 {goal.daily_study_time}분): 진도 {progress}%",
            f"일정 {detail.get('schedule_done', 0)}/{detail.get('schedule_total', 0)} 완료",
        ]
        if goal.linked_level:
            parts.append(
                f"{goal.linked_level} 레슨 {detail.get('lesson_done', 0)}/"
                f"{detail.get('lesson_total', 0)} 완료")
        lines.append(", ".join(parts))
    if len(goals) > FEEDBACK_MAX_ROWS:
        lines.append(f"- 이전 목표 {len(goals) - FEEDBACK_MAX_ROWS}개 생략")

    window_start = today - timedelta(days=FEEDBACK_WINDOW_DAYS)
    recent = list_schedules(db, user_id, window_start, today)
    done = [row for row in recent if row.completed]
    done_minutes = sum(row.duration_minutes for row in done)
    completion = round(len(done) / len(recent) * 100) if recent else 0
    lines.append(
        f"\n[최근 {FEEDBACK_WINDOW_DAYS}일 일정] 총 {len(recent)}개 중 "
        f"{len(done)}개 완료 (완료율 {completion}%), "
        f"완료한 학습 시간 {round(done_minutes / 60, 1)}시간")

    today_rows = [row for row in list_schedules(db, user_id, today, today)]
    if today_rows:
        lines.append("[오늘 일정]")
        for row in today_rows[:FEEDBACK_MAX_ROWS]:
            state = "완료" if row.completed else "예정"
            lines.append(f"- {row.time} {row.content} ({row.duration_minutes}분, {state})")
        if len(today_rows) > FEEDBACK_MAX_ROWS:
            lines.append(f"- 나머지 일정 {len(today_rows) - FEEDBACK_MAX_ROWS}개 생략")

    dashboard = get_dashboard_stats(db, user_id, today)
    lines.append(
        f"\n[통계] 전체 진도율 {dashboard['overall_progress']}%, "
        f"완료 목표 {dashboard['completed_goals']}/{dashboard['total_goals']}개, "
        f"이번 주 학습 {dashboard['weekly_hours']}시간, "
        f"연속 학습 {dashboard['current_streak']}일 "
        f"(최고 {dashboard['best_streak']}일)")

    return "\n".join(lines)
