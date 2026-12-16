"""Запуск внешних программ: без shell, с тайм-аутом, завершением дерева процессов и маскированием."""

from __future__ import annotations

import contextlib
import dataclasses
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from pathlib import Path

from .model import Git1cError

MASK = "***"

# Проверка «прервать выполняющуюся программу» для текущего потока (отмена задания).
_abort: ContextVar[Callable[[], bool] | None] = ContextVar("git1c_proc_abort", default=None)
ABORT_POLL = 1.0  # с: как часто проверяется прерывание


class Interrupted(BaseException):
    """Программа остановлена по запросу прерывания (:func:`abort_when`).

    Наследует ``BaseException``, как ``KeyboardInterrupt``: обработчики ошибок программ
    (повторы, переход к другому адресу, полная выгрузка вместо инкрементальной) его не
    перехватывают, и прерывание доходит до исполнителя задания.
    """


@contextlib.contextmanager
def abort_when(check: Callable[[], bool]) -> Iterator[None]:
    """Внутри блока внешние программы останавливаются (с дочерними процессами), как только
    ``check()`` вернёт истину, а :func:`run` бросает :class:`Interrupted`; новые не запускаются."""
    token = _abort.set(check)
    try:
        yield
    finally:
        _abort.reset(token)


@dataclasses.dataclass
class Result:
    args: list[str]
    returncode: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        return self.stdout + self.stderr


class CommandError(Git1cError):
    def __init__(self, message: str, result: Result | None = None):
        super().__init__(message)
        self.result = result


def mask(text: str, secrets: Iterable[str]) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, MASK)
    return text


class StalledError(CommandError):
    """Программа не подаёт признаков работы: не меняются ни её файлы, ни занятая память."""


@dataclasses.dataclass
class Stall:
    """Признаки зависания: за ``seconds`` секунд не изменились ни файлы ``files`` (размер и
    время изменения), ни память группы процессов (больше чем на ``memory_step`` байт).

    Зависанием считается только совпадение обоих условий: программа, которая молча считает
    (меняется память) или пишет лог, работает. Память читается из /proc (Linux); где её не
    прочитать, зависание не определяется и действует только общий тайм-аут.
    """

    seconds: float
    files: Sequence[Path] = ()
    memory_step: int = 1 << 20
    poll: float = 5.0


def _group_rss(pgid: int) -> int | None:
    """Резидентная память всех процессов группы, байт; None — не прочитать (не Linux)."""
    proc_dir = Path("/proc")
    if not sys.platform.startswith("linux") or not proc_dir.is_dir():
        return None
    page = os.sysconf("SC_PAGE_SIZE")
    total = 0
    for entry in proc_dir.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        # Поля после «(имя)»: state ppid pgrp … rss — 24-е поле stat (индекс 21 после имени).
        fields = stat[stat.rfind(")") + 2 :].split()
        if len(fields) > 21 and int(fields[2]) == pgid:
            total += int(fields[21]) * page
    return total


def _files_state(files: Sequence[Path]) -> tuple:
    state = []
    for f in files:
        try:
            st = f.stat()
            state.append((st.st_size, st.st_mtime_ns))
        except OSError:
            state.append(None)
    return tuple(state)


class _Watch:
    def __init__(self, stall: Stall, pgid: int):
        self.stall, self.pgid = stall, pgid
        self.files = _files_state(stall.files)
        self.memory = _group_rss(pgid)
        self.since = time.monotonic()

    def stalled(self) -> bool:
        files, memory = _files_state(self.stall.files), _group_rss(self.pgid)
        if memory is None or self.memory is None:
            return False
        moved = files != self.files or abs(memory - self.memory) >= self.stall.memory_step
        if moved:
            self.files, self.memory, self.since = files, memory, time.monotonic()
            return False
        return time.monotonic() - self.since >= self.stall.seconds


def _kill_tree(p: subprocess.Popen) -> None:
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(p.pid)],  # noqa: S607
            capture_output=True,
            check=False,
        )
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)


def run(
    args: Sequence[str | os.PathLike],
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float | None = None,
    secrets: Iterable[str] = (),
    input_text: str | None = None,
    check: bool = True,
    stall: Stall | None = None,
) -> Result:
    """Выполняет команду и возвращает результат с замаскированными секретами.

    Процесс запускается в отдельной группе (POSIX) или группе процессов (Windows),
    чтобы по тайм-ауту завершить и его дочерние процессы (например, xvfb-run → 1cv8).
    С ``stall`` процесс завершается раньше тайм-аута, если перестал подавать признаки работы
    (см. :class:`Stall`), — с ошибкой :class:`StalledError`. Внутри :func:`abort_when` процесс
    останавливается по запросу прерывания — :class:`Interrupted`.
    """
    secrets = [s for s in secrets if s]
    argv = [os.fspath(a) for a in args]
    shown = [mask(a, secrets) for a in argv]
    abort = _abort.get()
    if abort is not None and abort():
        raise Interrupted(f"прервано до запуска: {shown[0]}")
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    full_env = None if env is None else {**os.environ, **env}
    try:
        p = subprocess.Popen(
            argv,
            env=full_env,
            cwd=cwd,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **kwargs,
        )
    except OSError as e:
        raise CommandError(f"не удалось запустить {shown[0]}: {e}") from e
    deadline = None if timeout is None else time.monotonic() + timeout
    watch = _Watch(stall, p.pid) if stall and stall.seconds > 0 and sys.platform != "win32" else None
    pending = input_text
    while True:
        wait = None if deadline is None else max(deadline - time.monotonic(), 0)
        if watch is not None:
            wait = watch.stall.poll if wait is None else min(wait, watch.stall.poll)
        if abort is not None:
            wait = ABORT_POLL if wait is None else min(wait, ABORT_POLL)
        try:
            out, err = p.communicate(pending, timeout=wait)
            break
        except subprocess.TimeoutExpired:
            pending = None  # ввод уже передан; повторный communicate продолжает чтение
            if abort is not None and abort():
                _kill_tree(p)
                p.communicate()
                raise Interrupted(f"программа остановлена по запросу прерывания: {' '.join(shown)}") from None
            if deadline is not None and time.monotonic() >= deadline:
                error, message = CommandError, f"тайм-аут {timeout} с"
            elif watch is not None and watch.stalled():
                error = StalledError
                message = (
                    f"нет признаков работы {watch.stall.seconds:g} с "
                    "(не меняются ни лог, ни занятая память), программа остановлена"
                )
            else:
                continue
        _kill_tree(p)
        out, err = p.communicate()
        res = Result(shown, -1, mask(out, secrets), mask(err, secrets))
        raise error(f"{message}: {' '.join(shown)}", res) from None
    res = Result(shown, p.returncode, mask(out, secrets), mask(err, secrets))
    if check and p.returncode != 0:
        tail = res.output[-2000:]
        raise CommandError(f"код {p.returncode}: {' '.join(shown)}\n{tail}", res)
    return res


def read_text_auto(path: Path) -> str:
    """Читает текстовый файл платформы: UTF-8 (с BOM или без), иначе cp1251."""
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1251", errors="replace")
