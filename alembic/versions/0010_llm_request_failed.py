"""답변을 받지 못한 LLM 요청 표시 (llm_requests.failed)

LLM 오류로 답변을 받지 못한 요청을 한 사람의 하루 횟수에서 빼기 위해 구분한다.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-29
"""
from alembic import op
import sqlalchemy as sa

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("llm_requests", sa.Column(
        "failed", sa.Boolean(), nullable=False, server_default=sa.text("false")))


def downgrade() -> None:
    op.drop_column("llm_requests", "failed")
