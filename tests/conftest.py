# tests/conftest.py
"""DB 테스트 인프라.

주의: app.core.database가 import 시점에 create_engine(DATABASE_URL)을 실행하므로,
app 모듈을 import하기 **전에** DATABASE_URL을 SQLite로 고정해야 한다.
(database.py의 load_dotenv()는 이미 설정된 환경 변수를 덮어쓰지 않는다.)
"""
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("ADMIN_API_KEY", "test-admin-key")
# HS256은 32바이트 이상을 권장한다 (미만이면 PyJWT가 경고)
os.environ.setdefault("JWT_SECRET_KEY", "test-jwt-secret-key-for-pytest-0123456789")
# 서버 기동 시 임베딩 모델(약 2.6GB) 선로드를 끈다. 테스트는 임베딩을 가짜로 대체한다.
os.environ.setdefault("EMBEDDING_PRELOAD", "false")
# .env에 Langfuse 키가 있어도 테스트 기록을 실제 프로젝트로 보내지 않는다.
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"

from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import rate_limit
from app.core.database import Base, get_db, get_session_scope
from app.models import models  # noqa: F401 — Base.metadata에 테이블 등록


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    """로그인·가입 횟수는 서버 메모리에 남으므로 테스트마다 지운다."""
    rate_limit.reset()


@pytest.fixture()
def db_engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture()
def db_session(db_engine):
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=db_engine)
    session = TestingSessionLocal()
    yield session
    session.close()


@pytest.fixture()
def client(db_session):
    """get_db를 테스트 세션으로 오버라이드한 TestClient.

    app.main import가 무겁기(임베딩 모델 등) 때문에 fixture 내부에서 지연 import한다.
    """
    from fastapi.testclient import TestClient
    from app.main import app

    def _override_get_db():
        yield db_session

    @contextmanager
    def _test_scope():
        # 스트리밍 응답이 여는 별도 세션도 테스트 DB를 보게 한다 (닫지는 않는다)
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_session_scope] = lambda: _test_scope
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_session_scope, None)


@pytest.fixture()
def auth_user(db_session):
    """테스트용 학습자 계정 하나."""
    from app.crud import crud_users

    return crud_users.create_user(
        db_session, email="learner@example.com", password="password123",
        nickname="학습자")


@pytest.fixture()
def auth_headers(auth_user):
    """auth_user로 로그인한 Authorization 헤더."""
    from app.core.auth import create_access_token

    return {"Authorization": f"Bearer {create_access_token(auth_user.id)}"}
