"""실행 중인 재생성을 하나로 제한 (lesson_generations)

확인 후 생성하는 방식만으로는 동시에 들어온 요청이 함께 통과해 재생성이 여러 개 실행됐다.
partial unique index로 DB가 막는다.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-28
"""
from alembic import op
import sqlalchemy as sa

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

RUNNING_PIPELINE = "status = 'running' AND source = 'pipeline'"


def upgrade() -> None:
    # 이미 여러 개가 남아 있으면 인덱스를 만들 수 없으므로 최신 것만 두고 실패로 바꾼다
    op.execute(
        "UPDATE lesson_generations SET status = 'failed', completed_at = CURRENT_TIMESTAMP "
        f"WHERE {RUNNING_PIPELINE} AND id < "
        f"(SELECT max(id) FROM lesson_generations WHERE {RUNNING_PIPELINE})")
    op.create_index(
        "uq_lesson_generations_running",
        "lesson_generations",
        ["status"],
        unique=True,
        postgresql_where=sa.text(RUNNING_PIPELINE),
        sqlite_where=sa.text(RUNNING_PIPELINE),
    )


def downgrade() -> None:
    op.drop_index("uq_lesson_generations_running", table_name="lesson_generations")
