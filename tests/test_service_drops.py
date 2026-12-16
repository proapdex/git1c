"""Источник «каталог файлов cf и cfe» (ADR 0006)."""

import datetime as dt
import json
import os
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from test_service_runner import VERSION, cfg, storage_row, tools  # noqa: F401 — фикстуры
from test_sync import FakeExporter, git, remote_log

from git1c import drops, queue
from git1c.db.models import Base1c, DropItem, GitlabConnection, Job, Repository, utcnow
from git1c.model import Git1cError
from git1c.runner import SyncHandler, build_plan
from git1c.sources.files import FilesSource, UploadInfo
from git1c.web.app import create_app
from git1c.worker import WorkerService

LATER = dt.timedelta(minutes=5)


def tree(name="Бухгалтерия", **files):
    data = {
        "Configuration.xml": f"<Configuration><Properties><Name>{name}</Name></Properties></Configuration>"
    }
    return json.dumps(data | files)


@pytest.fixture
def drop(cfg, tmp_path):  # noqa: F811
    root = tmp_path / "drop"
    root.mkdir()
    return root, cfg.model_copy(update={"drop_dir": root, "drop_stable_seconds": 60})


def put(root, base, name, content):
    d = root / base
    d.mkdir(exist_ok=True)
    (d / name).write_text(content, encoding="utf-8")


def set_project(engine, tmp_path, *, drop_dir: str | None = "b"):
    """Подключение GitLab и проект 1С с каталогом на томе файлов."""
    remote_root = tmp_path / "gitlab"
    with Session(engine) as db:
        conn = GitlabConnection(
            name="gl",
            url=remote_root.as_uri(),
            committer_name="git1c",
            committer_email="g@x",
            root_group="onec",
        )
        db.add(conn)
        db.flush()
        base = Base1c(
            name="b", gitlab_connection_id=conn.id, group_path=f"onec/{drop_dir or 'b'}", drop_dir=drop_dir
        )
        db.add(base)
        db.commit()
        return remote_root, base.id


def items(engine):
    with engine.connect() as conn:
        return {(r.dir, r.file): r for r in conn.execute(select(DropItem.__table__)).all()}


# --- источник ---


def test_files_source(tmp_path):
    f = tmp_path / "buh.cf"
    f.write_text("v1")
    # Дата версии — время появления файла (mtime), в поясе хранилища.
    os.utime(f, (0, dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.UTC).timestamp()))
    last = {"hash": ""}
    src = FilesSource(
        f,
        timezone=ZoneInfo("Europe/Moscow"),
        default_author="Загрузка файлов",
        last_hash=lambda: last["hash"],
    )
    [v] = src.history(begin=3)
    assert (v.number, v.user, v.date) == (3, "Загрузка файлов", dt.datetime(2026, 12, 1, 12, 0))
    assert v.comment.startswith("Обновление из файла buh.cf (sha256 ") and len(v.source_hash) == 64
    last["hash"] = v.source_hash
    assert src.history(begin=4) == []
    f.write_text("v2")
    src.upload_info = {drops.file_sha256(f): UploadInfo("ivanov", "Новый релиз")}.get
    [v2] = src.history(begin=4)
    assert (v2.user, v2.comment) == ("ivanov", "Новый релиз")
    f.write_text("v3 изменился во время переноса")
    with pytest.raises(Git1cError, match="изменился"):
        src.dump(4, tmp_path / "copy.cf")


# --- сканирование и подтверждение ---


