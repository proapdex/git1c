"""Источник версий: пакетный режим конфигуратора 1С (DESIGNER) через служебную информационную базу.

Используются только команды чтения хранилища: /ConfigurationRepositoryReport и
/ConfigurationRepositoryDumpCfg. Конфигуратору нужна клиентская лицензия; служебная
база может быть файловой (/F) или серверной (/S).
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from .. import failures, proc
from ..model import Git1cError, Version
from .report import parse_report


def default_display_wrapper() -> list[str]:
    """На Linux конфигуратору нужен X-сервер; без DISPLAY используется xvfb-run."""
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        return ["xvfb-run", "-a"]
    return []


log = logging.getLogger(__name__)

# Ошибки, при которых перенос пробует следующий адрес хранилища (ADR 0011). Неверный пароль
# и зависание следующий адрес не пробуют: пароль общий, а зависание по каждому адресу
# растянуло бы задание.
NEXT_ADDRESS_KINDS = ("source_unavailable", "source_not_found")

# Сообщение конфигуратора, когда расширения с указанным именем нет в базе.
NO_EXTENSION = "Ошибка открытия расширения конфигурации"

STALL_HINT = (
    "Конфигуратор, скорее всего, ждёт ответа в окне: неверный пользователь или пароль хранилища "
    "или служебной базы, служебная база открыта другим конфигуратором."
)

# Запуски конфигуратора в одной служебной базе внутри процесса выполняются по очереди:
# параллельные задания разных хранилищ могут использовать одну служебную базу, а загрузка
# расширения-слота меняет её конфигурацию.
_infobase_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def infobase_lock(infobase: str) -> threading.Lock:
    key = infobase.strip().lower()
    with _locks_guard:
        return _infobase_locks.setdefault(key, threading.Lock())


class DesignerSource:
    def __init__(
        self,
        v8: str | Path,
        infobase: str,
        repository: str | Sequence[str],
        repository_user: str,
        repository_password: str,
        *,
        infobase_user: str = "",
        infobase_password: str = "",
        extension: str = "",
        extension_stub: Callable[[Path], None] | None = None,
        display_wrapper: Sequence[str] | None = None,
        extra_env: Mapping[str, str] | None = None,
        timeout: float = 3600,
        stall_seconds: float = 0,
    ):
        self.v8 = str(v8)
        self.infobase = infobase
        # Адреса хранилища конфигурации в порядке попыток (tcp, http(s), файл); текущий —
        # тот, по которому последний раз получен ответ.
        self.addresses = [repository] if isinstance(repository, str) else list(repository)
        if not self.addresses:
            raise Git1cError("у хранилища конфигурации нет адреса")
        self.repository = self.addresses[0]
        self.repository_user = repository_user
        self.repository_password = repository_password
        self.infobase_user = infobase_user
        self.infobase_password = infobase_password
        self.extension = extension
        # Создаёт пустое расширение (cfe) для слота в служебной базе: конфигуратор работает с
        # хранилищем расширения только через расширение, которое есть в базе.
        self.extension_stub = extension_stub
        self.display_wrapper = list(default_display_wrapper() if display_wrapper is None else display_wrapper)
        self.extra_env = dict(extra_env or {})
        self.timeout = timeout
        # Конфигуратор, который столько секунд не пишет лог и не меняет занятую память, обычно
        # ждёт ответа в невидимом окне (неверный пароль, база занята): он останавливается.
        self.stall_seconds = stall_seconds

    def _connection(self) -> list[str]:
        """``srv:<сервер>\\<база>`` — серверная база, иначе путь к каталогу файловой базы."""
        srv = self.infobase.startswith("srv:")
        conn = ["/S", self.infobase[4:]] if srv else ["/F", self.infobase]
        if self.infobase_user:
            conn += ["/N", self.infobase_user]
            if self.infobase_password:
                conn += ["/P", self.infobase_password]
        return conn

    def _run(self, command: list[str], *, repository: bool = True, watch: Sequence[Path] = ()) -> str:
        """Запуск конфигуратора; если хранилище недоступно или не найдено по адресу —
        по следующему адресу хранилища (ADR 0011)."""
        if not repository:
            return self._run_once(command, repository=False, watch=watch)
        order = [self.repository, *(a for a in self.addresses if a != self.repository)]
        for i, address in enumerate(order):
            self.repository = address
            try:
                text = self._run_once(command, watch=watch)
            except Git1cError as e:
                if i == len(order) - 1 or failures.classify(e).key not in NEXT_ADDRESS_KINDS:
                    raise
                log.warning(
                    "хранилище %s: %s; пробую %s", address, str(e).splitlines()[0][:300], order[i + 1]
                )
                continue
            if i:
                log.info("хранилище конфигурации доступно по адресу %s", address)
            return text
        raise AssertionError("недостижимо")

    def _run_once(self, command: list[str], *, repository: bool = True, watch: Sequence[Path] = ()) -> str:
        with tempfile.TemporaryDirectory(prefix="git1c-v8-") as d:
            log = Path(d) / "out.log"
            args = [
                *self.display_wrapper,
                self.v8,
                "DESIGNER",
                *self._connection(),
                *(
                    [
                        "/ConfigurationRepositoryF",
                        self.repository,
                        "/ConfigurationRepositoryN",
                        self.repository_user,
                        "/ConfigurationRepositoryP",
                        self.repository_password,
                    ]
                    if repository
                    else []
                ),
                *command,
                "/L",
                "ru",
                "/VL",
                "ru",
                "/Out",
                str(log),
                "/DisableStartupDialogs",
                "/DisableStartupMessages",
            ]
            secrets = [self.repository_password, self.infobase_password]
            with infobase_lock(self.infobase):
                stall = None
                if self.stall_seconds:
                    poll = min(5.0, self.stall_seconds / 5)
                    stall = proc.Stall(self.stall_seconds, files=[log, *watch], poll=poll)
                try:
                    res = proc.run(
                        args,
                        env=self.extra_env,
                        timeout=self.timeout,
                        secrets=secrets,
                        check=False,
                        stall=stall,
                    )
                except proc.StalledError as e:
                    raise proc.StalledError(f"{e}\n{STALL_HINT}", e.result) from None
            text = proc.mask(proc.read_text_auto(log), secrets) if log.exists() else ""
            if res.returncode != 0:
                raise Git1cError(f"конфигуратор завершился с кодом {res.returncode}: {text.strip()[-1500:]}")
            return text

    def _extension_args(self) -> list[str]:
        return ["-Extension", self.extension] if self.extension else []

    def _with_slot(self, action):
        """Выполняет действие; если в служебной базе нет расширения-слота — создаёт его и повторяет."""
        try:
            return action()
        except Git1cError as e:
            if not self.extension or self.extension_stub is None or NO_EXTENSION not in str(e):
                raise
        self.create_slot()
        return action()

    def create_slot(self) -> None:
        with tempfile.TemporaryDirectory(prefix="git1c-slot-") as d:
            stub = Path(d) / "slot.cfe"
            self.extension_stub(stub)
            # Без параметров хранилища: иначе конфигуратор подключает хранилище расширения как основное.
            self._run(["/LoadCfg", str(stub), "-Extension", self.extension], repository=False)

    def history(self, begin: int = 1) -> list[Version]:
        return self._with_slot(lambda: self._history(begin))

    def last_version(self) -> Version | None:
        """Последняя версия хранилища: отчёт только по ней (``-NBegin -1``) — быстро и для
        хранилища с тысячами версий (проверка подключения)."""
        versions = self._with_slot(lambda: self._report("-1"))
        return max(versions, key=lambda v: v.number) if versions else None

    def _history(self, begin: int) -> list[Version]:
        versions = self._report(str(begin))
        return sorted((v for v in versions if v.number >= begin), key=lambda v: v.number)

    def _report(self, begin: str) -> list[Version]:
        with tempfile.TemporaryDirectory(prefix="git1c-report-") as d:
            report = Path(d) / "report.txt"
            self._run(
                [
                    "/ConfigurationRepositoryReport",
                    str(report),
                    *self._extension_args(),
                    "-NBegin",
                    begin,
                    "-IncludeCommentLinesWithDoubleSlash",
                    "-ReportFormat",
                    "txt",
                ],
                watch=[report],
            )
            if not report.exists():
                raise Git1cError("конфигуратор не сформировал отчёт по версиям")
            return parse_report(proc.read_text_auto(report))

    def dump(self, number: int, target: Path) -> None:
        target.unlink(missing_ok=True)
        self._with_slot(
            lambda: self._run(
                # Имя файла — сразу после команды, -Extension — после него.
                ["/ConfigurationRepositoryDumpCfg", str(target), "-v", str(number), *self._extension_args()],
                watch=[target],
            )
        )
        if not target.exists() or target.stat().st_size == 0:
            raise Git1cError(f"конфигуратор не сохранил версию {number} в {target}")
