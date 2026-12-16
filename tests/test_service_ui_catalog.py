"""Веб-интерфейс, часть 2: каталог файлов, справочники, параметры, проверка подключения."""

import json

import httpx
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_service_ui import CSRF, post, seed

from git1c import checks, queue
from git1c.db.models import Author, Base1c, DropItem, Job, Repository, ServiceSetting, Vendor
from git1c.model import Git1cError, Version
from git1c.web.app import create_app


def ui(settings, engine, **changes):
    app = create_app(
        settings.model_copy(update={"admin_password": SecretStr("password-1"), **changes}), engine
    )
    c = TestClient(app, follow_redirects=False)
    c.__enter__()
    token = CSRF.search(c.get("/login").text).group(1)
    c.post("/login", data={"username": "admin", "password": "password-1", "csrf": token})
    return c


def test_project_upload(settings, engine, tmp_path):
    """Загрузка cf и cfe — только в проект 1С, с выбором вида; перенос ставится сразу."""
    root = tmp_path / "drop"
    c = ui(settings, engine, drop_dir=root)
    _, base_id, _ = seed(engine)  # в проекте уже есть основная конфигурация из хранилища
    page = c.get(f"/bases/{base_id}").text
    assert f'href="/bases/{base_id}/upload"' in page and 'href="/files"' not in page
    form = c.get(f"/bases/{base_id}/upload").text
    assert 'value="extension" checked' in form and "Новое расширение" in form
    token = CSRF.search(form).group(1)
    url = f"/bases/{base_id}/upload"
    r = c.post(url, data={"csrf": token, "kind": "extension", "author": "admin"})
    assert r.status_code == 422 and "Выберите файл .cf или .cfe" in r.text
    r = c.post(url, data={"csrf": token, "kind": "main", "author": "admin"}, files={"file": ("a.cf", b"x")})
    assert r.status_code == 422 and "переносится из хранилища" in r.text
    r = c.post(
        url, data={"csrf": token, "kind": "extension", "author": "admin"}, files={"file": ("a.cf", b"x")}
    )
    assert r.status_code == 422 and "файлом .cfe" in r.text
    r = c.post(
        url,
        data={"csrf": token, "kind": "extension", "author": "Петров", "comment": "Печать v1"},
        files={"file": ("print.cfe", b"cfe-body")},
    )
    assert r.status_code == 303 and r.headers["location"].startswith("/repositories/")
    with Session(engine) as db:
        base = db.get(Base1c, base_id)
        repo = db.scalar(select(Repository).where(Repository.source_kind == "files"))
        item = db.scalar(select(DropItem))
        assert (repo.extension_name, repo.project_path, repo.drop_file) == ("print", "ext/print", "print.cfe")
        assert (item.upload_author, item.upload_comment, item.state) == ("Петров", "Печать v1", "confirmed")
        assert db.scalar(select(Job.repository_id)) == repo.id
    assert (root / base.drop_dir / "print.cfe").read_bytes() == b"cfe-body"
    # Следующая версия выбранного расширения.
    form = c.get(url).text
    assert f'value="{repo.id}"' in form
    r = c.post(
        url,
        data={"csrf": token, "kind": "extension", "repository_id": str(repo.id), "author": "admin"},
        files={"file": ("print-v2.cfe", b"cfe-2")},
    )
    assert r.status_code == 303
    assert (root / base.drop_dir / "print.cfe").read_bytes() == b"cfe-2"


def test_upload_without_drop_dir(settings, engine):
    c = ui(settings, engine)
    _, base_id, _ = seed(engine)
    assert f"/bases/{base_id}/upload" not in c.get(f"/bases/{base_id}").text
    assert "Каталог файлов не настроен" in c.get(f"/bases/{base_id}/upload").text
    assert c.get("/files").status_code == 404


