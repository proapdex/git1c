"""Проверки и правила для настроек переноса: имена веток и путей GitLab, поставщики (ADR 0004)."""

from __future__ import annotations

import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Префиксы веток и тегов, которые сервис использует сам (ADR 0004).
RESERVED_REF_PREFIXES = ("vendor/", "snapshot/")

SOURCE_KINDS = ("tool1cd", "designer")
LICENSE_KINDS = ("cluster", "license_server", "hasp", "software")
VENDOR_KINDS = ("typical", "industry", "own", "other")
SETTING_OWN_VENDOR = "own_vendor_name"
# Часовой пояс дат в веб-интерфейсе (для всех пользователей).
SETTING_UI_TIMEZONE = "ui_timezone"
DEFAULT_UI_TIMEZONE = "Europe/Moscow"
# Путь проекта сборки в группе базы (ADR 0005): проекты хранилищ его занимать не могут.
BUILD_PROJECT = "build"

_PLATFORM = re.compile(r"^\d+\.\d+\.\d+\.\d+$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+$")
_GITLAB_SEGMENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_SLUG_SEGMENT = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_REF_FORBIDDEN = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")
_EXTENSION_NAME = re.compile(r"^[A-Za-zА-Яа-яЁё_][0-9A-Za-zА-Яа-яЁё_]*$")


def check_ref_name(name: str) -> str:
    """Имя ветки по правилам ``git check-ref-format`` (упрощённо, без ``refs/``)."""
    if (
        not name
        or len(name) > 255
        or _REF_FORBIDDEN.search(name)
        or name.startswith(("-", "/"))
        or name.endswith(("/", ".", ".lock"))
        or ".." in name
        or "//" in name
        or "@{" in name
        or name == "@"
        or any(part.startswith(".") for part in name.split("/"))
    ):
        raise ValueError(f"недопустимое имя ветки: {name!r}")
    if name.startswith(RESERVED_REF_PREFIXES):
        raise ValueError(f"префиксы {', '.join(RESERVED_REF_PREFIXES)} зарезервированы сервисом")
    return name


def check_gitlab_path(path: str) -> str:
    """Путь группы или проекта GitLab: сегменты через ``/``."""
    segments = path.split("/")
    for seg in segments:
        if not _GITLAB_SEGMENT.match(seg) or seg.endswith((".", ".git", ".atom")) or len(seg) > 255:
            raise ValueError(f"недопустимый путь GitLab: {path!r}")
    return path


def check_not_reserved_project(path: str) -> str:
    if path.strip("/").lower() == BUILD_PROJECT:
        raise ValueError(f"путь проекта {BUILD_PROJECT!r} зарезервирован для проекта сборки базы")
    return path


_DROP_NAME = re.compile(r"^[^/\\\x00-\x1f<>:\"|?*]+$")


def check_drop_name(name: str, what: str = "файла") -> str:
    """Имя каталога базы или файла в каталоге файлов: одно имя без пути, не скрытое."""
    if (
        not name
        or name in (".", "..")
        or name.startswith(".")
        or not _DROP_NAME.match(name)
        or len(name) > 255
    ):
        raise ValueError(f"недопустимое имя {what}: {name!r}")
    return name


def check_timezone(name: str) -> str:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"неизвестный часовой пояс: {name!r}") from e
    return name


def check_platform_version(value: str) -> str:
    if not _PLATFORM.match(value):
        raise ValueError("версия платформы в виде 8.3.27.1936")
    return value


# --- хранилища (ADR 0011) ---

# Виды адресов хранилища в порядке попыток: при недоступности адреса — следующий.
STORAGE_ADDRESS_KINDS = ("tcp", "http", "file")
_WINDOWS_PATH = re.compile(r"^(?:[A-Za-z]:|\\\\)")


def is_windows_path(path: str) -> bool:
    """Путь Windows: буква диска, ``\\\\сервер\\ресурс`` или разделитель ``\\``."""
    return bool(_WINDOWS_PATH.match(path)) or "\\" in path


def check_storage_address(kind: str, value: str) -> str:
    """Адрес хранилища: ``tcp://сервер[:порт]``, ``http(s)://…`` или абсолютный путь каталога."""
    value = value.strip()
    if len(value) > 1024:
        raise ValueError("адрес хранилища длиннее 1024 символов")
    if kind == "tcp":
        if not re.match(r"^tcp://[^/\s]+(/[^\s]*)?$", value, re.IGNORECASE):
            raise ValueError("tcp-адрес в виде tcp://сервер или tcp://сервер:порт")
    elif kind == "http":
        if not re.match(r"^https?://[^/\s]+(/[^\s]*)?$", value, re.IGNORECASE):
            raise ValueError("http-адрес в виде http://сервер/публикация или https://…")
    elif not (value.startswith("/") or is_windows_path(value)):
        raise ValueError("файловый адрес — абсолютный путь каталога, например /depots или D:\\1C\\Хранилища")
    return value


