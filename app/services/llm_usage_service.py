# app/services/llm_usage_service.py
"""학습자의 LLM 사용량 제한 (튜터 질문, 학습 피드백).

대화를 지우면 메시지도 지워지므로, 메시지 수가 아니라 별도 테이블에 기록해 센다.
"""
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..core.rate_limit import limit, too_many
from ..models.models import LlmRequest

LOCK_KEY = 7_202_612  # PostgreSQL advisory lock 번호. 이 기능에서만 쓴다.
DAY = timedelta(days=1)


def reserve(db: Session, user_id: int) -> int:
    """LLM을 부르기 전에 한 건을 기록하고 번호를 돌려준다. 한도에 닿았으면 기록하지 않고 429를 낸다.

    동시에 온 요청이 함께 통과하지 않도록 확인과 기록을 한 번에 한 건씩 처리한다.
    잠금은 commit이나 rollback 때 풀리므로, 거절할 때도 바로 rollback해 다음 요청을 막지 않는다.
    """
    rules = (
        ("LLM_USER_MINUTE_LIMIT", timedelta(minutes=1), user_id, "요청이 너무 빠릅니다."),
        ("LLM_USER_DAILY_LIMIT", DAY, user_id, "하루에 쓸 수 있는 AI 답변을 모두 썼습니다."),
        ("LLM_TOTAL_DAILY_LIMIT", DAY, None, "오늘 서비스 전체의 AI 사용량이 모두 찼습니다."),
    )
    try:
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK_KEY})
        now = datetime.now()
        for setting, window, owner, message in rules:
            query = db.query(LlmRequest.created_at)
            if owner is not None:
                query = query.filter(LlmRequest.user_id == owner)
            if setting == "LLM_USER_DAILY_LIMIT":
                query = query.filter(LlmRequest.failed.is_(False))
            # 한도만큼 거슬러 올라간 요청이 아직 기간 안이면 한도가 찬 것이다
            oldest = (query.order_by(LlmRequest.created_at.desc())
                      .offset(limit(setting) - 1).limit(1).scalar())
            if oldest is not None and oldest > now - window:
                raise too_many(message, (oldest + window - now).total_seconds())
        request = LlmRequest(user_id=user_id, created_at=now)
        db.add(request)
        db.flush()
        request_id = request.id  # commit 뒤에 읽으면 DB 연결을 다시 붙잡는다
        db.commit()
        return request_id
    except Exception:
        db.rollback()
        raise


def mark_failed(db: Session, request_id: int) -> None:
    """답변을 전혀 받지 못한 요청을 한 사람의 하루 횟수에서 뺀다.

    기록은 지우지 않는다. 실패해도 LLM에는 요청이 나갔으므로, 1분 제한과 서비스 전체 한도에서는
    계속 세어야 실패를 반복하는 요청을 막을 수 있다.
    """
    db.query(LlmRequest).filter(LlmRequest.id == request_id).update({"failed": True})
    db.commit()
