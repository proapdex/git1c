"""REST API настроек переноса (этап 2) на SQLite и PostgreSQL."""

import datetime as dt
import json

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from git1c import catalog, queue
from git1c.db.models import GitlabConnection, Job, Repository, RepositoryVersion, ServiceInfobase, utcnow
from git1c.security import SecretBox
from git1c.web.app import create_app

LEASE = dt.timedelta(minutes=1)


@pytest.fixture
def api(settings, engine):
    app = create_app(settings.model_copy(update={"admin_password": SecretStr("password-1")}), engine)
    with TestClient(app, follow_redirects=False) as c:
        c.auth = ("admin", "password-1")
        yield c


def ok(r, code=200):
    assert r.status_code == code, r.text
    return r.json() if r.content else None


def make_gitlab(api, **kw):
    data = {
        "name": "gl",
        "url": "https://gitlab.example.com/",
        "token": "test-token-value",
        "root_group": "onec",
    } | kw
    return ok(api.post("/api/v1/gitlab-connections", json=data), 201)


def make_base(api, **kw):
    conn = kw.pop("gitlab_connection_id", None) or make_gitlab(api)["id"]
    data = {"name": "Бухгалтерия", "gitlab_connection_id": conn, "group_path": "onec/buh"} | kw
    return ok(api.post("/api/v1/bases", json=data), 201)


def repo_data(base_id, **kw):
    return {
        "base_id": base_id,
        "name": "Основная",
        "project_path": "config",
        "source_kind": "tool1cd",
        "storage_id": 1,
        "storage_name": "buh",
        "timezone": "Asia/Novosibirsk",
    } | kw


def make_storage(api, **kw):
    data = {
        "name": "Сервер хранилищ",
        "platform_version": "8.3.27.1936",
        "tcp_address": "tcp://repo.example.com",
        "file_address": "/data/depots",
    } | kw
    return ok(api.post("/api/v1/storages", json=data), 201)


def make_repo(api, base_id, **kw):
    if "storage_id" not in kw:
        existing = ok(api.get("/api/v1/storages"))
        kw["storage_id"] = existing[0]["id"] if existing else make_storage(api)["id"]
    return ok(api.post("/api/v1/repositories", json=repo_data(base_id, **kw)), 201)


def mark_committed(engine, repo_id, number=1):
    from sqlalchemy.orm import Session

    with Session(engine) as db:
        db.add(
            RepositoryVersion(
                repository_id=repo_id,
                number=number,
                author_login="dev",
                stored_at=dt.datetime(2026, 11, 1, 10, 0),
                comment="",
                commit_sha="0" * 40,
                committed_at=utcnow(),
            )
        )
        db.commit()


# --- доступ ---


def test_api_requires_auth(api):
    api.auth = None
    for path in ("/api/v1/bases", "/api/v1/repositories", "/api/v1/gitlab-connections", "/api/v1/jobs"):
        assert api.get(path).status_code == 401
    assert api.get("/api/v1/bases", auth=("admin", "password-1")).status_code == 200


# --- подключения GitLab и секреты ---


def test_gitlab_token_is_write_only_and_encrypted(api, engine, settings):
    conn = make_gitlab(api)
    assert conn["token_set"] is True and "token" not in conn
    assert (conn["ci_template_project"], conn["ci_template_ref"]) == (None, "main")
    r = ok(api.patch(f"/api/v1/gitlab-connections/{conn['id']}", json={"ci_template_project": "tools/ci"}))
    assert r["ci_template_project"] == "tools/ci"
    assert conn["url"] == "https://gitlab.example.com"
    assert "test-token-value" not in api.get(f"/api/v1/gitlab-connections/{conn['id']}").text
    with engine.connect() as c:
        stored = c.execute(select(GitlabConnection.token_enc)).scalar_one()
    assert "test-token" not in stored
    assert SecretBox(settings.encryption_key.get_secret_value()).decrypt(stored) == "test-token-value"
    # Поле токена не передано — токен не меняется; пустая строка — удаляет.
    r = ok(api.patch(f"/api/v1/gitlab-connections/{conn['id']}", json={"committer_name": "bot"}))
    assert r["token_set"] and r["committer_name"] == "bot"
    r = ok(api.patch(f"/api/v1/gitlab-connections/{conn['id']}", json={"token": ""}))
    assert r["token_set"] is False


