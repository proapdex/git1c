"""Пользователи: список и создание в интерфейсе, пароли, блокировка, команда set-password."""

import base64

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_service_ui import CSRF, csrf, post, ui

from git1c import cli, security
from git1c.db.models import ApiToken, User
from git1c.web import auth
from git1c.web.app import create_app


def login(settings, engine, username, password):
    """Новый клиент со своей сессией; None — вход не удался."""
    c = TestClient(create_app(settings, engine), follow_redirects=False)
    token = CSRF.search(c.get("/login").text).group(1)
    r = c.post("/login", data={"username": username, "password": password, "csrf": token})
    return c if r.status_code == 303 else None


def logged_in(c) -> bool:
    return c.get("/settings/users").status_code == 200


def user_id(engine, username) -> int:
    with Session(engine) as db:
        return db.scalar(select(User.id).where(User.username == username))


def add_user(c, username="ivanov", password="password-2"):
    r = post(c, "/settings/users", {"username": username, "password": password, "password2": password})
    assert r.status_code == 303, r.text
    return r


def test_users_page_and_create(settings, engine):
    c = ui(settings, engine)
    page = c.get("/settings/users")
    assert page.status_code == 200
    assert "admin" in page.text and "(вы)" in page.text and "Сменить пароль" in page.text
    add_user(c)
    page = c.get("/settings/users")
    assert "Пользователь «ivanov» создан" in page.text and "Задать пароль" in page.text
    assert login(settings, engine, "ivanov", "password-2") is not None

    r = post(
        c, "/settings/users", {"username": "ivanov", "password": "password-3", "password2": "password-3"}
    )
    assert r.status_code == 422 and "Пользователь с таким именем уже есть" in r.text
    r = post(
        c, "/settings/users", {"username": "petrov", "password": "password-3", "password2": "other-pass"}
    )
    assert r.status_code == 422 and "Пароли не совпадают" in r.text and 'value="petrov"' in r.text
    r = post(c, "/settings/users", {"username": "petrov", "password": "short", "password2": "short"})
    assert r.status_code == 422 and "Пароль: не короче 8 символов" in r.text
    assert user_id(engine, "petrov") is None


def test_reset_password_ends_user_sessions(settings, engine):
    c = ui(settings, engine)
    add_user(c)
    other = login(settings, engine, "ivanov", "password-2")
    assert logged_in(other)
    uid = user_id(engine, "ivanov")
    page = c.get(f"/settings/users/{uid}/password")
    assert (
        page.status_code == 200
        and "Новый пароль для «ivanov»" in page.text
        and "Текущий пароль" not in page.text
    )
    path = f"/settings/users/{uid}/password"
    r = post(c, path, {"password": "new-pass-1", "password2": "new-pass-2"})
    assert r.status_code == 422 and "Пароли не совпадают" in r.text
    r = post(c, path, {"password": "new-pass-1", "password2": "new-pass-1"})
    assert r.status_code == 303
    assert not logged_in(other)  # сессия с прежним паролем завершена
    assert login(settings, engine, "ivanov", "password-2") is None
    assert login(settings, engine, "ivanov", "new-pass-1") is not None
    assert logged_in(c)  # сессия администратора не затронута
    # Свой пароль — только через форму с текущим паролем
    admin = user_id(engine, "admin")
    assert c.get(f"/settings/users/{admin}/password").headers["location"] == "/account/password"


def test_change_own_password(settings, engine):
    c = ui(settings, engine)
    second = login(settings, engine, "admin", "password-1")
    page = c.get("/account/password")
    assert page.status_code == 200 and "Текущий пароль" in page.text
    assert 'href="/account/password"' in c.get("/").text  # ссылка на имени пользователя
    r = post(
        c, "/account/password", {"current": "wrong-pass", "password": "new-pass-1", "password2": "new-pass-1"}
    )
    assert r.status_code == 422 and "Неверный текущий пароль" in r.text
    r = post(
        c, "/account/password", {"current": "password-1", "password": "new-pass-1", "password2": "new-pass-1"}
    )
    assert r.status_code == 303
    assert logged_in(c)  # текущая сессия продолжается
    assert not logged_in(second)  # другие сеансы завершены
    assert login(settings, engine, "admin", "new-pass-1") is not None


