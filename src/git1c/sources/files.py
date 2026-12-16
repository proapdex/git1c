"""Источник версий «каталог файлов cf и cfe» (ADR 0006).

Истории в файле нет: версия появляется, когда содержимое файла (sha256) отличается от
опубликованного в последнем коммите (trailer ``Repo-Source-Hash``). Номер — следующий
после последнего опубликованного. Промежуточные замены файла, не дождавшиеся переноса,
в историю не попадают: переносится то, что лежит в каталоге в момент переноса.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import shutil
from collections.abc import Callable
from pathlib import Path
from zoneinfo import ZoneInfo

from ..exporter import file_sha256
from ..model import Git1cError, Version


@dataclasses.dataclass(frozen=True)
class UploadInfo:
    """Сведения о загрузке через API: кто загрузил и с каким комментарием."""

    author: str
    comment: str = ""


class FilesSource:
    def __init__(
        self,
        path: Path,
        *,
        timezone: ZoneInfo,
        default_author: str,
        last_hash: Callable[[], str],
        upload_info: Callable[[str], UploadInfo | None] = lambda digest: None,
    ):
        self.path = path
        self.timezone = timezone
        self.default_author = default_author
        self.last_hash = last_hash
        self.upload_info = upload_info
        self._digest: str | None = None

    def history(self, begin: int = 1) -> list[Version]:
        if not self.path.is_file():
            raise Git1cError(f"файл {self.path} не найден")
        digest = file_sha256(self.path)
        if digest == self.last_hash():
            return []
        self._digest = digest
        info = self.upload_info(digest)
        author = info.author if info else self.default_author
        comment = (
            info.comment if info else ""
        ) or f"Обновление из файла {self.path.name} (sha256 {digest[:12]})"
        # Дата версии — время появления файла (для загрузки через интерфейс — время загрузки).
        changed = dt.datetime.fromtimestamp(self.path.stat().st_mtime, dt.UTC)
        local = changed.astimezone(self.timezone).replace(tzinfo=None, microsecond=0)
        return [Version(number=begin, user=author, date=local, comment=comment, source_hash=digest)]

    def dump(self, number: int, target: Path) -> None:
        """Копирует файл; если он изменился после чтения истории — ошибка (повтор задания)."""
        shutil.copyfile(self.path, target)
        if self._digest is not None and file_sha256(target) != self._digest:
            raise Git1cError(f"файл {self.path.name} изменился во время переноса: повтор позже")