def test_vendor_and_author_directories(settings, engine):
    c = ui(settings, engine)
    r = post(
        c,
        "/settings/vendors/new",
        {"vendor_name": 'Фирма "1С"', "config_name": "БухгалтерияПредприятия"},
        page="/settings/vendors/new",
    )
    assert r.status_code == 303
    with Session(engine) as db:
        v = db.scalar(select(Vendor))
        assert v.kind == "typical" and v.slug
    page = c.get("/settings/vendors").text
    assert "Типовая" in page and f"vendor/{v.slug}" in page
    r = post(
        c,
        f"/settings/vendors/{v.id}",
        {
            "vendor_name": 'Фирма "1С"',
            "config_name": "БухгалтерияПредприятия",
            "kind": "industry",
            "slug": "bp",
        },
    )
    assert r.status_code == 303
    with Session(engine) as db:
        assert (db.get(Vendor, v.id).kind, db.get(Vendor, v.id).slug) == ("industry", "bp")
    r = post(
        c,
        "/settings/authors/new",
        {"login": "ivanov", "name": "Иван", "email": "не почта"},
        page="/settings/authors/new",
    )
    assert r.status_code == 422 and 'id="f-email-error"' in r.text
    r = post(
        c,
        "/settings/authors/new",
        {"login": "ivanov", "name": "Иван", "email": "i@example.com"},
        page="/settings/authors/new",
    )
    assert r.status_code == 303 and "ivanov" in c.get("/settings/authors").text
    with Session(engine) as db:
        author_id = db.scalar(select(Author.id))
    r = post(c, f"/settings/authors/{author_id}/delete", {}, page=f"/settings/authors/{author_id}")
    assert r.status_code == 303
    with Session(engine) as db:
        assert db.scalar(select(Author)) is None


def test_service_params(settings, engine):
    c = ui(settings, engine)
    seed(engine)
    r = post(c, "/settings/params", {"own_vendor_name": "ООО Ромашка", "ui_timezone": "Asia/Novosibirsk"})
    assert r.status_code == 303
    with Session(engine) as db:
        stored = dict(db.execute(select(ServiceSetting.key, ServiceSetting.value)).all())
    assert stored["own_vendor_name"] == "ООО Ромашка"
    # Часовой пояс интерфейса — на каждой странице для скрипта, который выводит даты.
    assert stored["ui_timezone"] == "Asia/Novosibirsk"
    assert 'data-tz="Asia/Novosibirsk"' in c.get("/").text
    r = post(c, "/settings/params", {"ui_timezone": "Нет/Пояса"})
    assert r.status_code == 422 and 'id="f-ui_timezone-error"' in r.text
    assert "Новые базы из каталога файлов" not in c.get("/settings/params").text


def test_times_rendered_in_ui_timezone(settings, engine):
    """Даты выводит сервер в поясе из настроек: не зависит от скрипта в кэше браузера
    (пилот 0.4.0: после обновления браузер показывал время по старому скрипту)."""
    import datetime as dt

    from sqlalchemy import update

    from git1c import queue
    from git1c.db.models import Job

    c = ui(settings, engine)
    job_id = queue.enqueue(engine, "sync")
    with engine.begin() as conn:
        conn.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(created_at=dt.datetime(2026, 12, 1, 10, 0, tzinfo=dt.UTC))
        )
    assert post(c, "/settings/params", {"ui_timezone": "Asia/Novosibirsk"}).status_code == 303
    page = c.get(f"/jobs/{job_id}").text
    assert ">01.12.2026 17:00:00</time>" in page and "(Asia/Novosibirsk)" in page
    assert " UTC</time>" not in page


def test_job_start_and_relative_times(settings, engine):
    """«Поставлено» и «Начато» — разные моменты (задание ждало worker), длительность — без
    ожидания в очереди; «… назад» выводит сервер, а не только скрипт (пилот 0.5.0: при
    автообновлении страницы время «прыгало» между датой и «… назад»)."""
    import datetime as dt

    from sqlalchemy import update

    from git1c import queue
    from git1c.db.models import Job, JobAttempt
    from git1c.web.view import relative_text

    c = ui(settings, engine)
    now = dt.datetime.now(dt.UTC)
    job_id = queue.enqueue(engine, "sync")
    created, started = now - dt.timedelta(minutes=28), now - dt.timedelta(minutes=2)
    with engine.begin() as conn:
        conn.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(state="done", created_at=created, finished_at=now - dt.timedelta(minutes=1))
        )
        conn.execute(
            JobAttempt.__table__.insert().values(
                job_id=job_id, attempt=1, worker_id="w", started_at=started, outcome="done"
            )
        )
    page = c.get("/jobs/history").text
    assert ">28 мин назад</time>" in page and ">2 мин назад</time>" in page
    assert "1\u00a0мин 0\u00a0с" in page and "27\u00a0мин" not in page  # без ожидания в очереди
    job = c.get(f"/jobs/{job_id}").text
    assert "1\u00a0мин 0\u00a0с" in job and "27\u00a0мин" not in job
    assert relative_text(now - dt.timedelta(seconds=10), now) == "только что"
    assert relative_text(now - dt.timedelta(hours=3), now) == "3 ч назад"
    assert relative_text(now - dt.timedelta(days=40), now) == ""  # дальше — дата


