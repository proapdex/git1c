"""Источник версий: чтение копии каталога хранилища утилитой tool1cd (ctool1cd).

История берётся из таблиц хранилища VERSIONS, USERS и LABELS, версия выгружается
ключом ``-drc``. Лицензия платформы не нужна, но нужен доступ к согласованной копии
файла 1cv8ddb.1CD и каталога data рядом с ним.

Таблица USERS содержит хеши паролей пользователей хранилища: из неё используются
только идентификатор и имя, выгруженные таблицы удаляются сразу после чтения.
"""

from __future__ import annotations

import datetime as dt
import tempfile
from pathlib import Path

from defusedxml import ElementTree

from .. import proc
from ..model import Git1cError, Label, Version

TABLES = ("VERSIONS", "USERS", "LABELS")


class Tool1cdSource:
    def __init__(self, tool: str | Path, depot_file: str | Path, *, timeout: float = 3600):
        self.tool = str(tool)
        self.depot_file = str(depot_file)
        self.timeout = timeout

    def _run(self, *args: str) -> None:
        """Запуск ctool1cd со своим временным каталогом: tool1cd пишет файлы в
        ``$TMPDIR/t1cd`` и удаляет этот каталог при завершении, поэтому одновременные
        запуски с общим TMPDIR мешают друг другу."""
        with tempfile.TemporaryDirectory(prefix="git1c-t1cd-tmp-") as tmp:
            proc.run(
                [self.tool, "-ne", "-q", self.depot_file, *args],
                env={"TMPDIR": tmp, "TMP": tmp, "TEMP": tmp},
                timeout=self.timeout,
            )

    def _export_tables(self) -> dict[str, object]:
        with tempfile.TemporaryDirectory(prefix="git1c-t1cd-") as d:
            self._run("-ex", d, " ".join(TABLES))
            tables = {}
            for name in TABLES:
                path = Path(d) / f"{name}.xml"
                if not path.exists():
                    raise Git1cError(f"tool1cd не выгрузил таблицу {name}")
                tables[name] = ElementTree.parse(path).getroot()
            return tables

    def history(self, begin: int = 1) -> list[Version]:
        return parse_tables(self._export_tables(), begin)

    def dump(self, number: int, target: Path) -> None:
        target.unlink(missing_ok=True)
        self._run("-drc", str(number), str(target))
        if not target.exists() or target.stat().st_size == 0:
            raise Git1cError(f"tool1cd не сохранил версию {number} в {target}")


def parse_tables(tables: dict, begin: int = 1) -> list[Version]:
    users = {r.findtext("USERID"): r.findtext("NAME") or "" for r in tables["USERS"].iter("Record")}
    labels: dict[int, list[Label]] = {}
    for r in tables["LABELS"].iter("Record"):
        date = r.findtext("LABELDATE")
        user_id = r.findtext("USERID")
        labels.setdefault(int(r.findtext("VERNUM")), []).append(
            Label(
                name=r.findtext("NAME") or "",
                comment=_text(r.findtext("COMMENT")),
                user=users.get(user_id, user_id or ""),
                date=dt.datetime.fromisoformat(date) if date else None,
            )
        )
    result = []
    for r in tables["VERSIONS"].iter("Record"):
        number = int(r.findtext("VERNUM"))
        if number < begin:
            continue
        user_id = r.findtext("USERID")
        result.append(
            Version(
                number=number,
                user=users.get(user_id, user_id or ""),
                date=dt.datetime.fromisoformat(r.findtext("VERDATE")),
                comment=_text(r.findtext("COMMENT")),
                labels=tuple(sorted(labels.get(number, ()), key=_label_order)),
                platform=platform_version(r.findtext("PVERSION") or ""),
            )
        )
    return sorted(result, key=lambda v: v.number)


def _label_order(label: Label) -> tuple:
    return (label.date or dt.datetime.min, label.name)


def _text(value: str | None) -> str:
    return (value or "").replace("\r\n", "\n")


def platform_version(hex_value: str) -> str:
    """PVERSION хранит версию платформы как четыре 16-битных числа: 00080003001b0790 → 8.3.27.1936."""
    if len(hex_value) != 16:
        return ""
    try:
        return ".".join(str(int(hex_value[i : i + 4], 16)) for i in range(0, 16, 4))
    except ValueError:
        return ""
