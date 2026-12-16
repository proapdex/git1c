"""Этап 4: перенос хранилища worker по настройкам из базы (поддельные источник и выгрузка)."""

import base64
import datetime as dt
import json
import shutil
import sys

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from test_sync import TREES, FakeExporter, FakeSource, git, remote_log

from git1c import queue, scheduler
from git1c.db.models import (
    Author,
    Base1c,
    GitlabConnection,
    Job,
    LicenseSource,
    Platform,
    Repository,
    RepositoryVersion,
    ServiceInfobase,
    Storage,
)
from git1c.model import Git1cError
from git1c.runner import SyncHandler, VersionLog, build_plan, git_auth_env, remote_url
from git1c.security import SecretBox
from git1c.sources import DesignerSource, Tool1cdSource
from git1c.worker import WorkerService

VERSION = "8.3.27.1936"


@pytest.fixture
def tools(tmp_path):
    exe = ".exe" if sys.platform == "win32" else ""
    root = tmp_path / "platforms"
    for name in ("ibcmd", "1cv8"):
        p = root / "x86_64" / VERSION / f"{name}{exe}"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("")
    t1cd = tmp_path / "ctool1cd"
    t1cd.write_text("")
    return root, t1cd


@pytest.fixture
def cfg(settings, tools, tmp_path):
    root, t1cd = tools
    return settings.model_copy(
        update={
            "platforms_dir": root,
            "tool1cd": t1cd,
            "data_dir": tmp_path / "data",
            "display_wrapper": "xvfb-run -a",
        }
    )


def storage_row(db, version=VERSION, name="st", **addresses):
    """Хранилище справочника (ADR 0011); по умолчанию — tcp://h и каталог /depot."""
    platform = db.query(Platform).filter_by(version=version).one_or_none() or Platform(version=version)
    addresses = addresses or {"tcp_address": "tcp://h", "file_address": "/depot"}
    row = Storage(name=name, platform=platform, description="", **addresses)
    db.add(row)
    db.flush()
    return row


def add_repo(
    engine,
    cfg,
    tmp_path,
    *,
    source_kind="tool1cd",
    extension="",
    token="tok-123",
    platform_version=VERSION,
    **kw,
):
    box = SecretBox(cfg.encryption_key.get_secret_value())
    remote_root = tmp_path / "gitlab"
    remote = remote_root / "g" / "p.git"
    remote.parent.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "--bare", str(remote))
    with Session(engine) as db:
        conn = GitlabConnection(
            name="gl",
            url=remote_root.as_uri(),
            token_enc=box.encrypt(token) if token else None,
            committer_name="git1c",
            committer_email="git1c@example.com",
        )
        db.add(conn)
        db.flush()
        base = Base1c(name="b", gitlab_connection_id=conn.id, group_path="g")
        db.add(base)
        db.flush()
        lic = LicenseSource(name="l", kind="cluster", max_concurrent=1, description="")
        db.add(lic)
        db.flush()
        ib = ServiceInfobase(name="ib", connection="/srv/ib", license_source_id=lic.id, description="")
        db.add(ib)
        db.flush()
        storage = storage_row(db, platform_version)
        repo = Repository(
            base_id=base.id,
            name="Основная",
            repo_key="demo",
            extension_name=extension,
            project_path="p",
            branch="master",
            source_kind=source_kind,
            storage=storage,
            storage_name="r",
            repository_user="reader",
            repository_password_enc=box.encrypt("repo-pass"),
            service_infobase_id=ib.id,
            **({"timezone": "Europe/Moscow"} | kw),
        )
        db.add(repo)
        db.add(Author(login="Петров", name="Пётр Петров", email="petrov@example.com"))
        db.commit()
        return repo.id, remote


def fake_plan(source):
    def factory(db, repo, settings):
        plan = build_plan(db, repo, settings)
        plan.source = source
        plan.exporter = FakeExporter()
        return plan

    return factory


def worker(engine, cfg, source):
    w = WorkerService(engine, worker_id="w1", schedule=None)
    w.handlers["sync"] = SyncHandler(engine, cfg, plan_factory=fake_plan(source))
    return w


