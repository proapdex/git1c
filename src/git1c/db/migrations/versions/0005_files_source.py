"""Источник «каталог файлов cf и cfe» (ADR 0006).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op

from git1c.db.models import UTCDateTime

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("bases") as batch:
        batch.add_column(sa.Column("drop_dir", sa.String(255), nullable=True))
        batch.add_column(
            sa.Column("drop_author", sa.String(255), server_default="Загрузка файлов", nullable=False)
        )
        batch.add_column(
            sa.Column("drop_auto_confirm", sa.Boolean(), server_default=sa.false(), nullable=False)
        )
        batch.create_unique_constraint("uq_bases_drop_dir", ["drop_dir"])
    with op.batch_alter_table("repositories") as batch:
        batch.add_column(sa.Column("drop_file", sa.String(255), nullable=True))
    with op.batch_alter_table("repository_versions") as batch:
        batch.add_column(sa.Column("source_hash", sa.String(64), nullable=True))
    op.create_table(
        "drop_items",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("dir", sa.String(255), nullable=False),
        sa.Column("file", sa.String(255), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("mtime", sa.Float(), nullable=False),
        sa.Column("changed_at", UTCDateTime(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("repository_id", sa.Integer(), nullable=True),
        sa.Column("upload_sha256", sa.String(64), nullable=True),
        sa.Column("upload_author", sa.String(255), nullable=True),
        sa.Column("upload_comment", sa.Text(), nullable=True),
        sa.Column("queued_sha256", sa.String(64), nullable=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name="fk_drop_items_repository_id_repositories",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_drop_items"),
        sa.UniqueConstraint("dir", "file", name="uq_drop_items_dir_file"),
    )


def downgrade() -> None:
    op.drop_table("drop_items")
    with op.batch_alter_table("repository_versions") as batch:
        batch.drop_column("source_hash")
    with op.batch_alter_table("repositories") as batch:
        batch.drop_column("drop_file")
    with op.batch_alter_table("bases") as batch:
        batch.drop_constraint("uq_bases_drop_dir", type_="unique")
        batch.drop_column("drop_auto_confirm")
        batch.drop_column("drop_author")
        batch.drop_column("drop_dir")
