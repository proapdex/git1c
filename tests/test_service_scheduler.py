"""Этап 3: единственность задания хранилища, слоты лицензий, отмена, остановка, расписание."""

import datetime as dt
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from test_service_runner import storage_row

from git1c import proc, queue, scheduler
from git1c.db.models import (
    Base1c,
    GitlabConnection,
    Job,
    JobAttempt,
    LicenseSource,
    Repository,
    ServiceInfobase,
    utcnow,
)
from git1c.web.app import create_app
from git1c.worker import WorkerService

LEASE = dt.timedelta(minutes=1)


def add_license(engine, max_concurrent=1, name="lic"):
    with Session(engine) as db:
        src = LicenseSource(name=name, kind="cluster", max_concurrent=max_concurrent, description="")
        db.add(src)
        db.commit()
        return src.id


def add_repos(engine, n, *, license_source_id=None, active=True, interval=60):
    with Session(engine) as db:
        conn = GitlabConnection(name="gl", url="https://h", committer_name="b", committer_email="b@h")
        db.add(conn)
        db.flush()
        base = Base1c(name="b", gitlab_connection_id=conn.id, group_path="g")
        db.add(base)
        db.flush()
        ib = None
        if license_source_id:
            ib = ServiceInfobase(
                name="ib", connection="/srv/ib", license_source_id=license_source_id, description=""
            )
            db.add(ib)
            db.flush()
        storage = storage_row(db)
        repos = []
        for i in range(n):
            repo = Repository(
                base_id=base.id,
                name=f"r{i}",
                repo_key=f"k{i}",
                extension_name=f"E{i}" if i else "",
                project_path=f"p{i}",
                source_kind="designer" if license_source_id else "tool1cd",
                service_infobase_id=ib.id if ib else None,
                storage=storage,
                storage_name=f"s{i}",
                timezone="UTC",
                poll_interval_minutes=interval,
                active=active,
            )
            db.add(repo)
            repos.append(repo)
        db.commit()
        return [r.id for r in repos]


def job(engine, job_id):
    with engine.connect() as conn:
        return conn.execute(select(Job.__table__).where(Job.__table__.c.id == job_id)).one()


def attempts(engine, job_id):
    with engine.connect() as conn:
        return [
            tuple(r)
            for r in conn.execute(
                select(JobAttempt.attempt, JobAttempt.outcome)
                .where(JobAttempt.job_id == job_id)
                .order_by(JobAttempt.attempt)
            )
        ]


# --- единственность ---


def test_dedup_key_allows_one_active_job(engine):
    a, created = queue.submit(engine, "sync", dedup_key="repo:1")
    assert created
    assert queue.submit(engine, "sync", dedup_key="repo:1") == (a, False)
    assert queue.submit(engine, "sync", dedup_key="repo:2")[1]
    queue.claim(engine, "w", LEASE, kinds=["sync"])
    # Повтор после ошибки — задание остаётся активным, ключ занят.
    queue.finish(engine, a, "w", error="x", retry_after=dt.timedelta(seconds=-1))
    assert queue.submit(engine, "sync", dedup_key="repo:1") == (a, False)
    c = queue.claim(engine, "w", LEASE)
    queue.finish(engine, c.id, "w")
    b, created = queue.submit(engine, "sync", dedup_key="repo:1")
    assert created and b != a


