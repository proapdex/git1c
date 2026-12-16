"""Адрес PostgreSQL и режим TLS: форма адреса, проверки настроек, параметры подключения."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from git1c import doctor
from git1c.db import create_db_engine
from git1c.settings import Settings

CB = "channel_binding=require"


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://git1c@pg-bases:5432/git1c",
        "postgres://git1c@pg-bases:5432/git1c",
        "postgresql+psycopg://git1c@pg-bases:5432/git1c",
    ],
)
def test_url_forms_use_psycopg(url):
    engine = create_db_engine(Settings(database_url=url, database_password="pw"))
    assert engine.url.drivername == "postgresql+psycopg"
    assert engine.url.host == "pg-bases" and engine.url.database == "git1c"
    assert engine.url.password == "pw"  # пароль из файла подставляется в адрес без пароля


def test_password_in_url_wins():
    engine = create_db_engine(
        Settings(database_url="postgresql://git1c:inurl@h/git1c", database_password="file")
    )
    assert engine.url.password == "inurl"


def test_require_needs_channel_binding():
    with pytest.raises(ValidationError, match="channel_binding=require"):
        Settings(database_url="postgresql://u@h/db?sslmode=require")
    with pytest.raises(ValidationError, match="channel_binding=require"):
        Settings(database_url="postgresql://u@h/db", database_sslmode="require")
    with pytest.raises(ValidationError, match="channel_binding=require"):
        Settings(database_url="postgresql://u@h/db?channel_binding=prefer", database_sslmode="require")
    Settings(database_url=f"postgresql://u@h/db?sslmode=require&{CB}")
    Settings(database_url=f"postgresql://u@h/db?{CB}", database_sslmode="require")


@pytest.mark.parametrize("mode", ["allow", "prefer", "nonsense"])
def test_opportunistic_modes_rejected(mode):
    with pytest.raises(ValidationError, match="допустимо disable, require, verify-ca, verify-full"):
        Settings(database_url="postgresql://u@h/db", database_sslmode=mode)
    with pytest.raises(ValidationError, match="допустимо"):
        Settings(database_url=f"postgresql://u@h/db?sslmode={mode}")


def test_sslmode_in_url_and_setting_must_agree():
    with pytest.raises(ValidationError, match="оставьте одно значение"):
        Settings(database_url=f"postgresql://u@h/db?sslmode=require&{CB}", database_sslmode="verify-full")
    Settings(database_url="postgresql://u@h/db?sslmode=verify-full", database_sslmode="verify-full")


def test_empty_sslmode_is_unset():
    assert Settings(database_url="postgresql://u@h/db", database_sslmode="").database_sslmode is None


def test_tls_settings_go_to_connection(tmp_path):
    ca = tmp_path / "ca.pem"
    engine = create_db_engine(
        Settings(
            database_url=f"postgresql://u@h/db?{CB}", database_sslmode="verify-full", database_sslrootcert=ca
        )
    )
    params = engine.dialect.create_connect_args(engine.url)[1]
    assert params["sslmode"] == "verify-full" and params["sslrootcert"] == str(ca)
    assert params["channel_binding"] == "require"


def test_other_schemes_rejected():
    with pytest.raises(ValidationError, match="sqlite:/// и postgresql://"):
        Settings(database_url="mysql://u@h/db")


def test_doctor_shows_connection_tls(settings, raw_engine):
    check = doctor.run_checks(settings, raw_engine)[0]
    assert check.name == "База данных" and check.status == doctor.OK
    if raw_engine.dialect.name == "postgresql":
        assert "TLS" in check.detail  # «без TLS» или версия TLS
    else:
        assert check.detail == "доступна (sqlite)"