@pytest.mark.parametrize(
    "data",
    [
        {"name": "x", "url": "ftp://host"},
        {"name": "x", "url": "https://h", "committer_email": "nope"},
        {"name": "", "url": "https://h"},
        {"name": "x", "url": "https://h", "unknown": 1},
        {"name": "x", "url": "https://h"},  # без корневой группы
    ],
)
def test_gitlab_validation(api, data):
    assert api.post("/api/v1/gitlab-connections", json=data).status_code == 422


def test_duplicate_name_is_conflict(api):
    make_gitlab(api)
    assert (
        api.post(
            "/api/v1/gitlab-connections", json={"name": "gl", "url": "https://h", "root_group": "g"}
        ).status_code
        == 409
    )


def test_secret_without_encryption_key(settings, engine):
    app = create_app(
        settings.model_copy(update={"encryption_key": None, "admin_password": SecretStr("password-1")}),
        engine,
    )
    with TestClient(app) as c:
        c.auth = ("admin", "password-1")
        r = c.post(
            "/api/v1/gitlab-connections",
            json={"name": "a", "url": "https://h", "token": "t", "root_group": "g"},
        )
        assert r.status_code == 503 and "GIT1C_ENCRYPTION_KEY" in r.text
        # Без секретов запись создаётся.
        assert (
            c.post(
                "/api/v1/gitlab-connections", json={"name": "b", "url": "https://h", "root_group": "g"}
            ).status_code
            == 201
        )


# --- источники лицензий ---


def test_license_sources(api):
    src = ok(api.post("/api/v1/license-sources", json={"name": "HASP", "kind": "hasp"}), 201)
    assert src["max_concurrent"] == 1
    assert api.post("/api/v1/license-sources", json={"name": "x", "kind": "magic"}).status_code == 422
    bad = {"name": "x", "kind": "cluster", "max_concurrent": 0}
    assert api.post("/api/v1/license-sources", json=bad).status_code == 422
    r = ok(api.patch(f"/api/v1/license-sources/{src['id']}", json={"max_concurrent": 3}))
    assert r["max_concurrent"] == 3 and r["kind"] == "hasp"


# --- базы и хранилища ---


def test_base_group_inside_root_group(api):
    conn = make_gitlab(api)["id"]
    # Пусто — группа по названию латиницей внутри корневой.
    base = make_base(api, gitlab_connection_id=conn, name="Зарплата и кадры", group_path=None)
    assert base["group_path"] == "onec/zarplata-i-kadry"
    assert make_base(api, gitlab_connection_id=conn, name="Склад", group_path="onec/wh/sklad")[
        "group_path"
    ] == ("onec/wh/sklad")
    for group in ("other/buh", "onec"):
        r = api.post("/api/v1/bases", json={"name": "x", "gitlab_connection_id": conn, "group_path": group})
        assert r.status_code == 422 and "внутри корневой группы подключения onec" in r.text
    r = api.patch(f"/api/v1/bases/{base['id']}", json={"group_path": "elsewhere/x"})
    assert r.status_code == 422
    ok(api.patch(f"/api/v1/bases/{base['id']}", json={"group_path": "onec/zup"}))


