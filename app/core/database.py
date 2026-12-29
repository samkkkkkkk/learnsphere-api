# backend/app/core/database.py
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.ext.declarative import declarative_base
import os
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")

engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
# session_scope 전용 연결. 스트리밍은 이벤트 루프에서 저장하므로, 요청들이 연결을 다 쓰고 있을 때
# 같은 풀에서 기다리면 루프가 막혀 연결을 돌려줄 요청도 끝나지 못한다(서버 전체가 멈춘다).
_ScopeSession = sessionmaker(
    autocommit=False, autoflush=False, bind=create_engine(DATABASE_URL))
Base = declarative_base()

# 데이터베이스 세션을 가져오는 함수 (의존성 주입용)
# 동기 함수로 만들면 정리(close)도 스레드에서 실행된다. 요청이 몰리면 스레드는 모두 연결을 기다리고
# 연결을 쥔 요청은 스레드를 기다려 서버가 멈추므로, 정리는 이벤트 루프에서 바로 한다.
async def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope():
    """요청과 별개로 짧게 쓰고 닫는 세션.

    스트리밍 응답처럼 요청 의존성의 수명보다 오래 사는 작업이 쓴다.
    (get_db가 준 세션은 응답 본문이 끝나기 전에 닫힐 수 있다.)
    """
    db = _ScopeSession()
    try:
        yield db
    finally:
        db.close()


def get_session_scope():
    """session_scope 자체를 주입한다 (테스트에서 갈아끼울 수 있도록 의존성으로 노출)."""
    return session_scope