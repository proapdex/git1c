"""Этап 7: отказоустойчивость — виды сбоев, повторы, недоступность базы, место на диске,
падения на границах операций."""

import datetime as dt
import errno
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from test_service_runner import add_repo, cfg, tools, versions, worker  # noqa: F401 — фикстуры
from test_sync import TREES, FakeSource, remote_log

from git1c import failures, queue, runner, scheduler
from git1c.db.models import Job, Repository
from git1c.gitlab import GitlabError
from git1c.model import AccessError, ConflictError, Git1cError
from git1c.proc import CommandError, Result
from git1c.web.app import create_app
from git1c.worker import JobContext, WorkerService


def db_error():
    return OperationalError("select 1", {}, Exception("connection refused"))


def cmd_error(output):
    return CommandError("код 1: 1cv8 DESIGNER", Result(["1cv8"], 1, output, ""))


# --- виды сбоев ---


@pytest.mark.parametrize(
    ("exc", "kind", "retry"),
    [
        (
            cmd_error("Authentication error!\nCheck that the user name and password are entered correctly."),
            "source_auth",
            False,
        ),
        (Git1cError("конфигуратор завершился с кодом 1: Ошибка аутентификации!"), "source_auth", False),
        (
            cmd_error("Хранилище конфигурации по адресу:\ntcp://h/x\nне обнаружено."),
            "source_not_found",
            False,
        ),
        (
            cmd_error("Неклассифицированная ошибка работы с хранилищем конфигурации."),
            "source_unavailable",
            True,
        ),
        (cmd_error("Unknown error working with the configuration repository."), "source_unavailable", True),
        (
            cmd_error("Ошибка при выполнении операции с информационной базой\nserver_addr=h descr=-2"),
            "infobase",
            True,
        ),
        (
            cmd_error("License not found. Software protection key or acquired software license not found!"),
            "license",
            True,
        ),
        (CommandError("тайм-аут 3600 с: ibcmd config export"), "timeout", True),
        (OSError(errno.ENOSPC, "No space left on device"), "disk", True),
        (cmd_error("fatal: write error: No space left on device"), "disk", True),
        (failures.DiskSpaceError("свободно 10 МБ"), "disk", True),
        (GitlabError("GitLab https://gl недоступен: ConnectError"), "gitlab_unavailable", True),
        (GitlabError("502", status=502), "gitlab_unavailable", True),
        (GitlabError("отказ", status=401, retryable=False), "gitlab_access", False),
        (AccessError("нет доступа"), "gitlab_access", False),
        (ConflictError("отклонено"), "conflict", False),
        (
            cmd_error("fatal: unable to access 'https://gl/': Could not resolve host: gl"),
            "gitlab_unavailable",
            True,
        ),
        (
            cmd_error("error: RPC failed; curl 56\nfatal: the remote end hung up unexpectedly"),
            "gitlab_unavailable",
            True,
        ),
        (db_error(), "database", True),
        (Git1cError("не задан ключ шифрования"), "other", True),
        (failures.SettingsError("нет платформы"), "settings", False),
        (RuntimeError("что-то"), "other", True),
    ],
)
def test_classify(exc, kind, retry):
    assert failures.classify(exc).key == kind
    assert failures.retryable(exc) is retry


def test_every_kind_has_text():
    for kind in failures.KINDS.values():
        assert kind.title and kind.hint.endswith(".")


# --- worker: ошибки заданий ---


def run_failing(engine, exc):
    w = WorkerService(engine, worker_id="w1", schedule=None)

    def handler(ctx):
        raise exc

    w.handlers["sync"] = handler
    job_id = queue.enqueue(engine, "sync")
    w.run_one()
    with engine.connect() as conn:
        return conn.execute(select(Job.state, Job.error_kind, Job.last_error).where(Job.id == job_id)).one()


def test_wrong_password_fails_without_retry(engine):
    row = run_failing(engine, cmd_error("Authentication error!"))
    assert (row.state, row.error_kind) == ("failed", "source_auth")


def test_unavailable_gitlab_is_retried(engine):
    row = run_failing(engine, GitlabError("GitLab https://gl недоступен: ConnectError"))
    assert (row.state, row.error_kind) == ("queued", "gitlab_unavailable")


def test_success_clears_error_kind(engine):
    w = WorkerService(engine, worker_id="w1", schedule=None)
    calls = []

    def handler(ctx):
        calls.append(1)
        if len(calls) == 1:
            raise GitlabError("недоступен")

    w.handlers["sync"] = handler
    job_id = queue.enqueue(engine, "sync")
    w.run_one()
    with Session(engine) as db:
        db.get(Job, job_id).not_before = dt.datetime.now(dt.UTC)
        db.commit()
    w.run_one()
    with engine.connect() as conn:
        row = conn.execute(select(Job.state, Job.error_kind, Job.last_error).where(Job.id == job_id)).one()
    assert tuple(row) == ("done", None, None)


# --- worker: недоступная база данных ---


def test_worker_survives_database_outage(engine, monkeypatch):
    w = WorkerService(engine, worker_id="w1", schedule=None, poll=0.01)
    calls = []

    def run_one(owner=None):
        calls.append(owner)
        if len(calls) <= 3:
            raise db_error()
        w.stop.set()
        return False

    monkeypatch.setattr(w, "run_one", run_one)
    waits = []
    real_wait = w.stop.wait

    def wait(t=None):
        if threading.current_thread().name == "git1c-w1":  # паузы исполнителя
            waits.append(t)
        return real_wait(0)

    monkeypatch.setattr(w.stop, "wait", wait)
    w.run()
    assert calls == ["w1"] * 4
    assert waits[:3] == [0.01, 0.02, 0.04]  # пауза растёт