def test_base_and_repositories(api):
    base = make_base(api)
    assert (
        api.post(
            "/api/v1/bases", json={"name": "x", "gitlab_connection_id": 999, "group_path": "a"}
        ).status_code
        == 404
    )
    assert base["build_project"] is True
    cfg = make_repo(api, base["id"])
    assert cfg["kind"] == "configuration" and cfg["branch"] == "master"
    assert cfg["repo_key"]  # создан автоматически
    assert cfg["state"] == {"discovered": None, "committed": None, "pushed": None}
    assert cfg["repository_addresses"] == ["tcp://repo.example.com/buh", "/data/depots/buh"]
    assert cfg["platform_version"] == "8.3.27.1936" and cfg["extension_name"] == ""
    ext = make_repo(
        api,
        base["id"],
        name="Доработки",
        kind="extension",
        storage_name="dorabotki",
        project_path="ext-dorabotki",
    )
    # Имя расширения — временное по имени хранилища конфигурации, до первой выгрузки.
    assert ext["kind"] == "extension" and ext["extension_name"] == "dorabotki"
    # Вторая основная конфигурация и повтор хранилища конфигурации запрещены.
    r = api.post("/api/v1/repositories", json=repo_data(base["id"], storage_name="x", project_path="other"))
    assert r.status_code == 409 and "основная конфигурация" in r.text
    r = api.post(
        "/api/v1/repositories",
        json=repo_data(base["id"], kind="extension", storage_name="dorabotki", project_path="other"),
    )
    assert r.status_code == 409 and "уже переносится" in r.text
    listed = ok(api.get(f"/api/v1/repositories?base_id={base['id']}"))
    assert [x["kind"] for x in listed] == ["configuration", "extension"]
    assert ok(api.get(f"/api/v1/repositories/{cfg['id']}/versions")) == []


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"storage_name": None}, "storage_name"),
        ({"storage_name": "a/../b"}, "имя хранилища"),
        ({"source_kind": "designer"}, "repository_user"),
        ({"source_kind": "files"}, "drop_file"),
        ({"extension_name": "x"}, "extension_name"),
        ({"branch": "vendor/x"}, "зарезервированы"),
        ({"branch": "bad..name"}, "ветки"),
        ({"timezone": "Mars/Base"}, "часовой пояс"),
        ({"platform_version": "8.3"}, "8.3.27.1936"),
        ({"project_path": "-bad"}, "GitLab"),
        ({"project_path": "build"}, "зарезервирован"),
        ({"poll_interval_minutes": 0}, "poll_interval_minutes"),
    ],
)
def test_repository_validation(api, changes, message):
    base = make_base(api)
    r = api.post("/api/v1/repositories", json=repo_data(base["id"], **changes))
    assert r.status_code == 422 and message in r.text


def test_designer_repository_secrets(api, engine, settings):
    base = make_base(api)
    lic = ok(api.post("/api/v1/license-sources", json={"name": "cluster", "kind": "cluster"}), 201)
    ib = ok(
        api.post(
            "/api/v1/service-infobases",
            json={"name": "svc", "connection": "srv:srv\\svc", "license_source_id": lic["id"]},
        ),
        201,
    )
    assert not ib["password_set"] and ib["repositories"] == 0
    repo = make_repo(
        api,
        base["id"],
        source_kind="designer",
        repository_user="reader",
        repository_password="repo-pass",
        service_infobase_id=ib["id"],
    )
    assert repo["repository_password_set"] and repo["service_infobase_id"] == ib["id"]
    assert "repo-pass" not in api.get(f"/api/v1/repositories/{repo['id']}").text
    box = SecretBox(settings.encryption_key.get_secret_value())
    with engine.connect() as c:
        enc = c.execute(select(Repository.repository_password_enc)).scalar_one()
    assert box.decrypt(enc) == "repo-pass"
    # Пароль служебной базы — в справочнике, наружу не отдаётся.
    r = ok(api.patch(f"/api/v1/service-infobases/{ib['id']}", json={"password": "ib-pass", "user": "svc"}))
    assert r["password_set"] and r["user"] == "svc" and r["repositories"] == 1
    assert "ib-pass" not in api.get(f"/api/v1/service-infobases/{ib['id']}").text
    with engine.connect() as c:
        assert box.decrypt(c.execute(select(ServiceInfobase.password_enc)).scalar_one()) == "ib-pass"
    # Поле без пароля его не меняет, null удаляет.
    assert ok(api.patch(f"/api/v1/service-infobases/{ib['id']}", json={"description": "d"}))["password_set"]
    assert not ok(api.patch(f"/api/v1/service-infobases/{ib['id']}", json={"password": None}))["password_set"]
    # Используемые записи не удаляются.
    assert api.delete(f"/api/v1/license-sources/{lic['id']}").status_code == 409
    assert api.delete(f"/api/v1/service-infobases/{ib['id']}").status_code == 409


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"connection": "srv:only-server"}, "srv:<сервер>"),
        ({"connection": "  "}, "строку подключения"),
        ({"license_source_id": None}, "license_source_id"),
    ],
)
def test_service_infobase_validation(api, data, message):
    lic = ok(api.post("/api/v1/license-sources", json={"name": "l", "kind": "cluster"}), 201)
    body = {"name": "svc", "connection": "/data/ib", "license_source_id": lic["id"]} | data
    r = api.post("/api/v1/service-infobases", json=body)
    assert r.status_code == 422 and message in r.text
    body = {"name": "svc", "connection": "/data/ib", "license_source_id": 999}
    assert api.post("/api/v1/service-infobases", json=body).status_code == 404