def test_concurrent_submit_creates_one(engine):
    results = []
    lock = threading.Lock()

    def go():
        r = queue.submit(engine, "sync", dedup_key="repo:7")
        with lock:
            results.append(r)

    threads = [threading.Thread(target=go) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({job_id for job_id, _ in results}) == 1
    assert sum(created for _, created in results) == 1


# --- слоты лицензий ---


def test_license_slots_limit_running_jobs(engine):
    lic = add_license(engine, max_concurrent=2)
    ids = [queue.enqueue(engine, "sync", license_source_id=lic) for _ in range(3)]
    free = queue.enqueue(engine, "other")  # без лицензии
    taken = [queue.claim(engine, f"w{i}", LEASE, kinds=["sync"]) for i in range(3)]
    assert [t.id for t in taken[:2]] == ids[:2] and taken[2] is None
    assert {job(engine, i).license_slot for i in ids[:2]} == {f"{lic}:0", f"{lic}:1"}
    assert queue.claim(engine, "w9", LEASE).id == free
    queue.finish(engine, ids[0], "w0")
    assert job(engine, ids[0]).license_slot is None
    c = queue.claim(engine, "w3", LEASE)
    assert c.id == ids[2] and job(engine, ids[2]).license_slot == f"{lic}:0"


def test_license_slots_under_concurrency(engine):
    lic = add_license(engine, max_concurrent=2)
    for _ in range(8):
        queue.enqueue(engine, "sync", license_source_id=lic)
    taken = []
    lock = threading.Lock()

    def grab(name):
        while (c := queue.claim(engine, name, LEASE)) is not None:
            with lock:
                taken.append(c.id)

    threads = [threading.Thread(target=grab, args=(f"w{i}",)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(taken) == 2


def test_expired_job_keeps_its_slot(engine):
    lic = add_license(engine, max_concurrent=1)
    job_id = queue.enqueue(engine, "sync", license_source_id=lic)
    queue.claim(engine, "old", LEASE)
    with engine.begin() as conn:
        conn.execute(
            update(Job.__table__)
            .where(Job.__table__.c.id == job_id)
            .values(lease_until=utcnow() - dt.timedelta(seconds=1))
        )
    c = queue.claim(engine, "new", LEASE)
    assert c.id == job_id and job(engine, job_id).license_slot == f"{lic}:0"


# --- отмена и остановка ---


def test_cancel_queued(engine):
    job_id, _ = queue.submit(engine, "sync", dedup_key="repo:1")
    assert queue.cancel(engine, job_id) == "cancelled"
    row = job(engine, job_id)
    assert row.state == "cancelled" and row.dedup_key is None
    assert queue.claim(engine, "w", LEASE) is None
    assert queue.cancel(engine, job_id) == "cancelled"
    assert queue.cancel(engine, 999) is None


def test_cancel_running_stops_handler(engine):
    w = WorkerService(engine, worker_id="w1", lease=dt.timedelta(seconds=3), schedule=None)
    job_id = queue.enqueue(engine, "slow")
    seen = {}

    def slow(ctx):
        assert queue.cancel(engine, ctx.job.id) == "cancelling"
        for _ in range(100):
            if ctx.should_stop:
                seen["stopped"] = True
                ctx.interrupt()
            threading.Event().wait(0.1)

    w.handlers["slow"] = slow
    w.run_one()
    assert seen["stopped"]
    assert job(engine, job_id).state == "cancelled"
    assert attempts(engine, job_id) == [(1, "cancelled")]


def test_cancel_running_stops_external_program(engine):
    """Отмена останавливает выполняющуюся программу, не дожидаясь конца шага, и её не
    перехватывают обработчики ошибок программ."""
    w = WorkerService(engine, worker_id="w1", lease=dt.timedelta(seconds=3), schedule=None)
    job_id = queue.enqueue(engine, "slow")
    seen = {}

    def slow(ctx):
        assert queue.cancel(engine, ctx.job.id) == "cancelling"
        start = time.monotonic()
        try:
            proc.run([sys.executable, "-c", "import time; time.sleep(60)"], timeout=120)
        except Exception:  # обработчики ошибок программ прерывание не ловят
            seen["caught"] = True
        finally:
            seen["elapsed"] = time.monotonic() - start
        seen["after"] = True  # не выполняется

    w.handlers["slow"] = slow
    w.run_one()
    assert seen.keys() == {"elapsed"} and seen["elapsed"] < 10
    assert job(engine, job_id).state == "cancelled"
    assert attempts(engine, job_id) == [(1, "cancelled")]


def test_stop_releases_job_without_spending_attempt(engine):
    w = WorkerService(engine, worker_id="w1", schedule=None)
    job_id, _ = queue.submit(engine, "slow", dedup_key="repo:3", max_attempts=1)

    def slow(ctx):
        w.stop.set()  # сигнал остановки сервиса
        if ctx.should_stop:
            ctx.interrupt()

    w.handlers["slow"] = slow
    w.run_one()
    row = job(engine, job_id)
    assert row.state == "queued" and row.lease_owner is None and row.dedup_key == "repo:3"
    assert attempts(engine, job_id) == [(1, "released")]
    # Попытка не израсходована: задание снова берётся.
    c = queue.claim(engine, "w2", LEASE)
    assert c.id == job_id and c.attempt == 2


# --- расписание ---


def test_schedule_due(engine):
    lic = add_license(engine)
    designer = add_repos(engine, 1, license_source_id=lic)[0]
    created = scheduler.schedule_due(engine)
    assert len(created) == 1
    row = job(engine, created[0])
    assert (row.kind, row.repository_id, row.dedup_key, row.license_source_id) == (
        "sync",
        designer,
        f"repo:{designer}",
        lic,
    )
    assert scheduler.schedule_due(engine) == []  # уже в очереди
    c = queue.claim(engine, "w", LEASE)
    queue.finish(engine, c.id, "w")
    assert scheduler.schedule_due(engine) == []  # интервал не прошёл
    later = utcnow() + dt.timedelta(minutes=61)
    assert len(scheduler.schedule_due(engine, now=later)) == 1


def test_schedule_skips_inactive_and_tool1cd_has_no_license(engine):
    with Session(engine) as db:
        db.add(LicenseSource(name="unused", kind="hasp", max_concurrent=1, description=""))
        db.commit()
    repos = add_repos(engine, 2)
    with engine.begin() as conn:
        conn.execute(
            update(Repository.__table__).where(Repository.__table__.c.id == repos[1]).values(active=False)
        )
    created = scheduler.schedule_due(engine)
    assert len(created) == 1
    row = job(engine, created[0])
    assert row.repository_id == repos[0] and row.license_source_id is None


def test_worker_loop_schedules(engine):
    add_repos(engine, 1)
    w = WorkerService(engine, worker_id="w-s", heartbeat=0.2, poll=0.1, schedule=0.1)
    t = threading.Thread(target=w.run)
    t.start()
    try:
        for _ in range(50):
            with engine.connect() as conn:
                if conn.scalar(select(Job.id)) is not None:
                    break
            threading.Event().wait(0.1)
    finally:
        w.stop.set()
        t.join(5)
    with engine.connect() as conn:
        assert conn.scalar(select(Job.kind)) == "sync"


# --- API ---


@pytest.fixture
def api(settings, engine):
    app = create_app(settings.model_copy(update={"admin_password": SecretStr("password-1")}), engine)
    with TestClient(app) as c:
        c.auth = ("admin", "password-1")
        yield c


def test_api_manual_sync_and_cancel(api, engine):
    repo, off = add_repos(engine, 2)
    with engine.begin() as conn:
        conn.execute(
            update(Repository.__table__).where(Repository.__table__.c.id == off).values(active=False)
        )
    r = api.post(f"/api/v1/repositories/{repo}/sync")
    assert r.status_code == 202 and r.json()["created"] is True
    job_id = r.json()["job_id"]
    assert api.post(f"/api/v1/repositories/{repo}/sync").json() == {"job_id": job_id, "created": False}
    assert api.post(f"/api/v1/repositories/{off}/sync").status_code == 409
    assert job(engine, job_id).payload == f'{{"repository_id": {repo}, "manual": true}}'
    r = api.post(f"/api/v1/jobs/{job_id}/cancel")
    assert r.json() == {"job_id": job_id, "state": "cancelled"}
    assert api.post("/api/v1/jobs/999/cancel").status_code == 404
    assert api.post(f"/api/v1/repositories/{repo}/sync").json()["created"] is True


def test_license_metrics(engine):
    from git1c import metrics

    lic = add_license(engine, max_concurrent=2, name="cluster-1")
    queue.enqueue(engine, "sync", license_source_id=lic)
    queue.claim(engine, "w", LEASE)
    text = metrics.render(engine).decode()
    assert 'git1c_license_slots{source="cluster-1"} 2.0' in text
    assert 'git1c_license_slots_used{source="cluster-1"} 1.0' in text
