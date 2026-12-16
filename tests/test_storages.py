"""Справочники «Хранилища» и «Платформы», хранилище конфигурации — имя в хранилище (ADR 0011)."""

import datetime as dt
import re

import pytest
from sqlalchemy import MetaData, Table, insert, select
from test_service_api import api, make_base, make_repo, make_storage, ok  # noqa: F401 — фикстура api
from test_service_ui import post, seed, ui

from git1c import catalog
from git1c.db.migrate import downgrade, upgrade
from git1c.model import Git1cError
from git1c.sources import designer

# --- адреса ---


@pytest.mark.parametrize(
    ("kind", "base", "name", "address"),
    [
        ("tcp", "tcp://1c", "cicd", "tcp://1c/cicd"),
        ("tcp", "tcp://1c:1742/", "buh", "tcp://1c:1742/buh"),
        ("http", "https://h/repo/repository.1ccr", "buh", "https://h/repo/repository.1ccr/buh"),
        ("file", "/depots", "buh", "/depots/buh"),
        ("file", "/depots/", "buh", "/depots/buh"),
        ("file", "/", "buh", "/buh"),
        ("file", "D:\\1C\\Хранилища\\", "buh", "D:\\1C\\Хранилища\\buh"),
        ("file", "\\\\srv\\share", "a/b", "\\\\srv\\share\\a\\b"),
        ("file", "C:\\", "x", "C:\\x"),
    ],
)
def test_storage_address(kind, base, name, address):
    """Разделитель файлового адреса — как у пути хранилища (Windows или Linux), без удвоения."""
    assert catalog.storage_address(kind, base, name) == address
    split_kind, _, split_name = catalog.split_storage_address(address)
    assert split_kind == kind and split_name == name.replace("/", "\\").rsplit("\\", 1)[-1]


@pytest.mark.parametrize(
    ("kind", "value", "ok_"),
    [
        ("tcp", "tcp://1c", True),
        ("tcp", "TCP://1c:1742", True),
        ("tcp", "1c", False),
        ("tcp", "http://1c", False),
        ("http", "http://srv/repo/repository.1ccr", True),
        ("http", "https://srv", True),
        ("http", "ftp://srv", False),
        ("file", "/depots", True),
        ("file", "D:\\1C", True),
        ("file", "\\\\srv\\share", True),
        ("file", "depots", False),
    ],
)
def test_check_storage_address(kind, value, ok_):
    if ok_:
        assert catalog.check_storage_address(kind, value) == value
    else:
        with pytest.raises(ValueError):
            catalog.check_storage_address(kind, value)


# --- переход на следующий адрес ---


def _source(monkeypatch, answers):
    """Конфигуратор с тремя адресами; ``answers`` — что «отвечает» каждый адрес."""
    calls = []

    def run_once(self, command, *, repository=True, watch=()):
        calls.append(self.repository)
        answer = answers[self.repository]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(designer.DesignerSource, "_run_once", run_once)
    src = designer.DesignerSource(
        "1cv8",
        "/ib",
        ["tcp://h/r", "http://h/repo/repository.1ccr/r", "/depots/r"],
        "u",
        "p",
        display_wrapper=[],
    )
    return src, calls


def test_next_address_when_unavailable(monkeypatch):
    src, calls = _source(
        monkeypatch,
        {
            "tcp://h/r": Git1cError(
                "конфигуратор завершился с кодом 1: Unknown error working with the configuration repository."
            ),
            "http://h/repo/repository.1ccr/r": Git1cError(
                "конфигуратор завершился с кодом 1: Хранилище конфигурации по адресу http://h не обнаружено."
            ),
            "/depots/r": "ok",
        },
    )
    assert src._run(["/X"]) == "ok"
    assert calls == ["tcp://h/r", "http://h/repo/repository.1ccr/r", "/depots/r"]
    # Следующие запуски — сразу по адресу, который ответил.
    calls.clear()
    src._run(["/X"])
    assert calls == ["/depots/r"]


