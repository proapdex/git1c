"""Справочники «Платформы» и «Хранилища» (ADR 0011).

Хранилище конфигурации задаётся хранилищем из справочника и именем в нём, а не полной
строкой подключения; версия платформы — запись справочника.

Перенос настроек:

- адрес хранилища конфигурации (``repository_address``) и путь копии каталога tool1cd
  (``depot_path``, без имени файла ``1cv8ddb.1CD``) разбираются на адрес хранилища и имя —
  последний сегмент пути;
- хранилища конфигураций с одинаковым адресом хранилища и версией платформы получают одно
  хранилище; на одном адресе с разными версиями — отдельные записи с версией в названии;
- версии платформы всех записей попадают в справочник; у источника «файлы» версия остаётся
  своей, у остальных берётся у хранилища;
- уникальность хранилища конфигурации (хранилище и имя) проверяет сервис при сохранении, а
  не база: прежние настройки могли переносить одно хранилище в два проекта.

Откат восстанавливает поля из справочников: адрес — первый адрес хранилища и имя.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-05
"""

import datetime as dt
import re

import sqlalchemy as sa
from alembic import op

from git1c.db.models import UTCDateTime

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

DEPOT_FILE = "1cv8ddb.1cd"
STORAGE_FK = "fk_repositories_storage_id_storages"
PLATFORM_FK = "fk_repositories_platform_id_platforms"

_platforms = sa.table(
    "platforms",
    sa.column("id", sa.Integer),
    sa.column("version", sa.String),
    sa.column("created_at", UTCDateTime),
    sa.column("updated_at", UTCDateTime),
)
_storages = sa.table(
    "storages",
    sa.column("id", sa.Integer),
    sa.column("name", sa.String),
    sa.column("platform_id", sa.Integer),
    sa.column("tcp_address", sa.String),
    sa.column("http_address", sa.String),
    sa.column("file_address", sa.String),
    sa.column("description", sa.Text),
    sa.column("created_at", UTCDateTime),
    sa.column("updated_at", UTCDateTime),
)
_repos = sa.table(
    "repositories",
    sa.column("id", sa.Integer),
    sa.column("source_kind", sa.String),
    sa.column("repository_address", sa.String),
    sa.column("depot_path", sa.String),
    sa.column("platform_version", sa.String),
    sa.column("storage_id", sa.Integer),
    sa.column("storage_name", sa.String),
    sa.column("platform_id", sa.Integer),
)

# Копия правил catalog на момент миграции: миграция не зависит от их будущих изменений.
_WINDOWS = re.compile(r"^(?:[A-Za-z]:|\\\\)")


def _windows(path: str) -> bool:
    return bool(_WINDOWS.match(path)) or "\\" in path


def _split(address: str) -> tuple[str, str, str]:
    address = address.strip()
    lower = address.lower()
    kind = (
        "tcp"
        if lower.startswith("tcp://")
        else "http"
        if lower.startswith(("http://", "https://"))
        else "file"
    )
    trimmed = address.rstrip("/\\")
    if kind == "file":
        cut = max(trimmed.rfind("/"), trimmed.rfind("\\"))
        base, name = trimmed[:cut], trimmed[cut + 1 :]
        if not base or (len(base) == 2 and base[1] == ":"):
            base += "\\" if _windows(trimmed) else "/"
        return kind, base, name
    cut = trimmed.rfind("/")
    if cut < trimmed.index("://") + 3:
        return kind, trimmed, ""
    return kind, trimmed[:cut], trimmed[cut + 1 :]


def _join(kind: str, base: str, name: str) -> str:
    if kind == "file":
        sep = "\\" if _windows(base) else "/"
        return base.rstrip("/\\") + sep + name.strip("/\\")
    return base.rstrip("/") + "/" + name.strip("/")


def _depot_dir(path: str) -> str:
    path = path.strip().rstrip("/\\")
    if path.lower().endswith(DEPOT_FILE):
        path = path[: -len(DEPOT_FILE)].rstrip("/\\")
    return path


def _title(kind: str, base: str) -> str:
    return re.sub(r"^[a-z]+://", "", base, flags=re.IGNORECASE)[:80] or "Хранилище"


