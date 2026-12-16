"""Операции над настройками переноса, общие для REST API и веб-интерфейса.

Интерфейс не обходит проверки API: обе стороны вызывают эти функции, а ошибки
(:class:`ServiceError`) переводят в ответ своего вида — JSON или сообщение на странице.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy import delete, exists, false, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import catalog, checks, drops, platforms, queue, scheduler
from ..db.lookup import ensure_platform
from ..db.models import (
    Author,
    Base1c,
    DropItem,
    GitlabConnection,
    Job,
    LicenseSource,
    Platform,
    Repository,
    RepositoryVersion,
    ServiceInfobase,
    ServiceSetting,
    Storage,
    Vendor,
    utcnow,
)
from ..model import Git1cError
from ..security import SecretBox
from ..settings import Settings
from . import schemas as s

# Поля хранилища, которые нельзя менять после первого перенесённого коммита: иначе
# истории разных источников или веток незаметно смешаются (ТЗ, «Настройки»).
REPOSITORY_LOCKED = ("repo_key", "base_id", "kind", "project_path", "branch", "start_version")
BASE_LOCKED = ("gitlab_connection_id", "group_path")


class ServiceError(Exception):
    status = 400

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class NotFound(ServiceError):
    status = 404


class Conflict(ServiceError):
    status = 409


class Invalid(ServiceError):
    status = 422


class TooLarge(ServiceError):
    status = 413


class Unavailable(ServiceError):
    status = 503


class ValidationFailed(ServiceError):
    """Ошибки проверки полей (формат pydantic): ``loc``, ``msg``, ``type``."""

    status = 422

    def __init__(self, error: ValidationError):
        super().__init__("проверьте значения полей")
        self.errors = error.errors(include_url=False, include_context=False)
        # С контекстом (ограничения полей) — для сообщений интерфейса.
        self.details = error.errors(include_url=False)


def validate(model: type[BaseModel], data: dict[str, Any]) -> Any:
    try:
        return model.model_validate(data)
    except ValidationError as e:
        raise ValidationFailed(e) from e


def row_dict(row: Any, model: type[BaseModel]) -> dict[str, Any]:
    """Текущие значения записи для проверки полной схемой; у новой записи — пусто."""
    if getattr(row, "id", None) is None:
        return {}
    return {name: getattr(row, name) for name in model.model_fields if hasattr(row, name)}


def apply(row: Any, data: BaseModel, skip: tuple[str, ...] = ()) -> None:
    for name, value in data.model_dump().items():
        if name not in skip:
            setattr(row, name, value)


def flush(db: Session) -> None:
    try:
        db.flush()
    except IntegrityError as e:
        db.rollback()
        raise Conflict("запись с такими значениями уже есть или ссылка недействительна") from e


def get(db: Session, model: type, obj_id: int, what: str) -> Any:
    row = db.get(model, obj_id)
    if row is None:
        raise NotFound(f"{what} не найдено")
    return row


@dataclasses.dataclass
class Service:
    settings: Settings
    _box: SecretBox | None = None
    # Часовой пояс интерфейса читается на каждой странице: кэш на несколько секунд.
    _ui_tz: tuple[str, float] | None = None

    # --- секреты ---

    def secret_box(self) -> SecretBox:
        if self._box is None:
            if self.settings.encryption_key is None:
                raise Unavailable("секреты не сохраняются: не задан ключ шифрования (GIT1C_ENCRYPTION_KEY)")
            try:
                self._box = SecretBox(self.settings.encryption_key.get_secret_value())
            except Git1cError as e:
                raise Unavailable(str(e)) from e
        return self._box

    def set_secret(self, row: Any, column: str, value: str | None) -> None:
        setattr(row, column, self.secret_box().encrypt(value) if value else None)

    # --- подключения GitLab ---

    def gitlab_save(self, db: Session, row: GitlabConnection, changes: dict[str, Any]) -> GitlabConnection:
        """Создание (``row.id is None``) или изменение. ``token`` в ``changes``: значение —
        заменить, пусто — удалить, нет ключа — не менять."""
        data = validate(s.GitlabConnectionIn, row_dict(row, s.GitlabConnectionIn) | changes)
        apply(row, data, skip=("token", "url"))
        row.url = str(data.url).rstrip("/")
        if "token" in changes:
            self.set_secret(row, "token_enc", data.token)
        if row.id is None:
            db.add(row)
        flush(db)
        return row

    def gitlab_check(self, row: GitlabConnection) -> list[checks.Item]:
        token = self.secret_box().decrypt(row.token_enc) if row.token_enc else None
        return checks.check_gitlab(row.url, token, row.ca_file, root_group=row.root_group)

    def gitlab_delete(self, db: Session, row: GitlabConnection) -> None:
        if db.scalar(select(exists().where(Base1c.gitlab_connection_id == row.id))):
            raise Conflict("подключение используется базами")
        db.delete(row)
        flush(db)

    # --- источники лицензий ---

    def license_save(self, db: Session, row: LicenseSource, changes: dict[str, Any]) -> LicenseSource:
        apply(row, validate(s.LicenseSourceIn, row_dict(row, s.LicenseSourceIn) | changes))
        if row.id is None:
            db.add(row)
        flush(db)
        return row

    def license_delete(self, db: Session, row: LicenseSource) -> None:
        if db.scalar(select(exists().where(ServiceInfobase.license_source_id == row.id))):
            raise Conflict("источник лицензий используется служебными базами")
        db.delete(row)
        flush(db)

    # --- служебные базы (ADR 0008) ---

    def infobase_save(self, db: Session, row: ServiceInfobase, changes: dict[str, Any]) -> ServiceInfobase:
        """Создание (``row.id is None``) или изменение. ``password`` в ``changes``: значение —
        заменить, пусто — удалить, нет ключа — не менять."""
        changes = dict(changes)
        secret = {"password": changes.pop("password")} if "password" in changes else {}
        data = validate(s.ServiceInfobaseIn, row_dict(row, s.ServiceInfobaseIn) | changes)
        if db.get(LicenseSource, data.license_source_id) is None:
            raise NotFound("источник лицензий не найден")
        apply(row, data)
        row.user = data.user or None
        if secret:
            self.set_secret(row, "password_enc", secret["password"])
        if row.id is None:
            db.add(row)
        flush(db)
        return row

    @staticmethod
    def infobase_usage(db: Session, infobase_id: int) -> int:
        return db.scalar(select(func.count()).where(Repository.service_infobase_id == infobase_id)) or 0

    def infobase_delete(self, db: Session, row: ServiceInfobase) -> None:
        if self.infobase_usage(db, row.id):
            raise Conflict("служебная база используется хранилищами")
        db.delete(row)
        flush(db)

    # --- платформы и хранилища (ADR 0011) ---

    def platforms_sync(self, db: Session) -> None:
        """Версии из каталога платформ (``GIT1C_PLATFORMS_DIR``) — в справочник."""
        found = platforms.installed_versions(self.settings.platforms_dir)
        known = set(db.scalars(select(Platform.version)))
        for version in sorted(found - known):
            db.add(Platform(version=version))
        if found - known:
            flush(db)

    def platform_installed(self, version: str) -> bool | None:
        if self.settings.platforms_dir is None:
            return None
        return version in platforms.installed_versions(self.settings.platforms_dir)

    @staticmethod
    def platform_usage(db: Session, platform_id: int) -> tuple[int, int]:
        """Сколько хранилищ и конфигураций (источник «файлы») используют версию."""
        storages = db.scalar(select(func.count()).where(Storage.platform_id == platform_id)) or 0
        repos = db.scalar(select(func.count()).where(Repository.platform_id == platform_id)) or 0
        return storages, repos

    def platform_save(self, db: Session, row: Platform, changes: dict[str, Any]) -> Platform:
        data = validate(s.PlatformIn, row_dict(row, s.PlatformIn) | changes)
        apply(row, data)
        if row.id is None:
            db.add(row)
        flush(db)
        return row

    def platform_delete(self, db: Session, row: Platform) -> None:
        if any(self.platform_usage(db, row.id)):
            raise Conflict("версия платформы используется хранилищами или конфигурациями")
        db.delete(row)
        flush(db)

    def storage_save(self, db: Session, row: Storage, changes: dict[str, Any]) -> Storage:
        data = validate(s.StorageIn, row_dict(row, s.StorageIn) | changes)
        if row.id is not None and not data.file_address:
            tool1cd = db.scalar(
                select(Repository.name).where(
                    Repository.storage_id == row.id, Repository.source_kind == "tool1cd"
                )
            )
            if tool1cd is not None:
                raise Conflict(f"файловый адрес нужен источнику tool1cd хранилища конфигурации «{tool1cd}»")
        apply(row, data, skip=("platform_version",))
        row.platform = ensure_platform(db, data.platform_version)
        if row.id is None:
            db.add(row)
        flush(db)
        return row

    @staticmethod
    def storage_usage(db: Session, storage_id: int) -> int:
        return db.scalar(select(func.count()).where(Repository.storage_id == storage_id)) or 0

    def storage_delete(self, db: Session, row: Storage) -> None:
        if self.storage_usage(db, row.id):
            raise Conflict("хранилище используется хранилищами конфигураций")
        db.delete(row)
        flush(db)

    # --- базы ---

    @staticmethod
    def base_started(db: Session, base_id: int) -> bool:
        v = RepositoryVersion
        return bool(
            db.scalar(
                select(
                    exists()
                    .where(v.repository_id == Repository.id)
                    .where(Repository.base_id == base_id)
                    .where(or_(v.commit_sha.is_not(None), v.pushed_at.is_not(None)))
                )
            )
        )

    def base_save(self, db: Session, row: Base1c, changes: dict[str, Any]) -> Base1c:
        current = row_dict(row, s.BaseIn)
        data = validate(s.BaseIn, current | changes)
        conn = db.get(GitlabConnection, data.gitlab_connection_id)
        if conn is None:
            raise NotFound("подключение GitLab не найдено")
        group = self.base_group(conn, data.name, data.group_path)
        if row.id is not None:
            new = {"gitlab_connection_id": data.gitlab_connection_id, "group_path": group}
            changed = [f for f in BASE_LOCKED if new[f] != current[f]]
            if changed and self.base_started(db, row.id):
                raise Conflict(f"после начала переноса нельзя менять: {', '.join(changed)}")
        if row.id is None or group != current.get("group_path"):
            root = (conn.root_group or "").strip("/")
            if root and not group.startswith(f"{root}/"):
                raise Invalid(
                    f"группа проекта 1С должна быть внутри корневой группы подключения {root}, "
                    f"например {root}/{catalog.slugify(data.name)}"
                )
        apply(row, data)
        row.group_path = group
        if row.id is None:
            db.add(row)
        flush(db)
        return row

    @staticmethod
    def base_group(conn: GitlabConnection, name: str, group: str | None) -> str:
        """Группа проекта 1С: заданная или <корневая группа>/<название латиницей>."""
        if group:
            return group.strip("/")
        if not conn.root_group:
            raise Invalid(
                f"в подключении GitLab «{conn.name}» не задана корневая группа: укажите группу явно"
            )
        return f"{conn.root_group.strip('/')}/{catalog.slugify(name)}"

    def base_delete(self, db: Session, row: Base1c) -> None:
        """Удаляет проект 1С и его хранилища из сервиса. GitLab не меняется: при повторном
        добавлении перенос продолжится в существующие проекты (ADR 0004, поправка 2026-12-04)."""
        repos = list(db.scalars(select(Repository).where(Repository.base_id == row.id)))
        self._stop_jobs(db, [r.id for r in repos], base_id=row.id)
        for repo in repos:
            self._drop_repository(db, repo)
        db.delete(row)
        flush(db)

    # --- хранилища ---

    @staticmethod
    def repo_state(db: Session, repo_id: int) -> s.RepositoryState:
        v = RepositoryVersion
        row = db.execute(
            select(
                func.max(v.number),
                # Опубликованная версия считается и закоммиченной (например, перенесённая раньше
                # утилитой командной строки, без хеша в базе).
                func.max(v.number).filter(or_(v.commit_sha.is_not(None), v.pushed_at.is_not(None))),
                func.max(v.number).filter(v.pushed_at.is_not(None)),
            ).where(v.repository_id == repo_id)
        ).one()
        return s.RepositoryState(discovered=row[0], committed=row[1], pushed=row[2])

    def repo_started(self, db: Session, repo_id: int) -> bool:
        return self.repo_state(db, repo_id).committed is not None

    def repo_save(self, db: Session, row: Repository, changes: dict[str, Any]) -> Repository:
        """Создание (``row.id is None``) или изменение хранилища. Секреты в ``changes``:
        значение — заменить, пусто — удалить, нет ключа — не менять."""
        changes = dict(changes)
        secrets = {k: changes.pop(k) for k in s.REPOSITORY_SECRETS if k in changes}
        current = row_dict(row, s.RepositoryIn)
        data = validate(s.RepositoryIn, current | changes)
        if row.id is not None:
            changed = [f for f in REPOSITORY_LOCKED if getattr(data, f) != current[f]]
            if changed and self.repo_started(db, row.id):
                raise Conflict(f"после начала переноса нельзя менять: {', '.join(changed)}")
        if db.get(Base1c, data.base_id) is None:
            raise NotFound("база не найдено")
        if data.service_infobase_id is not None and db.get(ServiceInfobase, data.service_infobase_id) is None:
            raise NotFound("служебная база не найдена")
        others = select(Repository.name).where(Repository.id != row.id) if row.id else select(Repository.name)
        storage = None
        if data.source_kind != "files":
            storage = db.get(Storage, data.storage_id)
            if storage is None:
                raise NotFound("хранилище не найдено")
            if data.source_kind == "tool1cd" and not storage.file_address:
                raise Invalid(
                    f"у хранилища «{storage.name}» нет файлового адреса: tool1cd читает каталог хранилища"
                )
            # Только при выборе другого хранилища конфигурации: прежние настройки (до 0.6.0)
            # могли переносить одно хранилище в два проекта, их изменение не блокируется.
            moved = (storage.id, data.storage_name) != (row.storage_id, row.storage_name)
            clash = moved and db.scalar(
                others.where(
                    Repository.storage_id == storage.id, Repository.storage_name == data.storage_name
                )
            )
            if clash:
                raise Conflict(
                    f"хранилище конфигурации {data.storage_name} в «{storage.name}» "
                    f"уже переносится: «{clash}»"
                )
        if data.kind == "configuration":
            clash = db.scalar(
                others.where(Repository.base_id == data.base_id, Repository.extension_name == "")
            )
            if clash is not None:
                raise Conflict(f"в проекте 1С уже есть основная конфигурация: {clash}")
        apply(
            row,
            data,
            skip=("repo_key", "kind", "platform_version", "storage_id", "storage_name"),
        )
        row.storage = storage
        row.storage_name = data.storage_name if storage is not None else None
        row.platform = ensure_platform(db, data.platform_version) if data.source_kind == "files" else None
        if data.kind == "configuration":
            row.extension_name = ""
        elif not row.extension_name:
            # Временное имя до первой выгрузки: настоящее берётся из Configuration.xml.
            hint = (data.storage_name or "").replace("\\", "/").rsplit("/", 1)[-1]
            hint = hint or (Path(data.drop_file).stem if data.drop_file else data.name)
            row.extension_name = drops.unique_extension(db, data.base_id, drops.identifier(hint), row.id)
        if data.repo_key:
            row.repo_key = data.repo_key
        elif row.repo_key is None:
            row.repo_key = str(uuid.uuid4())
        for name, value in secrets.items():
            self.set_secret(row, f"{name}_enc", value)
        if row.id is None:
            db.add(row)
        flush(db)
        return row

    def repo_delete(self, db: Session, row: Repository) -> None:
        """Удаляет хранилище из сервиса; проект в GitLab не меняется."""
        self._stop_jobs(db, [row.id])
        self._drop_repository(db, row)
        flush(db)

    @staticmethod
    def _stop_jobs(db: Session, repo_ids: list[int], base_id: int | None = None) -> None:
        """Отменяет задания в очереди по хранилищам (и проекту 1С); выполняемое задание —
        конфликт: его нельзя прервать сразу, рабочая копия занята. Сначала отмена: условное
        обновление блокирует строки заданий, и worker не захватит их до конца транзакции."""
        repo_jobs = Job.repository_id.in_(repo_ids) if repo_ids else false()
        base_jobs: list[int] = []
        if base_id is not None:
            rows = db.execute(
                select(Job.id, Job.payload).where(
                    Job.state.in_(("queued", "running")), Job.repository_id.is_(None)
                )
            )
            for job_id, payload in rows:
                try:
                    data = json.loads(payload or "{}")
                except ValueError:
                    continue
                if isinstance(data, dict) and data.get("base_id") == base_id:
                    base_jobs.append(job_id)
        mine = or_(repo_jobs, Job.id.in_(base_jobs)) if base_jobs else repo_jobs
        now = utcnow()
        db.execute(
            update(Job)
            .where(mine, Job.state == "queued")
            .values(state="cancelled", finished_at=now, dedup_key=None, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if db.scalar(select(Job.id).where(mine, Job.state == "running").limit(1)) is not None:
            raise Conflict("идёт перенос или другое задание: удалите после его завершения или отмены")

    def _drop_repository(self, db: Session, row: Repository) -> None:
        """Учёт версий удаляется вместе с хранилищем; задания и файлы остаются в журнале без
        ссылки. Рабочая копия на томе удаляется (при повторном добавлении — из GitLab)."""
        db.execute(delete(RepositoryVersion).where(RepositoryVersion.repository_id == row.id))
        db.execute(update(Job).where(Job.repository_id == row.id).values(repository_id=None))
        db.execute(update(DropItem).where(DropItem.repository_id == row.id).values(repository_id=None))
        db.delete(row)
        work = self.settings.data_dir / "repositories" / str(row.id)
        shutil.rmtree(work, ignore_errors=True)

    # --- перенос поверх чужой истории GitLab ---

    @staticmethod
    def history_conflict(row: Repository) -> s.HistoryConflictOut | None:
        if not row.history_conflict:
            return None
        try:
            return s.HistoryConflictOut.model_validate_json(row.history_conflict)
        except ValueError:
            return None

    @staticmethod
    def accept_code(row: Repository, head: str) -> str:
        """Код, который пользователь вводит вручную, подтверждая перенос поверх истории."""
        digest = hashlib.sha256(f"git1c-accept:{row.id}:{row.repo_key}:{head}".encode()).hexdigest()
        return f"{int(digest[:12], 16) % 1_000_000:06d}"

    def repo_accept_history(self, db: Session, row: Repository, head: str) -> tuple[int, bool]:
        """Перенос поверх истории ветки GitLab с вершиной ``head`` подтверждён: ставится перенос."""
        conflict = self.history_conflict(row)
        if conflict is None:
            raise Conflict("перенос не останавливался из-за истории в GitLab: подтверждать нечего")
        if head.strip().lower() != conflict.sha.lower() and not conflict.sha.lower().startswith(
            head.strip().lower()
        ):
            raise Conflict("ветка в GitLab изменилась: проверьте её и подтвердите заново")
        row.accept_head = conflict.sha
        row.history_conflict = None
        flush(db)
        return self.repo_sync(db, row)

    @staticmethod
    def repo_sync(db: Session, row: Repository) -> tuple[int, bool]:
        """Ручной опрос: (id задания, создано ли новое)."""
        if not row.active:
            raise Conflict("хранилище отключено (active=false)")
        db.commit()  # задание ставится отдельным соединением (SQLite)
        return scheduler.submit_sync(db.get_bind(), row, manual=True)

    @staticmethod
    def repo_check(db: Session, row: Repository) -> tuple[int, bool]:
        """Проверка подключения хранилища заданием в worker: (id задания, создано ли)."""
        db.commit()
        job_id, created = checks.submit(db.get_bind(), row)
        if not created:
            job = db.get(Job, job_id)
            if job is not None and job.kind != checks.CHECK:
                raise Conflict(f"у хранилища выполняется задание №{job_id}: проверьте после его завершения")
        return job_id, created

    @staticmethod
    def repo_set_active(db: Session, row: Repository, active: bool) -> None:
        row.active = active
        flush(db)

    # --- авторы ---

    @staticmethod
    def author_save(db: Session, row: Author, changes: dict[str, Any]) -> Author:
        apply(row, validate(s.AuthorIn, row_dict(row, s.AuthorIn) | changes))
        if row.id is None:
            db.add(row)
        flush(db)
        return row

    # --- поставщики ---

    @staticmethod
    def own_vendor(db: Session) -> str:
        return (
            db.scalar(select(ServiceSetting.value).where(ServiceSetting.key == catalog.SETTING_OWN_VENDOR))
            or ""
        )

    def vendor_save(self, db: Session, row: Vendor, changes: dict[str, Any]) -> Vendor:
        data = validate(s.VendorIn, row_dict(row, s.VendorIn) | changes)
        row.vendor_name, row.config_name = data.vendor_name, data.config_name
        row.kind = data.kind or catalog.default_vendor_kind(data.vendor_name, self.own_vendor(db))
        row.slug = data.slug or catalog.vendor_slug(data.vendor_name, data.config_name)
        if row.id is None:
            db.add(row)
        flush(db)
        return row

    @staticmethod
    def delete(db: Session, row: Any) -> None:
        db.delete(row)
        flush(db)

    # --- настройки сервиса ---

    def ui_timezone(self, db: Session) -> str:
        now = time.monotonic()
        if self._ui_tz is None or self._ui_tz[1] < now:
            value = db.scalar(
                select(ServiceSetting.value).where(ServiceSetting.key == catalog.SETTING_UI_TIMEZONE)
            )
            self._ui_tz = (value or catalog.DEFAULT_UI_TIMEZONE, now + 10)
        return self._ui_tz[0]

    def settings_get(self, db: Session) -> s.ServiceSettingsOut:
        return s.ServiceSettingsOut(own_vendor_name=self.own_vendor(db), ui_timezone=self.ui_timezone(db))

    def settings_put(self, db: Session, data: s.ServiceSettingsIn) -> s.ServiceSettingsOut:
        db.merge(ServiceSetting(key=catalog.SETTING_OWN_VENDOR, value=data.own_vendor_name))
        db.merge(ServiceSetting(key=catalog.SETTING_UI_TIMEZONE, value=data.ui_timezone))
        self._ui_tz = None
        flush(db)
        return self.settings_get(db)

    # --- файлы cf и cfe проекта 1С (ADR 0006) ---

    def project_drop_dir(self, db: Session, base: Base1c) -> str:
        """Каталог проекта 1С на томе файлов; если не задан — задаётся по названию проекта."""
        if base.drop_dir:
            return base.drop_dir
        taken = set(db.scalars(select(Base1c.drop_dir).where(Base1c.drop_dir.is_not(None))))
        name = catalog.slugify(base.name)
        candidate, n = name, 2
        while candidate in taken:
            candidate, n = f"{name}-{n}", n + 1
        base.drop_dir = drops.check_name(candidate, "каталога проекта")
        flush(db)
        return base.drop_dir

    async def project_upload(
        self,
        db: Session,
        base: Base1c,
        file: Any,
        *,
        kind: str,
        repository_id: int | None,
        author: str,
        comment: str,
        platform_version: str | None = None,
    ) -> Repository:
        """Загрузка cf (основная конфигурация) или cfe (расширение) в проект 1С.

        Файл записывается в каталог проекта на томе; хранилище источника «каталог файлов»
        создаётся при первой загрузке, перенос ставится сразу. Дата версии — время загрузки.
        """
        root = self.settings.drop_dir
        if root is None:
            raise Unavailable("каталог файлов не настроен (GIT1C_DROP_DIR у api и worker)")
        try:
            name = drops.check_name(Path(file.filename or "").name, "файла")
        except ValueError as e:
            raise Invalid(str(e)) from e
        file_kind = drops.file_kind(name)
        expected = {"main": "cf", "extension": "cfe"}.get(kind)
        if expected is None:
            raise Invalid("укажите, что загружается: основная конфигурация или расширение")
        if file_kind != expected:
            raise Invalid(
                "основная конфигурация загружается файлом .cf"
                if kind == "main"
                else "расширение загружается файлом .cfe"
            )
        if platform_version:
            try:
                platform_version = catalog.check_platform_version(platform_version)
            except ValueError as e:
                raise Invalid(str(e)) from e
        repos = list(db.scalars(select(Repository).where(Repository.base_id == base.id)))
        target: Repository | None = None
        if kind == "main":
            target = next((r for r in repos if not r.extension_name), None)
            if target is not None and target.source_kind != "files":
                raise Conflict(
                    f"основная конфигурация проекта переносится из хранилища («{target.name}»): "
                    "загрузка cf для неё не используется"
                )
        elif repository_id is not None:
            target = next((r for r in repos if r.id == repository_id), None)
            if target is None or not target.extension_name or target.source_kind != "files":
                raise NotFound("расширение из файлов не найдено в этом проекте 1С")
        drop_dir = self.project_drop_dir(db, base)
        if target is not None:
            name = target.drop_file or name
        else:
            other = db.scalar(select(DropItem).where(DropItem.dir == drop_dir, DropItem.file == name))
            if other is not None and other.repository_id is not None:
                raise Conflict(f"файл {name} уже есть в проекте: выберите расширение, которое он обновляет")
        item = await self._write_upload(db, drop_dir, name, file_kind, file, author, comment)
        try:
            repo = drops.confirm(
                db, item, platform_version=platform_version, platforms_dir=self.settings.platforms_dir
            )
        except (Git1cError, ValueError) as e:
            raise Invalid(str(e)) from e
        if not repo.active:
            repo.active = True
        flush(db)
        db.commit()  # задание ставится отдельным соединением (SQLite)
        scheduler.submit_sync(db.get_bind(), repo, manual=True)
        item.queued_sha256 = item.sha256
        flush(db)
        return repo

    async def _write_upload(
        self, db: Session, drop_dir: str, name: str, kind: str, file: Any, author: str, comment: str
    ) -> DropItem:
        """Файл потоком на диск: во временный, затем переименование."""
        target_dir = self.settings.drop_dir / drop_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        limit = self.settings.upload_max_mb * 1024 * 1024
        tmp = target_dir / f".upload-{uuid.uuid4().hex}"
        digest = hashlib.sha256()
        size = 0
        try:
            with tmp.open("wb") as out:
                while chunk := await file.read(1024 * 1024):
                    size += len(chunk)
                    if size > limit:
                        raise TooLarge(f"файл больше {self.settings.upload_max_mb} МБ (GIT1C_UPLOAD_MAX_MB)")
                    digest.update(chunk)
                    out.write(chunk)
            os.replace(tmp, target_dir / name)
        finally:
            tmp.unlink(missing_ok=True)
        st = (target_dir / name).stat()
        item = db.scalar(select(DropItem).where(DropItem.dir == drop_dir, DropItem.file == name))
        if item is None:
            item = DropItem(dir=drop_dir, file=name, kind=kind, state="discovered")
            db.add(item)
        elif item.state in ("missing", "ignored"):
            item.state = "confirmed" if item.repository_id else "discovered"
        # Файл записан целиком: окно стабильности не нужно.
        stable = dt.timedelta(seconds=self.settings.drop_stable_seconds)
        item.size, item.mtime, item.changed_at = st.st_size, st.st_mtime, utcnow() - stable
        item.sha256 = item.upload_sha256 = digest.hexdigest()
        item.upload_author, item.upload_comment = author, comment.strip() or None
        flush(db)
        return item

    # --- задания ---

    @staticmethod
    def job_cancel(db: Session, job: Job) -> str:
        job_id = job.id
        db.commit()  # не держать транзакцию чтения, пока очередь меняет задание
        return queue.cancel(db.get_bind(), job_id)