def test_designer_requires_service_infobase(api):
    base = make_base(api)
    storage = make_storage(api)["id"]
    r = api.post(
        "/api/v1/repositories",
        json=repo_data(
            base["id"],
            source_kind="designer",
            storage_id=storage,
            repository_user="u",
        ),
    )
    assert r.status_code == 422 and "служебная база" in r.text
    r = api.post(
        "/api/v1/repositories",
        json=repo_data(
            base["id"],
            source_kind="designer",
            storage_id=storage,
            repository_user="u",
            service_infobase_id=42,
        ),
    )
    assert r.status_code == 404


def test_locked_fields_after_first_commit(api, engine):
    base = make_base(api)
    repo = make_repo(api, base["id"])
    path = f"/api/v1/repositories/{repo['id']}"
    # До начала переноса можно менять всё.
    ok(api.patch(path, json={"branch": "main"}))
    mark_committed(engine, repo["id"])
    assert ok(api.get(path))["state"]["committed"] == 1
    for changes in ({"branch": "other"}, {"start_version": 5}, {"project_path": "x"}, {"repo_key": "k"}):
        r = api.patch(path, json=changes)
        assert r.status_code == 409 and "после начала переноса" in r.text
    # Безопасные изменения и смена источника версий допустимы.
    ok(api.patch(path, json={"poll_interval_minutes": 15, "active": False}))
    r = api.patch(
        path,
        json={
            "source_kind": "designer",
            "repository_user": "u",
            "service_infobase_id": ok(
                api.post(
                    "/api/v1/service-infobases",
                    json={
                        "name": "ib",
                        "connection": "/data/ib",
                        "license_source_id": ok(
                            api.post("/api/v1/license-sources", json={"name": "l", "kind": "cluster"}), 201
                        )["id"],
                    },
                ),
                201,
            )["id"],
        },
    )
    assert r.status_code == 200, r.text
    r = api.patch(f"/api/v1/bases/{base['id']}", json={"group_path": "onec/other"})
    assert r.status_code == 409
    ok(api.patch(f"/api/v1/bases/{base['id']}", json={"snapshots": False}))


def test_delete_project_keeps_gitlab(api, engine, settings):
    """Проект 1С удаляется из сервиса вместе с хранилищами и учётом версий, в том числе после
    начала переноса; GitLab не меняется. Задания в очереди отменяются, выполняемое — конфликт."""
    base = make_base(api)
    cfg = make_repo(api, base["id"])
    ext = make_repo(api, base["id"], kind="extension", storage_name="dorabotki", project_path="ext/dorabotki")
    mark_committed(engine, cfg["id"])
    work = settings.data_dir / "repositories" / str(cfg["id"])
    work.mkdir(parents=True)
    (work / "x").write_text("x")
    running = queue.enqueue(engine, "sync", {"repository_id": ext["id"]}, repository_id=ext["id"])
    queued = queue.enqueue(engine, "sync", {"repository_id": cfg["id"]}, repository_id=cfg["id"])
    upload = queue.enqueue(engine, "drop", {"base_id": base["id"]})
    with engine.begin() as conn:
        conn.execute(update(Job).where(Job.id == running).values(state="running"))
    r = api.delete(f"/api/v1/bases/{base['id']}")
    assert r.status_code == 409 and "завершения" in r.text
    with Session(engine) as db:  # отказ ничего не меняет: задания в очереди остаются
        assert db.get(Job, queued).state == "queued" and db.get(Job, upload).state == "queued"
    with engine.begin() as conn:
        conn.execute(update(Job).where(Job.id == running).values(state="done"))
    assert api.delete(f"/api/v1/bases/{base['id']}").status_code == 204
    assert api.get(f"/api/v1/repositories/{cfg['id']}").status_code == 404
    assert not work.exists()
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(RepositoryVersion)) == 0
        assert db.get(Job, running).repository_id is None  # журнал заданий остаётся
        for job_id in (queued, upload):
            job = db.get(Job, job_id)
            assert job.state == "cancelled" and job.dedup_key is None and job.finished_at is not None


