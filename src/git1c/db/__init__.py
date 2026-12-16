"""Подключение к базе данных: PostgreSQL (основной режим) или SQLite (режим одной машины).

Код и миграции не используют возможности, которые есть только в одной из СУБД (ADR 0003).
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from ..settings import Settings, pg_url


def create_db_engine(settings: Settings) -> Engine:
    if settings.is_sqlite:
        return _sqlite_engine(make_url(settings.database_url.get_secret_value()))
    url = pg_url(settings.database_url.get_secret_value())
    if settings.database_password is not None and not url.password:
        url = url.set(password=settings.database_password.get_secret_value())
    # Параметры TLS — в адрес: так их видит git1c doctor; расхождение с адресом отсекают настройки.
    tls: dict[str, str] = {}
    if settings.database_sslmode:
        tls["sslmode"] = settings.database_sslmode
    if settings.database_sslrootcert:
        tls["sslrootcert"] = str(settings.database_sslrootcert)
    if tls:
        url = url.update_query_dict(tls)
    return create_engine(url, pool_pre_ping=True)


def _sqlite_engine(url) -> Engine:
    if url.database and url.database != ":memory:":
        Path(url.database).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(url, connect_args={"timeout": 30})

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        # WAL: чтение не блокируется записью; ожидание блокировки вместо мгновенной ошибки.
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()

    return engine


def session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)


def ping(engine: Engine) -> None:
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
