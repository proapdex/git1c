"""Разбор текстового отчёта по версиям хранилища (/ConfigurationRepositoryReport -ReportFormat txt).

Формат отчёта платформой не документирован. Разбор рассчитан на отчёт с группировкой
по версиям, сформированный конфигуратором с русским языком интерфейса (``/L ru /VL ru``):

    Версия:<TAB>4
    Версия конфигурации:<TAB>
    Пользователь:<TAB>Иванов
    Дата создания:<TAB>14.06.2025
    Время создания:<TAB>8:35:12
    Метка:<TAB>1.0.3
    Комментарий метки:
    <строки комментария метки>
    Комментарий:
    <строки комментария>

    <TAB>Добавлены<TAB>1
    <TAB>Справочник.Товары

Строки «Метка:», «Комментарий метки:» и «Комментарий:» есть только у версий с метками
и комментариями. Комментарий метки продолжается до строки «Комментарий:» или следующей
«Метка:», комментарий версии — до заголовка группы изменений или следующей «Версия:».
Комментарий, содержащий строку такого вида, разбирается неоднозначно; для точного
получения истории используйте источник tool1cd. Дата и автор метки в отчёте отсутствуют.
"""

from __future__ import annotations

import datetime as dt
import re

from ..model import Git1cError, Label, Version

_FIELD = re.compile(r"^(Версия конфигурации|Пользователь|Дата создания|Время создания):\t?(.*)$")
_VERSION = re.compile(r"^Версия:\t(\d+)$")
_LABEL = re.compile(r"^Метка:\t?(.*)$")
_LABEL_COMMENT = re.compile(r"^Комментарий метки:\t?(.*)$")
_COMMENT = re.compile(r"^Комментарий:\t?(.*)$")
_CHANGES = re.compile(r"^\t(Добавлены|Изменены|Удалены)\t\d+$")


def parse_report(text: str) -> list[Version]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    result: list[Version] = []
    cur: dict | None = None
    # куда добавляются строки без заголовка: None, "label" (комментарий метки) или "comment"
    mode: str | None = None
    for line in lines:
        m = _VERSION.match(line)
        if m:
            if cur is not None:
                result.append(_build(cur))
            cur = {"number": int(m.group(1)), "comment": [], "labels": []}
            mode = None
            continue
        if cur is None or cur.get("changes"):
            continue
        if _CHANGES.match(line):
            cur["changes"] = True
            mode = None
            continue
        if mode == "comment":
            cur["comment"].append(line)
            continue
        if m := _COMMENT.match(line):
            mode = "comment"
            if m.group(1):
                cur["comment"].append(m.group(1))
            continue
        if m := _LABEL.match(line):
            cur["labels"].append({"name": m.group(1), "comment": []})
            mode = None
            continue
        if (m := _LABEL_COMMENT.match(line)) and cur["labels"]:
            mode = "label"
            if m.group(1):
                cur["labels"][-1]["comment"].append(m.group(1))
            continue
        if mode == "label":
            cur["labels"][-1]["comment"].append(line)
            continue
        if f := _FIELD.match(line):
            cur[f.group(1)] = f.group(2)
    if cur is not None:
        result.append(_build(cur))
    return result


def _join(lines: list[str]) -> str:
    return "\n".join(lines).strip("\n")


def _build(c: dict) -> Version:
    try:
        date = dt.datetime.strptime(f"{c['Дата создания']} {c['Время создания']}", "%d.%m.%Y %H:%M:%S")
    except (KeyError, ValueError) as e:
        raise Git1cError(f"версия {c['number']}: не удалось разобрать дату и время ({e})") from e
    return Version(
        number=c["number"],
        user=c.get("Пользователь", ""),
        date=date,
        comment=_join(c["comment"]),
        labels=tuple(Label(name=lb["name"], comment=_join(lb["comment"])) for lb in c["labels"]),
    )
