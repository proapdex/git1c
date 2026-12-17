"""Веб-интерфейс: страницы, формы с проверками API, действия, подтверждения."""

import datetime as dt
import re

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_service_runner import storage_row

from git1c.db.models import Base1c, GitlabConnection, Job, Repository, RepositoryVersion, Storage
from git1c.web.app import create_app
from git1c.web.forms import message
from git1c.web.ui import _safe_next

CSRF = re.compile(r'name="csrf" value="([^"]+)"')


def ui(settings, engine):
    app = create_app(settings.model_copy(update={"admin_password": SecretStr("password-1")}), engine)
    c = TestClient(app, follow_redirects=False)
    c.__enter__()  # lifespan: администратор из настроек
    token = CSRF.search(c.get("/login").text).group(1)
    r = c.post("/login", data={"username": "admin", "password": "password-1", "csrf": token})
    assert r.status_code == 303
    return c


def csrf(c, path="/"):
    return CSRF.search(c.get(path).text).group(1)


def post(c, path, data, page=None):
    return c.post(path, data={"csrf": csrf(c, page or path), **data})


def seed(engine):
    with Session(engine) as db:
        conn = GitlabConnection(
            name="GitLab", url="https://gitlab.example.com", committer_name="git1c", committer_email="g@x.y"
        )
        db.add(conn)
        db.flush()
        base = Base1c(name="Бухгалтерия", gitlab_connection_id=conn.id, group_path="1c/buh")
        db.add(base)
        db.flush()
        repo = Repository(
            base_id=base.id,
            name="Основная",
            repo_key="k1",
            project_path="config",
            source_kind="tool1cd",
            storage=storage_row(db, name="Хранилища"),
            storage_name="buh",
            timezone="Europe/Moscow",
        )
        db.add(repo)
        db.commit()
        return conn.id, base.id, repo.id


def test_login_redirect_keeps_target(settings, engine):
    app = create_app(settings.model_copy(update={"admin_password": SecretStr("password-1")}), engine)
    with TestClient(app, follow_redirects=False) as c:
        r = c.get("/repositories?status=error")
        assert r.headers["location"] == "/login?next=%2Frepositories%3Fstatus%3Derror"
        token = csrf(c, "/login")
        r = c.post(
            "/login",
            data={"username": "admin", "password": "password-1", "csrf": token, "next": "//evil.example"},
        )
        assert r.headers["location"] == "/"
        assert c.get("/jobs", headers={"HX-Request": "true"}).status_code == 200


def test_safe_next_only_local_paths():
    for url in ["/repositories?status=error", "/jobs/1#log", "/a//b"]:
        assert _safe_next(url) == url
    for url in [
        None,
        "",
        "jobs",
        "//evil.example",
        "/\\evil.example",
        "/\t/evil.example",
        "/\n/evil.example",
        "https://evil.example/",
        "javascript:alert(1)",
    ]:
        assert _safe_next(url) == "/", url


def test_session_expiry_for_htmx(settings, engine):
    app = create_app(settings.model_copy(update={"admin_password": SecretStr("password-1")}), engine)
    with TestClient(app, follow_redirects=False) as c:
        r = c.get("/jobs", headers={"HX-Request": "true"})
        assert r.status_code == 200 and r.headers["HX-Redirect"].startswith("/login?next=")


def test_pages_render(settings, engine):
    c = ui(settings, engine)
    _, base_id, repo_id = seed(engine)
    with Session(engine) as db:
        db.add(
            RepositoryVersion(
                repository_id=repo_id,
                number=1,
                author_login="Иванов",
                stored_at=dt.datetime(2026, 1, 1, 10),
                comment="Первая\n// вторая",
                commit_sha="a" * 40,
                pushed_at=dt.datetime.now(dt.UTC),
            )
        )
        db.add(
            Job(
                kind="sync",
                repository_id=repo_id,
                state="failed",
                last_error="GitlabError: 401\nподробно",
                error_kind="gitlab_access",
            )
        )
        db.commit()
    pages = [
        "/",
        "/bases",
        f"/bases/{base_id}",
        "/bases/new",
        f"/bases/{base_id}/edit",
        "/repositories",
        "/repositories?status=error&sort=-name&q=Осн",
        f"/repositories/{repo_id}",
        f"/repositories/{repo_id}?tab=jobs",
        f"/repositories/{repo_id}/edit",
        "/repositories/new",
        "/jobs",
        "/jobs?state=failed",
        "/jobs/1",
        "/settings/gitlab",
        "/settings/gitlab/new",
        "/settings/licenses",
        "/settings/licenses/new",
        "/settings/tokens",
    ]
    for path in pages:
        r = c.get(path)
        assert r.status_code == 200, path
        assert "<title>" in r.text and "git1c</title>" in r.text
    page = c.get(f"/repositories/{repo_id}").text
    assert "Нет доступа к GitLab" in page and "Перенос остановлен." in page and "Замените токен" in page
    assert "(Europe/Moscow)" in page
    assert 'data-copy="' + "a" * 40 in page
    # Конфигуратор без пароля хранилища — предупреждение.
    with Session(engine) as db:
        db.get(Repository, repo_id).source_kind = "designer"
        db.commit()
    source = c.get(f"/repositories/{repo_id}").text.split('id="h-source"', 1)[1].split("</section>", 1)[0]
    assert "tone-warning" in source and "не задан" in source
    with Session(engine) as db:
        db.get(Repository, repo_id).source_kind = "tool1cd"
        db.commit()
    assert c.get("/repositories?status=error").text.count('/repositories/1"') == 1
    assert "Ничего не найдено" in c.get("/repositories?q=нет-такого").text
    assert c.get("/bases/999").status_code == 404