def test_static_assets_revalidated(settings, engine):
    from git1c import __version__

    c = ui(settings, engine)
    page = c.get("/login").text
    assert f"js/app.js?v={__version__}" in page and f"css/app.css?v={__version__}" in page
    r = c.get("/static/js/app.js")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"


def test_gitlab_check_page(settings, engine, monkeypatch):
    c = ui(settings, engine)
    conn_id, _, _ = seed(engine)
    page = c.get(f"/settings/gitlab/{conn_id}").text
    assert "Проверить подключение" in page
    r = post(c, f"/settings/gitlab/{conn_id}/check", {}, page=f"/settings/gitlab/{conn_id}")
    assert r.status_code == 200 and "Проверка не пройдена" in r.text and "Токен не задан" in r.text


def test_check_gitlab_items():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/version"):
            return httpx.Response(200, json={"version": "18.6.1"})
        if request.url.path.endswith("/user"):
            return httpx.Response(401, json={"message": "401 Unauthorized"})
        return httpx.Response(404)

    items = checks.check_gitlab("https://gl", "t", None, transport=httpx.MockTransport(handler))
    assert [(i.name, i.ok) for i in items] == [("GitLab", True), ("Токен", False)]
    assert "18.6.1" in items[0].detail and "проверьте токен" in items[1].detail


def test_repository_check_job(settings, engine):
    c = ui(settings, engine)
    _, _, repo_id = seed(engine)
    r = post(c, f"/repositories/{repo_id}/check", {}, page=f"/repositories/{repo_id}")
    assert r.status_code == 303 and r.headers["location"] == "/jobs/1"
    with Session(engine) as db:
        assert db.get(Job, 1).kind == "check"
    assert "Проверка подключения" in c.get("/jobs/1").text
    # Пока ждёт проверка, повторная не создаётся; при переносе — проверка недоступна.
    post(c, f"/repositories/{repo_id}/check", {}, page=f"/repositories/{repo_id}")
    with Session(engine) as db:
        db.get(Job, 1).kind = "sync"
        db.commit()
        assert len(db.scalars(select(Job)).all()) == 1
    r = post(c, f"/repositories/{repo_id}/check", {}, page=f"/repositories/{repo_id}")
    assert "выполняется задание №1" in c.get(r.headers["location"]).text
    # API
    api = TestClient(c.app)
    r = api.post(f"/api/v1/repositories/{repo_id}/check", auth=("admin", "password-1"))
    assert r.status_code == 409


def test_check_handler_result(settings, engine, tmp_path):
    _, _, repo_id = seed(engine)

    class Source:
        def history(self, begin):
            return [
                Version(number=n, user="ivanov", date=__import__("datetime").datetime(2026, 1, n), comment="")
                for n in (1, 2)
            ]

    class Plan:
        source = Source()
        start_version = 1
        gitlab = None

    platforms = tmp_path / "pl" / "8.3.27.1936"
    platforms.mkdir(parents=True)
    (platforms / "ibcmd").write_text("")
    cfg = settings.model_copy(update={"platforms_dir": tmp_path / "pl"})
    handler = checks.CheckHandler(engine, cfg, plan_factory=lambda db, repo, s: Plan())
    with Session(engine) as db:
        repo = db.get(Repository, repo_id)
        job_id, _ = checks.submit(engine, repo)
    job = queue.claim(engine, "w1", __import__("datetime").timedelta(minutes=5))
    ctx = type("Ctx", (), {"job": job, "worker_id": "w1"})()
    handler(ctx)
    with Session(engine) as db:
        result = json.loads(db.get(Job, job_id).result)
    by_name = {i["name"]: i for i in result["checks"]}
    assert by_name["Платформа: ibcmd"]["ok"]
    assert by_name["Источник версий"]["ok"] and "последняя — 2" in by_name["Источник версий"]["detail"]
    # Конфигуратор: только последняя версия, без отчёта по всей истории.

    class Designer:
        def last_version(self):
            return Version(
                number=120, user="petrov", date=__import__("datetime").datetime(2026, 2, 1), comment=""
            )

        def history(self, begin):
            raise AssertionError("отчёт по всей истории не нужен")

    Plan.source, Plan.start_version = Designer(), 101
    item = checks.CheckHandler._source(Plan)
    assert item.ok and "версий с 101: 20, последняя — 120" in item.detail
    Plan.start_version = 121
    assert "версий начиная с 121 нет, последняя — 120" in checks.CheckHandler._source(Plan).detail

    # Ошибка источника при пустом пароле хранилища — подсказка о пароле.
    class Stalled(Designer):
        repository_password = ""

        def last_version(self):
            raise Git1cError("нет признаков работы 600 с")

    Plan.source = Stalled()
    item = checks.CheckHandler._source(Plan)
    assert not item.ok and "Пароль хранилища не задан" in item.detail
    assert not by_name["GitLab"]["ok"]
    app = create_app(settings.model_copy(update={"admin_password": SecretStr("password-1")}), engine)
    with TestClient(app) as api:
        r = api.get(f"/api/v1/jobs/{job_id}", auth=("admin", "password-1"))
    assert r.status_code == 200 and r.json()["result"]["checks"][0]["name"] == "Платформа: ibcmd"