def versions(engine, repo_id):
    with engine.connect() as conn:
        return conn.execute(
            select(RepositoryVersion.number, RepositoryVersion.commit_sha, RepositoryVersion.pushed_at)
            .where(RepositoryVersion.repository_id == repo_id)
            .order_by(RepositoryVersion.number)
        ).all()


def job_state(engine, job_id):
    with engine.connect() as conn:
        return conn.scalar(select(Job.state).where(Job.id == job_id))


# --- план переноса ---


def test_build_plan_tool1cd(engine, cfg, tmp_path):
    repo_id, _ = add_repo(engine, cfg, tmp_path)
    with Session(engine) as db:
        plan = build_plan(db, db.get(Repository, repo_id), cfg)
    assert isinstance(plan.source, Tool1cdSource) and plan.source.depot_file == "/depot/r/1cv8ddb.1CD"
    assert plan.exporter.ibcmd.endswith("ibcmd" + (".exe" if sys.platform == "win32" else ""))
    assert plan.repo.remote == f"{(tmp_path / 'gitlab').as_uri()}/g/p.git"
    assert "tok-123" not in plan.repo.remote
    assert plan.commit.repo_id == "demo" and plan.commit.authors["Петров"].email == "petrov@example.com"
    assert plan.work_dir == cfg.data_dir / "repositories" / str(repo_id)


def test_build_plan_designer_decrypts_secrets(engine, cfg, tmp_path):
    repo_id, _ = add_repo(engine, cfg, tmp_path, source_kind="designer")
    with Session(engine) as db:
        plan = build_plan(db, db.get(Repository, repo_id), cfg)
    assert isinstance(plan.source, DesignerSource)
    assert plan.source.repository_password == "repo-pass"
    # Адреса хранилища конфигурации по порядку попыток: tcp, затем каталог (ADR 0011).
    assert plan.source.addresses == ["tcp://h/r", "/depot/r"]
    assert plan.source.display_wrapper == ["xvfb-run", "-a"]


def test_build_plan_errors(engine, cfg, tmp_path):
    repo_id, _ = add_repo(engine, cfg, tmp_path, platform_version="8.3.99.1")
    with Session(engine) as db, pytest.raises(Git1cError, match=r"8\.3\.99\.1"):
        build_plan(db, db.get(Repository, repo_id), cfg)
    with Session(engine) as db, pytest.raises(Git1cError, match="GIT1C_TOOL1CD"):
        repo = db.get(Repository, repo_id)
        repo.storage.platform = Platform(version=VERSION)
        build_plan(db, repo, cfg.model_copy(update={"tool1cd": None}))


def test_git_auth_env_keeps_token_out_of_url():
    env, secrets = git_auth_env("https://gitlab.example.com/", "tok", "/ca.pem")
    basic = base64.b64encode(b"oauth2:tok").decode()
    assert env["GIT_CONFIG_KEY_0"] == "http.https://gitlab.example.com/.extraHeader"
    assert env["GIT_CONFIG_VALUE_0"] == f"Authorization: Basic {basic}"
    assert env["GIT_CONFIG_KEY_1"] == "http.sslCAInfo" and env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert set(secrets) == {"tok", basic}
    assert git_auth_env("https://h", None, None)[0]["GIT_CONFIG_COUNT"] == "0"
    assert remote_url("https://h/", "/grp/sub/", "proj") == "https://h/grp/sub/proj.git"


# --- обработчик ---


def test_worker_syncs_repository(engine, cfg, tmp_path):
    repo_id, remote = add_repo(engine, cfg, tmp_path)
    source = FakeSource(TREES, comments={4: "Удалён B"})
    w = worker(engine, cfg, source)
    with Session(engine) as db:
        job_id, _ = scheduler.submit_sync(engine, db.get(Repository, repo_id), manual=True)
    assert w.run_one()
    assert job_state(engine, job_id) == "done"
    assert remote_log(remote) == ["1", "2", "3", "4"]
    rows = versions(engine, repo_id)
    assert [r.number for r in rows] == [1, 2, 3, 4]
    assert all(r.commit_sha and r.pushed_at for r in rows)
    assert (
        git("--git-dir", str(remote), "log", "-1", "--format=%an <%ae>", "master").strip().startswith("Пётр")
    )
    # Следующий опрос: новых версий нет, ничего не меняется.
    source.trees = [*TREES, {"Catalogs/A.xml": "a5"}]
    with Session(engine) as db:
        job2, _ = scheduler.submit_sync(engine, db.get(Repository, repo_id))
    w.run_one()
    assert job_state(engine, job2) == "done" and remote_log(remote)[-1] == "5"
    assert source.dumped == [1, 2, 3, 4, 5]