def test_base_form_validation_and_create(settings, engine):
    c = ui(settings, engine)
    conn_id, _, _ = seed(engine)
    r = post(c, "/bases/new", {"name": "", "gitlab_connection_id": str(conn_id), "group_path": "bad path!"})
    assert r.status_code == 422
    assert 'id="f-name-error">Заполните поле' in r.text
    assert 'id="f-group_path-error"' in r.text and "Исправьте ошибки" in r.text
    assert 'value="bad path!"' in r.text  # введённое не теряется
    r = post(
        c,
        "/bases/new",
        {
            "name": "ЗУП",
            "gitlab_connection_id": str(conn_id),
            "group_path": "1c/zup",
            "snapshots": "true",
            "drop_author": "Загрузка",
        },
        page="/bases/new",
    )
    assert r.status_code == 303
    with Session(engine) as db:
        base = db.scalar(select(Base1c).where(Base1c.name == "ЗУП"))
        assert base.snapshots and not base.vendor_branches and base.drop_dir is None
    assert "Проект 1С «ЗУП» создан" in c.get(r.headers["location"]).text


def test_repository_form_source_fields_and_secrets(settings, engine):
    c = ui(settings, engine)
    _, base_id, _ = seed(engine)
    data = {
        "base_id": str(base_id),
        "name": "Расширение",
        "kind": "extension",
        "source_kind": "designer",
        "project_path": "ext/print",
        "branch": "master",
        "platform_version": "8.3.27.1936",
        "timezone": "Europe/Moscow",
        "start_version": "1",
        "poll_interval_minutes": "60",
        "active": "true",
    }
    r = post(c, "/repositories/new", data, page="/repositories/new")
    assert r.status_code == 422
    for name in ("storage_id", "storage_name", "repository_user", "service_infobase_id"):
        assert f'id="f-{name}-error">Заполните поле' in r.text
    assert 'id="f-extension_name"' not in r.text  # имя расширения определяется по выгрузке
    with Session(engine) as db:
        storage_id = db.scalar(select(Storage.id))
    data |= {
        "source_kind": "tool1cd",
        "storage_id": str(storage_id),
        "storage_name": "ext",
        "repository_password": "секрет",
    }
    r = post(c, "/repositories/new", data, page="/repositories/new")
    assert r.status_code == 303
    repo_id = int(r.headers["location"].rsplit("/", 1)[1])
    edit = c.get(f"/repositories/{repo_id}/edit").text
    assert "секрет" not in edit and "задан" in edit
    with Session(engine) as db:
        created = db.get(Repository, repo_id)
        # Временное имя расширения — по имени хранилища конфигурации; каталог — /depot/ext.
        assert (created.extension_name, created.depot_path) == ("ext", "/depot/ext")
    # Пустое поле секрета не меняет его; флажок удаляет.
    r = post(c, f"/repositories/{repo_id}/edit", data | {"repository_password": ""})
    assert r.status_code == 303
    with Session(engine) as db:
        assert db.get(Repository, repo_id).repository_password_enc is not None
    r = post(c, f"/repositories/{repo_id}/edit", data | {"repository_password__clear": "1"})
    with Session(engine) as db:
        assert db.get(Repository, repo_id).repository_password_enc is None