def test_scan_project_dir_and_missing(engine, drop, cfg, tmp_path):  # noqa: F811
    root, _ = drop
    set_project(engine, tmp_path, drop_dir="Бухгалтерия")
    put(root, "Бухгалтерия", "buh.cf", tree())
    put(root, "Бухгалтерия", ".upload-123", "незавершённая загрузка")
    put(root, ".hidden", "x.cf", tree())
    t0 = utcnow()
    assert drops.scan(engine, root, 60, now=t0, platforms_dir=cfg.platforms_dir) == []
    [item] = items(engine).values()
    assert (item.dir, item.file, item.kind, item.state, item.sha256) == (
        "Бухгалтерия",
        "buh.cf",
        "cf",
        "discovered",
        None,
    )
    # Окно стабильности прошло: хранилище создано без подтверждения, перенос поставлен.
    [job_id] = drops.scan(engine, root, 60, now=t0 + LATER, platforms_dir=cfg.platforms_dir)
    item = items(engine)[("Бухгалтерия", "buh.cf")]
    assert item.state == "confirmed" and item.sha256
    with Session(engine) as db:
        repo = db.get(Repository, item.repository_id)
        assert (repo.name, repo.project_path, repo.extension_name, repo.source_kind) == (
            "Основная конфигурация", "config", "", "files"
        )  # fmt: skip
        assert repo.platform_version == VERSION and repo.timezone == "Europe/Moscow"
        repo_id = repo.id
    assert drops.scan(engine, root, 60, now=t0 + LATER) == []  # тот же хеш — повторно не ставится
    with engine.connect() as conn:
        assert conn.scalar(select(Job.repository_id).where(Job.id == job_id)) == repo_id
    # Файл пропал — хранилище отключено; вернулся — включено.
    (root / "Бухгалтерия" / "buh.cf").unlink()
    drops.scan(engine, root, 60, now=t0 + 2 * LATER)
    with Session(engine) as db:
        assert db.get(DropItem, item.id).state == "missing" and not db.get(Repository, repo_id).active
    put(root, "Бухгалтерия", "buh.cf", tree())
    drops.scan(engine, root, 60, now=t0 + 3 * LATER)
    with Session(engine) as db:
        assert db.get(DropItem, item.id).state == "confirmed" and db.get(Repository, repo_id).active


def test_file_outside_project_waits(engine, drop, cfg, tmp_path):  # noqa: F811
    """Файл в каталоге без проекта 1С не переносится: в записи — что сделать."""
    root, _ = drop
    put(root, "Склад", "sklad.cf", tree())
    assert drops.scan(engine, root, 0, platforms_dir=cfg.platforms_dir) == []
    item = items(engine)[("Склад", "sklad.cf")]
    assert item.state == "discovered" and "не привязан к проекту 1С" in item.error
    with engine.connect() as conn:
        assert conn.scalar(select(Repository.id)) is None
    # Каталог привязали к проекту — файл переносится при следующем просмотре.
    set_project(engine, tmp_path, drop_dir="Склад")
    assert len(drops.scan(engine, root, 0, platforms_dir=cfg.platforms_dir)) == 1
    assert items(engine)[("Склад", "sklad.cf")].error is None


def test_changed_file_is_queued_after_running_job(engine, drop, cfg, tmp_path):  # noqa: F811
    root, _ = drop
    set_project(engine, tmp_path)
    put(root, "b", "c.cf", tree())
    t0 = utcnow()
    [job_id] = drops.scan(engine, root, 0, now=t0, platforms_dir=cfg.platforms_dir)
    queue.claim(engine, "w", dt.timedelta(minutes=1))  # перенос выполняется
    put(root, "b", "c.cf", tree(extra="2"))
    os.utime(root / "b" / "c.cf", (1, 1))
    assert drops.scan(engine, root, 0, now=t0 + LATER) == []  # ждём окончания
    queue.finish(engine, job_id, "w")
    assert len(drops.scan(engine, root, 0, now=t0 + LATER)) == 1


def test_extensions_and_second_configuration(engine, drop, cfg, tmp_path):  # noqa: F811
    root, _ = drop
    set_project(engine, tmp_path)
    put(root, "b", "c.cf", tree())
    put(root, "b", "1-доработки.cfe", tree("Доработки"))
    put(root, "b", "второй.cf", tree())
    drops.scan(engine, root, 0, platforms_dir=cfg.platforms_dir)
    found = items(engine)
    ext = found[("b", "1-доработки.cfe")]
    assert ext.state == "confirmed", (ext.error, ext.sha256)
    with Session(engine) as db:
        repo = db.get(Repository, ext.repository_id)
        assert repo.extension_name == "_1_доработки" and repo.project_path == "ext/1-dorabotki"
    second = found[("b", "второй.cf")]
    assert second.state == "discovered" and "уже есть основная конфигурация" in second.error


def test_platform_version_required(engine, drop, tmp_path):
    root, _ = drop
    set_project(engine, tmp_path)
    put(root, "b", "c.cf", tree())
    drops.scan(engine, root, 0)  # платформ нет и в проекте нет хранилищ
    assert "версия платформы" in items(engine)[("b", "c.cf")].error


# --- перенос через worker ---


def fake_files_plan(db, repo, settings):
    plan = build_plan(db, repo, settings)
    plan.exporter = FakeExporter()
    return plan


def worker(engine, settings):
    w = WorkerService(engine, worker_id="w", schedule=None, periodic=[])
    w.handlers["sync"] = SyncHandler(engine, settings, plan_factory=fake_files_plan)
    return w