def test_delete_repository_cancels_queued(api, engine):
    base = make_base(api)
    repo = make_repo(api, base["id"])
    other = make_repo(
        api, base["id"], kind="extension", storage_name="dorabotki", project_path="ext/dorabotki"
    )
    mine = queue.enqueue(engine, "sync", {"repository_id": repo["id"]}, repository_id=repo["id"])
    keep = queue.enqueue(engine, "sync", {"repository_id": other["id"]}, repository_id=other["id"])
    assert api.delete(f"/api/v1/repositories/{repo['id']}").status_code == 204
    with Session(engine) as db:
        assert db.get(Job, mine).state == "cancelled" and db.get(Job, keep).state == "queued"


def test_delete_started_repository(api, engine):
    base = make_base(api)
    cfg = make_repo(api, base["id"])
    mark_committed(engine, cfg["id"])
    assert api.delete(f"/api/v1/repositories/{cfg['id']}").status_code == 204
    # Добавленное заново хранилище — новое: учёт версий пуст, путь проекта тот же.
    again = make_repo(api, base["id"])
    assert again["state"]["committed"] is None and again["project_path"] == cfg["project_path"]


def test_accept_history(api, engine):
    base = make_base(api)
    repo = make_repo(api, base["id"])
    r = api.post(f"/api/v1/repositories/{repo['id']}/accept-history", json={"head": "a" * 40})
    assert r.status_code == 409 and "подтверждать нечего" in r.text
    conflict = {
        "sha": "b" * 40, "subject": "manual", "author": "x <x@example.com>",
        "date": "2026-12-04T10:00:00+03:00", "repo_id": "", "version": None, "user": "",
    }  # fmt: skip
    with engine.begin() as conn:
        q = update(Repository).where(Repository.id == repo["id"])
        conn.execute(q.values(history_conflict=json.dumps(conflict)))
    assert ok(api.get(f"/api/v1/repositories/{repo['id']}"))["history_conflict"] == conflict
    r = api.post(f"/api/v1/repositories/{repo['id']}/accept-history", json={"head": "c" * 40})
    assert r.status_code == 409 and "изменилась" in r.text
    r = ok(api.post(f"/api/v1/repositories/{repo['id']}/accept-history", json={"head": "b" * 12}), 202)
    assert r["created"]
    with Session(engine) as db:
        row = db.get(Repository, repo["id"])
        assert row.accept_head == "b" * 40 and row.history_conflict is None


def test_delete_unused(api):
    base = make_base(api)
    repo = make_repo(api, base["id"])
    assert api.delete(f"/api/v1/gitlab-connections/{base['gitlab_connection_id']}").status_code == 409
    assert api.delete(f"/api/v1/repositories/{repo['id']}").status_code == 204
    assert api.delete(f"/api/v1/bases/{base['id']}").status_code == 204
    assert api.delete(f"/api/v1/gitlab-connections/{base['gitlab_connection_id']}").status_code == 204
    assert api.get(f"/api/v1/bases/{base['id']}").status_code == 404


# --- авторы, поставщики, настройки ---


def test_authors(api):
    a = ok(
        api.post(
            "/api/v1/authors", json={"login": "Иванов", "name": "Иван Иванов", "email": "i@example.com"}
        ),
        201,
    )
    assert api.post("/api/v1/authors", json={"login": "x", "name": "x", "email": "bad"}).status_code == 422
    assert (
        api.post("/api/v1/authors", json={"login": "Иванов", "name": "x", "email": "x@e.com"}).status_code
        == 409
    )
    ok(api.patch(f"/api/v1/authors/{a['id']}", json={"email": "ivan@example.com"}))
    assert ok(api.get("/api/v1/authors"))[0]["email"] == "ivan@example.com"
    assert api.delete(f"/api/v1/authors/{a['id']}").status_code == 204


def test_vendors_default_kind_and_branch(api):
    ok(api.put("/api/v1/settings", json={"own_vendor_name": 'ООО "Проапдекс"'}))
    assert ok(api.get("/api/v1/settings"))["own_vendor_name"] == 'ООО "Проапдекс"'
    typical = ok(
        api.post(
            "/api/v1/vendors", json={"vendor_name": "Фирма «1C»", "config_name": "Бухгалтерия предприятия"}
        ),
        201,
    )
    assert typical["kind"] == "typical"
    assert typical["branch"] == "vendor/firma-1c/buhgalteriya-predpriyatiya"
    own = ok(api.post("/api/v1/vendors", json={"vendor_name": "ООО Проапдекс", "config_name": "Модуль"}), 201)
    assert own["kind"] == "own"
    other = ok(
        api.post(
            "/api/v1/vendors",
            json={"vendor_name": "Партнёр", "config_name": "Отрасль", "slug": "partner/industry"},
        ),
        201,
    )
    assert other["kind"] == "industry" and other["branch"] == "vendor/partner/industry"
    r = ok(api.patch(f"/api/v1/vendors/{other['id']}", json={"kind": "other"}))
    assert r["kind"] == "other" and r["slug"] == "partner/industry"
    bad = {"vendor_name": "a", "config_name": "b", "slug": "Bad Slug"}
    assert api.post("/api/v1/vendors", json=bad).status_code == 422


