"""Перенос версий хранилища в Git: одна версия — один коммит."""

from __future__ import annotations

import dataclasses
import datetime as dt
import logging
import time
from collections.abc import Callable
from pathlib import Path

from .exporter import Exporter
from .gitrepo import CommitSettings, GitRepo, HeadInfo
from .metadata import MetadataResult, sync_metadata
from .model import ConflictError, Version
from .sources.base import VersionSource
from .vendors import VendorBranches

log = logging.getLogger(__name__)


@dataclasses.dataclass
class SyncResult:
    published_before: int
    published_after: int
    processed: list[int] = dataclasses.field(default_factory=list)
    metadata: MetadataResult | None = None


class SyncInterrupted(Exception):
    """Перенос прерван между версиями (остановка сервиса или отмена задания)."""


class ForeignHistoryError(ConflictError):
    """В ветке GitLab история, которую перенос не может продолжить: коммиты не переноса или
    перенос другого хранилища. Перенос поверх неё — только после подтверждения пользователем."""

    def __init__(self, head: HeadInfo, branch: str):
        whose = (
            f"перенос другого хранилища до версии {head.version}"
            if head.repo_id and head.version is not None
            else "коммиты, созданные не переносом"
        )
        super().__init__(
            f"в ветке {branch} проекта GitLab другая история ({whose}; последний коммит "
            f"{head.sha[:12]} «{head.subject}», {head.author}): перенос остановлен. Подтвердите перенос "
            "поверх этой истории на странице хранилища или укажите другую группу или путь проекта"
        )
        self.head = head


def same_history(head: HeadInfo, source: VersionSource, settings: CommitSettings) -> bool:
    """Вершина ветки — коммит переноса этого же хранилища (например, хранилище удалили из
    сервиса и добавили снова): версия ``Repo-Version`` в хранилище того же автора и времени."""
    if not head.repo_id or head.version is None:
        return False
    try:
        committed = dt.datetime.fromisoformat(head.date)
    except ValueError:
        return False
    for v in source.history(begin=head.version):
        if v.number == head.version:
            return v.user == head.user and v.date.replace(tzinfo=settings.timezone) == committed
    return False


@dataclasses.dataclass
class SyncHooks:
    """Точки наблюдения за переносом (сервис записывает по ним состояние в базу)."""

    should_stop: Callable[[], bool] = lambda: False
    on_history: Callable[[list[Version]], None] = lambda versions: None
    on_commit: Callable[[Version, str], None] = lambda version, sha: None
    on_push: Callable[[int], None] = lambda number: None
    # В начале запуска: последняя версия, опубликованная в GitLab (0 — ветки нет).
    on_published: Callable[[int], None] = lambda number: None
    # Ветка GitLab — перенос этого же хранилища под другим Repo-Id: сервис берёт его себе.
    on_adopt: Callable[[str], None] = lambda repo_id: None


def sync(
    source: VersionSource,
    exporter: Exporter,
    repo: GitRepo,
    settings: CommitSettings,
    work_dir: Path,
    *,
    start_version: int = 1,
    push_every: int = 1,
    limit: int = 0,
    metadata: bool = True,
    hooks: SyncHooks | None = None,
    vendors: VendorBranches | None = None,
    accept_head: str | None = None,
) -> SyncResult:
    """Переносит в Git версии, которых ещё нет в удалённой ветке.

    Набор версий фиксируется в начале запуска; версии, появившиеся позже, переносит
    следующий запуск. ``limit`` ограничивает число версий за запуск (0 — без ограничения).
    ``metadata`` — синхронизировать метки (теги) и изменённые комментарии (заметки);
    для этого история читается целиком, начиная со ``start_version``.
    ``hooks.should_stop`` проверяется перед каждой версией: перенос останавливается после
    публикации уже созданных коммитов (исключение ``SyncInterrupted``).
    """
    hooks = hooks or SyncHooks()
    repo.prepare()
    head = repo.head_info()
    if head is None or head.repo_id == settings.repo_id:
        done = repo.last_version(settings.repo_id)
    elif same_history(head, source, settings):
        log.info(
            "ветка — перенос этого хранилища до версии %s: продолжаю (Repo-Id %s)", head.version, head.repo_id
        )
        hooks.on_adopt(head.repo_id)
        settings = dataclasses.replace(settings, repo_id=head.repo_id)
        done = head.version or 0
    elif accept_head and accept_head == head.sha:
        log.warning(
            "перенос поверх чужой истории ветки %s (вершина %s) по подтверждению", repo.branch, head.sha[:12]
        )
        # Ниже чужих коммитов может быть своя история (например, кто-то закоммитил в ветку
        # переноса): перенос продолжается после последней своей версии.
        own = repo.version_commits(settings.repo_id)
        done = max(own) if own else 0
        repo.clear_tree()
    else:
        raise ForeignHistoryError(head, repo.branch)
    begin = max(done + 1, start_version)
    history = source.history(begin=start_version if metadata else begin)
    versions = [v for v in history if v.number >= begin]
    hooks.on_history(history)
    hooks.on_published(done)
    if done:
        hooks.on_push(done)
    log.info("опубликовано до версии %s; к переносу: %s", done, [v.number for v in versions])
    result = SyncResult(done, done)
    work_dir.mkdir(parents=True, exist_ok=True)
    pending = 0
    for v in versions:
        if limit and len(result.processed) >= limit:
            break
        if hooks.should_stop():
            if pending:
                repo.push()
                result.published_after = result.processed[-1]
                hooks.on_push(result.published_after)
            raise SyncInterrupted(f"перенос остановлен перед версией {v.number}")
        t0 = time.monotonic()
        cf = work_dir / f"version-{v.number}.cf"
        try:
            source.dump(v.number, cf)
            t1 = time.monotonic()
            mode = exporter.export(cf, repo.source_dir)
            t2 = time.monotonic()
        finally:
            cf.unlink(missing_ok=True)
        parents, trailers = vendors.process(repo.source_dir) if vendors else ([], [])
        hooks.on_commit(v, repo.commit(v, settings, extra_parents=parents, extra_trailers=trailers))
        pending += 1
        if pending >= push_every:
            repo.push()
            pending = 0
            result.published_after = v.number
            hooks.on_push(v.number)
        result.processed.append(v.number)
        log.info(
            "версия %s: получение %.1f с, выгрузка (%s) %.1f с, git %.1f с",
            v.number, t1 - t0, mode, t2 - t1, time.monotonic() - t2,
        )  # fmt: skip
    if pending:
        repo.push()
        result.published_after = result.processed[-1]
        hooks.on_push(result.published_after)
    if metadata:
        result.metadata = sync_metadata(repo, history, settings)
    return result