def test_stop_between_versions_publishes_and_requeues(engine, cfg, tmp_path):
    repo_id, remote = add_repo(engine, cfg, tmp_path)
    source = FakeSource(TREES)
    w = worker(engine, cfg, source)
    original = source.dump

    def dump(number, target):
        original(number, target)
        if number == 2:
            w.stop.set()  # остановка сервиса во время версии 2

    source.dump = dump
    with Session(engine) as db:
        job_id, _ = scheduler.submit_sync(engine, db.get(Repository, repo_id))
    w.run_one()
    assert job_state(engine, job_id) == "queued"
    assert remote_log(remote) == ["1", "2"]
    assert [(r.number, r.pushed_at is not None) for r in versions(engine, repo_id)] == [
        (1, True), (2, True), (3, False), (4, False)
    ]  # fmt: skip
    # Повтор продолжает с версии 3 без дублей.
    w.stop.clear()
    w.run_one()
    assert job_state(engine, job_id) == "done" and remote_log(remote) == ["1", "2", "3", "4"]


def test_error_is_retried_and_reported(engine, cfg, tmp_path):
    repo_id, remote = add_repo(engine, cfg, tmp_path)
    source = FakeSource(TREES)
    source.fail_on = 3
    w = worker(engine, cfg, source)
    with Session(engine) as db:
        job_id, _ = scheduler.submit_sync(engine, db.get(Repository, repo_id))
    w.run_one()
    with engine.connect() as conn:
        row = conn.execute(select(Job.state, Job.last_error).where(Job.id == job_id)).one()
    assert row.state == "queued" and "сбой получения версии 3" in row.last_error
    assert remote_log(remote) == ["1", "2"]


def test_inactive_and_extension(engine, cfg, tmp_path):
    repo_id, remote = add_repo(engine, cfg, tmp_path)
    w = worker(engine, cfg, FakeSource(TREES))
    job_id = queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    with engine.begin() as conn:
        conn.execute(update(Repository.__table__).values(active=False))
    w.run_one()
    assert job_state(engine, job_id) == "done" and remote_log(remote) == []
    with engine.begin() as conn:
        conn.execute(update(Repository.__table__).values(active=True, extension_name="Ext"))
    job2 = queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    # Хранилище расширения переносится так же (этап 4б).
    assert job_state(engine, job2) == "done"


def test_versions_published_earlier_count_as_started(engine, cfg, tmp_path):
    """Версии, перенесённые раньше (например, утилитой), учитываются по удалённой ветке."""
    repo_id, _remote = add_repo(engine, cfg, tmp_path)
    w = worker(engine, cfg, FakeSource(TREES[:2]))
    queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    with engine.begin() as conn:  # база сервиса потеряла сведения о версиях
        conn.execute(RepositoryVersion.__table__.delete())
    queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    rows = versions(engine, repo_id)
    assert [(r.number, r.commit_sha, r.pushed_at is not None) for r in rows] == [
        (1, None, True),
        (2, None, True),
    ]
    assert dt.datetime.now(dt.UTC) - rows[0].pushed_at < dt.timedelta(minutes=1)


def test_recreated_gitlab_project_gets_full_history(engine, cfg, tmp_path):
    """Проект в GitLab удалили и создали заново: история переносится с начала, учёт версий
    в базе следует за GitLab (найдено на пилоте 0.4.0)."""
    repo_id, remote = add_repo(engine, cfg, tmp_path)
    w = worker(engine, cfg, FakeSource(TREES))
    queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    shutil.rmtree(remote)
    git("init", "-q", "--bare", str(remote))
    queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    assert remote_log(remote) == ["1", "2", "3", "4"]
    rows = versions(engine, repo_id)
    assert all(r.pushed_at is not None and r.commit_sha for r in rows)


