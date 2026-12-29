# app/api/auth_api.py
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from ..core.auth import create_access_token, get_current_user, verify_password
from ..core.database import get_db
from ..core.rate_limit import (
    client_ip, login_attempts, login_failures, password_slot, signup_attempts,
)
from ..crud import crud_users
from ..models.models import User
from ..schemas.auth import LoginRequest, SignupRequest, TokenResponse, UserOut

router = APIRouter(prefix="/auth", tags=["Auth"])


@router.post("/signup", response_model=TokenResponse,
             status_code=status.HTTP_201_CREATED, dependencies=[Depends(password_slot)])
def signup(request: SignupRequest, http_request: Request, db: Session = Depends(get_db)):
    """회원가입 후 바로 쓸 수 있도록 토큰까지 발급합니다."""
    signup_attempts.hit(client_ip(http_request))
    if crud_users.get_by_email(db, request.email):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="이미 가입된 이메일입니다.")

    user = crud_users.create_user(
        db, email=request.email, password=request.password, nickname=request.nickname)

    return TokenResponse(access_token=create_access_token(user.id))


@router.post("/login", response_model=TokenResponse, dependencies=[Depends(password_slot)])
def login(request: LoginRequest, http_request: Request, db: Session = Depends(get_db)):
    ip = client_ip(http_request)
    login_attempts.hit(ip)
    # 동시에 온 시도가 함께 통과하지 않도록 먼저 실패로 세고, 성공하면 지운다.
    # 이메일만으로 세면 남의 계정을 일부러 잠글 수 있어 IP와 묶는다.
    account = f"{ip} {request.email.lower()}"
    login_failures.hit(account)

    user = crud_users.get_by_email(db, request.email)

    # 이메일 존재 여부가 드러나지 않도록 두 경우 모두 같은 메시지와 같은 시간을 쓴다
    if not verify_password(request.password, user.password_hash if user else None):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="이메일 또는 비밀번호가 올바르지 않습니다.")
    login_failures.clear(account)

    return TokenResponse(access_token=create_access_token(user.id))


@router.get("/me", response_model=UserOut)
def me(current_user: User = Depends(get_current_user)):
    return current_user
