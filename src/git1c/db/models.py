"""Модели данных сервиса.

Время хранится в UTC. Тип ``UTCDateTime`` одинаково ведёт себя в PostgreSQL и SQLite:
записывает время без пояса в UTC и возвращает время с поясом UTC.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    false,
    true,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from ..catalog import storage_address

NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class UTCDateTime(TypeDecorator):
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("время без часового пояса не сохраняется")
        return value.astimezone(dt.UTC).replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=dt.UTC)


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
    last_login_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)

    tokens: Mapped[list[ApiToken]] = relationship(back_populates="user")


class ApiToken(Base):
    """Персональный токен. Значение показывается один раз; хранится SHA-256."""

    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    prefix: Mapped[str] = mapped_column(String(16))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    # Права через запятую: api, metrics.
    scopes: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_used_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)

    user: Mapped[User] = relationship(back_populates="tokens")

    def has_scope(self, scope: str) -> bool:
        return scope in {s.strip() for s in self.scopes.split(",")}


class Worker(Base):
    """Запущенный worker и его heartbeat."""

    __tablename__ = "workers"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    hostname: Mapped[str] = mapped_column(String(255))
    pid: Mapped[int] = mapped_column(Integer)
    version: Mapped[str] = mapped_column(String(32))
    started_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    heartbeat_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    # running, stopping, stopped
    state: Mapped[str] = mapped_column(String(16), default="running")


class Job(Base):
    """Задание очереди. Захват — арендой с продлением (git1c.queue)."""

    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_state_not_before", "state", "not_before"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    repository_id: Mapped[int | None] = mapped_column(
        ForeignKey("repositories.id", ondelete="SET NULL"), index=True
    )
    # Ключ единственности: пока задание в очереди или выполняется, второе задание с тем же
    # ключом не создаётся (например, «repo:5» — одно активное задание на хранилище).
    dedup_key: Mapped[str | None] = mapped_column(String(64), unique=True)
    # Источник лицензий и занятый слот (``<источник>:<номер>``) на время выполнения.
    license_source_id: Mapped[int | None] = mapped_column(
        ForeignKey("license_sources.id", ondelete="SET NULL")
    )
    license_slot: Mapped[str | None] = mapped_column(String(32), unique=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # queued, running, done, failed, cancelled
    state: Mapped[str] = mapped_column(String(16), default="queued")
    payload: Mapped[str] = mapped_column(Text, default="{}")
    not_before: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_until: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    # Вид последней ошибки (failures.KINDS): что случилось и поможет ли повтор.
    error_kind: Mapped[str | None] = mapped_column(String(32))
    # Итог задания в JSON (например, результаты проверки подключения).
    result: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
    finished_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)


class JobAttempt(Base):
    """Попытка выполнения задания: кто, когда, чем закончилась."""

    __tablename__ = "job_attempts"
    __table_args__ = (UniqueConstraint("job_id", "attempt"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"))
    attempt: Mapped[int] = mapped_column(Integer)
    worker_id: Mapped[str] = mapped_column(String(128))
    started_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    # running, done, error, cancelled, released (возвращено в очередь при остановке),
    # lost (аренду перехватил другой исполнитель)
    outcome: Mapped[str] = mapped_column(String(16), default="running")
    error: Mapped[str | None] = mapped_column(Text)


# --- справочники и настройки переноса (этап 2, ADR 0004) ---


class GitlabConnection(Base):
    """Подключение к GitLab. Токен хранится зашифрованным и наружу не отдаётся."""

    __tablename__ = "gitlab_connections"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    url: Mapped[str] = mapped_column(String(255))
    token_enc: Mapped[str | None] = mapped_column(Text)
    committer_name: Mapped[str] = mapped_column(String(100))
    committer_email: Mapped[str] = mapped_column(String(255))
    # Файл корневых сертификатов (PEM) для GitLab с собственным CA. Проверка TLS не отключается.
    ca_file: Mapped[str | None] = mapped_column(String(1024))
    # Корневая группа: в ней группы проектов 1С и проект шаблонов CI. Обязательна в API;
    # пустая только у подключений, созданных до миграции 0009 без баз.
    root_group: Mapped[str | None] = mapped_column(String(255))
    # Центральный проект шаблонов CI и ссылка на версию шаблона (ADR 0005).
    ci_template_project: Mapped[str | None] = mapped_column(String(255))
    ci_template_ref: Mapped[str] = mapped_column(String(255), default="main", server_default="main")
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class LicenseSource(Base):
    """Источник лицензий 1С с лимитом одновременных запусков."""

    __tablename__ = "license_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    # cluster, license_server, hasp, software
    kind: Mapped[str] = mapped_column(String(32))
    max_concurrent: Mapped[int] = mapped_column(Integer, default=1)
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class ServiceInfobase(Base):
    """Служебная база 1С, через которую конфигуратор читает хранилища (ADR 0008).

    Одна база обслуживает хранилища разных баз на той же версии платформы; запуски
    конфигуратора в ней worker выполняет по очереди. Лицензию даёт база, поэтому источник
    лицензий задаётся здесь, а не в хранилище.
    """

    __tablename__ = "service_infobases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    # srv:<сервер>\<база> — серверная, иначе путь к каталогу файловой базы.
    connection: Mapped[str] = mapped_column(String(1024))
    user: Mapped[str | None] = mapped_column(String(255))
    password_enc: Mapped[str | None] = mapped_column(Text)
    # Обязателен в API и интерфейсе; пустым бывает только после миграции 0008 у хранилищ,
    # где источник не был задан.
    license_source_id: Mapped[int | None] = mapped_column(ForeignKey("license_sources.id"))
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class Platform(Base):
    """Версия платформы 1С (ADR 0011): ``Число.Число.Число.Число``."""

    __tablename__ = "platforms"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[str] = mapped_column(String(32), unique=True)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class Storage(Base):
    """Хранилище — сервер или расположение хранилищ конфигураций (ADR 0011).

    От одного до трёх адресов: tcp, http(s) и каталог файлов. Перенос пробует их по
    порядку (``catalog.STORAGE_ADDRESS_KINDS``): если адрес недоступен — следующий.
    Пользователь и пароль задаются у хранилища конфигурации, а не здесь.
    """

    __tablename__ = "storages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    platform_id: Mapped[int] = mapped_column(ForeignKey("platforms.id"))
    tcp_address: Mapped[str | None] = mapped_column(String(1024))
    http_address: Mapped[str | None] = mapped_column(String(1024))
    file_address: Mapped[str | None] = mapped_column(String(1024))
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    # Загружается вместе с записью: версия нужна и вне сессии (план переноса, снимки).
    platform: Mapped[Platform] = relationship(lazy="joined")

    @property
    def platform_version(self) -> str:
        return self.platform.version if self.platform is not None else ""

    def addresses(self) -> list[tuple[str, str]]:
        """Заданные адреса (вид, адрес) в порядке попыток."""
        values = {"tcp": self.tcp_address, "http": self.http_address, "file": self.file_address}
        return [(kind, values[kind]) for kind in ("tcp", "http", "file") if values[kind]]


class Base1c(Base):
    """База 1С: группа GitLab с проектом конфигурации и проектами расширений."""

    __tablename__ = "bases"
    __table_args__ = (UniqueConstraint("gitlab_connection_id", "group_path"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    gitlab_connection_id: Mapped[int] = mapped_column(ForeignKey("gitlab_connections.id"))
    group_path: Mapped[str] = mapped_column(String(255))
    vendor_branches: Mapped[bool] = mapped_column(Boolean, default=True)
    snapshots: Mapped[bool] = mapped_column(Boolean, default=True)
    # Проект сборки build в группе базы (ADR 0005).
    build_project: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # Каталог базы на томе файлов (ADR 0006), автор версий из файлов на томе, автоподтверждение.
    drop_dir: Mapped[str | None] = mapped_column(String(255), unique=True)
    drop_author: Mapped[str] = mapped_column(
        String(255), default="Загрузка файлов", server_default="Загрузка файлов"
    )
    drop_auto_confirm: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    repositories: Mapped[list[Repository]] = relationship(back_populates="base")


class Repository(Base):
    """Хранилище 1С и проект GitLab, в который переносится его история.

    В базе одна основная конфигурация (``extension_name`` пустое) и расширения с
    уникальными именами: это обеспечивает уникальность ``(base_id, extension_name)``.
    """

    __tablename__ = "repositories"
    __table_args__ = (
        UniqueConstraint("base_id", "extension_name"),
        UniqueConstraint("base_id", "project_path"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    base_id: Mapped[int] = mapped_column(ForeignKey("bases.id"))
    name: Mapped[str] = mapped_column(String(100))
    # Постоянный идентификатор источника (trailer Repo-Id).
    repo_key: Mapped[str] = mapped_column(String(255), unique=True)
    extension_name: Mapped[str] = mapped_column(String(80), default="")
    project_path: Mapped[str] = mapped_column(String(255))
    branch: Mapped[str] = mapped_column(String(255), default="master")
    # tool1cd, designer, files
    source_kind: Mapped[str] = mapped_column(String(16))
    # Хранилище конфигурации (ADR 0011): хранилище из справочника и имя в нём.
    storage_id: Mapped[int | None] = mapped_column(ForeignKey("storages.id"))
    storage_name: Mapped[str | None] = mapped_column(String(255))
    repository_user: Mapped[str | None] = mapped_column(String(255))
    repository_password_enc: Mapped[str | None] = mapped_column(Text)
    # Служебная база источника «конфигуратор» (ADR 0008).
    service_infobase_id: Mapped[int | None] = mapped_column(ForeignKey("service_infobases.id"))
    # Имя файла в каталоге базы для источника files.
    drop_file: Mapped[str | None] = mapped_column(String(255))
    # Версия платформы источника «файлы»; у хранилищ конфигураций — версия хранилища.
    platform_id: Mapped[int | None] = mapped_column(ForeignKey("platforms.id"))
    timezone: Mapped[str] = mapped_column(String(64))
    start_version: Mapped[int] = mapped_column(Integer, default=1)
    poll_interval_minutes: Mapped[int] = mapped_column(Integer, default=60)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Ветка в GitLab с историей, которую перенос не может продолжить (JSON, sync.HeadInfo):
    # перенос остановлен до подтверждения пользователем.
    history_conflict: Mapped[str | None] = mapped_column(Text)
    # Подтверждённая вершина ветки GitLab: история хранилища переносится поверх неё.
    accept_head: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    base: Mapped[Base1c] = relationship(back_populates="repositories")
    service_infobase: Mapped[ServiceInfobase | None] = relationship()
    storage: Mapped[Storage | None] = relationship(lazy="joined")
    platform: Mapped[Platform | None] = relationship(lazy="joined")

    @property
    def is_extension(self) -> bool:
        return bool(self.extension_name)

    @property
    def kind(self) -> str:
        return "extension" if self.is_extension else "configuration"

    @property
    def platform_version(self) -> str:
        """Версия платформы переноса: хранилища (конфигуратор, tool1cd) или своя (файлы)."""
        if self.source_kind != "files" and self.storage is not None:
            return self.storage.platform.version
        return self.platform.version if self.platform is not None else ""

    def storage_addresses(self) -> list[tuple[str, str]]:
        """Полные адреса хранилища конфигурации (вид, адрес) в порядке попыток."""
        if self.storage is None or not self.storage_name:
            return []
        return [
            (kind, storage_address(kind, base, self.storage_name)) for kind, base in self.storage.addresses()
        ]

    @property
    def repository_address(self) -> str | None:
        """Первый адрес хранилища конфигурации (для показа и проверок)."""
        addresses = self.storage_addresses()
        return addresses[0][1] if addresses else None

    @property
    def depot_path(self) -> str | None:
        """Каталог хранилища конфигурации для tool1cd: файловый адрес хранилища и имя."""
        return next((a for kind, a in self.storage_addresses() if kind == "file"), None)

    @property
    def license_source_id(self) -> int | None:
        """Источник лицензий заданий хранилища: у конфигуратора — источник служебной базы."""
        if self.source_kind != "designer" or self.service_infobase is None:
            return None
        return self.service_infobase.license_source_id


class RepositoryVersion(Base):
    """Версия хранилища: обнаружена, закоммичена локально, подтверждена в GitLab."""

    __tablename__ = "repository_versions"
    __table_args__ = (UniqueConstraint("repository_id", "number"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    repository_id: Mapped[int] = mapped_column(ForeignKey("repositories.id", ondelete="CASCADE"))
    number: Mapped[int] = mapped_column(Integer)
    author_login: Mapped[str] = mapped_column(String(255))
    # Время версии как в хранилище: без часового пояса.
    stored_at: Mapped[dt.datetime] = mapped_column(DateTime)
    comment: Mapped[str] = mapped_column(Text, default="")
    label: Mapped[str | None] = mapped_column(String(255))
    discovered_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    commit_sha: Mapped[str | None] = mapped_column(String(64))
    source_hash: Mapped[str | None] = mapped_column(String(64))
    committed_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    pushed_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)


class Author(Base):
    """Сопоставление логина хранилища с именем и email автора коммита."""

    __tablename__ = "authors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    login: Mapped[str] = mapped_column(String(255), unique=True)
    name: Mapped[str] = mapped_column(String(255))
    email: Mapped[str] = mapped_column(String(255))


class Vendor(Base):
    """Конфигурация поставщика и вид её слоя (ADR 0004)."""

    __tablename__ = "vendors"
    __table_args__ = (UniqueConstraint("vendor_name", "config_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    vendor_name: Mapped[str] = mapped_column(String(255))
    config_name: Mapped[str] = mapped_column(String(255))
    # typical, industry, own, other
    kind: Mapped[str] = mapped_column(String(16))
    # Часть имени ветки: vendor/<slug>.
    slug: Mapped[str] = mapped_column(String(255), unique=True)


class ServiceSetting(Base):
    """Настройки сервиса, которые меняются в интерфейсе (ключ — значение)."""

    __tablename__ = "service_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class DropItem(Base):
    """Файл в каталоге файлов: обнаружен, подтверждён, проигнорирован, пропал (ADR 0006)."""

    __tablename__ = "drop_items"
    __table_args__ = (UniqueConstraint("dir", "file"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dir: Mapped[str] = mapped_column(String(255))
    file: Mapped[str] = mapped_column(String(255))
    # cf, cfe
    kind: Mapped[str] = mapped_column(String(8))
    size: Mapped[int] = mapped_column(BigInteger)
    mtime: Mapped[float] = mapped_column(Float)
    # Время последнего изменения размера или времени файла: от него считается стабильность.
    changed_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    sha256: Mapped[str | None] = mapped_column(String(64))
    # discovered, confirmed, ignored, missing
    state: Mapped[str] = mapped_column(String(16), default="discovered")
    error: Mapped[str | None] = mapped_column(Text)
    repository_id: Mapped[int | None] = mapped_column(ForeignKey("repositories.id", ondelete="SET NULL"))
    # Последняя загрузка через API: хеш файла, автор, комментарий.
    upload_sha256: Mapped[str | None] = mapped_column(String(64))
    upload_author: Mapped[str | None] = mapped_column(String(255))
    upload_comment: Mapped[str | None] = mapped_column(Text)
    # Хеш, для которого уже поставлен перенос.
    queued_sha256: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
