"""Схемы REST API: входные данные с проверками и ответы.

Секреты (токен GitLab, пароли хранилища и служебной базы) только принимаются: в ответах
вместо значения — признак ``*_set``. В PATCH отсутствующее поле секрета не меняет его,
пустая строка или ``null`` — удаляет.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Annotated, Any, Literal, Optional

from pydantic import (
    AfterValidator,
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    create_model,
    field_validator,
    model_validator,
)

from .. import catalog

Name = Annotated[str, Field(min_length=1, max_length=100), AfterValidator(str.strip)]
Ref = Annotated[str, AfterValidator(catalog.check_ref_name)]
GitlabPath = Annotated[str, Field(max_length=255), AfterValidator(catalog.check_gitlab_path)]
Email = Annotated[str, AfterValidator(catalog.check_email)]
Secret = Annotated[str, Field(max_length=4096)]
SourceKind = Literal["tool1cd", "designer", "files"]
LicenseKind = Literal["cluster", "license_server", "hasp", "software"]
VendorKind = Literal["typical", "industry", "own", "other"]


# Описание поля — docstring под ним: попадает в OpenAPI (/api/docs) и в справку (docs-export).
DOCS = ConfigDict(use_attribute_docstrings=True)


class In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, use_attribute_docstrings=True)


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True, use_attribute_docstrings=True)


def partial(model: type[BaseModel]) -> type[BaseModel]:
    """Схема PATCH: все поля необязательны; проверка — по полной схеме после слияния."""
    fields = {
        name: (Optional[f.annotation], Field(None, description=f.description))  # noqa: UP045
        for name, f in model.model_fields.items()
    }
    return create_model(
        f"{model.__name__.removesuffix('In')}Patch",
        __config__=ConfigDict(extra="forbid", str_strip_whitespace=True),
        **fields,
    )


# --- подключения GitLab ---


class GitlabConnectionIn(In):
    """Подключение GitLab."""

    name: Name
    """Название подключения."""
    url: AnyHttpUrl
    """Адрес GitLab, например `https://gitlab.example.com`."""
    token: Secret | None = None
    """Токен группы или пользователя с правами `api` и `write_repository` (роль не ниже Maintainer). Только
    принимается; пустая строка или `null` удаляет."""
    committer_name: Name = "git1c"
    """Имя коммиттера коммитов переноса."""
    committer_email: Email = "git1c@localhost"
    """Email коммиттера коммитов переноса."""
    ca_file: str | None = Field(None, max_length=1024)
    """Файл PEM с корневым сертификатом для GitLab с собственным удостоверяющим центром (путь на машинах api и
    worker)."""
    root_group: GitlabPath
    """Корневая группа: создаётся в GitLab заранее, группы проектов 1С и проект шаблонов CI сервис создаёт
    внутри неё."""
    ci_template_project: GitlabPath | None = None
    """Проект шаблонов CI; пусто — `<корневая группа>/ci-templates`, сервис создаёт его с `build.yml`."""
    ci_template_ref: Ref = "main"
    """Ветка или тег проекта шаблонов CI, на который ссылаются проекты сборки."""


class GitlabConnectionOut(Out):
    id: int
    """Идентификатор подключения."""
    name: str
    """Название подключения."""
    url: str
    """Адрес GitLab."""
    token_set: bool
    """Задан ли токен."""
    committer_name: str
    """Имя коммиттера."""
    committer_email: str
    """Email коммиттера."""
    ca_file: str | None
    """Файл корневых сертификатов."""
    root_group: str | None
    """Корневая группа."""
    ci_template_project: str | None
    """Проект шаблонов CI; `null` — `<корневая группа>/ci-templates`."""
    ci_template_ref: str
    """Ветка или тег проекта шаблонов CI."""
    created_at: dt.datetime
    """Время создания (UTC)."""
    updated_at: dt.datetime
    """Время последнего изменения (UTC)."""


# --- источники лицензий ---


class LicenseSourceIn(In):
    """Источник лицензий 1С."""

    name: Name
    """Название источника."""
    kind: LicenseKind
    """Вид: `cluster` — лицензии кластера 1С, `license_server` — сервер лицензирования, `hasp` — аппаратный
    ключ, `software` — программная лицензия."""
    max_concurrent: int = Field(1, ge=1, le=1000)
    """Сколько конфигураторов с этим источником запускаются одновременно."""
    description: str = Field("", max_length=2000)
    """Примечание."""


class LicenseSourceOut(Out):
    id: int
    """Идентификатор источника."""
    name: str
    """Название источника."""
    kind: str
    """Вид: `cluster`, `license_server`, `hasp`, `software`."""
    max_concurrent: int
    """Число одновременных запусков."""
    description: str
    """Примечание."""
    created_at: dt.datetime
    """Время создания (UTC)."""
    updated_at: dt.datetime
    """Время последнего изменения (UTC)."""


# --- служебные базы (ADR 0008) ---


def check_infobase_connection(value: str) -> str:
    """``srv:<сервер>\\<база>`` — серверная база, иначе путь к каталогу файловой базы."""
    value = value.strip()
    if not value:
        raise ValueError("укажите строку подключения служебной базы")
    if value.lower().startswith("srv:"):
        value = "srv:" + value[4:]  # worker распознаёт префикс только в нижнем регистре
        server, _, name = value[4:].partition("\\")
        if not server.strip() or not name.strip():
            raise ValueError(
                "серверная база задаётся как srv:<сервер>\\<база>, например srv:1c-server\\git1c"
            )
    return value


class ServiceInfobaseIn(In):
    """Служебная база конфигуратора."""

    name: Name
    """Название служебной базы."""
    connection: Annotated[str, Field(max_length=1024), AfterValidator(check_infobase_connection)]
    """`srv:<сервер>\\<база>` — серверная база, иначе путь к каталогу файловой базы на машине worker."""
    user: str | None = Field(None, max_length=255)
    """Пользователь служебной базы; пусто — без аутентификации."""
    license_source_id: int
    """Источник лицензий конфигуратора."""
    description: str = Field("", max_length=2000)
    """Примечание."""


class ServiceInfobaseCreate(ServiceInfobaseIn):
    password: Secret | None = None
    """Пароль пользователя служебной базы. Только принимается; пустая строка или `null` удаляет."""


class ServiceInfobaseOut(Out):
    id: int
    """Идентификатор служебной базы."""
    name: str
    """Название."""
    connection: str
    """Строка подключения."""
    user: str | None
    """Пользователь."""
    password_set: bool
    """Задан ли пароль."""
    license_source_id: int | None
    """Источник лицензий."""
    description: str
    """Примечание."""
    repositories: int
    """Сколько хранилищ конфигурации используют базу."""
    created_at: dt.datetime
    """Время создания (UTC)."""
    updated_at: dt.datetime
    """Время последнего изменения (UTC)."""


# --- платформы и хранилища (ADR 0011) ---

PlatformVersion = Annotated[str, AfterValidator(catalog.check_platform_version)]


class PlatformIn(In):
    version: PlatformVersion
    """Версия платформы 1С: четыре числа через точку, например `8.3.25.1374`."""


class PlatformOut(Out):
    id: int
    """Идентификатор версии."""
    version: str
    """Версия платформы 1С."""
    installed: bool | None
    """Есть ли каталог версии в `GIT1C_PLATFORMS_DIR` процесса api; `null` — каталог не задан."""
    storages: int
    """Сколько хранилищ на этой версии."""
    repositories: int
    """Сколько хранилищ конфигурации на этой версии."""
    created_at: dt.datetime
    """Время создания (UTC)."""
    updated_at: dt.datetime
    """Время последнего изменения (UTC)."""


def _address(kind: str):
    def check(value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return catalog.check_storage_address(kind, value)

    return check


class StorageIn(In):
    """Хранилище — сервер или каталог хранилищ конфигураций; нужен хотя бы один адрес."""

    name: Name
    """Название хранилища."""
    platform_version: PlatformVersion
    """Версия платформы 1С хранилища."""
    tcp_address: Annotated[str | None, AfterValidator(_address("tcp"))] = None
    """Адрес сервера хранилищ по TCP, например `tcp://server`."""
    http_address: Annotated[str | None, AfterValidator(_address("http"))] = None
    """Адрес хранилища по HTTP(S), например `http://server/repo/repository.1ccr`."""
    file_address: Annotated[str | None, AfterValidator(_address("file"))] = None
    """Каталог хранилищ конфигураций на машине worker; нужен для источника tool1cd."""
    description: str = Field("", max_length=2000)
    """Примечание."""

    @model_validator(mode="after")
    def _some_address(self) -> StorageIn:
        if not (self.tcp_address or self.http_address or self.file_address):
            raise ValueError("укажите хотя бы один адрес хранилища: tcp, http(s) или каталог файлов")
        return self


class StorageOut(Out):
    id: int
    """Идентификатор хранилища."""
    name: str
    """Название."""
    platform_version: str
    """Версия платформы 1С."""
    tcp_address: str | None
    """Адрес по TCP."""
    http_address: str | None
    """Адрес по HTTP(S)."""
    file_address: str | None
    """Каталог хранилищ."""
    description: str
    """Примечание."""
    repositories: int
    """Сколько хранилищ конфигурации ссылаются на хранилище."""
    created_at: dt.datetime
    """Время создания (UTC)."""
    updated_at: dt.datetime
    """Время последнего изменения (UTC)."""


# --- базы ---


class BaseIn(In):
    """Проект 1С — группа GitLab с проектами конфигурации и расширений."""

    name: Name
    """Название проекта 1С."""
    gitlab_connection_id: int
    """Подключение GitLab."""
    group_path: GitlabPath | None = None
    """Группа GitLab проекта внутри корневой группы; пусто — `<корневая группа>/<название латиницей>`."""
    vendor_branches: bool = True
    """Конфигурации поставщиков — в ветках `vendor/…`, а не в основной ветке."""
    snapshots: bool = True
    """Ставить снимки — теги `snapshot/…` на вершинах всех проектов после новых версий."""
    build_project: bool = True
    """Создать проект сборки `build` в группе."""
    drop_dir: Annotated[str, AfterValidator(lambda v: catalog.check_drop_name(v, "каталога базы"))] | None = (
        None
    )
    """Каталог проекта в каталоге файлов cf и cfe (`GIT1C_DROP_DIR`): одно имя без пути."""
    drop_author: Name = "Загрузка файлов"
    """Автор версий из файлов, положенных в каталог напрямую."""


class BaseOut(Out):
    id: int
    """Идентификатор проекта 1С."""
    name: str
    """Название."""
    gitlab_connection_id: int
    """Подключение GitLab."""
    group_path: str
    """Группа GitLab проекта."""
    vendor_branches: bool
    """Конфигурации поставщиков — в ветках `vendor/…`."""
    snapshots: bool
    """Ставятся ли снимки."""
    build_project: bool
    """Создаётся ли проект сборки."""
    drop_dir: str | None
    """Каталог проекта в каталоге файлов."""
    drop_author: str
    """Автор версий из файлов."""
    created_at: dt.datetime
    """Время создания (UTC)."""
    updated_at: dt.datetime
    """Время последнего изменения (UTC)."""


# --- хранилища ---


# Обязательные параметры каждого источника версий: поле → что это.
SOURCE_REQUIRED: dict[str, dict[str, str]] = {
    "tool1cd": {"storage_id": "хранилище", "storage_name": "имя хранилища конфигурации"},
    "designer": {
        "storage_id": "хранилище",
        "storage_name": "имя хранилища конфигурации",
        "repository_user": "пользователь хранилища",
        "service_infobase_id": "служебная база",
    },
    "files": {"drop_file": "имя файла в каталоге базы", "platform_version": "версия платформы"},
}


class RepositoryIn(In):
    """Хранилище конфигурации и его проект GitLab."""

    base_id: int
    """Проект 1С."""
    name: Name
    """Название."""
    repo_key: str | None = Field(None, min_length=1, max_length=255)
    """Постоянный идентификатор источника (trailer `Repo-Id` коммитов); не задан — создаётся. После первого
    коммита не меняется."""
    kind: Literal["configuration", "extension"] = "configuration"
    """`configuration` — основная конфигурация, `extension` — расширение. Имя расширения определяется по
    первой выгрузке."""
    project_path: Annotated[GitlabPath, AfterValidator(catalog.check_not_reserved_project)]
    """Путь проекта GitLab в группе проекта 1С; `build` зарезервирован."""
    branch: Ref = "master"
    """Ветка переноса."""
    source_kind: SourceKind
    """Источник версий: `designer` — конфигуратор, `tool1cd` — чтение каталога хранилища, `files` — файлы cf и
    cfe."""
    storage_id: int | None = None
    """Хранилище (сервер или каталог хранилищ) для `designer` и `tool1cd`."""
    storage_name: Annotated[str, AfterValidator(catalog.check_storage_name)] | None = None
    """Имя хранилища конфигурации в хранилище."""
    repository_user: str | None = Field(None, max_length=255)
    """Пользователь хранилища конфигурации (для `designer`)."""
    service_infobase_id: int | None = None
    """Служебная база конфигуратора (для `designer`)."""
    drop_file: Annotated[str, AfterValidator(catalog.check_drop_name)] | None = None
    """Имя файла в каталоге проекта 1С (для `files`)."""
    platform_version: PlatformVersion | None = None
    """Версия платформы 1С источника `files`; у остальных — версия хранилища."""
    timezone: Annotated[str, AfterValidator(catalog.check_timezone)]
    """Часовой пояс, в котором хранилище записывает время версий, например `Europe/Moscow`."""
    start_version: int = Field(1, ge=1)
    """С какой версии хранилища начинать перенос."""
    poll_interval_minutes: int = Field(60, ge=1, le=1440)
    """Интервал опроса хранилища, мин."""
    active: bool = True
    """Включено ли хранилище: отключённое не опрашивается."""

    @model_validator(mode="after")
    def _source_fields(self) -> RepositoryIn:
        required = SOURCE_REQUIRED[self.source_kind]
        missing = [f"{field} ({title})" for field, title in required.items() if not getattr(self, field)]
        if missing:
            raise ValueError(f"для источника {self.source_kind} нужно: {', '.join(missing)}")
        return self


REPOSITORY_SECRETS = ("repository_password",)


class RepositoryCreate(RepositoryIn):
    repository_password: Secret | None = None
    """Пароль пользователя хранилища. Только принимается; пустая строка или `null` удаляет."""


class RepositoryState(BaseModel):
    """Ход переноса хранилища конфигурации."""

    model_config = DOCS

    discovered: int | None = None
    """Последняя обнаруженная версия хранилища."""
    committed: int | None = None
    """Последняя закоммиченная версия."""
    pushed: int | None = None
    """Последняя опубликованная в GitLab версия."""


class HistoryConflictOut(BaseModel):
    """Ветка GitLab с историей, которую перенос не может продолжить."""

    model_config = DOCS

    sha: str
    """Вершина ветки GitLab."""
    subject: str
    """Заголовок её коммита."""
    author: str
    """Автор коммита."""
    date: str
    """Дата коммита."""
    repo_id: str
    """`Repo-Id` коммита; пусто — коммит создан не переносом."""
    version: int | None
    """Версия хранилища коммита, если он создан переносом."""
    user: str
    """Пользователь хранилища коммита."""


class AcceptHistoryIn(BaseModel):
    """Подтверждение переноса поверх истории ветки GitLab."""

    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)

    head: str = Field(min_length=7, max_length=64)
    """Вершина ветки GitLab из `history_conflict.sha`: перенос поверх неё подтверждён."""


class RepositoryOut(Out):
    id: int
    """Идентификатор хранилища конфигурации."""
    base_id: int
    """Проект 1С."""
    name: str
    """Название."""
    repo_key: str
    """Постоянный идентификатор источника (trailer `Repo-Id`)."""
    kind: Literal["configuration", "extension"]
    """`configuration` или `extension`."""
    extension_name: str
    """Имя расширения; пусто у основной конфигурации."""
    project_path: str
    """Путь проекта GitLab в группе проекта 1С."""
    branch: str
    """Ветка переноса."""
    source_kind: str
    """Источник версий: `designer`, `tool1cd`, `files`."""
    storage_id: int | None
    """Хранилище."""
    storage_name: str | None
    """Имя хранилища конфигурации в хранилище."""
    repository_addresses: list[str]
    """Полные адреса хранилища конфигурации в порядке попыток."""
    repository_user: str | None
    """Пользователь хранилища."""
    repository_password_set: bool
    """Задан ли пароль хранилища."""
    service_infobase_id: int | None
    """Служебная база конфигуратора."""
    drop_file: str | None
    """Имя файла в каталоге проекта 1С."""
    platform_version: str
    """Версия платформы 1С."""
    timezone: str
    """Часовой пояс времени версий."""
    start_version: int
    """Начальная версия."""
    poll_interval_minutes: int
    """Интервал опроса, мин."""
    active: bool
    """Включено ли хранилище."""
    state: RepositoryState
    """Обнаруженная, закоммиченная и опубликованная версии."""
    history_conflict: HistoryConflictOut | None
    """Ветка GitLab с историей, которую перенос не может продолжить; перенос ждёт подтверждения
    (`accept-history`)."""
    created_at: dt.datetime
    """Время создания (UTC)."""
    updated_at: dt.datetime
    """Время последнего изменения (UTC)."""


class VersionOut(Out):
    """Версия хранилища конфигурации и её перенос."""

    number: int
    """Номер версии хранилища."""
    author_login: str
    """Пользователь хранилища, поместивший версию."""
    stored_at: dt.datetime
    """Время версии в хранилище (в часовом поясе хранилища)."""
    comment: str
    """Комментарий версии."""
    label: str | None
    """Метка версии."""
    discovered_at: dt.datetime
    """Когда версия обнаружена (UTC)."""
    commit_sha: str | None
    """Коммит версии."""
    committed_at: dt.datetime | None
    """Когда создан коммит (UTC)."""
    pushed_at: dt.datetime | None
    """Когда опубликован (UTC)."""


# --- авторы, поставщики, настройки ---


class AuthorIn(In):
    """Соответствие пользователя хранилища автору коммитов."""

    login: Annotated[str, Field(min_length=1, max_length=255)]
    """Пользователь хранилища."""
    name: Annotated[str, Field(min_length=1, max_length=255)]
    """Имя автора коммитов."""
    email: Email
    """Email автора коммитов."""


class AuthorOut(Out):
    id: int
    """Идентификатор."""
    login: str
    """Пользователь хранилища."""
    name: str
    """Имя автора."""
    email: str
    """Email автора."""


class VendorIn(In):
    """Конфигурация поставщика."""

    vendor_name: Annotated[str, Field(min_length=1, max_length=255)]
    """Поставщик, как в `Ext/ParentConfigurations.bin`, например `Фирма "1С"`."""
    config_name: Annotated[str, Field(min_length=1, max_length=255)]
    """Название конфигурации поставщика."""
    kind: VendorKind | None = None
    """Вид слоя: `typical` — типовая, `industry` — отраслевая, `own` — своя поставка, `other` — прочее; не
    задан — по поставщику."""
    slug: Annotated[str, Field(max_length=255), AfterValidator(catalog.check_slug)] | None = None
    """Имя ветки поставщика `vendor/<slug>`: латиница в нижнем регистре, цифры, `. _ - /`; не задано — по
    названиям."""


class VendorOut(Out):
    id: int
    """Идентификатор."""
    vendor_name: str
    """Поставщик."""
    config_name: str
    """Конфигурация поставщика."""
    kind: str
    """Вид слоя: `typical`, `industry`, `own`, `other`."""
    slug: str
    """Часть имени ветки."""
    branch: str
    """Ветка поставщика."""


class ServiceSettingsIn(In):
    """Настройки сервиса."""

    own_vendor_name: str = Field("", max_length=255)
    """Название своей организации: её поставки получают вид `own`."""
    ui_timezone: Annotated[str, AfterValidator(catalog.check_timezone)] = catalog.DEFAULT_UI_TIMEZONE
    """Часовой пояс времени в веб-интерфейсе."""


class ServiceSettingsOut(BaseModel):
    model_config = DOCS

    own_vendor_name: str
    """Название своей организации."""
    ui_timezone: str = catalog.DEFAULT_UI_TIMEZONE
    """Часовой пояс веб-интерфейса."""


class DropItemOut(Out):
    """Файл в каталоге файлов cf и cfe."""

    id: int
    """Идентификатор."""
    dir: str
    """Каталог проекта 1С в каталоге файлов."""
    file: str
    """Имя файла."""
    kind: str
    """`cf` или `cfe`."""
    size: int
    """Размер, байт."""
    sha256: str | None
    """Хеш содержимого; `null` — ещё не посчитан."""
    state: str
    """`discovered` — обнаружен, `confirmed` — переносится, `ignored` — пропущен, `missing` — пропал."""
    error: str | None
    """Почему файл не переносится."""
    repository_id: int | None
    """Хранилище конфигурации файла."""
    base_id: int | None = None
    """Проект 1С каталога."""
    changed_at: dt.datetime
    """Когда менялись размер или время файла (UTC); от него считается стабильность."""
    updated_at: dt.datetime
    """Время последнего изменения записи (UTC)."""


# --- задания ---


class AttemptOut(Out):
    """Попытка выполнения задания."""

    attempt: int
    """Номер попытки."""
    worker_id: str
    """Исполнитель (`<worker>/<номер>`)."""
    started_at: dt.datetime
    """Начало (UTC)."""
    finished_at: dt.datetime | None
    """Окончание (UTC)."""
    outcome: str
    """`running`, `done`, `error`, `cancelled`, `released` — возвращено в очередь при остановке, `lost` —
    аренду перехватил другой исполнитель."""
    error: str | None
    """Текст ошибки."""


class JobOut(Out):
    """Задание очереди."""

    id: int
    """Идентификатор задания."""
    kind: str
    """Вид: `sync` — опрос хранилища, `check` — проверка подключения, `snapshot` — снимок проекта 1С."""
    repository_id: int | None
    """Хранилище конфигурации."""
    state: str
    """`queued`, `running`, `done`, `failed`, `cancelled`."""
    cancel_requested: bool
    """Запрошена отмена: выполняемое задание останавливается исполнителем."""
    license_slot: str | None
    """Занятый слот источника лицензий (`<источник>:<номер>`)."""
    not_before: dt.datetime
    """Не раньше этого времени (UTC): пауза перед повтором."""
    attempts: int
    """Сделано попыток."""
    max_attempts: int
    """Предел попыток."""
    lease_owner: str | None
    """Исполнитель, выполняющий задание."""
    last_error: str | None
    """Текст последней ошибки."""
    error_kind: str | None = None
    """Вид последней ошибки: ключ из справки «Виды сбоев», например `gitlab_access`."""
    result: dict | None = None
    """Итог задания, например результаты проверки подключения."""
    created_at: dt.datetime
    """Время создания (UTC)."""
    updated_at: dt.datetime
    """Время последнего изменения (UTC)."""
    finished_at: dt.datetime | None
    """Время завершения (UTC)."""

    @field_validator("result", mode="before")
    @classmethod
    def _json(cls, value: Any) -> Any:
        return json.loads(value) if isinstance(value, str) else value


class JobDetailOut(JobOut):
    attempt_log: list[AttemptOut]
    """Попытки задания."""


class CheckItem(BaseModel):
    """Результат одной проверки."""

    model_config = DOCS

    name: str
    """Что проверялось."""
    ok: bool
    """Успешно ли."""
    detail: str
    """Подробности."""


class GitlabCheckOut(BaseModel):
    model_config = DOCS

    ok: bool
    """Все проверки успешны."""
    checks: list[CheckItem]
    """Проверки по порядку."""


class SyncOut(BaseModel):
    """Поставленное задание."""

    model_config = DOCS

    job_id: int
    """Задание."""
    created: bool
    """Создано новое задание; `false` — у хранилища уже есть задание в очереди или в работе."""


class CancelOut(BaseModel):
    """Итог запроса отмены."""

    model_config = DOCS

    job_id: int
    """Задание."""
    state: str
    """Состояние после запроса: `cancelled` или `cancelling`."""