def test_locked_fields_after_start(settings, engine):
    c = ui(settings, engine)
    _, _base_id, repo_id = seed(engine)
    with Session(engine) as db:
        db.add(
            RepositoryVersion(
                repository_id=repo_id,
                number=1,
                author_login="a",
                stored_at=dt.datetime(2026, 1, 1),
                commit_sha="b" * 40,
            )
        )
        db.commit()
    page = c.get(f"/repositories/{repo_id}/edit").text
    assert "Перенос уже начат: поле нельзя изменить" in page
    assert re.search(r'id="f-project_path"[^>]*disabled', page)
    # Заблокированные поля не отправляются формой и не меняются.
    r = post(
        c,
        f"/repositories/{repo_id}/edit",
        {
            "name": "Новое имя",
            "source_kind": "tool1cd",
            "storage_id": "1",
            "storage_name": "buh",
            "timezone": "UTC",
            "poll_interval_minutes": "30",
            "active": "true",
        },
    )
    assert r.status_code == 303
    with Session(engine) as db:
        repo = db.get(Repository, repo_id)
        assert (repo.name, repo.project_path, repo.timezone) == ("Новое имя", "config", "UTC")
    page = c.get(f"/repositories/{repo_id}").text
    assert "Перенос уже начат" not in page  # хранилище с начатым переносом можно удалить


def test_repository_actions(settings, engine):
    c = ui(settings, engine)
    _, _base_id, repo_id = seed(engine)
    r = post(c, f"/repositories/{repo_id}/sync", {}, page=f"/repositories/{repo_id}")
    assert r.status_code == 303
    assert "Перенос поставлен в очередь: задание №1" in c.get(f"/repositories/{repo_id}").text
    post(c, f"/repositories/{repo_id}/sync", {}, page=f"/repositories/{repo_id}")
    assert "Перенос уже в очереди" in c.get(f"/repositories/{repo_id}").text
    post(c, f"/repositories/{repo_id}/pause", {}, page=f"/repositories/{repo_id}")
    page = c.get(f"/repositories/{repo_id}").text
    assert "Отключено" in page and "Возобновить" in page
    post(c, f"/repositories/{repo_id}/sync", {}, page=f"/repositories/{repo_id}")
    assert "хранилище отключено" in c.get(f"/repositories/{repo_id}").text.lower()
    post(c, f"/repositories/{repo_id}/resume", {}, page=f"/repositories/{repo_id}")
    with Session(engine) as db:
        assert db.get(Repository, repo_id).active
    # Отмена задания: ожидающее снимается сразу.
    r = post(c, "/jobs/1/cancel", {}, page="/jobs/1")
    assert r.status_code == 303 and "Задание отменено" in c.get("/jobs/1").text


def test_delete_requires_name_and_confirmation(settings, engine):
    c = ui(settings, engine)
    _, base_id, repo_id = seed(engine)
    # Диалог подтверждения для htmx — без каркаса страницы.
    dialog = c.get(
        f"/repositories/{repo_id}/delete", headers={"HX-Request": "true", "HX-Target": "dialog-body"}
    )
    assert "<html" not in dialog.text and 'data-confirm-name="Основная"' in dialog.text
    assert "<html" in c.get(f"/repositories/{repo_id}/delete").text
    # Задание в очереди не мешает удалению: оно отменяется (в диалоге так и написано).
    from git1c import queue
    from git1c.db.models import Job

    job_id = queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    assert "удалите после его завершения" not in c.get(f"/repositories/{repo_id}").text
    assert "Задания в очереди отменяются" in dialog.text
    post(c, f"/repositories/{repo_id}/delete", {"confirm_name": "не то"}, page=f"/repositories/{repo_id}")
    assert "не совпало" in c.get(f"/repositories/{repo_id}").text
    r = post(
        c, f"/repositories/{repo_id}/delete", {"confirm_name": "Основная"}, page=f"/repositories/{repo_id}"
    )
    assert r.headers["location"] == f"/bases/{base_id}"
    with Session(engine) as db:
        assert db.get(Job, job_id).state == "cancelled"
    # Проект 1С удаляется вместе с хранилищами; GitLab не меняется — так и написано в диалоге.
    with Session(engine) as db:
        db.add(
            Repository(
                base_id=base_id, name="Ещё", repo_key="k2", project_path="ext/eshche",
                extension_name="Eshche",
                source_kind="tool1cd", storage_id=1, storage_name="x", timezone="UTC",
            )
        )  # fmt: skip
        db.commit()
    assert "Группа и проекты в GitLab не меняются" in c.get(f"/bases/{base_id}/delete").text
    r = post(c, f"/bases/{base_id}/delete", {"confirm_name": "Бухгалтерия"}, page=f"/bases/{base_id}")
    assert r.headers["location"] == "/bases"
    with Session(engine) as db:
        assert db.scalar(select(Repository)) is None


