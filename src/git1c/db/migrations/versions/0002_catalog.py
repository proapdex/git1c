"""Базы, хранилища, подключения GitLab, источники лицензий, поставщики, авторы, версии, попытки.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-30
"""

import sqlalchemy as sa
from alembic import op

from git1c.db.models import UTCDateTime

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "gitlab_connections",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("url", sa.String(255), nullable=False),
        sa.Column("token_enc", sa.Text(), nullable=True),
        sa.Column("committer_name", sa.String(100), nullable=False),
        sa.Column("committer_email", sa.String(255), nullable=False),
        sa.Column("ca_file", sa.String(1024), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_gitlab_connections"),
        sa.UniqueConstraint("name", name="uq_gitlab_connections_name"),
    )
    op.create_table(
        "license_sources",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("max_concurrent", sa.Integer(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_license_sources"),
        sa.UniqueConstraint("name", name="uq_license_sources_name"),
    )
    op.create_table(
        "bases",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("gitlab_connection_id", sa.Integer(), nullable=False),
        sa.Column("group_path", sa.String(255), nullable=False),
        sa.Column("vendor_branches", sa.Boolean(), nullable=False),
        sa.Column("snapshots", sa.Boolean(), nullable=False),
        *_timestamps(),
        sa.ForeignKeyConstraint(
            ["gitlab_connection_id"],
            ["gitlab_connections.id"],
            name="fk_bases_gitlab_connection_id_gitlab_connections",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_bases"),
        sa.UniqueConstraint("name", name="uq_bases_name"),
        sa.UniqueConstraint(
            "gitlab_connection_id", "group_path", name="uq_bases_gitlab_connection_id_group_path"
        ),
    )
    op.create_table(
        "repositories",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("base_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("repo_key", sa.String(255), nullable=False),
        sa.Column("extension_name", sa.String(80), nullable=False),
        sa.Column("project_path", sa.String(255), nullable=False),
        sa.Column("branch", sa.String(255), nullable=False),
        sa.Column("source_kind", sa.String(16), nullable=False),
        sa.Column("depot_path", sa.String(1024), nullable=True),
        sa.Column("repository_address", sa.String(1024), nullable=True),
        sa.Column("repository_user", sa.String(255), nullable=True),
        sa.Column("repository_password_enc", sa.Text(), nullable=True),
        sa.Column("infobase", sa.String(1024), nullable=True),
        sa.Column("infobase_user", sa.String(255), nullable=True),
        sa.Column("infobase_password_enc", sa.Text(), nullable=True),
        sa.Column("license_source_id", sa.Integer(), nullable=True),
        sa.Column("platform_version", sa.String(32), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("start_version", sa.Integer(), nullable=False),
        sa.Column("poll_interval_minutes", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        *_timestamps(),
        sa.ForeignKeyConstraint(["base_id"], ["bases.id"], name="fk_repositories_base_id_bases"),
        sa.ForeignKeyConstraint(
            ["license_source_id"],
            ["license_sources.id"],
            name="fk_repositories_license_source_id_license_sources",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_repositories"),
        sa.UniqueConstraint("repo_key", name="uq_repositories_repo_key"),
        sa.UniqueConstraint("base_id", "extension_name", name="uq_repositories_base_id_extension_name"),
        sa.UniqueConstraint("base_id", "project_path", name="uq_repositories_base_id_project_path"),
    )
    op.create_table(
        "repository_versions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("repository_id", sa.Integer(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("author_login", sa.String(255), nullable=False),
        sa.Column("stored_at", sa.DateTime(), nullable=False),
        sa.Column("comment", sa.Text(), nullable=False),
        sa.Column("label", sa.String(255), nullable=True),
        sa.Column("discovered_at", UTCDateTime(), nullable=False),
        sa.Column("commit_sha", sa.String(64), nullable=True),
        sa.Column("committed_at", UTCDateTime(), nullable=True),
        sa.Column("pushed_at", UTCDateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name="fk_repository_versions_repository_id_repositories",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_repository_versions"),
        sa.UniqueConstraint("repository_id", "number", name="uq_repository_versions_repository_id_number"),
    )
    op.create_table(
        "authors",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("login", sa.String(255), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_authors"),
        sa.UniqueConstraint("login", name="uq_authors_login"),
    )
    op.create_table(
        "vendors",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("vendor_name", sa.String(255), nullable=False),
        sa.Column("config_name", sa.String(255), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("slug", sa.String(255), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_vendors"),
        sa.UniqueConstraint("slug", name="uq_vendors_slug"),
        sa.UniqueConstraint("vendor_name", "config_name", name="uq_vendors_vendor_name_config_name"),
    )
    op.create_table(
        "service_settings",
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("key", name="pk_service_settings"),
    )
    op.create_table(
        "job_attempts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("worker_id", sa.String(128), nullable=False),
        sa.Column("started_at", UTCDateTime(), nullable=False),
        sa.Column("finished_at", UTCDateTime(), nullable=True),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["job_id"], ["jobs.id"], name="fk_job_attempts_job_id_jobs", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_job_attempts"),
        sa.UniqueConstraint("job_id", "attempt", name="uq_job_attempts_job_id_attempt"),
    )
    with op.batch_alter_table("jobs") as batch:
        batch.add_column(sa.Column("repository_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_jobs_repository_id_repositories",
            "repositories",
            ["repository_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch.create_index("ix_jobs_repository_id", ["repository_id"])


def downgrade() -> None:
    with op.batch_alter_table("jobs") as batch:
        batch.drop_index("ix_jobs_repository_id")
        batch.drop_constraint("fk_jobs_repository_id_repositories", type_="foreignkey")
        batch.drop_column("repository_id")
    for table in (
        "job_attempts",
        "service_settings",
        "vendors",
        "authors",
        "repository_versions",
        "repositories",
        "bases",
        "license_sources",
        "gitlab_connections",
    ):
        op.drop_table(table)
