"""Расписание опросов хранилищ.

Опрос активного хранилища ставится, когда с завершения последнего опроса прошёл его
интервал (или опросов ещё не было). Пока задание хранилища в очереди или выполняется,
новое не ставится (``dedup_key``), поэтому планировщик можно запускать в нескольких
worker одновременно.
"""

from __future__ import annotations

import datetime as dt
import logging

from sqlalchemy import Engine, func, select

from . import queue
from .db.models import Job, Repository, ServiceInfobase, utcnow

log = logging.getLogger(__name__)

SYNC = "sync"


def repository_key(repository_id: int) -> str:
    return f"repo:{repository_id}"


def submit_sync(engine: Engine, repo: Repository | object, *, manual: bool = False) -> tuple[int, bool]:
    """Ставит опрос хранилища (``repo`` — хранилище или строка с полями id, source_kind,
    license_source_id; источник лицензий — служебной базы)."""
    license_source = repo.license_source_id if repo.source_kind == "designer" else None
    return queue.submit(
        engine,
        SYNC,
        {"repository_id": repo.id, "manual": manual},
        repository_id=repo.id,
        dedup_key=repository_key(repo.id),
        license_source_id=license_source,
    )


def schedule_due(engine: Engine, now: dt.datetime | None = None) -> list[int]:
    """Ставит опросы хранилищ, у которых подошёл срок. Возвращает id новых заданий."""
    now = now or utcnow()
    r, j, ib = Repository.__table__, Job.__table__, ServiceInfobase.__table__
    with engine.connect() as conn:
        repos = conn.execute(
            # Каталог файлов опрашивает сканер тома (git1c.drops), а не расписание.
            # Источник лицензий — у служебной базы хранилища (ADR 0008).
            select(r.c.id, r.c.source_kind, ib.c.license_source_id, r.c.poll_interval_minutes)
            .select_from(r.outerjoin(ib, r.c.service_infobase_id == ib.c.id))
            .where(r.c.active.is_(True), r.c.source_kind != "files")
        ).all()
        busy = set(conn.scalars(select(j.c.dedup_key).where(j.c.dedup_key.is_not(None))))
        last = dict(
            conn.execute(
                select(j.c.repository_id, func.max(j.c.finished_at))
                .where(j.c.kind == SYNC, j.c.repository_id.is_not(None))
                .group_by(j.c.repository_id)
            ).all()
        )
    created = []
    for repo in repos:
        if repository_key(repo.id) in busy:
            continue
        finished = last.get(repo.id)
        if finished is not None and finished + dt.timedelta(minutes=repo.poll_interval_minutes) > now:
            continue
        job_id, new = submit_sync(engine, repo)
        if new:
            created.append(job_id)
            log.info("поставлен опрос хранилища %s", repo.id, extra={"job_id": job_id})
    return created
