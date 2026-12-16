"""Проект сборки базы: шаблон CI в подключении GitLab, признак у базы (ADR 0005).

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-30
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("gitlab_connections") as batch:
        batch.add_column(sa.Column("ci_template_project", sa.String(255), nullable=True))
        batch.add_column(sa.Column("ci_template_ref", sa.String(255), server_default="main", nullable=False))
    with op.batch_alter_table("bases") as batch:
        batch.add_column(sa.Column("build_project", sa.Boolean(), server_default=sa.true(), nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("bases") as batch:
        batch.drop_column("build_project")
    with op.batch_alter_table("gitlab_connections") as batch:
        batch.drop_column("ci_template_ref")
        batch.drop_column("ci_template_project")
