"""Представление данных в интерфейсе: словарь состояний, даты, числа, размеры.

Правила — «Правила интерфейсов», разделы 8 и 10: единый словарь состояний с постоянными
цветами; дата ``30.11.2026 14:05``; длительность ``2 мин 46 с``; числа с пробелом между
разрядами; размеры ``1,2 ГБ``.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jinja2 import pass_context
from markupsafe import Markup, escape

NBSP = " "


@dataclasses.dataclass(frozen=True)
class Status:
    key: str
    label: str
    tone: str  # neutral, info, success, warning, danger, disabled
    icon: str
    hint: str = ""


STATUSES = {
    "new": Status("new", "Не переносилось", "neutral", "circle-dot"),
    "queued": Status("queued", "В очереди", "neutral", "clock"),
    "running": Status("running", "Выполняется", "info", "loader-circle"),
    "cancelling": Status("cancelling", "Отменяется", "info", "loader-circle"),
    "retry": Status("retry", "Повтор", "warning", "triangle-alert"),
    "behind": Status("behind", "Есть новые версии", "warning", "triangle-alert"),
    "ok": Status("ok", "Перенесено", "success", "circle-check"),
    "done": Status("done", "Выполнено", "success", "circle-check"),
    "error": Status("error", "Ошибка", "danger", "circle-x"),
    "failed": Status("failed", "Ошибка", "danger", "circle-x"),
    "cancelled": Status("cancelled", "Отменено", "disabled", "ban"),
    "disabled": Status("disabled", "Отключено", "disabled", "circle-pause"),
}

# Состояния заданий очереди → статус словаря.
JOB_STATES = {
    "queued": "queued",
    "running": "running",
    "done": "done",
    "failed": "failed",
    "cancelled": "cancelled",
}

JOB_KINDS = {"sync": "Перенос", "snapshot": "Снимок базы", "check": "Проверка подключения"}
SOURCE_KINDS = {"tool1cd": "Копия каталога (tool1cd)", "designer": "Конфигуратор", "files": "Каталог файлов"}
LICENSE_KINDS = {
    "cluster": "Кластер серверов",
    "license_server": "Сервер лицензирования",
    "hasp": "Ключ HASP",
    "software": "Программная лицензия",
}
VENDOR_KINDS = {"typical": "Типовая", "industry": "Отраслевая", "own": "Своя поставка", "other": "Прочее"}
ACTIVE_JOB = ("queued", "running")
DROP_STATES = {
    "discovered": Status("discovered", "Ждёт подтверждения", "warning", "clock"),
    "confirmed": Status("confirmed", "Подтверждён", "success", "circle-check"),
    "ignored": Status("ignored", "Пропущен", "disabled", "ban"),
    "missing": Status("missing", "Файла нет", "danger", "circle-x"),
}


def job_status(job: Any) -> Status:
    if job.state == "running" and job.cancel_requested:
        return STATUSES["cancelling"]
    if job.state == "queued" and job.attempts and job.last_error:
        return STATUSES["retry"]
    return STATUSES[JOB_STATES.get(job.state, "queued")]


ATTEMPT_STATUSES = {
    "running": STATUSES["running"],
    "done": STATUSES["done"],
    "error": STATUSES["failed"],
    "cancelled": STATUSES["cancelled"],
    "lost": Status("lost", "Исполнитель пропал", "warning", "triangle-alert"),
    "released": Status("released", "Возвращено в очередь", "neutral", "refresh-cw"),
}


def attempt_status(outcome: str) -> Status:
    return ATTEMPT_STATUSES.get(outcome, Status(outcome, outcome, "neutral", "circle-dot"))


def repo_status(active: bool, job: Any | None, state: Any) -> Status:
    """Состояние хранилища: отключено, задание (в очереди, выполняется, ошибка) или итог."""
    if not active:
        return STATUSES["disabled"]
    if job is not None and job.state in ACTIVE_JOB:
        return job_status(job)
    if job is not None and job.state == "failed":
        return STATUSES["error"]
    if state.discovered is None and state.pushed is None:
        return STATUSES["new"]
    if state.discovered is not None and (state.pushed or 0) < state.discovered:
        return STATUSES["behind"]
    return STATUSES["ok"]


# --- числа, размеры, длительности ---


def number(value: int | None) -> str:
    if value is None:
        return "—"
    return f"{value:,}".replace(",", NBSP)


def size(value: int | None) -> str:
    if value is None:
        return "—"
    units = ["байт", "КБ", "МБ", "ГБ", "ТБ"]
    v, i = float(value), 0
    while v >= 1024 and i < len(units) - 1:
        v, i = v / 1024, i + 1
    text = f"{int(v)}" if i == 0 else f"{v:.1f}".replace(".", ",")
    return f"{text}{NBSP}{units[i]}"


def duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = round(seconds)
    if s < 60:
        return f"{s}{NBSP}с"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}{NBSP}мин {s}{NBSP}с"
    h, m = divmod(m, 60)
    return f"{h}{NBSP}ч {m}{NBSP}мин"


def between(start: dt.datetime | None, end: dt.datetime | None) -> str:
    if start is None or end is None:
        return "—"
    return duration((end - start).total_seconds())


# --- дата и время ---


def _utc(value: dt.datetime) -> dt.datetime:
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


def fmt(value: dt.datetime, seconds: bool = False) -> str:
    return value.strftime("%d.%m.%Y %H:%M:%S" if seconds else "%d.%m.%Y %H:%M")


def relative_text(value: dt.datetime, now: dt.datetime | None = None) -> str:
    """«5 мин назад» — так же, как скрипт страницы (app.js, relative)."""
    diff = ((now or dt.datetime.now(dt.UTC)) - _utc(value)).total_seconds()
    future, diff = diff < 0, abs(diff)
    if diff < 45:
        return "через несколько секунд" if future else "только что"
    if diff < 3600:
        text = f"{round(diff / 60)} мин"
    elif diff < 86400:
        text = f"{round(diff / 3600)} ч"
    elif diff < 86400 * 30:
        text = f"{round(diff / 86400)} дн"
    else:
        return ""
    return f"через {text}" if future else f"{text} назад"


@pass_context
def local_time(ctx, value: dt.datetime | None, seconds: bool = False, relative: bool = False) -> Markup:
    """Момент времени (UTC в базе) в часовом поясе интерфейса из настроек сервиса (``ui_tz``
    в контексте шаблона). Сервер выводит готовое время, при ``relative`` — «5 мин назад»
    (скрипт страницы только обновляет его со временем) — от кэша браузера и JavaScript время
    не зависит, и после автообновления части страницы вид не меняется."""
    if value is None:
        return Markup("—")
    u = _utc(value)
    tz = ctx.get("ui_tz") or "UTC"
    try:
        local = u.astimezone(ZoneInfo(tz))
    except (ZoneInfoNotFoundError, ValueError):
        tz, local = "UTC", u
    iso = u.isoformat().replace("+00:00", "Z")
    attrs = ' data-local="rel"' if relative else (' data-local="sec"' if seconds else ' data-local=""')
    title = f"{fmt(local, True)} ({tz})"
    text = (relative_text(u) if relative else "") or fmt(local, seconds)
    return Markup(  # noqa: S704
        f'<time datetime="{iso}"{attrs} title="{escape(title)}">{escape(text)}</time>'
    )


def zoned_time(value: dt.datetime | None, tz: str) -> Markup:
    """Время со своим поясом (время версии хранилища): показывается с поясом."""
    if value is None:
        return Markup("—")
    return Markup(f'{escape(fmt(value))} <span class="muted">({escape(tz)})</span>')  # noqa: S704


# --- идентификаторы ---


def ident(value: str | int | None, length: int = 8) -> Markup:
    """Идентификатор моноширинным шрифтом, сокращённо; полное значение — в подсказке
    и копируется по нажатию."""
    if value in (None, ""):
        return Markup("—")
    full = str(value)
    short = full if len(full) <= length + 1 else full[:length]
    # Значения экранированы.
    return Markup(  # noqa: S704
        f'<button type="button" class="ident" data-copy="{escape(full)}" title="{escape(full)}"'
        f' aria-label="Скопировать {escape(full)}">{escape(short)}</button>'
    )


def first_line(text: str | None, limit: int = 120) -> str:
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return line if len(line) <= limit else line[: limit - 1] + "…"


FILTERS = {
    "number": number,
    "size": size,
    "duration": duration,
    "local_time": local_time,
    "zoned_time": zoned_time,
    "ident": ident,
    "first_line": first_line,
}


def failure(job: Any):
    """Вид ошибки задания (failures.Kind) или ``None``."""
    from ..failures import KINDS

    if job is None or not getattr(job, "last_error", None):
        return None
    return KINDS.get(getattr(job, "error_kind", None) or "other", KINDS["other"])
