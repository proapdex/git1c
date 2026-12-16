"""Интерфейс источника версий."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from ..model import Version


class VersionSource(Protocol):
    """Источник версий хранилища: история и содержимое конкретной версии."""

    def history(self, begin: int = 1) -> list[Version]:
        """Версии с номером ``begin`` и больше, по возрастанию номера."""
        ...

    def dump(self, number: int, target: Path) -> None:
        """Сохраняет версию ``number`` в файл конфигурации (cf) или расширения (cfe)."""
        ...
