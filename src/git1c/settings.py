"""Настройки сервиса (api и worker) из переменных окружения.

Каждая переменная имеет префикс ``GIT1C_``. Секретные значения можно передать файлом:
переменная ``GIT1C_<ИМЯ>_FILE`` с путём к файлу имеет приоритет над ``GIT1C_<ИМЯ>``
(так передаются Docker secrets и файлы служб Windows).
"""

from __future__ import annotations

import json
import os
from enum import StrEnum
from pathlib import Path

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)

from .model import Git1cError

# Переменные, которые можно передать файлом (GIT1C_<ИМЯ>_FILE).
FILE_VARIABLES = ("DATABASE_URL", "DATABASE_PASSWORD", "SECRET_KEY", "ENCRYPTION_KEY", "ADMIN_PASSWORD")


# Допустимые режимы TLS PostgreSQL. allow и prefer не используются: при них соединение
# молча идёт без TLS. require допускается только с channel_binding=require.
SSLMODES = ("disable", "require", "verify-ca", "verify-full")


def pg_url(url: str):
    """URL SQLAlchemy для PostgreSQL; postgresql:// и postgres:// — драйвер psycopg."""
    from sqlalchemy.engine import make_url

    u = make_url("postgresql" + url[len("postgres") :] if url.startswith("postgres:") else url)
    if u.drivername == "postgresql":
        u = u.set(drivername="postgresql+psycopg")
    return u


class MetricsAuth(StrEnum):
    NONE = "none"
    BASIC = "basic"
    TOKEN = "token"  # noqa: S105 — название режима