def test_accept_history_page(settings, engine):
    """Чужая история в GitLab: предупреждение на странице хранилища и подтверждение кодом."""
    import json

    from git1c.web.service import Service

    c = ui(settings, engine)
    _, _, repo_id = seed(engine)
    assert "Перенести поверх истории" not in c.get(f"/repositories/{repo_id}").text
    conflict = {
        "sha": "f" * 40, "subject": "Ручной коммит", "author": "x <x@example.com>",
        "date": "2026-12-04T10:00:00+03:00", "repo_id": "", "version": None, "user": "",
    }  # fmt: skip
    with Session(engine) as db:
        db.get(Repository, repo_id).history_conflict = json.dumps(conflict)
        db.commit()
        code = Service.accept_code(db.get(Repository, repo_id), "f" * 40)
    page = c.get(f"/repositories/{repo_id}").text
    assert "В проекте GitLab другая история" in page and "Ручной коммит" in page
    dialog = c.get(f"/repositories/{repo_id}/accept-history").text
    assert f'data-confirm-name="{code}"' in dialog and "Эти коммиты останутся" in dialog
    r = post(c, f"/repositories/{repo_id}/accept-history", {"head": "f" * 40, "confirm_name": "000000"})
    assert "Код не совпал" in c.get(r.headers["location"]).text
    r = post(c, f"/repositories/{repo_id}/accept-history", {"head": "f" * 40, "confirm_name": code})
    assert "подтверждён" in c.get(r.headers["location"]).text
    with Session(engine) as db:
        row = db.get(Repository, repo_id)
        assert row.accept_head == "f" * 40 and row.history_conflict is None
        assert db.scalar(select(Job.id).where(Job.repository_id == repo_id, Job.state == "queued"))


def test_csrf_required(settings, engine):
    c = ui(settings, engine)
    _, _, repo_id = seed(engine)
    assert c.post(f"/repositories/{repo_id}/sync", data={}).status_code == 403
    assert c.post(f"/repositories/{repo_id}/sync", data={"csrf": "x"}).status_code == 403
    assert c.post("/bases/new", data={"name": "x"}).status_code == 403


def test_gitlab_connection_token_write_only(settings, engine):
    c = ui(settings, engine)
    data = {
        "name": "Main",
        "url": "https://gitlab.example.com/",
        "token": "glpat-secret-value",
        "committer_name": "git1c",
        "committer_email": "g@example.com",
        "ci_template_ref": "main",
    }
    r = post(c, "/settings/gitlab/new", data, page="/settings/gitlab/new")
    assert r.status_code == 422 and 'id="f-root_group-error"' in r.text  # корневая группа обязательна
    data["root_group"] = "1c"
    r = post(c, "/settings/gitlab/new", data, page="/settings/gitlab/new")
    assert r.status_code == 303
    with Session(engine) as db:
        conn = db.scalar(select(GitlabConnection))
        assert conn.url == "https://gitlab.example.com" and conn.token_enc
    for path in ("/settings/gitlab", f"/settings/gitlab/{conn.id}"):
        assert "glpat-secret-value" not in c.get(path).text
    r = post(c, "/settings/gitlab/new", data | {"url": "не адрес", "token": "x"}, page="/settings/gitlab/new")
    assert r.status_code == 422 and "Введите адрес вида https://gitlab.example.com" in r.text
    assert 'value="x"' not in r.text  # пароли и токены при ошибке не возвращаются


def test_license_source_form(settings, engine):
    c = ui(settings, engine)
    r = post(
        c,
        "/settings/licenses/new",
        {"name": "HASP", "kind": "hasp", "max_concurrent": "0"},
        page="/settings/licenses/new",
    )
    assert r.status_code == 422 and "Введите число не меньше 1" in r.text
    r = post(
        c,
        "/settings/licenses/new",
        {"name": "HASP", "kind": "hasp", "max_concurrent": "1"},
        page="/settings/licenses/new",
    )
    assert r.status_code == 303
    assert "Ключ HASP" in c.get("/settings/licenses").text


def test_error_messages():
    assert message({"type": "missing"}) == "Заполните поле"
    assert message({"type": "string_too_long", "ctx": {"max_length": 100}}) == "Не длиннее 100 символов"
    assert message({"type": "value_error", "msg": "Value error, недопустимый путь"}) == "Недопустимый путь"


