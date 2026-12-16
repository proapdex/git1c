"""Очередь и worker на SQLite и PostgreSQL."""

import datetime as dt
import threading

import pytest
from sqlalchemy import select, update

from git1c import queue
from git1c.db.models import Job, utcnow
from git1c.worker import WorkerService, is_alive

LEASE = dt.timedelta(minutes=1)


def _job(engine, job_id):
    with engine.connect() as conn:
        return conn.execute(select(Job.__table__).where(Job.__table__.c.id == job_id)).one()


def _expire_lease(engine, job_id):
    with engine.begin() as conn:
        conn.execute(
            update(Job.__table__)
            .where(Job.__table__.c.id == job_id)
            .values(lease_until=utcnow() - dt.timedelta(seconds=1))
        )


def test_claim_extend_finish(engine):
    job_id = queue.enqueue(engine, "sync", {"repo": 1})
    assert queue.claim(engine, "w1", LEASE, kinds=["other"]) is None
    c = queue.claim(engine, "w1", LEASE)
    assert (c.id, c.kind, c.payload, c.attempt) == (job_id, "sync", {"repo": 1}, 1)
    assert queue.claim(engine, "w2", LEASE) is None  # уже захвачено
    assert queue.extend(engine, job_id, "w1", LEASE)
    assert not queue.extend(engine, job_id, "w2", LEASE)
    assert queue.finish(engine, job_id, "w1") == "done"
    row = _job(engine, job_id)
    assert row.state == "done" and row.lease_owner is None and row.finished_at is not None


def test_not_before_is_respected(engine):
    queue.enqueue(engine, "sync", not_before=utcnow() + dt.timedelta(hours=1))
    assert queue.claim(engine, "w1", LEASE) is None


def test_retry_then_fail(engine):
    job_id = queue.enqueue(engine, "sync", max_attempts=2)
    c = queue.claim(engine, "w1", LEASE)
    assert queue.finish(engine, c.id, "w1", error="сбой", retry_after=dt.timedelta(seconds=-1)) == "queued"
    row = _job(engine, job_id)
    assert row.last_error == "сбой" and row.lease_owner is None
    c = queue.claim(engine, "w1", LEASE)
    assert c.attempt == 2
    assert queue.finish(engine, c.id, "w1", error="снова", retry_after=dt.timedelta(seconds=1)) == "failed"
    assert _job(engine, job_id).state == "failed"


def test_expired_lease_is_taken_over(engine):
    job_id = queue.enqueue(engine, "sync")
    queue.claim(engine, "old", LEASE)
    _expire_lease(engine, job_id)
    assert not queue.extend(engine, job_id, "old", LEASE)  # аренда истекла
    c = queue.claim(engine, "new", LEASE)
    assert c.id == job_id and c.attempt == 2
    # Старый исполнитель больше ничего не меняет.
    assert queue.finish(engine, job_id, "old") is None
    assert _job(engine, job_id).lease_owner == "new"


def test_concurrent_claims_do_not_duplicate(engine):
    ids = {queue.enqueue(engine, "sync") for _ in range(30)}
    taken: list[int] = []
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
    assert sorted(taken) == sorted(ids)


def test_retry_delay_grows_and_is_capped():
    assert queue.retry_delay(1) == dt.timedelta(seconds=30)
    assert queue.retry_delay(3) == dt.timedelta(seconds=120)
    assert queue.retry_delay(50) == dt.timedelta(hours=1)


# --- worker ---


def test_worker_runs_handlers(engine):
    w = WorkerService(engine, worker_id="w1", lease=LEASE)
    done, failed = queue.enqueue(engine, "ok"), queue.enqueue(engine, "boom")
    seen = []
    w.handlers["ok"] = lambda ctx: seen.append(ctx.job.id)

    def boom(ctx):
        raise RuntimeError("не получилось")

    w.handlers["boom"] = boom
    assert w.run_one() and w.run_one()
    assert not w.run_one()
    assert seen == [done]
    assert _job(engine, done).state == "done"
    row = _job(engine, failed)
    assert row.state == "queued" and "не получилось" in row.last_error


def test_worker_stops_after_losing_lease(engine):
    w = WorkerService(engine, worker_id="w1", lease=dt.timedelta(seconds=3))
    job_id = queue.enqueue(engine, "slow")
    observed = {}

    def slow(ctx):
        # Задание перехватил другой исполнитель: аренда переходит к нему.
        with engine.begin() as conn:
            conn.execute(
                update(Job.__table__).where(Job.__table__.c.id == job_id).values(lease_owner="other")
            )
        observed["stopped"] = ctx.lost.wait(5)

    w.handlers["slow"] = slow
    w.run_one()
    assert observed["stopped"]
    row = _job(engine, job_id)
    assert row.state == "running" and row.lease_owner == "other"  # потерявший аренду ничего не изменил


def test_heartbeat_and_stop(engine):
    w = WorkerService(engine, worker_id="w-hb", heartbeat=0.2, poll=0.1)
    assert not is_alive(engine, "w-hb", dt.timedelta(seconds=5))
    t = threading.Thread(target=w.run)
    t.start()
    try:
        for _ in range(50):
            if is_alive(engine, "w-hb", dt.timedelta(seconds=5)):
                break
            threading.Event().wait(0.1)
        assert is_alive(engine, "w-hb", dt.timedelta(seconds=5))
    finally:
        w.stop.set()
        t.join(5)
    assert not t.is_alive()
    assert not is_alive(engine, "w-hb", dt.timedelta(seconds=5))  # состояние stopped


@pytest.mark.parametrize("age", [0, 3600])
def test_is_alive_respects_age(engine, age):
    w = WorkerService(engine, worker_id="w-age")
    w.beat()
    if age:
        with engine.begin() as conn:
            from git1c.db.models import Worker

            conn.execute(update(Worker.__table__).values(heartbeat_at=utcnow() - dt.timedelta(seconds=age)))
    assert is_alive(engine, "w-age", dt.timedelta(seconds=60)) is (age == 0)


def test_attempt_lost_on_takeover(engine):
    from git1c.db.models import JobAttempt

    job_id = queue.enqueue(engine, "sync")
    queue.claim(engine, "old", LEASE)
    _expire_lease(engine, job_id)
    queue.claim(engine, "new", LEASE)
    queue.finish(engine, job_id, "new")
    with engine.connect() as conn:
        rows = conn.execute(
            select(JobAttempt.attempt, JobAttempt.worker_id, JobAttempt.outcome)
            .where(JobAttempt.job_id == job_id)
            .order_by(JobAttempt.attempt)
        ).all()
    assert [tuple(r) for r in rows] == [(1, "old", "lost"), (2, "new", "done")]
