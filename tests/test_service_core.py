"""Настройки, безопасность, журналы, миграции, резервная копия."""

import json
import logging

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from cryptography.fernet import Fernet

from git1c import logs, security
from git1c.db.backup import backup_sqlite
from git1c.db.migrate import current_revision, downgrade, head_revision, is_up_to_date, upgrade
from git1c.db.models import Base
from git1c.model import Git1cError
from git1c.settings import MetricsAuth, load_settings

# --- настройки ---


def test_settings_defaults():
    s = load_settings({})
    assert s.is_sqlite
    assert s.metrics_auth == MetricsAuth.TOKEN
    assert s.admin_password is None


def test_settings_file_variable_has_priority(tmp_path):
    f = tmp_path / "pw"
    f.write_text("from-file\n", encoding="utf-8")
    s = load_settings({"GIT1C_ADMIN_PASSWORD": "from-env", "GIT1C_ADMIN_PASSWORD_FILE": str(f)})
    assert s.admin_password.get_secret_value() == "from-file"


def test_settings_missing_file(tmp_path):
    with pytest.raises(Git1cError, match="GIT1C_SECRET_KEY_FILE"):
        load_settings({"GIT1C_SECRET_KEY_FILE": str(tmp_path / "nope")})


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"GIT1C_DATABASE_SSLMODE": "maybe"}, "DATABASE_SSLMODE"),
        ({"GIT1C_METRICS_AUTH": "magic"}, "METRICS_AUTH"),
        ({"GIT1C_DATABASE_URL": "mysql://x"}, "postgresql"),
        ({"GIT1C_UNKNOWN_OPTION": "1"}, "UNKNOWN_OPTION"),
    ],
)
def test_settings_errors(env, message):
    with pytest.raises(Git1cError, match=message):
        load_settings(env)


def test_settings_ignores_test_variables():
    load_settings({"GIT1C_IT_DEPOT": "/x", "GIT1C_TEST_PG_URL": "postgresql://"})


def test_secret_values_are_not_shown_in_repr():
    s = load_settings({"GIT1C_ADMIN_PASSWORD": "very-secret-1"})
    assert "very-secret-1" not in repr(s)


# --- безопасность ---


def test_password_hash():
    h = security.hash_password("correct horse")
    assert h.startswith("$argon2id$")
    assert security.verify_password(h, "correct horse")
    assert not security.verify_password(h, "wrong")
    assert not security.verify_password("not-a-hash", "x")


def test_tokens():
    t = security.new_token()
    assert t.startswith(security.TOKEN_PREFIX) and len(t) > 40
    assert security.new_token() != t
    assert len(security.token_hash(t)) == 64
    assert t.startswith(security.token_display_prefix(t)) and len(security.token_display_prefix(t)) == 10


def test_secret_box_rotation():
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    encrypted = security.SecretBox(old).encrypt("пароль хранилища")
    rotated_box = security.SecretBox(f"{new},{old}")
    assert rotated_box.decrypt(encrypted) == "пароль хранилища"
    rotated = rotated_box.rotate(encrypted)
    assert security.SecretBox(new).decrypt(rotated) == "пароль хранилища"
    with pytest.raises(Git1cError, match="неверный ключ"):
        security.SecretBox(Fernet.generate_key().decode()).decrypt(encrypted)


@pytest.mark.parametrize("key", ["", "short", " , "])
def test_secret_box_bad_key(key):
    with pytest.raises(Git1cError):
        security.SecretBox(key)


# --- журналы ---


def test_masking_in_json_log():
    logs.register_secret("s3cr3t-value")
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "пароль %s", ("s3cr3t-value",), None)
    rec.job_id = 7
    data = json.loads(logs.JsonFormatter().format(rec))
    assert data["msg"] == "пароль ***"
    assert data["job_id"] == 7
    assert logs.mask("a s3cr3t-value b") == "a *** b"


# --- миграции ---


def test_migrations_up_to_date_and_match_models(raw_engine):
    assert current_revision(raw_engine) is None
    assert not is_up_to_date(raw_engine)
    upgrade(raw_engine)
    assert current_revision(raw_engine) == head_revision()
    with raw_engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)
    assert diff == []
    downgrade(raw_engine, "base")
    assert current_revision(raw_engine) is None


def test_sqlite_backup(engine, tmp_path):
    if engine.dialect.name != "sqlite":
        pytest.skip("только SQLite")
    target = tmp_path / "copy" / "backup.db"
    backup_sqlite(engine, target)
    assert target.stat().st_size > 0
    with pytest.raises(Git1cError, match="уже существует"):
        backup_sqlite(engine, target)
