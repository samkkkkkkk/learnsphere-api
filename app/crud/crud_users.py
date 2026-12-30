# app/crud/crud_users.py
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..core.auth import hash_password
from ..models.models import User


def get_by_email(db: Session, email: str) -> Optional[User]:
    """대소문자를 구분하지 않고 찾는다. 휴대폰 자판이 첫 글자를 대문자로 바꿔도 로그인되게 한다.

    예전에는 구분했기 때문에 대소문자만 다른 계정이 함께 있을 수 있다. 그때는 입력과 똑같은 계정을 고른다.
    """
    return (db.query(User)
            .filter(func.lower(User.email) == email.lower())
            .order_by((User.email == email).desc(), User.id)
            .first())


def create_user(db: Session, email: str, password: str, nickname: str) -> User:
    user = User(
        email=email.lower(),
        password_hash=hash_password(password),
        nickname=nickname,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user