def upgrade() -> None:
    op.create_table(
        "platforms",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_platforms"),
        sa.UniqueConstraint("version", name="uq_platforms_version"),
    )
    op.create_table(
        "storages",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("platform_id", sa.Integer(), nullable=False),
        sa.Column("tcp_address", sa.String(1024), nullable=True),
        sa.Column("http_address", sa.String(1024), nullable=True),
        sa.Column("file_address", sa.String(1024), nullable=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(["platform_id"], ["platforms.id"], name="fk_storages_platform_id_platforms"),
        sa.PrimaryKeyConstraint("id", name="pk_storages"),
        sa.UniqueConstraint("name", name="uq_storages_name"),
    )
    with op.batch_alter_table("repositories") as batch:
        batch.add_column(sa.Column("storage_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("storage_name", sa.String(255), nullable=True))
        batch.add_column(sa.Column("platform_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(STORAGE_FK, "storages", ["storage_id"], ["id"])
        batch.create_foreign_key(PLATFORM_FK, "platforms", ["platform_id"], ["id"])

    bind = op.get_bind()
    now = dt.datetime.now(dt.UTC)
    rows = bind.execute(
        sa.select(
            _repos.c.id,
            _repos.c.source_kind,
            _repos.c.repository_address,
            _repos.c.depot_path,
            _repos.c.platform_version,
        ).order_by(_repos.c.id)
    ).all()

    platforms: dict[str, int] = {}

    def platform(version: str) -> int:
        if version not in platforms:
            platforms[version] = bind.execute(
                _platforms.insert()
                .values(version=version, created_at=now, updated_at=now)
                .returning(_platforms.c.id)
            ).scalar_one()
        return platforms[version]

    storages: dict[tuple[str, str, str], int] = {}  # (вид, адрес, версия) → id
    titles: set[str] = set()
    versions_by_address: dict[tuple[str, str], set[str]] = {}
    plans = []
    for row in rows:
        version = (row.platform_version or "").strip()
        if row.source_kind == "designer" and row.repository_address:
            kind, base, name = _split(row.repository_address)
        elif row.source_kind == "tool1cd" and row.depot_path:
            kind, base, name = _split(_depot_dir(row.depot_path))
            kind = "file"
        else:
            plans.append((row.id, None, None, version))
            continue
        versions_by_address.setdefault((kind, base.lower()), set()).add(version)
        plans.append((row.id, (kind, base, name), None, version))

    for repo_id, target, _, version in plans:
        if target is None:
            values = {"platform_id": platform(version)} if version else {}
            if values:
                bind.execute(_repos.update().where(_repos.c.id == repo_id).values(**values))
            continue
        kind, base, name = target
        key = (kind, base.lower(), version)
        if key not in storages:
            title = _title(kind, base)
            if len(versions_by_address[(kind, base.lower())]) > 1:
                title = f"{title} ({version})"
            candidate, n = title, 2
            while candidate.lower() in titles:
                candidate, n = f"{title} ({n})", n + 1
            titles.add(candidate.lower())
            storages[key] = bind.execute(
                _storages.insert()
                .values(
                    name=candidate,
                    platform_id=platform(version),
                    tcp_address=base if kind == "tcp" else None,
                    http_address=base if kind == "http" else None,
                    file_address=base if kind == "file" else None,
                    description="",
                    created_at=now,
                    updated_at=now,
                )
                .returning(_storages.c.id)
            ).scalar_one()
        bind.execute(
            _repos.update().where(_repos.c.id == repo_id).values(storage_id=storages[key], storage_name=name)
        )

    with op.batch_alter_table("repositories") as batch:
        batch.drop_column("platform_version")
        batch.drop_column("depot_path")
        batch.drop_column("repository_address")


def downgrade() -> None:
    with op.batch_alter_table("repositories") as batch:
        batch.add_column(sa.Column("repository_address", sa.String(1024), nullable=True))
        batch.add_column(sa.Column("depot_path", sa.String(1024), nullable=True))
        batch.add_column(sa.Column("platform_version", sa.String(32), nullable=True))

    bind = op.get_bind()
    versions = dict(bind.execute(sa.select(_platforms.c.id, _platforms.c.version)).all())
    storages = {s.id: s for s in bind.execute(sa.select(_storages)).all()}
    for row in bind.execute(
        sa.select(
            _repos.c.id,
            _repos.c.source_kind,
            _repos.c.storage_id,
            _repos.c.storage_name,
            _repos.c.platform_id,
        )
    ).all():
        storage = storages.get(row.storage_id)
        values: dict = {}
        if storage is not None and row.storage_name:
            values["platform_version"] = versions.get(storage.platform_id)
            addresses = [
                (k, a)
                for k, a in (
                    ("tcp", storage.tcp_address),
                    ("http", storage.http_address),
                    ("file", storage.file_address),
                )
                if a
            ]
            if row.source_kind == "tool1cd" and storage.file_address:
                folder = _join("file", storage.file_address, row.storage_name)
                values["depot_path"] = _join("file", folder, "1cv8ddb.1CD")
            elif addresses:
                values["repository_address"] = _join(*addresses[0], row.storage_name)
        if not values.get("platform_version"):
            values["platform_version"] = versions.get(row.platform_id) or ""
        bind.execute(_repos.update().where(_repos.c.id == row.id).values(**values))

    with op.batch_alter_table("repositories") as batch:
        batch.alter_column("platform_version", existing_type=sa.String(32), nullable=False)
        batch.drop_constraint(PLATFORM_FK, type_="foreignkey")
        batch.drop_constraint(STORAGE_FK, type_="foreignkey")
        batch.drop_column("platform_id")
        batch.drop_column("storage_name")
        batch.drop_column("storage_id")
    op.drop_table("storages")
    op.drop_table("platforms")