def test_version_log_clears_unpublished(engine, cfg, tmp_path):
    repo_id, _ = add_repo(engine, cfg, tmp_path)
    w = worker(engine, cfg, FakeSource(TREES))
    queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    VersionLog(engine, repo_id).published(2)
    assert [(r.number, bool(r.commit_sha), r.pushed_at is not None) for r in versions(engine, repo_id)] == [
        (1, True, True), (2, True, True), (3, False, False), (4, False, False)
    ]  # fmt: skip


def push_foreign_commit(tmp_path, remote):
    other = tmp_path / "other"
    git("clone", "-q", str(remote), str(other))
    git("checkout", "-q", "-B", "master", cwd=other)
    (other / "README.md").write_text("x", encoding="utf-8")
    git("add", ".", cwd=other)
    git("-c", "user.name=x", "-c", "user.email=x@example.com", "commit", "-qm", "Ручной коммит", cwd=other)
    git("push", "-q", "origin", "master", cwd=other)
    return git("rev-parse", "HEAD", cwd=other).strip()


def test_foreign_history_waits_for_confirmation(engine, cfg, tmp_path):
    """Чужая история в ветке GitLab: перенос останавливается без повторов и запоминает её;
    после подтверждения история хранилища переносится поверх, отметка снимается."""
    repo_id, remote = add_repo(engine, cfg, tmp_path)
    foreign = push_foreign_commit(tmp_path, remote)
    w = worker(engine, cfg, FakeSource(TREES))
    job_id = queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    assert job_state(engine, job_id) == "failed"
    with Session(engine) as db:
        conflict = json.loads(db.get(Repository, repo_id).history_conflict)
    assert conflict["sha"] == foreign and conflict["subject"] == "Ручной коммит" and conflict["repo_id"] == ""
    with engine.begin() as conn:
        conn.execute(update(Repository).where(Repository.id == repo_id).values(accept_head=foreign))
    job_id = queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    assert job_state(engine, job_id) == "done" and remote_log(remote) == ["1", "2", "3", "4"]
    with Session(engine) as db:
        row = db.get(Repository, repo_id)
        assert row.history_conflict is None and row.accept_head is None


def test_repository_added_again_continues_in_gitlab(engine, cfg, tmp_path):
    """Хранилище удалили из сервиса и добавили снова: перенос продолжается с версии после
    опубликованной, хранилище берёт прежний Repo-Id."""
    repo_id, remote = add_repo(engine, cfg, tmp_path)
    w = worker(engine, cfg, FakeSource(TREES[:2]))
    queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    with Session(engine) as db:
        old_key = db.get(Repository, repo_id).repo_key
    with engine.begin() as conn:  # как новое хранилище: новый ключ, пустой учёт, нет рабочей копии
        conn.execute(update(Repository).where(Repository.id == repo_id).values(repo_key="new-key"))
        conn.execute(RepositoryVersion.__table__.delete())
    shutil.rmtree(cfg.data_dir / "repositories" / str(repo_id))
    w = worker(engine, cfg, FakeSource(TREES))
    job_id = queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    assert job_state(engine, job_id) == "done" and remote_log(remote) == ["1", "2", "3", "4"]
    with Session(engine) as db:
        assert db.get(Repository, repo_id).repo_key == old_key


def test_repository_metrics(engine, cfg, tmp_path):
    from git1c import metrics

    repo_id, _ = add_repo(engine, cfg, tmp_path)
    w = worker(engine, cfg, FakeSource(TREES))
    queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    text = metrics.render(engine).decode()
    assert 'git1c_repository_version{base="b",repository="Основная",state="pushed"} 4.0' in text
    assert 'git1c_repository_lag_versions{base="b",repository="Основная"} 0.0' in text
    assert 'git1c_repository_last_success_timestamp_seconds{base="b",repository="Основная"}' in text
    assert 'git1c_repository_active{base="b",repository="Основная"} 1.0' in text