def test_worker_transfers_files(engine, drop, cfg, tmp_path):  # noqa: F811
    root, settings = drop
    remote_root, _ = set_project(engine, tmp_path)
    with Session(engine) as db:
        db.execute(update(Base1c).values(drop_author="Робот выгрузки"))
        db.commit()
    put(root, "b", "c.cf", tree(**{"Catalogs/A.xml": "a1"}))
    put(root, "b", "Доработки.cfe", tree("ДоработкиВнутр", **{"Catalogs/X.xml": "x"}))
    os.utime(root / "b" / "c.cf", (0, dt.datetime(2026, 11, 30, 7, 0, tzinfo=dt.UTC).timestamp()))
    for path in ("onec/b/config.git", "onec/b/ext/dorabotkivnutr.git"):
        (remote_root / path).parent.mkdir(parents=True, exist_ok=True)
        git("init", "-q", "--bare", "-b", "master", str(remote_root / path))
    w = worker(engine, settings)
    drops.scan(engine, root, 0, platforms_dir=cfg.platforms_dir)
    with Session(engine) as db:
        repos = {r.drop_file: r.id for r in db.scalars(select(Repository))}
    while w.run_one():
        pass
    cf_remote = remote_root / "onec/b/config.git"
    assert remote_log(cf_remote) == ["1"]
    msg = git("--git-dir", str(cf_remote), "log", "-1", "--format=%an|%ad|%B", "--date=iso-strict", "master")
    assert msg.startswith("Робот выгрузки|2026-11-30T10:00:00+03:00|Обновление из файла c.cf")  # дата — файла
    assert "Repo-Source-Hash: " in msg
    # Расширение: имя и проект — по внутреннему имени из выгрузки.
    with Session(engine) as db:
        ext = db.get(Repository, repos["Доработки.cfe"])
        assert (ext.extension_name, ext.project_path) == ("ДоработкиВнутр", "ext/dorabotkivnutr")
    assert remote_log(remote_root / "onec/b/ext/dorabotkivnutr.git") == ["1"]
    # Тот же файл — новых версий нет; изменённый — версия 2.
    drops.scan(engine, root, 0)
    assert not w.run_one()
    put(root, "b", "c.cf", tree(**{"Catalogs/A.xml": "a2"}))
    os.utime(root / "b" / "c.cf", (2, 2))
    drops.scan(engine, root, 0)
    while w.run_one():
        pass
    assert remote_log(cf_remote) == ["1", "2"]


# --- API ---


@pytest.fixture
def api(drop, engine):
    root, settings = drop
    app = create_app(
        settings.model_copy(update={"admin_password": SecretStr("password-1"), "upload_max_mb": 1}), engine
    )
    with TestClient(app) as c:
        c.auth = ("admin", "password-1")
        yield c, root


def upload(c, base_id, name, body, **data):
    return c.post(f"/api/v1/bases/{base_id}/files", data=data, files={"file": (name, body)})