def test_project_page_main_and_extensions(settings, engine):
    """Проект 1С: основная конфигурация и расширения — отдельными блоками; «Хранилищ» нет в меню."""
    c = ui(settings, engine)
    _, base_id, repo_id = seed(engine)
    page = c.get(f"/bases/{base_id}").text
    assert "Основная конфигурация" in page and "Расширений пока нет" in page
    assert f"/repositories/new?base_id={base_id}&amp;kind=extension" in page
    assert 'href="/repositories" ' not in page.split("<main")[0]  # пункта меню нет
    assert "Проекты 1С" in page
    # Форма из кнопки «Добавить расширение»: вид «Расширение», путь не подставлен.
    form = c.get(f"/repositories/new?base_id={base_id}&kind=extension").text
    assert 'value="extension" checked' in form
    data = {
        "base_id": str(base_id),
        "name": "Печать",
        "kind": "extension",
        "source_kind": "tool1cd",
        "storage_id": "1",
        "storage_name": "buh",
        "project_path": "ext/print",
        "branch": "master",
        "platform_version": "8.3.27.1936",
        "timezone": "Europe/Moscow",
        "start_version": "1",
        "poll_interval_minutes": "60",
        "active": "true",
    }
    # Одно хранилище конфигурации переносится в одну конфигурацию сервиса.
    r = post(c, "/repositories/new", data, page="/repositories/new")
    assert r.status_code == 422 and "уже переносится" in r.text
    r = post(c, "/repositories/new", data | {"storage_name": "print"}, page="/repositories/new")
    assert r.status_code == 303
    # Вторая основная конфигурация не создаётся.
    r = post(
        c,
        "/repositories/new",
        data | {"kind": "main", "storage_name": "other", "project_path": "config2"},
        page="/repositories/new",
    )
    assert r.status_code == 422 and "уже есть основная конфигурация" in r.text
    with Session(engine) as db:
        kinds = sorted(db.scalars(select(Repository.extension_name).where(Repository.base_id == base_id)))
    assert kinds == ["", "print"]  # временное имя — по имени хранилища конфигурации
    edit = c.get(f"/repositories/{repo_id}/edit").text
    assert 'value="main" checked' in edit


def test_jobs_latest_and_history(settings, engine):
    """«Задания»: последнее задание по объекту и виду с проектом 1С; история — по клику;
    полный текст ошибки раскрывается и копируется."""
    from git1c import queue

    c = ui(settings, engine)
    _, base_id, repo_id = seed(engine)
    first = queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    error = (
        "CommandError: код 1: ibcmd config load\n[ERROR] Операция невозможна: подробности <на> второй строке"
    )
    with Session(engine) as db:
        db.get(Job, first).state, db.get(Job, first).last_error = "failed", error
        db.commit()
    second = queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    check = queue.enqueue(engine, "check", {"repository_id": repo_id}, repository_id=repo_id)
    snapshot = queue.enqueue(engine, "snapshot", {"base_id": base_id})
    page = c.get("/jobs").text
    rows = re.findall(r"<tr>.*?</tr>", page.split("<tbody>", 1)[1], re.S)
    assert len(rows) == 3  # перенос, проверка, снимок — по одной строке
    assert all("Бухгалтерия" in r for r in rows) and "№" not in page.split("<tbody>", 1)[1]
    sync_row = next(r for r in rows if "Перенос" in r)
    assert f"/jobs/history?kind=sync&amp;repository={repo_id}" in sync_row and ">2</a>" in sync_row
    snap_row = next(r for r in rows if "Снимок" in r)
    assert "весь проект" in snap_row and f"/jobs/history?kind=snapshot&amp;base={base_id}" in snap_row
    # Отбор по проекту 1С.
    assert "<tbody>" not in c.get("/jobs?base=999").text
    assert len(re.findall(r"<tr>", c.get(f"/jobs?base={base_id}&kind=sync").text.split("<tbody>", 1)[1])) == 1
    # История объекта — задания с номерами, последнее сверху.
    history = c.get(f"/jobs/history?kind=sync&repository={repo_id}").text
    assert f"№{second}" in history and f"№{first}" in history and f"№{check}" not in history
    assert history.index(f"№{second}") < history.index(f"№{first}")
    assert f"№{snapshot}" in c.get(f"/jobs/history?kind=snapshot&base={base_id}").text
    # Текст ошибки: заголовок вида, полный текст по клику и кнопка копирования.
    cell = re.search(r'<details class="error-text">.*?</details>', history, re.S).group(0)
    assert "<summary" in cell and "подробности &lt;на&gt; второй строке</pre>" in cell
    assert "<pre>CommandError: код 1: ibcmd config load\n[ERROR]" in cell
