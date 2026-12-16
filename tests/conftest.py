"""Общие фикстуры: база данных сервиса на SQLite и PostgreSQL.

PostgreSQL используется, если задана переменная ``GIT1C_TEST_PG_URL`` (например,
``postgresql+psycopg://postgres:postgres@localhost:5432/postgres``): для каждого теста
создаётся отдельная временная база.
"""

from __future__ import annotations

import os
import secrets
import uuid

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from git1c.db import create_db_engine
from git1c.db.migrate import upgrade
from git1c.settings import Settings

PG_URL = os.environ.get("GIT1C_TEST_PG_URL")
BACKENDS = [
    "sqlite",
    pytest.param("postgres", marks=pytest.mark.skipif(not PG_URL, reason="нет GIT1C_TEST_PG_URL")),
]


@pytest.fixture(params=BACKENDS)
def db_url(request, tmp_path):
    if request.param == "sqlite":
        yield f"sqlite:///{(tmp_path / 'git1c.db').as_posix()}"
        return
    admin = create_engine(PG_URL, isolation_level="AUTOCOMMIT")
    name = f"git1c_test_{uuid.uuid4().hex[:12]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield make_url(PG_URL).set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture
def settings(db_url, tmp_path):
    return Settings(
        database_url=db_url,
        data_dir=tmp_path / "data",
        secret_key=secrets.token_urlsafe(32),
        encryption_key=Fernet.generate_key().decode(),
    )


@pytest.fixture
def raw_engine(settings):
    engine = create_db_engine(settings)
    yield engine
    engine.dispose()


@pytest.fixture
def engine(raw_engine):
    upgrade(raw_engine)
    return raw_engine