# --- задания ---


def test_jobs_and_attempts(api, engine):
    base = make_base(api)
    repo = make_repo(api, base["id"])
    job_id = queue.enqueue(engine, "sync", {"x": 1}, repository_id=repo["id"])
    c = queue.claim(engine, "w1", LEASE)
    queue.finish(engine, c.id, "w1", error="сбой", retry_after=dt.timedelta(seconds=-1))
    c = queue.claim(engine, "w2", LEASE)
    queue.finish(engine, c.id, "w2")
    jobs = ok(api.get(f"/api/v1/jobs?repository_id={repo['id']}"))
    assert [j["id"] for j in jobs] == [job_id] and jobs[0]["state"] == "done"
    detail = ok(api.get(f"/api/v1/jobs/{job_id}"))
    assert [(a["attempt"], a["worker_id"], a["outcome"]) for a in detail["attempt_log"]] == [
        (1, "w1", "error"),
        (2, "w2", "done"),
    ]
    assert detail["attempt_log"][0]["error"] == "сбой"
    assert ok(api.get("/api/v1/jobs?state=queued")) == []

    # Вид ошибки — в списке и в подробностях задания.
    job_id = queue.enqueue(engine, "sync", {"x": 2}, repository_id=repo["id"])
    c = queue.claim(engine, "w1", LEASE)
    queue.finish(engine, c.id, "w1", error="отказ", error_kind="gitlab_access")
    assert ok(api.get(f"/api/v1/jobs/{job_id}"))["error_kind"] == "gitlab_access"
    assert ok(api.get("/api/v1/jobs?state=failed"))[0]["error_kind"] == "gitlab_access"


def test_openapi_lists_catalog(api):
    paths = ok(api.get("/api/openapi.json"))["paths"]
    for p in (
        "/api/v1/bases",
        "/api/v1/repositories/{repo_id}",
        "/api/v1/vendors",
        "/api/v1/authors/{obj_id}",
    ):
        assert p in paths


# --- правила без базы данных ---


@pytest.mark.parametrize("name", ["master", "main", "release/1.0", "feature_x"])
def test_ref_name_ok(name):
    assert catalog.check_ref_name(name) == name


@pytest.mark.parametrize(
    "name",
    ["", "a..b", "a b", "-x", "x/", "x.lock", "a//b", "a@{1}", ".hidden", "snapshot/x", "vendor/a", "a:b"],
)
def test_ref_name_bad(name):
    with pytest.raises(ValueError):
        catalog.check_ref_name(name)


@pytest.mark.parametrize(
    ("vendor", "own", "kind"),
    [
        ('Фирма "1С"', "", "typical"),
        ("фирма 1C", "", "typical"),
        ("Фирма «1С»", "Фирма 1С", "own"),
        ("ООО Партнёр", "", "industry"),
        ('ООО "Проапдекс"', "ООО Проапдекс", "own"),
    ],
)
def test_default_vendor_kind(vendor, own, kind):
    assert catalog.default_vendor_kind(vendor, own) == kind


def test_slugify():
    assert catalog.slugify("Управление торговлей, ред. 11") == "upravlenie-torgovley-red-11"
    assert catalog.slugify("???") == "x"


def test_rotate_key(api, engine, settings):
    from cryptography.fernet import Fernet

    from git1c.db.rotate import rotate_secrets

    make_gitlab(api)
    old = settings.encryption_key.get_secret_value()
    new = Fernet.generate_key().decode()
    assert rotate_secrets(engine, SecretBox(f"{new},{old}")) == 1
    with engine.connect() as c:
        stored = c.execute(select(GitlabConnection.token_enc)).scalar_one()
    assert SecretBox(new).decrypt(stored) == "test-token-value"
