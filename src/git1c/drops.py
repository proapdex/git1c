"""Каталог файлов cf и cfe проектов 1С: обнаружение и постановка переноса (ADR 0006).

Структура тома: ``<GIT1C_DROP_DIR>/<каталог проекта 1С>/<файл>.cf|.cfe``. Каталог привязывается
к проекту 1С его настройкой «Каталог на томе файлов» (загрузка через интерфейс задаёт его сама).
Скрытые файлы и каталоги (с точкой в начале имени) пропускаются: так записываются незавершённые
загрузки.

Сканирование (в цикле worker):

- новый файл в каталоге проекта 1С — хранилище источника «каталог файлов» создаётся сразу:
  cf — основная конфигурация, cfe — расширение; файл в каталоге без проекта ждёт привязки
  (ошибка в записи файла);
- размер или время изменения поменялись — файл ждёт окна стабильности, затем
  вычисляется sha256;
- у подтверждённого файла новый хеш — ставится перенос его хранилища;
- файл пропал — хранилище отключается, история в Git остаётся; файл вернулся —
  хранилище включается снова.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from pathlib import Path

from sqlalchemy import Engine, exists, func, select
from sqlalchemy.orm import Session

from . import catalog, scheduler
from .db.lookup import ensure_platform
from .db.models import (
    Base1c,
    DropItem,
    Job,
    Repository,
    RepositoryVersion,
    ServiceSetting,
    utcnow,
)
from .exporter import file_sha256
from .model import Git1cError

log = logging.getLogger(__name__)

KINDS = {".cf": "cf", ".cfe": "cfe"}


def check_name(name: str, what: str) -> str:
    """Имя каталога базы или файла: одно имя без пути, не скрытое."""
    return catalog.check_drop_name(name, what)


def file_kind(name: str) -> str | None:
    return KINDS.get(Path(name).suffix.lower())


def list_files(root: Path) -> dict[tuple[str, str], tuple[str, int, float]]:
    """(каталог, файл) → (вид, размер, время изменения) для всех cf и cfe на томе."""
    result = {}
    if not root.is_dir():
        return result
    for base_dir in sorted(root.iterdir()):
        if not base_dir.is_dir() or base_dir.name.startswith("."):
            continue
        for f in sorted(base_dir.iterdir()):
            kind = file_kind(f.name)
            if kind is None or f.name.startswith(".") or not f.is_file():
                continue
            st = f.stat()
            result[(base_dir.name, f.name)] = (kind, st.st_size, st.st_mtime)
    return result


def default_platform(db: Session, base: Base1c, platforms_dir: Path | None) -> str | None:
    """Версия платформы нового хранилища из файла: как у основной конфигурации проекта или
    другого его хранилища; иначе — самая новая установленная."""
    repos = db.scalars(
        select(Repository)
        .where(Repository.base_id == base.id)
        .order_by(Repository.extension_name != "", Repository.id)
    )
    versions = [r.platform_version for r in repos if r.platform_version]
    if versions:
        return versions[0]
    if platforms_dir is None:
        return None
    found = []
    for root in (platforms_dir, platforms_dir / "x86_64"):
        if root.is_dir():
            found += [p.name for p in root.iterdir() if p.is_dir() and re.fullmatch(r"\d+(\.\d+){3}", p.name)]
    return max(found, key=lambda v: tuple(int(x) for x in v.split(".")), default=None)


def ui_timezone(db: Session) -> str:
    value = db.scalar(select(ServiceSetting.value).where(ServiceSetting.key == catalog.SETTING_UI_TIMEZONE))
    return value or catalog.DEFAULT_UI_TIMEZONE


def identifier(text: str) -> str:
    """Временное имя расширения из имени файла (до первой выгрузки)."""
    s = re.sub(r"\W", "_", text) or "Расширение"
    return f"_{s}" if s[0].isdigit() else s


def confirm(
    db: Session, item: DropItem, *, platform_version: str | None = None, platforms_dir: Path | None = None
) -> Repository:
    """Хранилище источника «каталог файлов» для файла каталога проекта 1С (создаётся один раз)."""
    if item.repository_id and (repo := db.get(Repository, item.repository_id)) is not None:
        item.state, item.error = "confirmed", None
        return repo
    base = db.scalar(select(Base1c).where(Base1c.drop_dir == item.dir))
    if base is None:
        raise Git1cError(
            f"каталог {item.dir} не привязан к проекту 1С: укажите его в настройках проекта "
            "(«Каталог на томе файлов») или загружайте файлы со страницы проекта"
        )
    stem = Path(item.file).stem
    if item.kind == "cf":
        clash = db.scalar(
            select(Repository).where(Repository.base_id == base.id, Repository.extension_name == "")
        )
        if clash is not None:
            if clash.source_kind == "files" and clash.drop_file == item.file:
                item.state, item.repository_id, item.error = "confirmed", clash.id, None
                return clash
            raise Git1cError(
                f"у проекта 1С «{base.name}» уже есть основная конфигурация «{clash.name}»"
                + (f" (файл {clash.drop_file})" if clash.drop_file else "")
            )
        extension = ""
    else:
        extension = unique_extension(db, base.id, identifier(stem))
    platform = platform_version or default_platform(db, base, platforms_dir)
    if not platform:
        raise Git1cError("не определена версия платформы: укажите её при загрузке файла")
    project = "config" if item.kind == "cf" else f"ext/{catalog.slugify(stem)}"
    project = _unique_project(
        db, base.id, catalog.check_not_reserved_project(catalog.check_gitlab_path(project))
    )
    repo = Repository(
        base_id=base.id,
        name="Основная конфигурация" if item.kind == "cf" else stem,
        repo_key=f"files:{item.dir}/{project}",
        extension_name=extension,
        project_path=project,
        branch="master",
        source_kind="files",
        drop_file=item.file,
        platform=ensure_platform(db, platform),
        timezone=catalog.check_timezone(ui_timezone(db)),
        active=True,
    )
    db.add(repo)
    db.flush()
    item.state, item.repository_id, item.error = "confirmed", repo.id, None
    return repo


def unique_extension(db: Session, base_id: int, name: str, exclude_id: int | None = None) -> str:
    q = select(Repository.extension_name).where(Repository.base_id == base_id)
    if exclude_id is not None:
        q = q.where(Repository.id != exclude_id)
    taken = set(db.scalars(q))
    candidate, n = name, 2
    while candidate in taken:
        candidate, n = f"{name}{n}", n + 1
    return candidate


def _unique_project(db: Session, base_id: int, path: str) -> str:
    taken = set(db.scalars(select(Repository.project_path).where(Repository.base_id == base_id)))
    candidate, n = path, 2
    while candidate in taken:
        candidate, n = f"{path}-{n}", n + 1
    return candidate


def started(db: Session, repository_id: int) -> bool:
    v = RepositoryVersion
    return bool(
        db.scalar(
            select(
                exists().where(
                    v.repository_id == repository_id, (v.commit_sha.is_not(None)) | (v.pushed_at.is_not(None))
                )
            )
        )
    )


def scan(
    engine: Engine,
    root: Path | None,
    stable_seconds: float,
    now: dt.datetime | None = None,
    platforms_dir: Path | None = None,
) -> list[int]:
    """Один проход по тому. Возвращает id поставленных заданий переноса."""
    if root is None:
        return []
    now = now or utcnow()
    files = list_files(root)
    submitted: list[int] = []
    with Session(engine) as db:
        items = {(i.dir, i.file): i for i in db.scalars(select(DropItem))}
        for key, (kind, size, mtime) in files.items():
            item = items.get(key)
            if item is None:
                item = DropItem(
                    dir=key[0],
                    file=key[1],
                    kind=kind,
                    size=size,
                    mtime=mtime,
                    changed_at=now,
                    state="discovered",
                )
                db.add(item)
                items[key] = item
                log.info("обнаружен файл %s/%s", *key)
            elif (item.size, item.mtime) != (size, mtime):
                item.size, item.mtime, item.changed_at, item.sha256 = size, mtime, now, None
            if item.state == "missing":
                item.state = "confirmed" if item.repository_id else "discovered"
                if item.repository_id and (repo := db.get(Repository, item.repository_id)) is not None:
                    repo.active = True
                    log.info("файл %s/%s вернулся: хранилище включено", *key)
            if item.sha256 is None and (now - item.changed_at).total_seconds() >= stable_seconds:
                item.sha256 = file_sha256(root / key[0] / key[1])
            if item.state == "discovered" and item.sha256:
                try:
                    repo = confirm(db, item, platforms_dir=platforms_dir)
                    log.info("файл %s/%s: хранилище «%s»", *key, repo.name)
                except (Git1cError, ValueError) as e:
                    if item.error != str(e):
                        log.warning("файл %s/%s не принят: %s", *key, e)
                    item.error = str(e)
        for key, item in items.items():
            if key not in files and item.state != "missing":
                item.state = "missing"
                if item.repository_id and (repo := db.get(Repository, item.repository_id)) is not None:
                    repo.active = False
                    log.info("файл %s/%s пропал: хранилище отключено", *key)
        db.commit()
        due = [
            i
            for i in items.values()
            if i.state == "confirmed" and i.repository_id and i.sha256 and i.sha256 != i.queued_sha256
        ]
        queued: list[tuple[DropItem, str]] = []
        for item in due:
            repo = db.get(Repository, item.repository_id)
            if repo is None or not repo.active:
                continue
            running = db.scalar(
                select(func.count())
                .select_from(Job)
                .where(Job.dedup_key == scheduler.repository_key(repo.id), Job.state == "running")
            )
            if running:
                continue  # выполняющийся перенос мог прочитать прежний файл — поставим после него
            db.commit()  # без открытой записи: задание ставится отдельным соединением (SQLite)
            job_id, _ = scheduler.submit_sync(engine, repo)
            queued.append((item, item.sha256))
            submitted.append(job_id)
        for item, digest in queued:
            item.queued_sha256 = digest
        db.commit()
    return submitted
