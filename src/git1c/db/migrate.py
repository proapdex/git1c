"""Применение и проверка миграций схемы (Alembic) без файла alembic.ini."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine

MIGRATIONS = Path(__file__).parent / "migrations"


def _config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    return cfg


def head_revision() -> str:
    return ScriptDirectory.from_config(_config()).get_current_head() or ""


def current_revision(engine: Engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def _run(engine: Engine, action, revision: str) -> None:
    """Миграция в одной транзакции. SQLite пересоздаёт таблицы при изменении столбцов
    (пакетный режим): на это время проверка внешних ключей выключается, после миграции
    целостность проверяется явно (рекомендация Alembic для SQLite)."""
    cfg = _config()
    sqlite = engine.dialect.name == "sqlite"
    with engine.connect() as conn:
        if sqlite:
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")  # вне транзакции: внутри не действует
            conn.commit()
        try:
            with conn.begin():
                cfg.attributes["connection"] = conn
                action(cfg, revision)
                if sqlite:
                    broken = conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
                    if broken:
                        raise RuntimeError(f"миграция нарушила ссылочную целостность: {broken[:5]}")
        finally:
            if sqlite:
                conn.exec_driver_sql("PRAGMA foreign_keys=ON")
                conn.commit()


def upgrade(engine: Engine, revision: str = "head") -> None:
    _run(engine, command.upgrade, revision)


def downgrade(engine: Engine, revision: str) -> None:
    _run(engine, command.downgrade, revision)


def is_up_to_date(engine: Engine) -> bool:
    return current_revision(engine) == head_revision()


def is_newer_than_code(revision: str | None) -> bool:
    """Ревизия схемы неизвестна этой версии кода: базу обновила более новая версия git1c
    (например, api обновлён, а worker запущен из старого образа)."""
    from alembic.util import CommandError

    if not revision:
        return False
    try:
        return ScriptDirectory.from_config(_config()).get_revision(revision) is None
    except CommandError:
        return True
