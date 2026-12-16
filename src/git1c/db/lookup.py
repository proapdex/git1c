"""Записи справочников по значению: версия платформы (ADR 0011)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import catalog
from .models import Platform


def ensure_platform(db: Session, version: str) -> Platform:
    """Запись справочника «Платформы» для версии; если её нет — добавляется."""
    version = catalog.check_platform_version(version.strip())
    row = db.scalar(select(Platform).where(Platform.version == version))
    if row is None:
        row = Platform(version=version)
        db.add(row)
        db.flush()
    return row