def test_block_and_unblock(settings, engine):
    c = ui(settings, engine)
    add_user(c)
    uid = user_id(engine, "ivanov")
    other = login(settings, engine, "ivanov", "password-2")
    value = security.new_token()
    with Session(engine) as db:
        db.add(
            ApiToken(
                user_id=uid,
                name="ci",
                prefix=security.token_display_prefix(value),
                token_hash=security.token_hash(value),
                scopes="api",
            )
        )
        db.commit()
    bearer = {"Authorization": f"Bearer {value}"}
    basic = {"Authorization": "Basic " + base64.b64encode(b"ivanov:password-2").decode()}
    assert c.get("/api/v1/bases", headers=bearer).status_code == 200

    page = c.get(f"/settings/users/{uid}/block")
    assert page.status_code == 200 and "Заблокировать «ivanov»?" in page.text
    assert post(c, f"/settings/users/{uid}/block", {}, page=f"/settings/users/{uid}/block").status_code == 303
    assert "Заблокирован" in c.get("/settings/users").text
    assert not logged_in(other)
    assert login(settings, engine, "ivanov", "password-2") is None
    assert c.get("/api/v1/bases", headers=bearer).status_code == 401
    assert c.get("/api/v1/bases", headers=basic).status_code == 401

    assert (
        post(c, f"/settings/users/{uid}/unblock", {}, page=f"/settings/users/{uid}/unblock").status_code
        == 303
    )
    assert login(settings, engine, "ivanov", "password-2") is not None
    assert c.get("/api/v1/bases", headers=bearer).status_code == 200

    # Себя заблокировать нельзя
    admin = user_id(engine, "admin")
    r = post(c, f"/settings/users/{admin}/block", {}, page="/settings/users")
    assert r.status_code == 303
    assert "Нельзя заблокировать себя." in c.get("/settings/users").text
    assert logged_in(c)
    assert c.get(f"/settings/users/{uid}/other").status_code == 404
    assert c.get("/settings/users/999/block").status_code == 404


def test_last_active_user_cannot_be_blocked(engine):
    with Session(engine) as db:
        a = auth.create_user(db, "a", "password-1")
        b = auth.create_user(db, "b", "password-1")
        b.is_active = False
        with pytest.raises(ValueError, match="последний активный"):
            auth.set_active(db, b, a, False)
        auth.set_active(db, a, b, True)
        auth.set_active(db, b, a, False)
        assert not a.is_active and b.is_active


def test_csrf_required_for_user_actions(settings, engine):
    c = ui(settings, engine)
    add_user(c)
    uid = user_id(engine, "ivanov")
    for path, data in [
        ("/settings/users", {"username": "x", "password": "password-9", "password2": "password-9"}),
        (f"/settings/users/{uid}/password", {"password": "password-9", "password2": "password-9"}),
        (f"/settings/users/{uid}/block", {}),
        ("/account/password", {"current": "password-1", "password": "password-9", "password2": "password-9"}),
    ]:
        assert c.post(path, data={"csrf": "bad", **data}).status_code == 403, path
    assert csrf(c)


def test_set_password_command(settings, engine, monkeypatch, capsys):
    monkeypatch.setenv("GIT1C_DATABASE_URL", settings.database_url.get_secret_value())
    with Session(engine) as db:
        user = auth.create_user(db, "ivanov", "password-1")
        user.is_active = False
        db.commit()
    answers = iter(["new-pass-1", "new-pass-1"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert cli.main(["set-password", "ivanov"]) == 0
    with Session(engine) as db:
        assert auth.check_password(db, "ivanov", "new-pass-1") is not None  # и разблокирован

    answers = iter(["new-pass-2", "other-pass"])
    assert cli.main(["set-password", "ivanov"]) == 2
    assert "пароли не совпадают" in capsys.readouterr().out
    assert cli.main(["set-password", "nobody"]) == 2
