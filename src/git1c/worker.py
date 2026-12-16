"""Worker: heartbeat, захват заданий очереди, продление аренды, корректная остановка.

Обработчики заданий регистрируются по виду задания (``kind``). Пока у задания есть
исполнитель, фоновый поток продлевает его аренду; если продление не удалось, контекст
задания помечается как потерянный, и обработчик должен прекратить работу без изменений.

Обработчик проверяет ``ctx.should_stop`` между шагами. Если работа прервана остановкой
сервиса или отменой, обработчик вызывает ``ctx.interrupt()`` (исключение
``JobInterrupted``): при отмене задание завершается как ``cancelled``, при остановке —
возвращается в очередь без расхода попытки. При отмене и потере аренды выполняющаяся внешняя
программа (конфигуратор, ibcmd, git) останавливается сразу, не дожидаясь конца шага
(``proc.abort_when``); остановка сервиса по-прежнему ждёт конца шага.

Worker также ставит плановые опросы хранилищ (``git1c.scheduler``).

Задания выполняются в отдельных потоках-исполнителях (при ``concurrency`` > 1 у каждого свой
владелец аренды ``<id worker>/<номер>``). Основной поток отмечает heartbeat и выполняет
периодические задачи и во время долгого переноса: по heartbeat работают проверка здоровья
контейнера (``git1c worker --check``) и состояние worker в интерфейсе. Версии одного
хранилища по-прежнему обрабатываются строго последовательно: у хранилища не больше одного
задания в работе (``dedup_key``).
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import signal
import socket
import threading
import time
from collections.abc import Callable

from sqlalchemy import Engine, select, update
from sqlalchemy.exc import SQLAlchemyError

from . import __version__, failures, proc, queue, scheduler
from .db.models import Worker, utcnow

log = logging.getLogger(__name__)
# Наибольшая пауза между попытками связаться с недоступной базой данных, с.
DB_RETRY_MAX = 30.0


class JobInterrupted(Exception):
    """Обработчик прервал работу по ``should_stop``."""


class JobContext:
    def __init__(self, job: queue.Claimed, stop: threading.Event, worker_id: str = ""):
        self.job = job
        self.worker_id = worker_id
        self._stop = stop
        self.lost = threading.Event()
        self.cancelled = threading.Event()

    @property
    def should_stop(self) -> bool:
        """Прекратить работу: аренда потеряна, задание отменено или сервис останавливается."""
        return self.lost.is_set() or self.cancelled.is_set() or self._stop.is_set()

    def interrupt(self) -> None:
        raise JobInterrupted


Handler = Callable[[JobContext], None]


def default_worker_id() -> str:
    return socket.gethostname()


class WorkerService:
    def __init__(
        self,
        engine: Engine,
        *,
        worker_id: str | None = None,
        heartbeat: float = 10.0,
        poll: float = 5.0,
        lease: dt.timedelta = dt.timedelta(minutes=2),
        schedule: float | None = 30.0,
        periodic: list[Callable[[Engine], object]] | None = None,
        concurrency: int = 1,
    ):
        self.engine = engine
        self.id = worker_id or default_worker_id()
        self.heartbeat_interval = heartbeat
        self.poll_interval = poll
        self.lease = lease
        # Период постановки плановых опросов, с; None — не планировать.
        self.schedule_interval = schedule
        # Периодические задачи этого периода: расписание опросов, сканирование тома файлов.
        self.periodic = periodic if periodic is not None else [scheduler.schedule_due]
        self.handlers: dict[str, Handler] = {}
        self.stop = threading.Event()
        self.concurrency = max(1, concurrency)

    def owners(self) -> list[str]:
        """Владельцы аренды: сам worker или его исполнители ``<id>/<n>``."""
        if self.concurrency == 1:
            return [self.id]
        return [f"{self.id}/{n}" for n in range(1, self.concurrency + 1)]

    # --- heartbeat ---

    def beat(self, state: str = "running") -> None:
        now = utcnow()
        with self.engine.begin() as conn:
            changed = conn.execute(
                update(Worker.__table__)
                .where(Worker.__table__.c.id == self.id)
                .values(heartbeat_at=now, state=state, pid=os.getpid(), version=__version__)
            ).rowcount
            if changed == 0:
                conn.execute(
                    Worker.__table__.insert().values(
                        id=self.id,
                        hostname=socket.gethostname(),
                        pid=os.getpid(),
                        version=__version__,
                        started_at=now,
                        heartbeat_at=now,
                        state=state,
                    )
                )

    # --- задания ---

    def _keep_lease(self, ctx: JobContext, done: threading.Event) -> None:
        """Продлевает аренду. Если база недоступна дольше срока аренды, задание считается
        потерянным: другой исполнитель может его взять, этот прекращает изменения."""
        period = max(1.0, self.lease.total_seconds() / 3)
        last_ok = time.monotonic()
        while not done.wait(period):
            try:
                extended = queue.extend(self.engine, ctx.job.id, ctx.worker_id, self.lease)
                cancel = not ctx.cancelled.is_set() and queue.cancel_requested(self.engine, ctx.job.id)
            except SQLAlchemyError as e:
                log.warning(
                    "задание %s: база данных недоступна, аренда не продлена: %s",
                    ctx.job.id,
                    type(e).__name__,
                    extra={"job_id": ctx.job.id},
                )
                if time.monotonic() - last_ok >= self.lease.total_seconds():
                    log.warning("аренда задания %s истекла без связи с базой", ctx.job.id)
                    ctx.lost.set()
                    return
                continue
            last_ok = time.monotonic()
            if not extended:
                log.warning("аренда задания %s потеряна", ctx.job.id, extra={"job_id": ctx.job.id})
                ctx.lost.set()
                return
            if cancel:
                log.info("задание %s: запрошена отмена", ctx.job.id, extra={"job_id": ctx.job.id})
                ctx.cancelled.set()

    def run_one(self, owner: str | None = None) -> bool:
        """Берёт и выполняет одно задание от имени ``owner`` (по умолчанию — сам worker).
        ``False`` — брать нечего."""
        if not self.handlers:
            return False
        owner = owner or self.id
        job = queue.claim(self.engine, owner, self.lease, kinds=list(self.handlers))
        if job is None:
            return False
        ctx = JobContext(job, self.stop, owner)
        if queue.cancel_requested(self.engine, job.id):
            ctx.cancelled.set()
        done = threading.Event()
        keeper = threading.Thread(target=self._keep_lease, args=(ctx, done), daemon=True)
        keeper.start()
        error: str | None = None
        error_kind: str | None = None
        retryable = True
        interrupted = False
        try:
            if not ctx.should_stop:
                with proc.abort_when(lambda: ctx.cancelled.is_set() or ctx.lost.is_set()):
                    self.handlers[job.kind](ctx)
            else:
                interrupted = True
        except (JobInterrupted, proc.Interrupted):
            interrupted = True
        except Exception as e:  # обработчик сообщает об ошибке исключением
            kind = failures.classify(e)
            error_kind = kind.key
            log.exception(
                "задание %s (%s): ошибка (%s)", job.id, job.kind, kind.title, extra={"job_id": job.id}
            )
            error = f"{type(e).__name__}: {e}"
            # Неверные пароли и токены, конфликты повтором не исправляются: задание сразу failed.
            retryable = failures.retryable(e)
        finally:
            done.set()
            keeper.join()
        if ctx.lost.is_set():
            return True
        if ctx.cancelled.is_set():
            state = queue.finish(self.engine, job.id, owner, error=error, cancelled=True)
        elif interrupted:
            state = "queued" if queue.release(self.engine, job.id, owner) else None
        else:
            state = self._finish(job, error, retryable, error_kind, owner)
        log.info("задание %s (%s): %s", job.id, job.kind, state, extra={"job_id": job.id})
        return True

    def _finish(
        self,
        job: queue.Claimed,
        error: str | None,
        retryable: bool = True,
        error_kind: str | None = None,
        owner: str | None = None,
    ) -> str | None:
        return queue.finish(
            self.engine,
            job.id,
            owner or self.id,
            error=error,
            retry_after=queue.retry_delay(job.attempt) if error and retryable else None,
            error_kind=error_kind,
        )

    def schedule(self) -> None:
        for task in self.periodic:
            try:
                task(self.engine)
            except SQLAlchemyError:
                raise  # недоступная база: ожидание в цикле run()
            except Exception:  # сбой планирования не останавливает worker
                log.exception("ошибка периодической задачи %s", getattr(task, "__name__", task))

    # --- цикл ---

    def _db_backoff(self, outage: int, e: Exception, who: str = "") -> None:
        """База недоступна: ожидание с увеличивающимся интервалом вместо завершения."""
        delay = min(self.poll_interval * 2 ** min(outage - 1, 6), DB_RETRY_MAX)
        log.warning("%sбаза данных недоступна (%s), повтор через %.0f с", who, type(e).__name__, delay)
        self.stop.wait(delay)

    def run(self) -> None:
        log.info("worker %s запущен (git1c %s, исполнителей: %d)", self.id, __version__, self.concurrency)
        # Исполнители — всегда отдельные потоки: задание не должно задерживать heartbeat.
        slots = []
        for owner in self.owners():
            t = threading.Thread(target=self._slot, args=(owner,), name=f"git1c-{owner}", daemon=True)
            t.start()
            slots.append(t)
        # Первый heartbeat — в цикле: при недоступной базе worker ждёт её, а не завершается.
        last_beat, last_schedule = None, None
        outage = 0  # циклов подряд без связи с базой
        while not self.stop.is_set():
            try:
                now = utcnow()
                if self.schedule_interval is not None and (
                    last_schedule is None or (now - last_schedule).total_seconds() >= self.schedule_interval
                ):
                    self.schedule()
                    last_schedule = now
                if last_beat is None or (utcnow() - last_beat).total_seconds() >= self.heartbeat_interval:
                    self.beat()
                    last_beat = utcnow()
            except SQLAlchemyError as e:
                outage += 1
                self._db_backoff(outage, e)
                continue
            if outage:
                log.info("связь с базой данных восстановлена")
                outage = 0
            self.stop.wait(min(self.poll_interval, self.heartbeat_interval))
        for t in slots:  # исполнители завершают или возвращают в очередь текущие задания
            t.join()
        try:
            self.beat("stopped")
        except SQLAlchemyError:
            log.warning("не удалось отметить остановку worker: база данных недоступна")
        log.info("worker %s остановлен", self.id)

    def _slot(self, owner: str) -> None:
        """Цикл исполнителя: берёт и выполняет задания, пока worker не остановлен."""
        outage = 0
        while not self.stop.is_set():
            try:
                worked = self.run_one(owner)
            except SQLAlchemyError as e:
                outage += 1
                self._db_backoff(outage, e, f"{owner}: ")
                continue
            except Exception:  # сбой вне обработчика не должен останавливать исполнителя
                log.exception("исполнитель %s: непредвиденная ошибка", owner)
                worked = False
            outage = 0
            if not worked:
                self.stop.wait(self.poll_interval)

    def install_signal_handlers(self) -> None:
        def _stop(signum, _frame):
            log.info("получен сигнал %s, завершаю текущую работу", signum)
            self.stop.set()

        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
        if hasattr(signal, "SIGBREAK"):  # Windows: Ctrl+Break и остановка службы WinSW
            signal.signal(signal.SIGBREAK, _stop)


def is_alive(engine: Engine, worker_id: str, max_age: dt.timedelta) -> bool:
    """Для проверки здоровья: worker с этим идентификатором работает и недавно отметился."""
    w = Worker.__table__
    with engine.connect() as conn:
        row = conn.execute(select(w.c.state, w.c.heartbeat_at).where(w.c.id == worker_id)).first()
    if row is None or row.state != "running":
        return False
    return utcnow() - row.heartbeat_at <= max_age
