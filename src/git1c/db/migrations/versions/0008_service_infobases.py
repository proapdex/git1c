"""Справочник служебных баз (ADR 0008).

Служебная база, её пользователь, пароль и источник лицензий переносятся из хранилищ в
отдельную таблицу. Хранилища с одинаковой строкой подключения, пользователем и источником
лицензий получают одну служебную базу. Пароль берётся из последнего изменённого хранилища
группы (у одной базы и пользователя пароль один); шифрованное значение переносится как
есть, ключ шифрования не нужен.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-03
"""

import datetime as dt

import sqlalchemy as sa
from alembic import op

from git1c.db.models import UTCDateTime

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

OLD_FK = "fk_repositories_license_source_id_license_sources"
NEW_FK = "fk_repositories_service_infobase_id_service_infobases"

_infobases = sa.table(
    "service_infobases",
    sa.column("id", sa.Integer),
    sa.column("name", sa.String),
    sa.column("connection", sa.String),
    sa.column("user", sa.String),
    sa.column("password_enc", sa.Text),
    sa.column("license_source_id", sa.Integer),
    sa.column("description", sa.Text),
    sa.column("created_at", UTCDateTime),
    sa.column("updated_at", UTCDateTime),
)


def _repositories(*extra: sa.ColumnClause) -> sa.TableClause:
    return sa.table("repositories", sa.column("id", sa.Integer), sa.column("updated_at", UTCDateTime), *extra)


def _normalize(connection: str) -> str:
    """Префикс серверной базы — в нижнем регистре: worker распознаёт только «srv:»."""
    return "srv:" + connection[4:] if connection.lower().startswith("srv:") else connection


def _name(connection: str, taken: set[str]) -> str:
    base = (connection[4:] if connection.lower().startswith("srv:") else connection)[:90] or "Служебная база"
    name, n = base, 2
    while name.lower() in taken:
        name, n = f"{base} ({n})", n + 1
    taken.add(name.lower())
    return name


def upgrade() -> None:
    op.create_table(
        "service_infobases",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("connection", sa.String(1024), nullable=False),
        sa.Column("user", sa.String(255), nullable=True),
        sa.Column("password_enc", sa.Text(), nullable=True),
        sa.Column("license_source_id", sa.Integer(), nullable=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["license_source_id"],
            ["license_sources.id"],
            name="fk_service_infobases_license_source_id_license_sources",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_service_infobases"),
        sa.UniqueConstraint("name", name="uq_service_infobases_name"),
    )
    with op.batch_alter_table("repositories") as batch:
        batch.add_column(sa.Column("service_infobase_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(NEW_FK, "service_infobases", ["service_infobase_id"], ["id"])

    bind = op.get_bind()
    repos = _repositories(
        sa.column("infobase", sa.String),
        sa.column("infobase_user", sa.String),
        sa.column("infobase_password_enc", sa.Text),
        sa.column("license_source_id", sa.Integer),
        sa.column("service_infobase_id", sa.Integer),
    )
    rows = bind.execute(
        sa.select(
            repos.c.id,
            repos.c.infobase,
            repos.c.infobase_user,
            repos.c.infobase_password_enc,
            repos.c.license_source_id,
        )
        .where(repos.c.infobase.is_not(None))
        .order_by(repos.c.updated_at.desc(), repos.c.id.desc())
    ).all()
    groups: dict[tuple, list] = {}
    for row in rows:
        connection = _normalize((row.infobase or "").strip())
        if not connection:
            continue
        key = (connection.lower(), (row.infobase_user or "").strip(), row.license_source_id)
        groups.setdefault(key, []).append(row)
    now = dt.datetime.now(dt.UTC)
    taken: set[str] = set()
    for (_, user, license_id), members in groups.items():
        connection = _normalize(members[0].infobase.strip())
        # Строки отсортированы от последнего изменения: первый заданный пароль — актуальный.
        password = next((m.infobase_password_enc for m in members if m.infobase_password_enc), None)
        infobase_id = bind.execute(
            _infobases.insert()
            .values(
                name=_name(connection, taken),
                connection=connection,
                user=user or None,
                password_enc=password,
                license_source_id=license_id,
                description="",
                created_at=now,
                updated_at=now,
            )
            .returning(_infobases.c.id)
        ).scalar_one()
        bind.execute(
            repos.update()
            .where(repos.c.id.in_([m.id for m in members]))
            .values(service_infobase_id=infobase_id)
        )

    with op.batch_alter_table("repositories") as batch:
        batch.drop_constraint(OLD_FK, type_="foreignkey")
        batch.drop_column("license_source_id")
        batch.drop_column("infobase_password_enc")
        batch.drop_column("infobase_user")
        batch.drop_column("infobase")


def downgrade() -> None:
    with op.batch_alter_table("repositories") as batch:
        batch.add_column(sa.Column("infobase", sa.String(1024), nullable=True))
        batch.add_column(sa.Column("infobase_user", sa.String(255), nullable=True))
        batch.add_column(sa.Column("infobase_password_enc", sa.Text(), nullable=True))
        batch.add_column(sa.Column("license_source_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(OLD_FK, "license_sources", ["license_source_id"], ["id"])

    bind = op.get_bind()
    repos = _repositories(
        sa.column("infobase", sa.String),
        sa.column("infobase_user", sa.String),
        sa.column("infobase_password_enc", sa.Text),
        sa.column("license_source_id", sa.Integer),
        sa.column("service_infobase_id", sa.Integer),
    )
    for ib in bind.execute(sa.select(_infobases)).all():
        bind.execute(
            repos.update()
            .where(repos.c.service_infobase_id == ib.id)
            .values(
                infobase=ib.connection,
                infobase_user=ib.user,
                infobase_password_enc=ib.password_enc,
                license_source_id=ib.license_source_id,
            )
        )

    with op.batch_alter_table("repositories") as batch:
        batch.drop_constraint(NEW_FK, type_="foreignkey")
        batch.drop_column("service_infobase_id")
    op.drop_table("service_infobases")
