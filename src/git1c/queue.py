"""Очередь заданий в базе данных (ADR 0003).

Захват — атомарным ``UPDATE … RETURNING`` по заданию, которое ждёт выполнения или у
которого истекла аренда. Работает одинаково в PostgreSQL и SQLite: если два worker
выбрали одно задание, условие в ``WHERE`` проверяется повторно при записи, и второй
получает пустой результат.

Аренда продлевается исполнителем. Исполнитель, потерявший аренду (продление вернуло
``False``), прекращает работу над заданием и ничего больше не меняет.

Ограничения, которые обеспечивают уникальные столбцы (без блокировок и гонок):

- ``dedup_key`` — пока задание в очереди или выполняется, второе с тем же ключом не
  создаётся. Ключ ``repo:<id>`` даёт строго последовательную обработку хранилища.
- ``license_slot`` — задание, которому нужна лицензия, на время выполнения занимает слот
  ``<источник>:<номер>`` с номером меньше ``max_concurrent`` источника. Если два worker
  выбрали один слот, второй получает нарушение уникальности и пробует другой.

Каждый захват записывается попыткой (``job_attempts``): исполнитель, время, итог. Если
аренду перехватили, предыдущая незавершённая попытка получает итог ``lost``.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json

from sqlalchemy import Connection, Engine, and_, or_, select, update
from sqlalchemy.exc import IntegrityError

from .db.models import Job, JobAttempt, LicenseSource, utcnow

_jobs = Job.__table__
_attempts = JobAttempt.__table__
_CANDIDATES = 100


@dataclasses.dataclass(frozen=True)
class Claimed:
    id: int
    kind: str
    payload: dict
    attempt: int
    repository_id: int | None = None


def submit(
    engine: Engine,
    kind: str,
    payload: dict | None = None,
    *,
    not_before: dt.datetime | None = None,
    max_attempts: int = 5,
    repository_id: int | None = None,
    dedup_key: str | None = None,
    license_source_id: int | None = None,
) -> tuple[int, bool]:
    """Ставит задание. Возвращает ``(id, создано)``: при активном задании с тем же
    ``dedup_key`` новое не создаётся и возвращается существующее."""
    for _ in range(3):
        now = utcnow()
        try:
            with engine.begin() as conn:
                result = conn.execute(
                    _jobs.insert().values(
                        kind=kind,
                        repository_id=repository_id,
                        dedup_key=dedup_key,
                        license_source_id=license_source_id,
                        state="queued",
                        payload=json.dumps(payload or {}, ensure_ascii=False),
                        not_before=not_before or now,
                        attempts=0,
                        max_attempts=max_attempts,
                        cancel_requested=False,
                        created_at=now,
                        updated_at=now,
                    )
                )
                return int(result.inserted_primary_key[0]), True
        except IntegrityError:
            if dedup_key is None:
                raise
        with engine.connect() as conn:
            existing = conn.scalar(select(_jobs.c.id).where(_jobs.c.dedup_key == dedup_key))
        if existing is not None:
            return int(existing), False
        # Активное задание завершилось между вставкой и чтением — пробуем снова.
    raise RuntimeError(f"не удалось поставить задание с ключом {dedup_key}")


def enqueue(engine: Engine, kind: str, payload: dict | None = None, **kwargs) -> int:
    return submit(engine, kind, payload, **kwargs)[0]


def _available(now: dt.datetime, kinds: list[str] | None):
    cond = or_(
        and_(_jobs.c.state == "queued", _jobs.c.not_before <= now),
        and_(_jobs.c.state == "running", _jobs.c.lease_until < now),
    )
    if kinds is not None:
        cond = and_(cond, _jobs.c.kind.in_(kinds))
    return cond


def _license_usage(conn: Connection) -> tuple[dict[int, int], set[str]]:
    caps = dict(conn.execute(select(LicenseSource.id, LicenseSource.max_concurrent)).all())
    used = set(conn.scalars(select(_jobs.c.license_slot).where(_jobs.c.license_slot.is_not(None))))
    return caps, used


def _free_slot(source_id: int, caps: dict[int, int], used: set[str]) -> str | None:
    for n in range(caps.get(source_id, 0)):
        slot = f"{source_id}:{n}"
        if slot not in used:
            return slot
    return None


def claim(
    engine: Engine, worker_id: str, lease: dt.timedelta, *, kinds: list[str] | None = None
) -> Claimed | None:
    """Захватывает одно задание (из ``kinds``, если заданы) или возвращает ``None``.

    Задания, для которых нет свободного слота источника лицензий, пропускаются.
    """
    now = utcnow()
    available = _available(now, kinds)
    with engine.connect() as conn:
        candidates = conn.execute(
            select(_jobs.c.id, _jobs.c.license_source_id, _jobs.c.license_slot)
            .where(available)
            .order_by(_jobs.c.not_before, _jobs.c.id)
            .limit(_CANDIDATES)
        ).all()
        caps, used = _license_usage(conn) if any(c.license_source_id for c in candidates) else ({}, set())
    for cand in candidates:
        slot = cand.license_slot  # перехват задания с истёкшей арендой сохраняет его слот
        if cand.license_source_id is not None and slot is None:
            slot = _free_slot(cand.license_source_id, caps, used)
            if slot is None:
                continue
        try:
            claimed = _take(engine, cand.id, slot, worker_id, lease, available, now)
        except IntegrityError:  # слот занят параллельно другим worker
            if slot:
                used.add(slot)
            continue
        if claimed is not None:
            return claimed
    return None


def _take(engine, job_id, slot, worker_id, lease, available, now) -> Claimed | None:
    stmt = (
        update(_jobs)
        .where(_jobs.c.id == job_id, available)
        .values(
            state="running",
            lease_owner=worker_id,
            lease_until=now + lease,
            license_slot=slot,
            attempts=_jobs.c.attempts + 1,
            updated_at=now,
        )
        .returning(_jobs.c.id, _jobs.c.kind, _jobs.c.payload, _jobs.c.attempts, _jobs.c.repository_id)
    )
    with engine.begin() as conn:
        row = conn.execute(stmt).first()
        if row is None:
            return None
        conn.execute(
            update(_attempts)
            .where(_attempts.c.job_id == row.id, _attempts.c.finished_at.is_(None))
            .values(outcome="lost", finished_at=now)
        )
        conn.execute(
            _attempts.insert().values(
                job_id=row.id, attempt=row.attempts, worker_id=worker_id, started_at=now, outcome="running"
            )
        )
    return Claimed(
        id=row.id,
        kind=row.kind,
        payload=json.loads(row.payload),
        attempt=row.attempts,
        repository_id=row.repository_id,
    )


def extend(engine: Engine, job_id: int, worker_id: str, lease: dt.timedelta) -> bool:
    """Продлевает аренду. ``False`` — аренда потеряна, работу над заданием надо прекратить."""
    now = utcnow()
    stmt = (
        update(_jobs)
        .where(
            _jobs.c.id == job_id,
            _jobs.c.state == "running",
            _jobs.c.lease_owner == worker_id,
            _jobs.c.lease_until >= now,
        )
        .values(lease_until=now + lease, updated_at=now)
    )
    with engine.begin() as conn:
        return conn.execute(stmt).rowcount == 1


def cancel_requested(engine: Engine, job_id: int) -> bool:
    with engine.connect() as conn:
        return bool(conn.scalar(select(_jobs.c.cancel_requested).where(_jobs.c.id == job_id)))


def _close(conn: Connection, job_id: int, attempt: int, outcome: str, error: str | None, now) -> None:
    conn.execute(
        update(_attempts)
        .where(_attempts.c.job_id == job_id, _attempts.c.attempt == attempt)
        .values(outcome=outcome, error=error, finished_at=now)
    )


def finish(
    engine: Engine,
    job_id: int,
    worker_id: str,
    *,
    error: str | None = None,
    retry_after: dt.timedelta | None = None,
    cancelled: bool = False,
    error_kind: str | None = None,
) -> str | None:
    """Завершает задание исполнителем, который им владеет.

    Без ошибки — ``done``; ``cancelled`` — по запросу отмены. С ошибкой — повтор через
    ``retry_after``, если попытки не исчерпаны, иначе ``failed``. Возвращает новое
    состояние или ``None``, если аренда уже потеряна (тогда ничего не меняется).
    """
    now = utcnow()
    owned = and_(_jobs.c.id == job_id, _jobs.c.state == "running", _jobs.c.lease_owner == worker_id)
    with engine.begin() as conn:
        row = conn.execute(select(_jobs.c.attempts, _jobs.c.max_attempts).where(owned)).first()
        if row is None:
            return None
        final = {"finished_at": now, "dedup_key": None}
        if cancelled:
            values = {"state": "cancelled", "last_error": error} | final
            outcome = "cancelled"
        elif error is None:
            values = {"state": "done", "last_error": None} | final
            outcome = "done"
        elif row.attempts < row.max_attempts and retry_after is not None:
            values = {"state": "queued", "not_before": now + retry_after, "last_error": error}
            outcome = "error"
        else:
            values = {"state": "failed", "last_error": error} | final
            outcome = "error"
        values |= {
            "lease_owner": None,
            "lease_until": None,
            "license_slot": None,
            "updated_at": now,
            "error_kind": error_kind if error is not None else None,
        }
        changed = conn.execute(update(_jobs).where(owned).values(**values)).rowcount
        if changed == 1:
            _close(conn, job_id, row.attempts, outcome, error, now)
    return values["state"] if changed == 1 else None


def release(engine: Engine, job_id: int, worker_id: str) -> bool:
    """Возвращает прерванное задание в очередь (остановка worker). Попытка не расходуется."""
    now = utcnow()
    owned = and_(_jobs.c.id == job_id, _jobs.c.state == "running", _jobs.c.lease_owner == worker_id)
    with engine.begin() as conn:
        attempt = conn.scalar(select(_jobs.c.attempts).where(owned))
        if attempt is None:
            return False
        conn.execute(
            update(_jobs)
            .where(owned)
            .values(
                state="queued",
                not_before=now,
                max_attempts=_jobs.c.max_attempts + 1,
                lease_owner=None,
                lease_until=None,
                license_slot=None,
                updated_at=now,
            )
        )
        _close(conn, job_id, attempt, "released", None, now)
    return True


def cancel(engine: Engine, job_id: int) -> str | None:
    """Отменяет задание: ожидающее — сразу, выполняемое — запросом исполнителю.

    Возвращает ``cancelled``, ``cancelling`` (исполнитель остановится сам), текущее
    состояние уже завершённого задания или ``None``, если задания нет.
    """
    now = utcnow()
    with engine.begin() as conn:
        state = conn.scalar(select(_jobs.c.state).where(_jobs.c.id == job_id))
        if state == "queued":
            conn.execute(
                update(_jobs)
                .where(_jobs.c.id == job_id, _jobs.c.state == "queued")
                .values(state="cancelled", finished_at=now, dedup_key=None, updated_at=now)
            )
            return "cancelled"
        if state == "running":
            conn.execute(
                update(_jobs).where(_jobs.c.id == job_id).values(cancel_requested=True, updated_at=now)
            )
            return "cancelling"
        return state


def set_result(engine: Engine, job_id: int, worker_id: str, result: dict) -> bool:
    """Записывает итог выполняемого задания (пока исполнитель владеет им)."""
    with engine.begin() as conn:
        changed = conn.execute(
            _jobs.update()
            .where(_jobs.c.id == job_id, _jobs.c.state == "running", _jobs.c.lease_owner == worker_id)
            .values(result=json.dumps(result, ensure_ascii=False), updated_at=utcnow())
        ).rowcount
    return changed == 1


def retry_delay(attempt: int, base: float = 30.0, cap: float = 3600.0) -> dt.timedelta:
    """Увеличивающийся интервал повтора: 30 с, 60 с, 120 с … не больше часа."""
    return dt.timedelta(seconds=min(cap, base * 2 ** max(0, attempt - 1)))
