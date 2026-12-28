# app/schemas/auth.py
"""학습자 인증 요청/응답 스키마."""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, EmailStr, Field, field_validator

# bcrypt는 72바이트를 넘는 비밀번호에 오류를 낸다. UTF-8에서 한글은 한 글자가 3바이트다.
PASSWORD_MAX_BYTES = 72


class SignupRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=PASSWORD_MAX_BYTES)
    nickname: str = Field(min_length=1, max_length=50)

    @field_validator("password")
    @classmethod
    def _password_fits_bcrypt(cls, value: str) -> str:
        if len(value.encode("utf-8")) > PASSWORD_MAX_BYTES:
            raise ValueError(
                "비밀번호가 너무 깁니다. 영문·숫자는 72자, 한글은 24자까지 쓸 수 있습니다.")
        return value


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserOut(BaseModel):
    id: int
    email: str
    nickname: str
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True