class Settings(BaseModel):
    """Настройки сервиса. Описание каждого поля попадает в справку (``git1c docs-export``)."""

    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)

    database_url: SecretStr = SecretStr("sqlite:///git1c.db")
    """База данных: `postgresql://пользователь@сервер:5432/база[?параметры libpq]` или `sqlite:///путь`."""
    database_password: SecretStr | None = None
    """Пароль PostgreSQL, если его нет в адресе."""
    database_sslmode: str | None = None
    """TLS PostgreSQL: `disable`, `require`, `verify-ca`, `verify-full`; можно задать и в адресе
    (`?sslmode=`). `require` — только вместе с `channel_binding=require` в адресе."""
    database_sslrootcert: Path | None = None
    """Корневой сертификат для `verify-ca` и `verify-full`."""

    secret_key: SecretStr | None = None
    """Подпись cookie сессии. Если не задан, создаётся случайный при каждом запуске, и сессии
    сбрасываются при перезапуске."""
    encryption_key: SecretStr | None = None
    """Ключ шифрования паролей и токенов (Fernet, base64). Несколько ключей через запятую:
    первым шифруется, остальными только расшифровывается (смена ключа, `git1c rotate-key`)."""

    admin_user: str = "admin"
    """Имя первого пользователя, создаваемого при запуске, если пользователей нет."""
    admin_password: SecretStr | None = None
    """Пароль первого пользователя. Если не задан, первый пользователь создаётся формой при
    первом входе."""

    metrics_auth: MetricsAuth = MetricsAuth.TOKEN
    """Доступ к `/metrics`: `none` — без авторизации, `basic` — логин и пароль пользователя,
    `token` — токен с правом `metrics`."""

    api_host: str = "127.0.0.1"
    """Адрес, на котором api принимает соединения."""
    api_port: int = 8080
    """Порт api."""
    cookie_secure: bool = False
    """Cookie сессии только по HTTPS (включите, если интерфейс открыт через HTTPS)."""
    data_dir: Path = Path("data")
    """Каталог данных: локальные Git-репозитории, служебные базы, временные файлы."""

    worker_id: str | None = None
    """Идентификатор worker (heartbeat, `git1c worker --check`); по умолчанию — имя компьютера."""
    worker_heartbeat_seconds: float = 10.0
    """Как часто worker отмечает в базе, что работает, с; `git1c worker --check` считает его
    живым, пока отметка не старше трёх периодов."""
    worker_poll_seconds: float = 5.0
    """Как часто свободный worker проверяет очередь заданий, с."""
    worker_schedule_seconds: float = Field(30.0, ge=0)
    """Как часто worker ставит плановые опросы хранилищ, с; `0` — этот worker опросы не ставит."""
    worker_concurrency: int = Field(1, ge=1, le=32)
    """Сколько хранилищ worker переносит одновременно (до 32); версии одного хранилища —
    всегда по очереди."""

    platforms_dir: Path | None = None
    """Каталог платформ 1С (в образе — `/opt/1cv8`); программы версии ищутся в
    `<каталог>/x86_64/<версия>/`, `<каталог>/<версия>/bin/` или `<каталог>/<версия>/`."""
    tool1cd: Path | None = None
    """Путь к `ctool1cd` для источника tool1cd (в образе — `/usr/local/bin/ctool1cd`)."""
    display_wrapper: str = ""
    """Запуск конфигуратора без дисплея на Linux, например `xvfb-run -a` (задан в образе)."""
    platform_env: dict[str, str] = Field(default_factory=dict)
    """Переменные окружения программ платформы, JSON-объект, например
    `{"LD_PRELOAD": "/lib/x86_64-linux-gnu/libgcc_s.so.1"}` (задан в образе)."""
    tool_timeout: float = Field(3600.0, gt=0)
    """Тайм-аут одной операции платформы или tool1cd, с."""
    tool_idle_timeout: float = Field(600.0, ge=0)
    """Конфигуратор, который столько секунд не пишет лог и не меняет занятую память, считается
    зависшим (ждёт ответа в окне) и останавливается, с; `0` — не проверять. Только Linux."""

    drop_dir: Path | None = None
    """Каталог файлов cf и cfe (api и worker): `<каталог>/<каталог проекта 1С>/<файлы>`;
    в Docker Compose — `/drop`."""
    drop_stable_seconds: float = Field(60.0, ge=0)
    """Файл, записанный в каталог напрямую, берётся, если размер и время изменения не менялись
    столько секунд."""
    upload_max_mb: int = Field(4096, gt=0)
    """Предельный размер файла при загрузке через API, МБ."""
    db_wait_seconds: float = Field(300.0, ge=0)
    """Сколько api и worker при запуске ждут недоступную базу данных, с."""
    min_free_mb: int = Field(2048, ge=0)
    """Свободное место в каталоге данных, без которого перенос не начинается (задание ждёт), МБ;
    `0` — не проверять."""

    log_format: str = "json"
    """Формат журнала: `json` или `text`."""
    log_level: str = "INFO"
    """Уровень журнала: `DEBUG`, `INFO`, `WARNING`, `ERROR`."""
    log_file: Path | None = None
    """Файл журнала с ротацией, дополнительно к stdout."""

    @field_validator("platform_env", mode="before")
    @classmethod
    def _platform_env(cls, v):
        if isinstance(v, str):
            if not v.strip():
                return {}
            try:
                v = json.loads(v)
            except json.JSONDecodeError as e:
                raise ValueError("platform_env: ожидается JSON-объект") from e
        return v

    @field_validator("database_sslmode", mode="before")
    @classmethod
    def _sslmode(cls, v: str | None) -> str | None:
        if isinstance(v, str) and not v.strip():
            return None
        if v is not None and v not in SSLMODES:
            raise ValueError(f"database_sslmode: допустимо {', '.join(SSLMODES)}")
        return v

    @model_validator(mode="after")
    def _url_kind(self) -> Settings:
        url = self.database_url.get_secret_value()
        if url.startswith("sqlite"):
            return self
        if not url.startswith(("postgresql", "postgres:")):
            raise ValueError("database_url: поддерживаются только sqlite:/// и postgresql://")
        query = pg_url(url).query
        in_url = query.get("sslmode")
        if in_url is not None and self.database_sslmode is not None and in_url != self.database_sslmode:
            raise ValueError(
                f"database_url: sslmode={in_url} в адресе, а GIT1C_DATABASE_SSLMODE={self.database_sslmode}; "
                "оставьте одно значение (в Compose — GIT1C_EXTERNAL_DATABASE_SSLMODE)"
            )
        mode = self.database_sslmode or in_url
        if mode is not None and mode not in SSLMODES:
            raise ValueError(f"database_url: sslmode={mode}, допустимо {', '.join(SSLMODES)}")
        if mode == "require" and query.get("channel_binding") != "require":
            raise ValueError(
                "database_url: sslmode=require не проверяет сертификат сервера; добавьте в адрес "
                "?channel_binding=require (вход SCRAM с привязкой к TLS) или используйте verify-full"
            )
        return self

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.get_secret_value().startswith("sqlite")


# Переменные GIT1C_*, которые читает не сервис (испытания, CLI этапа 0).
_IGNORED = {"it_tool1cd", "it_depot", "it_ibcmd", "it_env", "test_pg_url"}


def _apply_file_variables(environ: dict[str, str]) -> dict[str, str]:
    """Подставляет значения из файлов ``GIT1C_<ИМЯ>_FILE``."""
    result = dict(environ)
    for name in FILE_VARIABLES:
        path = environ.get(f"GIT1C_{name}_FILE")
        if not path:
            continue
        try:
            result[f"GIT1C_{name}"] = Path(path).read_text(encoding="utf-8").strip()
        except OSError as e:
            raise Git1cError(f"не удалось прочитать GIT1C_{name}_FILE ({path}): {e.strerror}") from e
    return result


def load_settings(environ: dict[str, str] | None = None) -> Settings:
    env = _apply_file_variables(dict(os.environ if environ is None else environ))
    values = {k[len("GIT1C_") :].lower(): v for k, v in env.items() if k.startswith("GIT1C_")}
    values = {k: v for k, v in values.items() if not k.endswith("_file") and k not in _IGNORED}
    try:
        return Settings(**values)
    except ValidationError as e:
        problems = "; ".join(
            f"GIT1C_{'_'.join(map(str, err['loc'])).upper()}: {err['msg']}" for err in e.errors()
        )
        raise Git1cError(f"ошибка настроек: {problems}") from None