def test_no_next_address_on_auth_error(monkeypatch):
    """Пароль один для всех адресов: ошибка аутентификации остальные адреса не пробует."""
    src, calls = _source(
        monkeypatch,
        {
            "tcp://h/r": Git1cError("конфигуратор завершился с кодом 1: Ошибка аутентификации в хранилище"),
            "http://h/repo/repository.1ccr/r": "ok",
            "/depots/r": "ok",
        },
    )
    with pytest.raises(Git1cError, match="аутентификации"):
        src._run(["/X"])
    assert calls == ["tcp://h/r"]


def test_last_address_error_is_raised(monkeypatch):
    unavailable = Git1cError(
        "конфигуратор завершился с кодом 1: Unknown error working with the configuration repository."
    )
    src, calls = _source(
        monkeypatch, dict.fromkeys(["tcp://h/r", "http://h/repo/repository.1ccr/r", "/depots/r"], unavailable)
    )
    with pytest.raises(Git1cError, match="Unknown error"):
        src._run(["/X"])
    assert len(calls) == 3


# --- REST API ---


def test_storages_and_platforms_api(api, engine):  # noqa: F811
    storage = make_storage(api, http_address="http://h/repo/repository.1ccr")
    assert storage["platform_version"] == "8.3.27.1936" and storage["repositories"] == 0
    platforms = ok(api.get("/api/v1/platforms"))
    assert [p["version"] for p in platforms] == ["8.3.27.1936"] and platforms[0]["storages"] == 1
    # Хотя бы один адрес; адреса проверяются по виду.
    r = api.post("/api/v1/storages", json={"name": "x", "platform_version": "8.3.27.1936"})
    assert r.status_code == 422 and "хотя бы один адрес" in r.text
    r = api.post(
        "/api/v1/storages", json={"name": "x", "platform_version": "8.3.27.1936", "tcp_address": "1c"}
    )
    assert r.status_code == 422 and "tcp://" in r.text
    r = api.post("/api/v1/storages", json={"name": "x", "platform_version": "8.3", "tcp_address": "tcp://1c"})
    assert r.status_code == 422 and "8.3.27.1936" in r.text
    # Версия платформы — запись справочника, новая добавляется сама.
    ok(api.patch(f"/api/v1/storages/{storage['id']}", json={"platform_version": "8.3.24.1000"}))
    assert {p["version"] for p in ok(api.get("/api/v1/platforms"))} == {"8.3.27.1936", "8.3.24.1000"}
    base = make_base(api)
    repo = make_repo(api, base["id"], storage_id=storage["id"])
    assert repo["platform_version"] == "8.3.24.1000"
    assert repo["repository_addresses"] == [
        "tcp://repo.example.com/buh",
        "http://h/repo/repository.1ccr/buh",
        "/data/depots/buh",
    ]
    # tool1cd читает каталог: без файлового адреса хранилище ему не подходит.
    r = api.patch(f"/api/v1/storages/{storage['id']}", json={"file_address": None})
    assert r.status_code == 409 and "tool1cd" in r.text
    no_files = make_storage(api, name="Только TCP", file_address=None)
    r = api.post(
        "/api/v1/repositories",
        json={
            "base_id": base["id"],
            "name": "Расширение",
            "kind": "extension",
            "project_path": "ext/a",
            "source_kind": "tool1cd",
            "storage_id": no_files["id"],
            "storage_name": "a",
            "timezone": "UTC",
        },
    )
    assert r.status_code == 422 and "нет файлового адреса" in r.text
    # Используемые записи не удаляются.
    assert api.delete(f"/api/v1/storages/{storage['id']}").status_code == 409
    used = next(p for p in ok(api.get("/api/v1/platforms")) if p["version"] == "8.3.24.1000")
    assert api.delete(f"/api/v1/platforms/{used['id']}").status_code == 409
    unused = next(p for p in ok(api.get("/api/v1/platforms")) if p["version"] == "8.3.27.1936")
    assert api.delete(f"/api/v1/platforms/{unused['id']}").status_code == 409  # у «Только TCP»
    assert api.delete(f"/api/v1/storages/{no_files['id']}").status_code == 204
    assert api.delete(f"/api/v1/platforms/{unused['id']}").status_code == 204


