"""Перенос в проект GitLab с чужой историей: найденная история и подтверждение.

``history_conflict`` — сведения о вершине ветки GitLab, которую перенос не может продолжить
(JSON); ``accept_head`` — подтверждённая пользователем вершина, поверх которой разрешено
переносить историю хранилища.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("repositories") as batch:
        batch.add_column(sa.Column("history_conflict", sa.Text(), nullable=True))
        batch.add_column(sa.Column("accept_head", sa.String(64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("repositories") as batch:
        batch.drop_column("accept_head")
        batch.drop_column("history_conflict")