def test_api_project_upload(api, engine, cfg, tmp_path):  # noqa: F811
    c, root = api
    _, base_id = set_project(engine, tmp_path, drop_dir=None)
    r = upload(
        c, base_id, "sklad.cf", tree().encode(), kind="main", comment="Релиз 2.0", platform_version=VERSION
    )
    assert r.status_code == 201, r.text
    repo = r.json()
    assert (repo["source_kind"], repo["drop_file"], repo["project_path"], repo["kind"]) == (
        "files",
        "sklad.cf",
        "config",
        "configuration",
    )
    # Каталог проекта на томе задан при первой загрузке; файл на месте, временных нет.
    with Session(engine) as db:
        drop_dir = db.get(Base1c, base_id).drop_dir
        row = db.scalar(select(DropItem))
        assert (row.upload_author, row.upload_comment, row.state) == ("admin", "Релиз 2.0", "confirmed")
        assert row.queued_sha256 == row.sha256  # перенос поставлен сразу
    assert drop_dir == "b" and (root / "b" / "sklad.cf").read_text(encoding="utf-8") == tree()
    assert not [p for p in (root / "b").iterdir() if p.name.startswith(".upload")]
    with engine.connect() as conn:
        assert conn.scalar(select(Job.repository_id)) == repo["id"]
    # Новая версия основной конфигурации — в тот же файл, как бы ни назывался загруженный.
    r = upload(c, base_id, "другое-имя.cf", tree(v="2").encode(), kind="main", author="Петров")
    assert r.status_code == 201 and r.json()["id"] == repo["id"]
    assert not (root / "b" / "другое-имя.cf").exists()
    # Расширение: новое, затем новая версия выбранного.
    ext = upload(c, base_id, "print.cfe", tree("Печать").encode(), kind="extension").json()
    assert ext["kind"] == "extension" and ext["project_path"] == "ext/print"
    again = upload(
        c, base_id, "x.cfe", tree("Печать", v="2").encode(), kind="extension", repository_id=ext["id"]
    )
    assert again.status_code == 201 and again.json()["id"] == ext["id"]
    bad = [
        ({"kind": "main"}, ("a.cfe", b"x"), 422, "файлом .cf"),
        ({"kind": "extension"}, ("a.cf", b"x"), 422, "файлом .cfe"),
        ({"kind": "extension"}, ("print.cfe", b"x"), 409, "уже есть в проекте"),
        ({"kind": "extension", "repository_id": repo["id"]}, ("a.cfe", b"x"), 404, ""),
        ({"kind": "other"}, ("a.cf", b"x"), 422, ""),
        ({"kind": "main"}, ("../a.cf", b"x"), 201, ""),  # из имени берётся только последняя часть
        ({"kind": "extension"}, ("big.cfe", b"x" * (1024 * 1024 + 1)), 413, ""),
    ]
    for data, (name, body), code, text in bad:
        r = upload(c, base_id, name, body, **data)
        assert r.status_code == code and text in r.text, (name, r.text)
    assert not (root / "b" / "big.cfe").exists()
    assert {i["file"] for i in c.get("/api/v1/drop").json()} == {"sklad.cf", "print.cfe"}


def test_upload_into_project_with_repository_source(api, engine, tmp_path):
    c, _ = api
    _, base_id = set_project(engine, tmp_path)
    with Session(engine) as db:
        db.add(
            Repository(
                base_id=base_id,
                name="Из хранилища",
                repo_key="k",
                project_path="config",
                source_kind="tool1cd",
                storage=storage_row(db),
                storage_name="x",
                timezone="UTC",
            )
        )
        db.commit()
    r = upload(c, base_id, "a.cf", b"x", kind="main")
    assert r.status_code == 409 and "переносится из хранилища" in r.text


def test_api_settings_ui_timezone(api):
    c, _ = api
    assert c.put(
        "/api/v1/settings", json={"own_vendor_name": "", "ui_timezone": "Asia/Novosibirsk"}
    ).json() == {
        "own_vendor_name": "",
        "ui_timezone": "Asia/Novosibirsk",
    }
    assert c.put("/api/v1/settings", json={"ui_timezone": "Mars"}).status_code == 422


# --- безопасность путей ---


@pytest.mark.parametrize("bad", ["..", "../etc", "a/b", "/etc", ".hidden", "a\\b", ""])
def test_api_rejects_drop_paths(api, bad):
    c, _ = api
    conn = c.post(
        "/api/v1/gitlab-connections", json={"name": "g", "url": "https://h", "root_group": "g"}
    ).json()
    r = c.post(
        "/api/v1/bases",
        json={"name": "b", "gitlab_connection_id": conn["id"], "group_path": "g/b", "drop_dir": bad},
    )
    assert r.status_code == 422
    base = c.post(
        "/api/v1/bases", json={"name": "ok", "gitlab_connection_id": conn["id"], "group_path": "g/ok"}
    ).json()
    data = {
        "base_id": base["id"],
        "name": "r",
        "project_path": "r",
        "source_kind": "files",
        "drop_file": bad,
        "platform_version": VERSION,
        "timezone": "UTC",
    }
    assert c.post("/api/v1/repositories", json=data).status_code == 422


def test_plan_keeps_files_inside_drop_dir(engine, drop, cfg, tmp_path):  # noqa: F811
    from git1c.runner import contained

    root, settings = drop
    set_project(engine, tmp_path)
    put(root, "b", "c.cf", tree())
    drops.scan(engine, root, 0, platforms_dir=cfg.platforms_dir)
    with Session(engine) as db:
        repo = db.scalar(select(Repository))
        repo.drop_file = "../../secret.cf"  # значение в базе в обход проверок API
        db.commit()
        with pytest.raises(Git1cError, match="за пределы"):
            build_plan(db, repo, settings)
    assert contained(root, "b", "c.cf") == (root / "b" / "c.cf").resolve()
    with pytest.raises(Git1cError):
        contained(root, "/etc", "passwd")
