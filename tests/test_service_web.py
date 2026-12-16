"""api: первый вход, вход, токены, REST API, метрики, проверки здоровья."""

import re

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from git1c import queue
from git1c.settings import MetricsAuth
from git1c.web.app import create_app

CSRF = re.compile(r'name="csrf" value="([^"]+)"')
TOKEN = re.compile(r"(g1c_[A-Za-z0-9_-]{43})")


def client(settings, engine, **changes):
    app = create_app(settings.model_copy(update=changes), engine)
    return TestClient(app, follow_redirects=False)


def csrf(c, path):
    return CSRF.search(c.get(path).text).group(1)


def setup_admin(c, username="admin", password="password-1"):
    token = csrf(c, "/setup")
    r = c.post(
        "/setup", data={"username": username, "password": password, "password2": password, "csrf": token}
    )
    assert r.status_code == 303 and r.headers["location"] == "/"
    return c


def create_token(c, scopes):
    r = c.post("/settings/tokens", data={"name": "t", "scope": scopes, "csrf": csrf(c, "/settings/tokens")})
    assert r.status_code == 200
    return TOKEN.search(r.text).group(1)


def test_health(settings, engine):
    c = client(settings, engine)
    assert c.get("/health/live").json() == {"status": "ok"}
    assert c.get("/health/ready").status_code == 200


def test_ready_requires_migrations(settings, raw_engine):
    r = client(settings, raw_engine).get("/health/ready")
    assert r.status_code == 503
    assert r.json()["database"] == "migrations pending"


def test_first_visit_creates_admin(settings, engine):
    c = client(settings, engine)
    assert c.get("/").headers["location"] == "/setup"
    assert c.get("/login").headers["location"] == "/setup"
    # Без CSRF-токена форма не принимается.
    r = c.post(
        "/setup", data={"username": "a", "password": "password-1", "password2": "password-1", "csrf": "x"}
    )
    assert r.status_code == 403
    token = csrf(c, "/setup")
    r = c.post("/setup", data={"username": "a", "password": "short", "password2": "short", "csrf": token})
    assert r.status_code == 400 and "не короче 8" in r.text
    setup_admin(c)
    assert "Обзор" in c.get("/").text
    # Повторно форма первого входа недоступна.
    other = client(settings, engine)
    assert other.get("/setup").headers["location"] == "/login"
    r = other.post("/setup", data={"username": "x", "password": "password-2", "password2": "password-2",
                                   "csrf": csrf(other, "/login")})  # fmt: skip
    assert r.headers["location"] == "/login"


def test_admin_from_settings(settings, engine):
    with client(settings, engine, admin_user="root", admin_password=SecretStr("from-env-pass")) as c:
        assert c.get("/").headers["location"] == "/login"
        r = c.post(
            "/login", data={"username": "root", "password": "from-env-pass", "csrf": csrf(c, "/login")}
        )
        assert r.status_code == 303


def test_login_logout(settings, engine):
    setup_admin(client(settings, engine))
    c = client(settings, engine)
    assert c.get("/").headers["location"] == "/login"
    r = c.post("/login", data={"username": "admin", "password": "wrong-pass", "csrf": csrf(c, "/login")})
    assert r.status_code == 401 and "Неверное имя пользователя или пароль" in r.text
    r = c.post("/login", data={"username": "admin", "password": "password-1", "csrf": csrf(c, "/login")})
    assert r.status_code == 303
    assert c.get("/").status_code == 200
    c.post("/logout", data={"csrf": csrf(c, "/")})
    assert c.get("/").headers["location"] == "/login"


def test_api_basic_and_token(settings, engine):
    c = setup_admin(client(settings, engine))
    api = client(settings, engine)
    r = api.get("/api/v1/me")
    assert r.status_code == 401 and "Basic" in r.headers["www-authenticate"]
    assert api.get("/api/v1/me", auth=("admin", "wrong")).status_code == 401
    assert api.get("/api/v1/me", auth=("admin", "password-1")).json() == {"username": "admin"}
    api_token = create_token(c, ["api"])
    metrics_token = create_token(c, ["metrics"])
    assert api.get("/api/v1/me", headers={"Authorization": f"Bearer {api_token}"}).status_code == 200
    assert api.get("/api/v1/me", headers={"Authorization": f"Bearer {metrics_token}"}).status_code == 401
    # Значение токена после создания больше не показывается.
    assert api_token not in c.get("/settings/tokens").text
    status = api.get("/api/v1/status", auth=("admin", "password-1")).json()
    assert set(status) == {"version", "workers", "jobs"}


def test_revoked_token_is_rejected(settings, engine):
    c = setup_admin(client(settings, engine))
    token = create_token(c, ["api"])
    page = c.get("/settings/tokens").text
    token_id = re.search(r'href="/settings/tokens/(\d+)/revoke"', page).group(1)
    r = c.post(f"/settings/tokens/{token_id}/revoke", data={"csrf": csrf(c, "/settings/tokens")})
    assert r.status_code == 303
    r = client(settings, engine).get("/api/v1/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


def test_metrics_format(settings, engine):
    queue.enqueue(engine, "sync")
    r = client(settings, engine, metrics_auth=MetricsAuth.NONE).get("/metrics")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/openmetrics-text")
    assert 'git1c_build_info{version="' in r.text
    assert 'git1c_jobs{kind="sync",state="queued"} 1.0' in r.text
    assert r.text.rstrip().endswith("# EOF")


@pytest.mark.parametrize("mode", [MetricsAuth.BASIC, MetricsAuth.TOKEN])
def test_metrics_auth(settings, engine, mode):
    c = setup_admin(client(settings, engine))
    metrics_token = create_token(c, ["metrics"])
    api_token = create_token(c, ["api"])
    m = client(settings, engine, metrics_auth=mode)
    assert m.get("/metrics").status_code == 401
    ok_basic = m.get("/metrics", auth=("admin", "password-1")).status_code
    ok_token = m.get("/metrics", headers={"Authorization": f"Bearer {metrics_token}"}).status_code
    wrong_scope = m.get("/metrics", headers={"Authorization": f"Bearer {api_token}"}).status_code
    if mode == MetricsAuth.BASIC:
        assert (ok_basic, ok_token) == (200, 401)
    else:
        assert (ok_basic, ok_token, wrong_scope) == (401, 200, 401)


def test_theme_and_brand_assets(settings, engine):
    c = client(settings, engine)
    css = c.get("/static/css/tokens.css").text
    for value in ("#01586E", "#00C5D1", "#EEFCFD", "#202020", "#383838"):
        assert value in css
    assert 'data-theme="dark"' in css and "prefers-color-scheme: dark" in css
    page = c.get("/setup").text
    assert "git1c-theme" in page  # тема применяется до отрисовки
