"""Очередь: единственность активного задания, слоты источников лицензий, отмена.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-30
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("jobs") as batch:
        batch.add_column(sa.Column("dedup_key", sa.String(64), nullable=True))
        batch.add_column(sa.Column("license_source_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("license_slot", sa.String(32), nullable=True))
        batch.add_column(
            sa.Column("cancel_requested", sa.Boolean(), server_default=sa.false(), nullable=False)
        )
        batch.create_unique_constraint("uq_jobs_dedup_key", ["dedup_key"])
        batch.create_unique_constraint("uq_jobs_license_slot", ["license_slot"])
        batch.create_foreign_key(
            "fk_jobs_license_source_id_license_sources",
            "license_sources",
            ["license_source_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("jobs") as batch:
        batch.drop_constraint("fk_jobs_license_source_id_license_sources", type_="foreignkey")
        batch.drop_constraint("uq_jobs_license_slot", type_="unique")
        batch.drop_constraint("uq_jobs_dedup_key", type_="unique")
        batch.drop_column("cancel_requested")
        batch.drop_column("license_slot")
        batch.drop_column("license_source_id")
        batch.drop_column("dedup_key")
