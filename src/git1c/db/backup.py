"""Резервная копия базы SQLite штатным механизмом SQLite (согласованная копия работающей базы)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from sqlalchemy import Engine

from ..model import Git1cError


def backup_sqlite(engine: Engine, target: Path) -> None:
    if engine.dialect.name != "sqlite":
        raise Git1cError("резервная копия этой командой — только для SQLite")
    target = Path(target)
    if target.exists():
        raise Git1cError(f"файл {target} уже существует")
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = engine.raw_connection()
    try:
        source: sqlite3.Connection = raw.driver_connection
        dest = sqlite3.connect(target)
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        raw.close()
