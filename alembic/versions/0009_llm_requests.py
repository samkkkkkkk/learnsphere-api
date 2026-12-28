"""LLM 사용량 기록 테이블 추가 (llm_requests)

학습자마다, 그리고 서비스 전체에서 하루에 보낼 수 있는 LLM 요청을 제한하기 위해 기록한다.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-28
"""
from alembic import op
import sqlalchemy as sa

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "llm_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_llm_requests_user_created", "llm_requests", ["user_id", "created_at"])
    op.create_index("ix_llm_requests_created_at", "llm_requests", ["created_at"])


def downgrade() -> None:
    op.drop_table("llm_requests")
