# app/core/rate_limit.py
"""횟수 제한 설정과, 서버 메모리에서 세는 제한.

로그인·가입·관리자 키는 여기서 센다. 서버를 다시 켜면 초기화되고 서버를 여러 개 띄우면
따로 세므로, 그때는 Redis 같은 공용 저장소로 옮겨야 한다.
LLM 사용량은 services/llm_usage_service.py가 DB에 기록해 센다.
"""
import asyncio
import ipaddress
import math
import os
import threading
import time
from collections import deque

from fastapi import HTTPException, Request

DEFAULTS = {
    "LOGIN_FAILURE_LIMIT": 10,        # 같은 IP와 이메일의 로그인 실패, 15분
    "LOGIN_IP_LIMIT": 50,             # 같은 IP의 로그인 전체, 15분
    "SIGNUP_IP_LIMIT": 10,            # 같은 IP의 가입, 1시간
    "ADMIN_KEY_FAILURE_LIMIT": 10,    # 같은 IP의 관리자 키 실패, 15분
    "PASSWORD_CHECK_CONCURRENCY": 4,  # 동시에 처리하는 비밀번호 확인
    "LLM_USER_MINUTE_LIMIT": 5,       # 한 사람의 LLM 요청, 1분
    "LLM_USER_DAILY_LIMIT": 50,       # 한 사람의 LLM 요청, 24시간
    "LLM_TOTAL_DAILY_LIMIT": 400,     # 모든 사람의 LLM 요청, 24시간 (Gemini 무료 한도는 하루 500)
}
MINUTE, HOUR = 60, 3600
SLOT_WAIT_SECONDS = 2


def limit(name: str) -> int:
    value = os.getenv(name) or DEFAULTS[name]
    try:
        number = int(value)
    except ValueError:
        number = 0
    if number < 1:
        raise ValueError(f"{name}는 1 이상의 정수여야 합니다: {value!r}")
    return number


def check_settings() -> None:
    """잘못된 값이 요청마다 500을 내지 않도록 서버를 켤 때 확인한다."""
    for name in DEFAULTS:
        limit(name)


def wait_text(seconds: int) -> str:
    if seconds < MINUTE:
        return f"{seconds}초"
    if seconds < HOUR:
        return f"{math.ceil(seconds / MINUTE)}분"
    return f"{math.ceil(seconds / HOUR)}시간"


def too_many(message: str, seconds: float) -> HTTPException:
    seconds = max(1, math.ceil(seconds))
    return HTTPException(
        status_code=429, detail=f"{message} {wait_text(seconds)} 뒤에 다시 시도해주세요.",
        headers={"Retry-After": str(seconds)})


def client_ip(request: Request) -> str:
    """횟수를 셀 기준 주소. IPv6은 한 사람이 주소를 여러 개 쓰므로 /64로 묶는다.

    프록시 뒤에서는 uvicorn의 --proxy-headers와 --forwarded-allow-ips를 설정해야
    프록시 주소가 아닌 실제 주소가 들어온다.
    """
    host = request.client.host.split("%")[0] if request.client else "unknown"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if address.version == 4:
        return host
    if address.ipv4_mapped:
        return str(address.ipv4_mapped)
    return str(ipaddress.ip_network(f"{host}/64", strict=False))


class WindowLimiter:
    """최근 window초 동안의 횟수를 키별로 센다."""

    def __init__(self, setting: str, window: int, message: str):
        self.setting, self.window, self.message = setting, window, message
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._next_sweep = 0.0

    def check(self, key: str) -> None:
        """한도에 닿았으면 429. 횟수는 세지 않는다."""
        with self._lock:
            self._check(key, time.monotonic())

    def hit(self, key: str) -> None:
        """한도에 닿았으면 429, 아니면 한 번으로 센다."""
        with self._lock:
            now = time.monotonic()
            self._sweep(now)
            self._check(key, now)
            self._hits.setdefault(key, deque()).append(now)

    def clear(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._hits.clear()
            else:
                self._hits.pop(key, None)

    def _check(self, key: str, now: float) -> None:
        hits = self._hits.get(key)
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        if hits and len(hits) >= limit(self.setting):
            raise too_many(self.message, hits[0] + self.window - now)

    def _sweep(self, now: float) -> None:
        """기한이 지난 키를 지워 메모리가 계속 늘지 않게 한다."""
        if now < self._next_sweep:
            return
        self._next_sweep = now + self.window
        self._hits = {key: hits for key, hits in self._hits.items()
                      if hits and hits[-1] > now - self.window}


login_failures = WindowLimiter("LOGIN_FAILURE_LIMIT", 15 * MINUTE, "로그인에 여러 번 실패했습니다.")
login_attempts = WindowLimiter("LOGIN_IP_LIMIT", 15 * MINUTE, "로그인 시도가 너무 많습니다.")
signup_attempts = WindowLimiter("SIGNUP_IP_LIMIT", HOUR, "가입 시도가 너무 많습니다.")
admin_key_failures = WindowLimiter("ADMIN_KEY_FAILURE_LIMIT", 15 * MINUTE, "관리자 키를 여러 번 틀렸습니다.")

_password_slots: asyncio.Semaphore | None = None


async def password_slot():
    """비밀번호 확인(bcrypt)은 CPU를 오래 써서, 몰리면 다른 요청까지 느려진다.

    동시에 처리하는 수를 제한한다. 차례를 기다리는 요청이 스레드를 차지하지 않도록
    이벤트 루프에서 기다리게 한다.
    """
    global _password_slots
    if _password_slots is None:
        _password_slots = asyncio.Semaphore(limit("PASSWORD_CHECK_CONCURRENCY"))
    slots = _password_slots
    try:
        async with asyncio.timeout(SLOT_WAIT_SECONDS):
            await slots.acquire()
    except TimeoutError:
        raise too_many("로그인 요청이 몰렸습니다.", 5)
    try:
        yield
    finally:
        slots.release()


def reset() -> None:
    """메모리에서 센 횟수를 모두 지운다 (테스트용)."""
    global _password_slots
    _password_slots = None
    for limiter in (login_failures, login_attempts, signup_attempts, admin_key_failures):
        limiter.clear()