def check_storage_name(value: str) -> str:
    """Имя хранилища конфигурации в хранилище: имя на сервере или каталог."""
    value = value.strip()
    parts = [p for p in re.split(r"[/\\]", value)]
    if (
        not value
        or len(value) > 255
        or any(p in ("", ".", "..") for p in parts)
        or re.search(r"[\x00-\x1f]", value)
    ):
        raise ValueError(f"недопустимое имя хранилища конфигурации: {value!r}")
    return value


def storage_address(kind: str, base: str, name: str) -> str:
    """Полный адрес хранилища конфигурации: адрес хранилища и имя.

    tcp и http(s) — через ``/``; файловый — через разделитель пути адреса хранилища
    (``\\`` для путей Windows, иначе ``/``). Разделитель на стыке не удваивается.
    """
    if kind == "file":
        sep = "\\" if is_windows_path(base) else "/"
        name = name.replace("/" if sep == "\\" else "\\", sep)
        return base.rstrip("/\\") + sep + name.strip("/\\")
    return base.rstrip("/") + "/" + name.strip("/")


def split_storage_address(address: str) -> tuple[str, str, str]:
    """Обратное :func:`storage_address`: (вид, адрес хранилища, имя) — по последнему сегменту."""
    address = address.strip()
    lower = address.lower()
    kind = (
        "tcp"
        if lower.startswith("tcp://")
        else "http"
        if lower.startswith(("http://", "https://"))
        else "file"
    )
    trimmed = address.rstrip("/\\")
    if kind == "file":
        cut = max(trimmed.rfind("/"), trimmed.rfind("\\"))
        base, name = trimmed[:cut], trimmed[cut + 1 :]
        if not base or (len(base) == 2 and base[1] == ":"):
            base += "\\" if is_windows_path(trimmed) else "/"
        return kind, base, name
    scheme_end = trimmed.index("://") + 3
    cut = trimmed.rfind("/")
    if cut < scheme_end:  # адрес без имени: tcp://server
        return kind, trimmed, ""
    return kind, trimmed[:cut], trimmed[cut + 1 :]


def check_email(value: str) -> str:
    if not _EMAIL.match(value) or len(value) > 255:
        raise ValueError(f"недопустимый email: {value!r}")
    return value


def check_extension_name(value: str) -> str:
    if value and (len(value) > 80 or not _EXTENSION_NAME.match(value)):
        raise ValueError("имя расширения — идентификатор 1С: буквы, цифры и _, не с цифры")
    return value


def check_slug(value: str) -> str:
    parts = value.split("/")
    if not all(_SLUG_SEGMENT.match(p) and not p.endswith((".", ".lock")) for p in parts) or ".." in value:
        raise ValueError("имя ветки поставщика: латиница в нижнем регистре, цифры, . _ - и /")
    return value


_TRANSLIT = dict(
    zip(
        "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
        [
            "a",
            "b",
            "v",
            "g",
            "d",
            "e",
            "e",
            "zh",
            "z",
            "i",
            "y",
            "k",
            "l",
            "m",
            "n",
            "o",
            "p",
            "r",
            "s",
            "t",
            "u",
            "f",
            "h",
            "ts",
            "ch",
            "sh",
            "sch",
            "",
            "y",
            "",
            "e",
            "yu",
            "ya",
        ],
        strict=True,
    )
)


def slugify(text: str) -> str:
    """Латинское имя для ветки: транслитерация, нижний регистр, разделитель ``-``."""
    out = "".join(_TRANSLIT.get(ch, ch) for ch in text.lower())
    out = re.sub(r"[^a-z0-9]+", "-", out).strip("-")
    return out or "x"


def vendor_slug(vendor_name: str, config_name: str) -> str:
    return f"{slugify(vendor_name)}/{slugify(config_name)}"


def _norm_vendor(name: str) -> str:
    # Кавычки и пробелы не важны; латинская «C» в «1C» — то же, что кириллическая «С».
    return re.sub(r"[\s\"'«»“”„]", "", name.lower()).replace("c", "с")


def default_vendor_kind(vendor_name: str, own_vendor_name: str = "") -> str:
    """Вид слоя по умолчанию: «Фирма "1С"» — типовая, своя организация — своя поставка."""
    norm = _norm_vendor(vendor_name)
    if own_vendor_name and norm == _norm_vendor(own_vendor_name):
        return "own"
    if norm == _norm_vendor('Фирма "1С"'):
        return "typical"
    return "industry"
