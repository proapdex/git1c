"""Проверка окружения сервиса: ``git1c doctor``.

Запускается на машине worker (в Docker — ``docker compose exec worker git1c doctor``) после
установки, обновления или переезда. Ничего не меняет: проверяет базу данных и схему, ключи,
каталоги, свободное место, git, tool1cd, платформы и копии хранилищ, которые нужны
активным хранилищам. Код выхода 1, если есть ошибки.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import Engine, select, text
from sqlalchemy.exc import SQLAlchemyError

from .platforms import find_program
from .settings import Settings

OK, WARN, FAIL = "ok", "warn", "fail"
LABELS = {OK: "ОК", WARN: "ВНИМАНИЕ", FAIL: "ОШИБКА"}


@dataclasses.dataclass
class Check:
    name: str
    status: str
    detail: str


def run_checks(settings: Settings, engine: Engine) -> list[Check]:
    checks: list[Check] = []
    repos = _database(engine, checks)
    _keys(settings, engine, checks)
    _directories(settings, checks)
    _git(checks)
    if repos is not None:
        _tools(settings, repos, checks)
    return checks


def _database(engine: Engine, checks: list[Check]) -> list | None:
    from sqlalchemy.orm import Session

    from .db.migrate import current_revision, head_revision, is_newer_than_code
    from .db.models import Repository

    try:
        current = current_revision(engine)
    except SQLAlchemyError as e:
        orig = getattr(e, "orig", None) or e
        # Первая строка сообщения драйвера (сервер, TLS, вход); пароля в ней нет.
        reason = (str(orig).strip().splitlines() or [""])[0][:300]
        checks.append(Check("База данных", FAIL, f"недоступна: {type(orig).__name__}: {reason}"))
        return None
    head = head_revision()
    checks.append(Check("База данных", OK, f"доступна ({engine.dialect.name}{_tls(engine)})"))
    if current != head:
        hint = (
            "база обновлена более новой версией git1c: обновите git1c (api и worker — одной версии)"
            if is_newer_than_code(current)
            else "выполните git1c migrate"
        )
        checks.append(Check("Схема базы", FAIL, f"версия {current or 'пусто'}, нужна {head}: {hint}"))
        return None
    checks.append(Check("Схема базы", OK, f"актуальна ({head})"))
    with Session(engine) as db:
        rows = [
            SimpleNamespace(
                id=r.id,
                name=r.name,
                source_kind=r.source_kind,
                # Версия хранилища (конфигуратор, tool1cd) или своя (файлы), ADR 0011.
                platform_version=r.platform_version,
                depot_path=r.depot_path,
                infobase_name=r.service_infobase.name if r.service_infobase else None,
                license_source_id=r.service_infobase.license_source_id if r.service_infobase else None,
                service_infobase_id=r.service_infobase_id,
            )
            for r in db.scalars(select(Repository).where(Repository.active.is_(True)))
        ]
    checks.append(Check("Хранилища", OK, f"активных: {len(rows)}"))
    return rows


def _tls(engine: Engine) -> str:
    """Шифрование соединения с PostgreSQL: версия TLS из pg_stat_ssl."""
    if engine.dialect.name != "postgresql":
        return ""
    sql = text("SELECT ssl, version FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
    try:
        with engine.connect() as conn:
            row = conn.execute(sql).first()
    except SQLAlchemyError:
        return ""
    if row is None or not row.ssl:
        return ", без TLS"
    mode = engine.url.query.get("sslmode") or "по умолчанию"
    return f", {row.version}, sslmode {mode}"


def _keys(settings: Settings, engine: Engine, checks: list[Check]) -> None:
    from .db.rotate import ENCRYPTED
    from .security import SecretBox

    if settings.secret_key is None:
        checks.append(
            Check("Ключ сессий", WARN, "GIT1C_SECRET_KEY не задан: вход сбрасывается при перезапуске api")
        )
    if settings.encryption_key is None:
        checks.append(Check("Ключ шифрования", FAIL, "GIT1C_ENCRYPTION_KEY не задан"))
        return
    try:
        box = SecretBox(settings.encryption_key.get_secret_value())
    except Exception as e:  # неверный формат ключа
        checks.append(Check("Ключ шифрования", FAIL, f"неверный формат: {type(e).__name__}"))
        return
    total = bad = 0
    try:
        with engine.connect() as conn:
            for table, columns in ENCRYPTED:
                for row in conn.execute(select(*(table.c[c] for c in columns))):
                    for value in row:
                        if value is None:
                            continue
                        total += 1
                        try:
                            box.decrypt(value)
                        except Exception:  # другой ключ: значение не расшифровывается
                            bad += 1
    except SQLAlchemyError:
        return  # ошибка базы уже в отчёте
    if bad:
        checks.append(
            Check(
                "Ключ шифрования",
                FAIL,
                f"не расшифровываются {bad} из {total} сохранённых паролей и токенов: "
                "ключ не тот, что при их сохранении",
            )
        )
    else:
        checks.append(Check("Ключ шифрования", OK, f"расшифровываются все сохранённые секреты ({total})"))


def _directories(settings: Settings, checks: list[Check]) -> None:
    data = settings.data_dir
    if not _writable(data):
        checks.append(Check("Каталог данных", FAIL, f"{data}: нет доступа на запись"))
    else:
        free = shutil.disk_usage(data).free // (1024 * 1024)
        status = FAIL if free < settings.min_free_mb else OK
        checks.append(
            Check(
                "Каталог данных",
                status,
                f"{data}: свободно {free} МБ (минимум GIT1C_MIN_FREE_MB={settings.min_free_mb})",
            )
        )
    if settings.drop_dir is not None:
        ok = _writable(settings.drop_dir)
        checks.append(
            Check(
                "Каталог файлов",
                OK if ok else FAIL,
                f"{settings.drop_dir}" + ("" if ok else ": нет доступа на запись"),
            )
        )


def _writable(path: Path) -> bool:
    return path.is_dir() and os.access(path, os.W_OK | os.X_OK)


def _git(checks: list[Check]) -> None:
    git = shutil.which("git")
    if git is None:
        checks.append(Check("Git", FAIL, "программа git не найдена"))
        return
    try:
        out = subprocess.run(
            [git, "--version"], capture_output=True, text=True, timeout=30, check=True
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        checks.append(Check("Git", FAIL, f"{git}: {type(e).__name__}"))
        return
    checks.append(Check("Git", OK, out))


def _tools(settings: Settings, repos: list, checks: list[Check]) -> None:
    """Платформы, tool1cd и копии хранилищ, которые нужны активным хранилищам."""
    if settings.platforms_dir is not None:
        found = sorted(_installed(settings.platforms_dir))
        checks.append(
            Check(
                "Каталог платформ",
                OK if found else WARN,
                f"{settings.platforms_dir}: " + (", ".join(found) if found else "версий не найдено"),
            )
        )
    needed: dict[tuple[str, str], list[str]] = {}
    for r in repos:
        programs = ["ibcmd"] + (["1cv8"] if r.source_kind == "designer" else [])
        for program in programs:
            needed.setdefault((r.platform_version, program), []).append(r.name)
    for (version, program), names in sorted(needed.items()):
        try:
            path = find_program(settings.platforms_dir, version, program)
            checks.append(Check(f"Платформа {version}: {program}", OK, str(path)))
        except Exception as e:  # Git1cError: нет каталога или программы
            checks.append(Check(f"Платформа {version}: {program}", FAIL, f"{e}; нужна для: {_names(names)}"))
    _infobases(repos, checks)
    tool1cd = [r for r in repos if r.source_kind == "tool1cd"]
    if not tool1cd:
        return
    if settings.tool1cd is None or not settings.tool1cd.is_file():
        names = _names(r.name for r in tool1cd)
        checks.append(Check("tool1cd", FAIL, f"GIT1C_TOOL1CD не задан или файла нет; нужен для: {names}"))
    else:
        checks.append(Check("tool1cd", OK, str(settings.tool1cd)))
    for r in tool1cd:
        if not r.depot_path:
            checks.append(Check(f"Копия хранилища: {r.name}", FAIL, "у хранилища нет файлового адреса"))
            continue
        target = Path(r.depot_path) / "1cv8ddb.1CD"
        ok = target.is_file() and os.access(target, os.R_OK)
        checks.append(
            Check(
                f"Копия хранилища: {r.name}",
                OK if ok else FAIL,
                str(target) + ("" if ok else ": файла нет или нет доступа на чтение"),
            )
        )


def _infobases(repos: list, checks: list[Check]) -> None:
    """Служебные базы хранилищ конфигуратора: выбрана ли база и задан ли у неё источник лицензий."""
    designer = [r for r in repos if r.source_kind == "designer"]
    missing = [r.name for r in designer if r.service_infobase_id is None]
    if missing:
        checks.append(Check("Служебная база", FAIL, f"не выбрана у хранилищ: {_names(missing)}"))
    used: dict[str, list[str]] = {}
    no_license: set[str] = set()
    for r in designer:
        if r.service_infobase_id is None:
            continue
        used.setdefault(r.infobase_name, []).append(r.name)
        if r.license_source_id is None:
            no_license.add(r.infobase_name)
    for name, names in sorted(used.items()):
        if name in no_license:
            checks.append(
                Check(
                    f"Служебная база: {name}", FAIL, f"не задан источник лицензий; нужна для: {_names(names)}"
                )
            )
        else:
            checks.append(Check(f"Служебная база: {name}", OK, f"хранилищ: {len(names)}"))


def _installed(root: Path) -> set[str]:
    versions: set[str] = set()
    for base in (root, root / "x86_64"):
        if base.is_dir():
            versions |= {p.name for p in base.iterdir() if p.is_dir() and p.name[:1].isdigit()}
    return versions


def _names(names) -> str:
    names = list(names)
    return ", ".join(names[:5]) + (f" и ещё {len(names) - 5}" if len(names) > 5 else "")


def report(checks: list[Check]) -> str:
    width = max(len(LABELS[c.status]) for c in checks)
    return "\n".join(f"{LABELS[c.status]:<{width}}  {c.name}: {c.detail}" for c in checks)
