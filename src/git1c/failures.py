"""Виды сбоев: что случилось, поможет ли повтор и что сделать администратору.

Вид ошибки задания определяется по типу исключения и по тексту ошибки внешней программы
(конфигуратор, git, tool1cd, ibcmd). Вид записывается в ``jobs.error_kind`` и показывается
в интерфейсе вместо технического текста; полный текст остаётся в ``last_error``.

Повтор задания имеет смысл, если причина может пройти сама: недоступна сеть или сервер,
нет свободной лицензии, кончилось место (его освободят). Не повторяются ошибки, которые
исправляются только изменением настроек: неверный пароль или токен, неверный адрес,
посторонние коммиты в ветке.
"""

from __future__ import annotations

import dataclasses
import errno
import shutil
from pathlib import Path

from sqlalchemy.exc import DBAPIError, OperationalError

from .model import Git1cError


@dataclasses.dataclass(frozen=True)
class Kind:
    key: str
    title: str
    hint: str
    retryable: bool


KINDS = {
    k.key: k
    for k in (
        Kind(
            "gitlab_unavailable",
            "Нет связи с GitLab",
            "GitLab недоступен или не отвечает. Перенос повторится сам; если ошибка не проходит, "
            "проверьте адрес подключения и сеть до GitLab.",
            True,
        ),
        Kind(
            "gitlab_access",
            "Нет доступа к GitLab",
            "GitLab отклонил токен или у него нет прав. Замените токен в подключении GitLab "
            "и запустите перенос.",
            False,
        ),
        Kind(
            "conflict",
            "Ветка в GitLab изменена не переносом",
            "В ветке есть посторонние коммиты. Публикация остановлена, чтобы их не потерять: "
            "перенесите их в другую ветку и верните ветку к последнему коммиту переноса.",
            False,
        ),
        Kind(
            "push_too_large",
            "Превышен лимит размера push в GitLab",
            "GitLab отклонил публикацию по размеру, в том числе при загрузке частями. Увеличьте "
            "Maximum push size (Admin → Settings → General → Account and limit) и лимит тела запроса "
            "прокси перед GitLab (client_max_body_size в nginx) и запустите перенос.",
            False,
        ),
        Kind(
            "source_unavailable",
            "Нет связи с хранилищем 1С",
            "Сервер хранилища недоступен или вернул неклассифицированную ошибку. Перенос "
            "повторится сам; если ошибка не проходит, проверьте сервер хранилища.",
            True,
        ),
        Kind(
            "source_auth",
            "Неверный пользователь или пароль хранилища",
            "Проверьте пользователя и пароль хранилища в настройках и запустите перенос.",
            False,
        ),
        Kind(
            "source_not_found",
            "Хранилище не найдено",
            "Проверьте адрес хранилища или путь к копии каталога хранилища.",
            False,
        ),
        Kind(
            "infobase",
            "Нет связи со служебной базой",
            "Служебная база конфигуратора недоступна. Перенос повторится сам; если ошибка не "
            "проходит, проверьте сервер 1С и параметры служебной базы.",
            True,
        ),
        Kind(
            "license",
            "Нет лицензии 1С",
            "Конфигуратор не получил лицензию. Перенос повторится сам; проверьте ключ или сервер "
            "лицензирования и число одновременных запусков в источнике лицензий.",
            True,
        ),
        Kind(
            "timeout",
            "Превышено время выполнения",
            "Внешняя программа не завершилась вовремя и была остановлена. Перенос повторится; "
            "для больших конфигураций увеличьте GIT1C_TOOL_TIMEOUT.",
            True,
        ),
        Kind(
            "stalled",
            "Конфигуратор не отвечает",
            "Конфигуратор не писал лог и не менял занятую память GIT1C_TOOL_IDLE_TIMEOUT секунд и был "
            "остановлен. Обычно он ждёт ответа в окне: проверьте пользователя и пароль хранилища и "
            "служебной базы, не открыта ли служебная база другим конфигуратором, и нажмите «Проверить "
            "подключение». Перенос повторится.",
            True,
        ),
        Kind(
            "disk",
            "Мало места на диске",
            "Освободите место в каталоге данных сервиса (GIT1C_DATA_DIR) или расширьте диск. "
            "Перенос повторится сам.",
            True,
        ),
        Kind(
            "database",
            "Нет связи с базой данных сервиса",
            "База данных сервиса недоступна. Задание повторится, когда связь восстановится.",
            True,
        ),
        Kind(
            "settings",
            "Ошибка настроек",
            "Исправьте настройки по тексту ошибки и запустите перенос.",
            False,
        ),
        Kind("other", "Ошибка", "Подробности — в тексте ошибки. Перенос повторится.", True),
    )
}