def test_worker_stops_cleanly_without_database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/missing/dir/x.db")
    w = WorkerService(engine, worker_id="w1", schedule=None, poll=0.01)
    threading.Timer(0.3, w.stop.set).start()
    w.run()  # не падает: ждёт базу до остановки


def test_lease_lost_when_database_unreachable(engine, monkeypatch):
    w = WorkerService(engine, worker_id="w1", schedule=None, lease=dt.timedelta(seconds=3))
    job = queue.Claimed(id=1, kind="sync", payload={}, attempt=1)
    ctx = JobContext(job, threading.Event(), "w1")
    monkeypatch.setattr(queue, "extend", lambda *a, **k: (_ for _ in ()).throw(db_error()))
    done = threading.Event()
    keeper = threading.Thread(target=w._keep_lease, args=(ctx, done))
    keeper.start()
    keeper.join(timeout=10)
    done.set()
    assert ctx.lost.is_set()


# --- api: недоступная база данных ---


def test_api_reports_database_unavailable(settings, tmp_path):
    broken = create_engine(f"sqlite:///{tmp_path}/missing/dir/x.db")
    c = TestClient(create_app(settings, broken), raise_server_exceptions=False)
    r = c.get("/api/v1/me", auth=("admin", "x"))
    assert r.status_code == 503 and r.headers["Retry-After"] == "30"
    r = c.get("/login")
    assert r.status_code == 503 and "Нет связи с базой данных сервиса" in r.text and "Повторить" in r.text
    assert c.get("/health/ready").status_code == 503


# --- место на диске ---


def test_free_space_check(tmp_path):
    failures.check_free_space(tmp_path / "not" / "yet", 1)
    with pytest.raises(failures.DiskSpaceError, match="GIT1C_MIN_FREE_MB"):
        failures.check_free_space(tmp_path, 10**12)


def test_sync_waits_for_disk_space(engine, cfg, tmp_path):  # noqa: F811
    repo_id, remote = add_repo(engine, cfg, tmp_path)
    w = worker(engine, cfg.model_copy(update={"min_free_mb": 10**12}), FakeSource(TREES))
    with Session(engine) as db:
        job_id, _ = scheduler.submit_sync(engine, db.get(Repository, repo_id))
    w.run_one()
    with engine.connect() as conn:
        row = conn.execute(select(Job.state, Job.error_kind).where(Job.id == job_id)).one()
    assert tuple(row) == ("queued", "disk")
    assert remote_log(remote) == []


# --- падения на границах операций ---


def test_crash_after_push_before_database_record(engine, cfg, tmp_path, monkeypatch):  # noqa: F811
    """Коммиты опубликованы, а запись в базу не прошла: следующий запуск признаёт их по
    удалённой ветке, без дублей."""
    repo_id, remote = add_repo(engine, cfg, tmp_path)
    source = FakeSource(TREES)
    w = worker(engine, cfg, source)
    original = runner.VersionLog.pushed
    state = {"fail": True}

    def pushed(self, number):
        if state["fail"] and number == 2:
            raise db_error()
        return original(self, number)

    monkeypatch.setattr(runner.VersionLog, "pushed", pushed)
    with Session(engine) as db:
        job_id, _ = scheduler.submit_sync(engine, db.get(Repository, repo_id))
    w.run_one()
    with engine.connect() as conn:
        assert conn.execute(select(Job.state, Job.error_kind).where(Job.id == job_id)).one() == (
            "queued",
            "database",
        )
    assert remote_log(remote) == ["1", "2"]
    state["fail"] = False
    with Session(engine) as db:
        db.get(Job, job_id).not_before = dt.datetime.now(dt.UTC)
        db.commit()
    w.run_one()
    assert remote_log(remote) == ["1", "2", "3", "4"]
    assert all(r.pushed_at for r in versions(engine, repo_id))


def test_crash_before_finish_is_recovered_by_lease(engine, cfg, tmp_path, monkeypatch):  # noqa: F811
    """worker упал после переноса, но до записи итога: аренда истекает, задание берётся
    снова и завершается без новых коммитов."""
    repo_id, remote = add_repo(engine, cfg, tmp_path)
    source = FakeSource(TREES)
    w = worker(engine, cfg, source)
    monkeypatch.setattr(queue, "finish", lambda *a, **k: (_ for _ in ()).throw(db_error()))
    with Session(engine) as db:
        job_id, _ = scheduler.submit_sync(engine, db.get(Repository, repo_id))
    with pytest.raises(OperationalError):
        w.run_one()
    monkeypatch.undo()
    with Session(engine) as db:
        job = db.get(Job, job_id)
        assert job.state == "running"
        job.lease_until = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
        db.commit()
    w2 = worker(engine, cfg, source)
    w2.id = "w2"
    assert w2.run_one()
    with engine.connect() as conn:
        assert conn.scalar(select(Job.state).where(Job.id == job_id)) == "done"
    assert remote_log(remote) == ["1", "2", "3", "4"]
    assert source.dumped.count(1) == 1  # версии повторно не выгружались


def test_git_stall_limits():
    from git1c.gitrepo import GitRepo

    repo = GitRepo(
        tmp := __import__("pathlib").Path("/nonexistent"), "https://gl/x.git", "master", env={"A": "1"}
    )
    assert repo.env["GIT_HTTP_LOW_SPEED_LIMIT"] == "1000" and repo.env["A"] == "1"
    assert tmp
