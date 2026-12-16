"""Ветки конфигураций поставщиков (ADR 0004, ADR 0007).

В основной ветке cf поставщиков (``src/Ext/ParentConfigurations/*.cf``) не хранятся. Их
содержимое — выгрузка XML в ветке ``vendor/<slug>``: один коммит и аннотированный тег
``vendor/<slug>/<версия>`` на каждый выпуск, который встречался в хранилище.

Коммит версии хранилища:

- перечисляет выпуски, на которые опирается: ``Repo-Vendor: <slug> <версия> <имя>``;
- получает дополнительного родителя — коммит выпуска — в версии, где выпуск появился
  впервые. Тогда ``git blame`` по основной ветке приписывает неизменённые строки
  поставщику.

По trailer ``Repo-Vendor`` сборка восстанавливает cf поставщика из тега выпуска.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import logging
import re
from collections.abc import Callable
from pathlib import Path

from .gitrepo import GITIGNORE_BASE, SOURCE_DIR, Author, GitRepo
from .model import Git1cError

log = logging.getLogger(__name__)

PARENT_BIN = Path("Ext") / "ParentConfigurations.bin"
PARENT_DIR = Path("Ext") / "ParentConfigurations"
TRAILER = "Repo-Vendor"
TAG_PREFIX = "vendor/"

# В ParentConfigurations.bin (скобочный формат 1С) каждая конфигурация поставщика
# описывается так: uuid,число,uuid,"версия","поставщик","имя",число объектов,…
_ENTRY = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}),\d+,"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12},"
    r'"((?:[^"]|"")*)","((?:[^"]|"")*)","((?:[^"]|"")*)",(\d+)'
)


@dataclasses.dataclass(frozen=True)
class ParentConfig:
    uuid: str
    version: str
    vendor: str
    name: str
    objects: int


def parse_parent_configurations(text: str) -> list[ParentConfig]:
    """Конфигурации поставщиков из ``Ext/ParentConfigurations.bin``."""
    text = text.lstrip("﻿")
    return [
        ParentConfig(
            m[1], m[2].replace('""', '"'), m[3].replace('""', '"'), m[4].replace('""', '"'), int(m[5])
        )
        for m in _ENTRY.finditer(text)
    ]


def read_parent_configurations(src: Path) -> list[ParentConfig]:
    path = src / PARENT_BIN
    if not path.is_file():
        return []
    return parse_parent_configurations(path.read_text(encoding="utf-8-sig", errors="replace"))


def author_name(vendor: str) -> str:
    """Имя автора коммита выпуска: git обрезает кавычки по краям имени, поэтому «ёлочки»."""
    quotes = iter("«»" * (vendor.count('"') // 2 + 1))
    return re.sub('"', lambda _m: next(quotes), vendor).strip() or "vendor"


def tag_name(slug: str, version: str) -> str:
    return f"{TAG_PREFIX}{slug}/{version}"


def parse_trailers(text: str) -> list[tuple[str, str, str]]:
    """(slug, версия, имя) из значений trailer ``Repo-Vendor``."""
    result = []
    for line in text.splitlines():
        parts = line.strip().split(" ", 2)
        if len(parts) == 3:
            result.append((parts[0], parts[1], parts[2]))
    return result


@dataclasses.dataclass(frozen=True)
class VendorInfo:
    slug: str
    kind: str  # typical, industry, own, other


class VendorBranches:
    """Выпуски поставщиков для коммитов версии хранилища."""

    def __init__(
        self,
        repo: GitRepo,
        work_dir: Path,
        exporter_factory: Callable[[Path], object],
        resolve: Callable[[str, str], VendorInfo],
        committer: Author,
        *,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    ):
        self.repo = repo
        self.work_dir = work_dir
        self.exporter_factory = exporter_factory
        self.resolve = resolve
        self.committer = committer
        self.now = now

    def process(self, src: Path) -> tuple[list[str], list[str]]:
        """Для выгрузки ``src`` версии хранилища: (доп. родители, trailers ``Repo-Vendor``).

        Выпуски, которых ещё нет в ветках поставщиков, создаются и публикуются сразу.
        """
        configs = read_parent_configurations(src)
        if not configs:
            return [], []
        previous = {(slug, ver) for slug, ver, _ in parse_trailers(self.repo.last_trailer(TRAILER))}
        parents, trailers = [], []
        for pc in configs:
            info = self.resolve(pc.vendor, pc.name)
            trailers.append(f"{TRAILER}: {info.slug} {pc.version} {pc.name}")
            commit = self.repo.tag_commit(tag_name(info.slug, pc.version)) or self._release(src, pc, info)
            if (info.slug, pc.version) not in previous:
                parents.append(commit)
        return parents, trailers

    def _release(self, src: Path, pc: ParentConfig, info: VendorInfo) -> str:
        cf = src / PARENT_DIR / f"{pc.name}.cf"
        if not cf.is_file():
            raise Git1cError(
                f"нет файла поставщика {PARENT_DIR / cf.name}: выпуск {pc.name} {pc.version} не построить"
            )
        tag = tag_name(info.slug, pc.version)
        log.info("поставщик %s: выпуск %s %s → %s", pc.vendor, pc.name, pc.version, tag)
        vendor_dir = self.work_dir / "vendors" / info.slug.replace("/", "__")
        tree_dir = vendor_dir / "tree"
        tree_dir.mkdir(parents=True, exist_ok=True)
        self.exporter_factory(vendor_dir / "infobase").export(cf, tree_dir / SOURCE_DIR)
        (tree_dir / ".gitignore").write_text(GITIGNORE_BASE, encoding="utf-8")
        tree = self.repo.write_tree_from(tree_dir)
        branch = f"vendor/{info.slug}"
        parent = self.repo.branch_commit(branch)
        message = (
            f"{pc.name} {pc.version}\n\n"
            f"Vendor-Name: {pc.vendor}\n"
            f"Vendor-Config: {pc.name}\n"
            f"Vendor-Version: {pc.version}\n"
            f"Vendor-Kind: {info.kind}\n"
        )
        when = self.now().isoformat()
        ident = {
            "GIT_AUTHOR_NAME": author_name(pc.vendor),
            "GIT_AUTHOR_EMAIL": f"{info.slug.split('/')[0]}@vendor.repo.1c.local",
            "GIT_AUTHOR_DATE": when,
            "GIT_COMMITTER_NAME": self.committer.name,
            "GIT_COMMITTER_EMAIL": self.committer.email,
            "GIT_COMMITTER_DATE": when,
        }
        commit = self.repo.commit_tree(tree, [parent] if parent else [], message, ident)
        self.repo.git("update-ref", f"refs/heads/{branch}", commit)
        tagger = {"GIT_COMMITTER_NAME": self.committer.name, "GIT_COMMITTER_EMAIL": self.committer.email}
        self.repo.create_tag(tag, commit, message, tagger)
        self.repo.push_refs([f"refs/heads/{branch}:refs/heads/{branch}", f"refs/tags/{tag}:refs/tags/{tag}"])
        return commit
