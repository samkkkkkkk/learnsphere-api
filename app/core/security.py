# backend/app/core/security.py
import os
import secrets
from typing import Optional
from fastapi import Header, HTTPException, Request

from .rate_limit import admin_key_failures, client_ip

EXAMPLE_PREFIX = "your-"  # ENV_EXAMPLE.txt의 예시 값은 모두 이렇게 시작한다
JWT_SECRET_MIN_BYTES = 32  # HS256 서명 키의 최소 길이


class SecretConfigError(Exception):
    """그대로 쓰면 안 되는 비밀값. 서버를 켜지 않는다."""


def check_secrets() -> None:
    """공개된 예시 값이나 짧은 서명 키를 쓰고 있으면 SecretConfigError를 낸다.

    예시 값은 저장소에 공개되어 있어, 그대로 쓰면 누구나 관리자 API를 부르거나
    로그인 토큰을 위조할 수 있다. 비어 있는 값은 요청할 때 503으로 막히므로 여기서 다루지 않는다.
    """
    problems = []
    for name in ("ADMIN_API_KEY", "JWT_SECRET_KEY"):
        value = os.getenv(name, "")
        if value.strip().lower().startswith(EXAMPLE_PREFIX):
            problems.append(f"{name}가 ENV_EXAMPLE.txt의 예시 값입니다.")
        elif name == "JWT_SECRET_KEY" and 0 < len(value.encode("utf-8")) < JWT_SECRET_MIN_BYTES:
            problems.append(f"{name}가 {JWT_SECRET_MIN_BYTES}바이트보다 짧습니다.")
    if problems:
        raise SecretConfigError(
            " ".join(problems) + " .env의 값을 새로 만든 키로 바꾼 뒤 서버를 다시 켜세요."
            ' (키 만들기: python -c "import secrets; print(secrets.token_urlsafe(32))")')


def verify_admin_key(request: Request,
                     x_admin_api_key: Optional[str] = Header(None, alias="X-Admin-API-Key")):
    """
    관리자 전용 엔드포인트 보호용 의존성.
    요청 헤더 'X-Admin-API-Key'가 환경 변수 ADMIN_API_KEY와 일치해야 통과합니다.
    같은 IP에서 여러 번 틀리면 한동안 맞는 키도 429로 막습니다.
    """
    expected = os.getenv("ADMIN_API_KEY")
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="서버에 ADMIN_API_KEY가 설정되지 않았습니다. .env 파일에 ADMIN_API_KEY를 설정해주세요.",
        )
    invalid = HTTPException(status_code=401, detail="유효하지 않은 관리자 API 키입니다.")
    if not x_admin_api_key:
        raise invalid
    ip = client_ip(request)
    admin_key_failures.check(ip)
    # 문자열로 비교하면 한글 등이 들어온 키에서 TypeError가 난다
    if not secrets.compare_digest(x_admin_api_key.encode("utf-8"), expected.encode("utf-8")):
        admin_key_failures.hit(ip)
        raise invalid
