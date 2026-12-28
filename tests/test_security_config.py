# tests/test_security_config.py
"""서버를 켤 때 하는 비밀값 검사."""
from pathlib import Path

import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient

from app.core.security import SecretConfigError, check_secrets

GOOD_ADMIN_KEY = "k3Yq-admin"
GOOD_JWT_KEY = "a" * 32
EXAMPLE = dotenv_values(Path(__file__).parent.parent / "ENV_EXAMPLE.txt")


def _set(monkeypatch, admin, jwt_key):
    for name, value in (("ADMIN_API_KEY", admin), ("JWT_SECRET_KEY", jwt_key)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


@pytest.mark.parametrize("admin, jwt_key", [
    (GOOD_ADMIN_KEY, GOOD_JWT_KEY),
    (GOOD_ADMIN_KEY, "가" * 11),  # 글자 수가 아니라 바이트로 잰다 (33바이트)
    (None, None),  # 비어 있으면 서버는 켜지고, 요청할 때 503으로 막힌다
    ("", ""),
])
def test_accepts_safe_or_empty_values(monkeypatch, admin, jwt_key):
    _set(monkeypatch, admin, jwt_key)
    check_secrets()


@pytest.mark.parametrize("admin, jwt_key, named", [
    (EXAMPLE["ADMIN_API_KEY"], GOOD_JWT_KEY, "ADMIN_API_KEY"),
    (GOOD_ADMIN_KEY, EXAMPLE["JWT_SECRET_KEY"], "JWT_SECRET_KEY"),
    (" YOUR-admin-api-key ", GOOD_JWT_KEY, "ADMIN_API_KEY"),
    (GOOD_ADMIN_KEY, "a" * 31, "JWT_SECRET_KEY"),
    (GOOD_ADMIN_KEY, "   ", "JWT_SECRET_KEY"),
])
def test_rejects_example_or_short_values(monkeypatch, admin, jwt_key, named):
    _set(monkeypatch, admin, jwt_key)
    with pytest.raises(SecretConfigError) as error:
        check_secrets()
    names = {name for name in ("ADMIN_API_KEY", "JWT_SECRET_KEY") if f"{name}가" in str(error.value)}
    assert names == {named}


def test_reports_every_problem_without_the_value(monkeypatch):
    _set(monkeypatch, EXAMPLE["ADMIN_API_KEY"], "short-secret")
    with pytest.raises(SecretConfigError) as error:
        check_secrets()
    message = str(error.value)
    assert "ADMIN_API_KEY가" in message and "JWT_SECRET_KEY가" in message
    assert "short-secret" not in message


def test_server_does_not_start_with_example_key(monkeypatch):
    from app import main

    _set(monkeypatch, EXAMPLE["ADMIN_API_KEY"], GOOD_JWT_KEY)
    # 비밀값 검사가 DB를 건드리는 정리 작업보다 먼저여야 한다
    monkeypatch.setattr(main, "fail_interrupted_jobs", lambda: pytest.fail("검사 전에 DB를 썼다"))
    with pytest.raises(SecretConfigError):
        with TestClient(main.app):
            pass