def test_files_source_needs_platform(api):  # noqa: F811
    base = make_base(api)
    data = {
        "base_id": base["id"],
        "name": "Из файлов",
        "project_path": "config",
        "source_kind": "files",
        "drop_file": "buh.cf",
        "timezone": "UTC",
    }
    r = api.post("/api/v1/repositories", json=data)
    assert r.status_code == 422 and "platform_version" in r.text
    repo = ok(api.post("/api/v1/repositories", json=data | {"platform_version": "8.3.25.1000"}), 201)
    assert repo["platform_version"] == "8.3.25.1000" and repo["storage_id"] is None


def test_platforms_from_platforms_dir(settings, engine, tmp_path):
    """Версии из каталога платформ попадают в справочник сами; видно, какие установлены."""
    from fastapi.testclient import TestClient
    from pydantic import SecretStr

    from git1c.web.app import create_app

    root = tmp_path / "platforms"
    (root / "x86_64" / "8.3.27.1936").mkdir(parents=True)
    (root / "8.5.1.1000").mkdir(parents=True)
    (root / "readme").mkdir()
    cfg = settings.model_copy(update={"admin_password": SecretStr("password-1"), "platforms_dir": root})
    with TestClient(create_app(cfg, engine)) as c:
        c.auth = ("admin", "password-1")
        ok(c.post("/api/v1/platforms", json={"version": "8.3.24.1000"}), 201)
        rows = {p["version"]: p["installed"] for p in ok(c.get("/api/v1/platforms"))}
    assert rows == {"8.3.27.1936": True, "8.5.1.1000": True, "8.3.24.1000": False}


# --- веб-интерфейс ---


def test_settings_pages(settings, engine):
    c = ui(settings, engine)
    page = c.get("/settings/storages").text
    assert "Хранилищ пока нет" in page and 'href="/settings/platforms"' in page
    # Без версий платформы хранилище не добавить: сначала справочник «Платформы».
    assert "Сначала добавьте версию платформы" in c.get("/settings/storages/new").text
    form = c.get("/settings/platforms/new").text
    assert re.search(r'id="f-version"[^>]*data-mask="version"', form)
    r = post(c, "/settings/platforms/new", {"version": "8.3"}, page="/settings/platforms/new")
    assert r.status_code == 422 and "8.3.27.1936" in r.text
    assert (
        post(
            c, "/settings/platforms/new", {"version": "8.3.27.1936"}, page="/settings/platforms/new"
        ).status_code
        == 303
    )
    data = {
        "name": "Сервер 1c",
        "platform_version": "8.3.27.1936",
        "tcp_address": "",
        "http_address": "",
        "file_address": "",
    }
    r = post(c, "/settings/storages/new", data, page="/settings/storages/new")
    assert r.status_code == 422 and "хотя бы один адрес" in r.text
    r = post(c, "/settings/storages/new", data | {"tcp_address": "tcp://1c"}, page="/settings/storages/new")
    assert r.status_code == 303
    page = c.get("/settings/storages").text
    assert "Сервер 1c" in page and "tcp://1c" in page
    # Форма хранилища конфигурации: хранилище из справочника и имя, без адреса и имени расширения.
    seed(engine)
    form = c.get("/repositories/new").text
    assert 'id="f-storage_id"' in form and "Сервер 1c (TCP; 8.3.27.1936)" in form
    assert 'id="f-repository_address"' not in form and 'id="f-extension_name"' not in form
    assert "<h1>Новое хранилище конфигурации</h1>" in form
    # Поля, обязательные для выбранного источника, не подписаны «необязательно».
    for name in ("storage_id", "storage_name", "repository_user", "service_infobase_id", "drop_file"):
        label = re.search(rf'<label for="f-{name}">(.*?)</label>', form).group(1)
        assert "необязательно" not in label, name
    # Используемая версия не удаляется: сообщение на странице.
    r = post(c, "/settings/platforms/1/delete", {}, page="/settings/platforms/1")
    assert r.headers["location"] == "/settings/platforms/1"
    assert "используется" in c.get("/settings/platforms/1").text


# --- миграция 0011 ---


