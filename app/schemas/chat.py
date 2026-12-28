# app/schemas/chat.py
"""튜터 챗 요청/응답 스키마.

레슨 도메인(schemas.py)과 분리해 챗 관련 스키마만 모은다.
"""
from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator


class ChatTurn(BaseModel):
    """대화 한 줄."""
    role: Literal["user", "assistant"]
    content: str


# --- 세션 ---

class SessionCreateRequest(BaseModel):
    lesson_id: Optional[int] = Field(
        default=None, description="지정 시 해당 레슨 본문을 답변 근거에 우선 포함")


class SessionOut(BaseModel):
    id: int
    title: Optional[str] = None
    lesson_id: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class SourceRef(BaseModel):
    """답변 근거 문서 하나. 볼 수 있는 레슨과 연결되면 lesson_id/level이 채워진다."""
    title: str
    lesson_id: Optional[int] = None
    level: Optional[str] = None


class MessageOut(BaseModel):
    id: int
    role: str
    content: str
    sources: Optional[List[SourceRef]] = None
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True

    @field_validator("sources", mode="before")
    @classmethod
    def _upgrade_legacy_sources(cls, value):
        # 레슨 연결 이전에 저장된 메시지는 출처를 제목 문자열로만 갖고 있다
        if value is None:
            return None
        return [{"title": item} if isinstance(item, str) else item for item in value]


# --- 메시지 전송 ---

# 프론트 constants/limits.ts와 같은 값이어야 한다
MESSAGE_MAX_LENGTH = 2000


class MessageRequest(BaseModel):
    message: str = Field(
        min_length=1, max_length=MESSAGE_MAX_LENGTH, description="사용자 질문")


class ChatResponse(BaseModel):
    answer: str
    sources: List[SourceRef] = Field(default_factory=list, description="답변 근거 문서")
