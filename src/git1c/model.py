"""Общие типы данных."""

from __future__ import annotations

import dataclasses
import datetime as dt


@dataclasses.dataclass(frozen=True)
class Label:
    """Метка версии хранилища. Дата и пользователь известны не для всех источников."""

    name: str
    comment: str = ""
    user: str = ""
    date: dt.datetime | None = None


@dataclasses.dataclass(frozen=True)
class Version:
    """Версия хранилища конфигурации.

    ``date`` — время версии так, как его хранит хранилище: без часового пояса.
    Пояс задаётся в настройках хранилища и применяется при создании коммита.
    """

    number: int
    user: str
    date: dt.datetime
    comment: str
    labels: tuple[Label, ...] = ()
    platform: str = ""
    # sha256 исходного файла для источника «каталог файлов» (ADR 0006).
    source_hash: str = ""


class Git1cError(RuntimeError):
    """Ошибка, после которой перенос нужно остановить с диагностикой.

    ``retryable`` — поможет ли повтор задания без изменения настроек или данных.
    """

    retryable = True


class ConflictError(Git1cError):
    """Удалённая ветка изменена не переносом: публикация остановлена до разбора."""

    retryable = False


class AccessError(Git1cError):
    """Нет доступа (неверный токен, пароль, права): нужен исправленный доступ."""

    retryable = False