def _seed_0010(engine):
    meta = MetaData()
    t = {n: Table(n, meta, autoload_with=engine) for n in ("gitlab_connections", "bases", "repositories")}
    now = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
    stamps = {"created_at": now, "updated_at": now}
    with engine.begin() as c:
        conn = c.execute(
            insert(t["gitlab_connections"]).values(
                name="gl",
                url="https://gl",
                committer_name="g",
                committer_email="g@x",
                ci_template_ref="main",
                **stamps,
            )
        ).inserted_primary_key[0]
        base = c.execute(
            insert(t["bases"]).values(
                name="b",
                gitlab_connection_id=conn,
                group_path="g",
                vendor_branches=True,
                snapshots=True,
                **stamps,
            )
        ).inserted_primary_key[0]

        def repo(key, kind, *, address=None, depot=None, version="8.3.27.1936", drop=None):
            return c.execute(
                insert(t["repositories"]).values(
                    base_id=base, name=key, repo_key=key, extension_name="" if key == "main" else key,
                    project_path=key, branch="master", source_kind=kind, repository_address=address,
                    depot_path=depot, drop_file=drop, platform_version=version, timezone="UTC",
                    start_version=1, poll_interval_minutes=60, active=True, **stamps,
                )
            ).inserted_primary_key[0]  # fmt: skip

        return {
            "main": repo("main", "designer", address="tcp://1c/cicd"),
            "e1": repo("e1", "designer", address="TCP://1c/test_ext"),
            # Тот же адрес, другая версия — отдельное хранилище с версией в названии.
            "e2": repo("e2", "designer", address="tcp://1c/old", version="8.3.24.1000"),
            "e3": repo("e3", "designer", address="http://web/repo/repository.1ccr/buh"),
            "e4": repo("e4", "tool1cd", depot="/depots/buh/1cv8ddb.1CD"),
            "e5": repo("e5", "tool1cd", depot="D:\\Хранилища\\zup"),
            "e6": repo("e6", "files", drop="e6.cfe", version="8.3.25.1000"),
        }


def test_migration_0011(raw_engine):
    upgrade(raw_engine, "0010")
    ids = _seed_0010(raw_engine)
    upgrade(raw_engine, "0011")
    meta = MetaData()
    repos, storages, platforms = (
        Table(n, meta, autoload_with=raw_engine) for n in ("repositories", "storages", "platforms")
    )
    assert not {"repository_address", "depot_path", "platform_version"} & set(repos.c.keys())
    with raw_engine.connect() as c:
        versions = dict(c.execute(select(platforms.c.id, platforms.c.version)).all())
        st = {r.id: r for r in c.execute(select(storages))}
        rows = {r.repo_key: r for r in c.execute(select(repos))}
    assert set(versions.values()) == {"8.3.27.1936", "8.3.24.1000", "8.3.25.1000"}

    def storage(key):
        r = rows[key]
        return st[r.storage_id], r.storage_name

    main, name = storage("main")
    assert (main.tcp_address, name, versions[main.platform_id]) == ("tcp://1c", "cicd", "8.3.27.1936")
    assert storage("e1")[0].id == main.id and storage("e1")[1] == "test_ext"  # регистр схемы не важен
    old, _ = storage("e2")
    assert old.id != main.id and old.name == "1c (8.3.24.1000)" and main.name == "1c (8.3.27.1936)"
    web, name = storage("e3")
    assert (web.http_address, name) == ("http://web/repo/repository.1ccr", "buh")
    depot, name = storage("e4")
    assert (depot.file_address, name) == ("/depots", "buh")
    win, name = storage("e5")
    assert (win.file_address, name) == ("D:\\Хранилища", "zup")
    assert rows["e6"].storage_id is None and versions[rows["e6"].platform_id] == "8.3.25.1000"

    downgrade(raw_engine, "0010")
    meta = MetaData()
    repos = Table("repositories", meta, autoload_with=raw_engine)
    with raw_engine.connect() as c:
        rows = {r.repo_key: r for r in c.execute(select(repos))}
    assert rows["main"].repository_address == "tcp://1c/cicd" and rows["e2"].platform_version == "8.3.24.1000"
    assert rows["e3"].repository_address == "http://web/repo/repository.1ccr/buh"
    assert rows["e4"].depot_path == "/depots/buh/1cv8ddb.1CD"
    assert rows["e5"].depot_path == "D:\\Хранилища\\zup\\1cv8ddb.1CD"
    assert rows["e6"].platform_version == "8.3.25.1000"
    upgrade(raw_engine)  # и снова вперёд
    assert ids
