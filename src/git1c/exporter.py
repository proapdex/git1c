"""Выгрузка конфигурации в файлы утилитой ibcmd через файловую служебную базу.

Порядок: ``ibcmd config load <cf>`` в служебную базу, затем ``ibcmd config export``.
Если в каталоге выгрузки есть ConfigDumpInfo.xml, выполняется инкрементальная
выгрузка (``--sync``); при её ошибке каталог очищается и выполняется полная выгрузка.

``config export --file`` не используется: с ``--sync`` он несовместим, а в испытаниях
на 8.3.27.1936 часть запусков завершалась аварийно или давала неполный результат.
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

from . import proc
from .model import Git1cError

DUMP_INFO = "ConfigDumpInfo.xml"
# Ответы ``config load``, если в базе конфигурация на поддержке с запрещёнными изменениями:
# такую конфигурацию платформа заменить не даёт (8.3.10+), поэтому база создаётся заново.
# Второй — при загрузке cf поставщика (Ext/ParentConfigurations) поверх его прошлого выпуска.
SUPPORT_LOCKED = (
    "требуется разблокировать все объекты",
    "на поддержке без возможности редактирования",
)
# Техническое имя, под которым расширение загружается в служебную базу.
EXTENSION_SLOT = "git1c"


def ibcmd_base(db: Path) -> list[str]:
    """Параметры служебной файловой базы ibcmd: каталог базы и свой каталог данных сервера.

    Без ``--data`` ibcmd использует общий каталог данных по умолчанию, и одновременные
    запуски для разных баз завершаются ошибкой «Ошибка блокировки каталога данных сервера».
    """
    return [f"--db-path={db}", f"--data={db.with_name(db.name + '.data')}"]


def extension_stub(ibcmd: str | Path, name: str, prefix: str, env: Mapping[str, str], timeout: float = 600):
    """Функция, создающая пустое расширение ``name`` (cfe) через ibcmd — без лицензии."""

    def make(target: Path) -> None:
        with tempfile.TemporaryDirectory(prefix="git1c-stub-") as d:
            db = ibcmd_base(Path(d) / "ib")
            for args in (
                ("infobase", "create"),
                ("infobase", "config", "extension", "create", f"--name={name}", f"--name-prefix={prefix}"),
                ("infobase", "config", "save", f"--extension={name}", str(target)),
            ):
                proc.run([str(ibcmd), *args, *db], env=env, timeout=timeout)

    return make


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class Exporter(Protocol):
    def export(self, cf: Path, target: Path) -> str:
        """Выгружает конфигурацию из ``cf`` в каталог ``target``; возвращает "full" или "sync"."""
        ...


class IbcmdExporter:
    def __init__(
        self,
        ibcmd: str | Path,
        infobase_dir: Path,
        *,
        extra_env: Mapping[str, str] | None = None,
        timeout: float = 3600,
        extension: bool = False,
        base_cf: Path | None = None,
    ):
        self.ibcmd = str(ibcmd)
        self.infobase_dir = infobase_dir
        self.extra_env = dict(extra_env or {})
        self.timeout = timeout
        # Расширение загружается под техническим именем: внутреннее имя попадает в выгрузку
        # (Configuration.xml) и не зависит от имени файла.
        self.extension = extension
        # Основная конфигурация, на которую рассчитано расширение (заимствованные объекты).
        self.base_cf = base_cf

    def _ibcmd(self, *args: str, check: bool = True) -> proc.Result:
        return proc.run(
            [self.ibcmd, *args, *ibcmd_base(self.infobase_dir)],
            env=self.extra_env,
            timeout=self.timeout,
            check=check,
        )

    def ensure_infobase(self) -> None:
        if not (self.infobase_dir / "1Cv8.1CD").exists():
            self.infobase_dir.mkdir(parents=True, exist_ok=True)
            self._ibcmd("infobase", "create")

    def recreate_infobase(self) -> None:
        """Удаляет служебную базу (и её каталог данных сервера) и создаёт пустую."""
        for path in (self.infobase_dir, self.infobase_dir.with_name(self.infobase_dir.name + ".data")):
            shutil.rmtree(path, ignore_errors=True)
        self.ensure_infobase()

    def _load(self, *args: str, reload_base: bool = False) -> None:
        """``config load``; конфигурацию на поддержке (типовую) поверх прежней загрузить нельзя —
        тогда база пересоздаётся и загрузка повторяется один раз (для расширения — вместе
        с основной конфигурацией)."""
        try:
            self._ibcmd("config", "load", *args)
        except proc.CommandError as e:
            if not any(marker in str(e).lower() for marker in SUPPORT_LOCKED):
                raise
            self.recreate_infobase()
            if reload_base:
                self._load_base(retry=False)
            self._ibcmd("config", "load", *args)

    def _load_base(self, *, retry: bool = True) -> None:
        """Загружает основную конфигурацию для расширения, если она изменилась с прошлого раза."""
        if self.base_cf is None or not self.base_cf.exists():
            return
        marker = self.infobase_dir / "git1c-base.sha256"
        digest = file_sha256(self.base_cf)
        if marker.exists() and marker.read_text().strip() == digest:
            return
        if retry:
            self._load(str(self.base_cf))
        else:
            self._ibcmd("config", "load", str(self.base_cf))
        marker.write_text(digest + "\n")

    def export(self, cf: Path, target: Path) -> str:
        self.ensure_infobase()
        ext = [f"--extension={EXTENSION_SLOT}"] if self.extension else []
        if self.extension:
            self._load_base()
        self._load(*ext, str(cf), reload_base=self.extension)
        if (target / DUMP_INFO).exists():
            res = self._ibcmd("config", "export", *ext, "--sync", str(target), check=False)
            if res.returncode == 0 and "[ERROR]" not in res.output:
                return "sync"
        if target.exists():
            shutil.rmtree(target)
        self._ibcmd("config", "export", *ext, str(target))
        if not (target / DUMP_INFO).exists():
            raise Git1cError(f"полная выгрузка завершилась без {DUMP_INFO}")
        return "full"