def test_check_branch_state():
    """«Проверить подключение» заранее говорит, что перенос сделает с веткой GitLab."""
    import datetime as dt
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from git1c.gitrepo import Author as GitAuthor
    from git1c.gitrepo import CommitSettings

    class Source:
        def history(self, begin):
            day = dt.datetime(2026, 1, 1, 10)
            return [Version(number=n, user="ivanov", date=day.replace(day=n), comment="") for n in (1, 2)]

    plan = SimpleNamespace(
        source=Source(),
        start_version=1,
        repo=SimpleNamespace(branch="master"),
        commit=CommitSettings(
            repo_id="new", timezone=ZoneInfo("Europe/Moscow"), committer=GitAuthor("g", "g@x"), authors={}
        ),
    )

    def commit(repo_id, version, user="ivanov", day=2, subject="Версия"):
        return {
            "id": "a" * 40,
            "message": f"{subject}\n\nRepo-Id: {repo_id}\nRepo-Version: {version}\nRepo-User: {user}\n",
            "author_name": "Иванов",
            "author_email": "i@x",
            "authored_date": f"2026-01-0{day}T10:00:00+03:00",
        }

    state = checks.CheckHandler._branch_state
    assert state(plan, "g/config", None)[1].endswith("ветки master нет: перенос начнётся с версии 1.")
    assert "продолжится" in state(plan, "g/config", commit("new", 2))[1]
    ok_, text = state(plan, "g/config", commit("old", 2))
    assert ok_ and "добавлялось раньше" in text and "с версии 3" in text
    ok_, text = state(plan, "g/config", commit("old", 2, user="petrov"))
    assert not ok_ and "другая история" in text
    manual = {"id": "b" * 40, "message": "README", "author_name": "x", "author_email": "x@x"}
    assert not state(plan, "g/config", manual)[0]


def test_overview_shows_rejected_files(settings, engine):
    c = ui(settings, engine)
    seed(engine)
    with Session(engine) as db:
        db.add(
            DropItem(
                dir="Склад",
                file="sklad.cf",
                kind="cf",
                size=1,
                mtime=0,
                state="discovered",
                error="каталог Склад не привязан к проекту 1С",
            )
        )
        db.commit()
    page = c.get("/").text
    assert "Файл Склад/sklad.cf не перенесён" in page and "не привязан к проекту 1С" in page


def test_overview_warns_about_worker_version(settings, engine):
    """Пилот 0.5.0: api обновлён, worker остался из образа 0.3.0 и не запускался — на обзоре
    видно, что версия worker другая."""
    import datetime as dt

    from git1c import __version__
    from git1c.db.models import Worker

    c = ui(settings, engine)
    old = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=2)
    with Session(engine) as db:
        db.add(Worker(id="worker-1", hostname="h", pid=1, version="0.3.0", heartbeat_at=old, state="stopped"))
        db.commit()
    page = c.get("/").text
    assert "Нет работающего worker" in page and "Worker другой версии" in page
    assert f"Версия worker — 0.3.0, сервиса — {__version__}" in page
    with Session(engine) as db:
        w = db.get(Worker, "worker-1")
        w.version, w.state, w.heartbeat_at = __version__, "running", dt.datetime.now(dt.UTC)
        db.commit()
    page = c.get("/").text
    assert "Worker другой версии" not in page and "Нет работающего worker" not in page