# Признаки в тексте ошибки, по порядку проверки (нижний регистр).
_MARKERS: list[tuple[str, tuple[str, ...]]] = [
    ("disk", ("no space left on device", "недостаточно места на диске", "disk quota exceeded")),
    ("stalled", ("нет признаков работы",)),
    ("push_too_large", ("pack exceeds maximum allowed size", "the requested url returned error: 413")),
    ("timeout", ("тайм-аут ",)),
    (
        "source_auth",
        ("authentication error", "ошибка аутентификации", "неправильное имя пользователя или пароль"),
    ),
    (
        "source_not_found",
        ("configuration repository not found", "хранилище конфигурации по адресу", "\nне обнаружено."),
    ),
    (
        "license",
        (
            "license not found",
            "не обнаружено свободной лицензии",
            "лицензия не обнаружена",
            "нет свободной лицензии",
        ),
    ),
    (
        "source_unavailable",
        (
            "неклассифицированная ошибка работы с хранилищем",
            "unknown error working with the configuration repository",
            "сервер хранилища конфигурации недоступен",
        ),
    ),
    (
        "infobase",
        ("ошибка при выполнении операции с информационной базой", "error performing operation with infobase"),
    ),
    (
        "gitlab_unavailable",
        (
            "could not resolve host",
            "failed to connect",
            "connection refused",
            "connection timed out",
            "operation timed out",
            "the remote end hung up unexpectedly",
            "the requested url returned error: 502",
            "the requested url returned error: 503",
            "the requested url returned error: 504",
        ),
    ),
]


def classify(exc: BaseException) -> Kind:
    """Вид сбоя по исключению."""
    explicit = getattr(exc, "kind", None)
    if isinstance(explicit, str) and explicit in KINDS:
        return KINDS[explicit]
    if isinstance(exc, (OperationalError, DBAPIError)):
        return KINDS["database"]
    if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
        return KINDS["disk"]
    from .gitlab import GitlabError
    from .model import AccessError, ConflictError

    if isinstance(exc, ConflictError):
        return KINDS["conflict"]
    if isinstance(exc, AccessError):
        return KINDS["gitlab_access"]
    if isinstance(exc, GitlabError):
        if exc.status in (401, 403):
            return KINDS["gitlab_access"]
        if exc.status is None or exc.status >= 500 or exc.status == 429:
            return KINDS["gitlab_unavailable"]
        return KINDS["other"] if exc.retryable else KINDS["settings"]
    text = _text(exc).lower()
    for key, markers in _MARKERS:
        if any(m in text for m in markers):
            return KINDS[key]
    if type(exc).__name__ == "InvalidToken":
        return KINDS["settings"]
    if isinstance(exc, Git1cError) and not exc.retryable:
        return KINDS["settings"]
    return KINDS["other"]


def retryable(exc: BaseException) -> bool:
    """Поможет ли повтор: явный признак исключения важнее вида."""
    kind = classify(exc)
    explicit = getattr(exc, "retryable", None)
    if explicit is False:
        return False
    return kind.retryable


def _text(exc: BaseException) -> str:
    parts = [str(exc)]
    result = getattr(exc, "result", None)
    if result is not None:
        parts.append(getattr(result, "output", "") or "")
    return "\n".join(parts)


class DiskSpaceError(Git1cError):
    kind = "disk"


class SettingsError(Git1cError):
    kind = "settings"
    retryable = False


def check_free_space(path: Path, min_mb: int) -> None:
    """Перед переносом: на диске каталога данных не меньше ``min_mb`` МБ свободно."""
    if min_mb <= 0:
        return
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    free = shutil.disk_usage(probe).free // (1024 * 1024)
    if free < min_mb:
        raise DiskSpaceError(f"свободно {free} МБ в {path}, нужно не меньше {min_mb} МБ (GIT1C_MIN_FREE_MB)")
