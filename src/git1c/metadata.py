"""Синхронизация меток и изменённых комментариев хранилища (ADR 0002).

Коммиты версий не переписываются. Изменяемые метаданные публикуются отдельно:

- метка → аннотированный тег на коммит своей версии. Набор тегов полностью соответствует
  меткам хранилища: тег удалённой метки удаляется, тег перенесённой или переименованной
  метки удаляется и создаётся заново. Изменение комментария метки тег не меняет;
- текущий комментарий версии (если он изменён после переноса) и метки с текущими
  комментариями → заметка Git в ``refs/notes/git1c`` к коммиту версии.

Переносом управляются только аннотированные теги с его ``Repo-Id``; посторонние теги
не изменяются.
"""

from __future__ import annotations

import dataclasses
import logging
import re

from .gitrepo import CommitSettings, GitRepo
from .model import Label, Version

log = logging.getLogger(__name__)

_TAG_BAD = re.compile(r"[^\w.-]+")


@dataclasses.dataclass
class MetadataResult:
    tags_created: list[str] = dataclasses.field(default_factory=list)
    tags_deleted: list[str] = dataclasses.field(default_factory=list)
    notes_changed: list[int] = dataclasses.field(default_factory=list)
    skipped: list[str] = dataclasses.field(default_factory=list)


def tag_base(name: str) -> str:
    """Имя тега из имени метки: символы, недопустимые или неудобные в имени ссылки Git, — «-»."""
    s = _TAG_BAD.sub("-", name)
    s = re.sub(r"\.{2,}", ".", s)
    s = re.sub(r"-{2,}", "-", s).strip("-.")
    if s.endswith(".lock"):
        s += "-"
    return s or "label"


def tag_names(versions: list[Version]) -> dict[str, tuple[Version, Label]]:
    """Имена тегов для всех меток. При совпадении имён добавляется ``-v<номер версии>``."""
    groups: dict[str, list[tuple[Version, Label]]] = {}
    for v in versions:
        for lb in v.labels:
            groups.setdefault(tag_base(lb.name), []).append((v, lb))
    result: dict[str, tuple[Version, Label]] = {}
    for base, items in groups.items():
        if len(items) == 1:
            result[base] = items[0]
            continue
        for i, (v, lb) in enumerate(items):
            name = f"{base}-v{v.number}"
            if name in result:
                name = f"{name}-{i + 1}"
            result[name] = (v, lb)
    return result


def tag_message(v: Version, lb: Label, repo_id: str) -> str:
    body = lb.comment.strip() or f"Метка хранилища: {lb.name}"
    return f"{body}\n\nRepo-Id: {repo_id}\nRepo-Version: {v.number}\nRepo-Label: {lb.name}\n"


def _trailer(message: str, key: str) -> str:
    found = re.findall(rf"^{key}: (.*)$", message, flags=re.MULTILINE)
    return found[-1].strip() if found else ""


def managed_version(objecttype: str, message: str, repo_id: str) -> int | None:
    """Номер версии тега, созданного переносом этого хранилища; None — посторонний тег."""
    if objecttype != "tag" or _trailer(message, "Repo-Id") != repo_id:
        return None
    ver = _trailer(message, "Repo-Version")
    return int(ver) if ver.isdigit() else None


def commit_body(message: str) -> str:
    """Комментарий, записанный в коммит версии (без служебных строк)."""
    body, sep, _ = message.rpartition("\n\nRepo-Id: ")
    return (body if sep else message).strip()


def normalize(text: str) -> str:
    """Приводит текст к виду, в котором его хранит ``git notes``."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    while out and not out[-1]:
        out.pop()
    return "\n".join(out) + "\n" if out else ""


def note_text(v: Version, recorded_body: str) -> str:
    """Текст заметки к коммиту версии; пустая строка — заметка не нужна."""
    parts = []
    current = v.comment.strip()
    if (current or f"Версия хранилища {v.number}") != recorded_body:
        parts.append("Комментарий версии изменён в хранилище:\n" + (current or "(пусто)"))
    for lb in v.labels:
        parts.append(f"Метка: {lb.name}\nКомментарий метки:\n" + (lb.comment.strip() or "(пусто)"))
    return normalize("\n\n".join(parts))


def _ident(settings: CommitSettings) -> dict[str, str]:
    # коммиты заметок требуют и автора, и коммиттера; глобальная настройка Git не нужна
    return {
        "GIT_AUTHOR_NAME": settings.committer.name,
        "GIT_AUTHOR_EMAIL": settings.committer.email,
        "GIT_COMMITTER_NAME": settings.committer.name,
        "GIT_COMMITTER_EMAIL": settings.committer.email,
    }


def sync_metadata(repo: GitRepo, versions: list[Version], settings: CommitSettings) -> MetadataResult:
    """Приводит теги и заметки удалённого репозитория к текущим меткам и комментариям.

    ``versions`` — полная история хранилища начиная с первой переносимой версии.
    Метаданные версий, ещё не перенесённых в ветку, пропускаются.
    """
    result = MetadataResult()
    commits = repo.version_commits(settings.repo_id)
    published = [v for v in versions if v.number in commits]
    for v in versions:
        if v.number not in commits and v.labels:
            log.info("версия %s ещё не перенесена: метки будут опубликованы позже", v.number)

    desired = tag_names(published)
    existing = repo.tags()
    managed = {
        name: ver
        for name, (otype, msg) in existing.items()
        if (ver := managed_version(otype, msg, settings.repo_id)) is not None
    }
    to_delete = sorted(
        name for name, ver in managed.items() if name not in desired or desired[name][0].number != ver
    )
    to_create = []
    for name in sorted(desired):
        if name in existing and name not in managed:
            log.error(
                "тег %s уже есть и создан не переносом: метка %r пропущена", name, desired[name][1].name
            )
            result.skipped.append(name)
        elif name not in managed or name in to_delete:
            to_create.append(name)

    for name in to_delete:
        repo.delete_tag(name)
    for name in to_create:
        v, lb = desired[name]
        tagger = _ident(settings)
        if lb.date is not None:
            tagger["GIT_COMMITTER_DATE"] = lb.date.replace(tzinfo=settings.timezone).isoformat()
        repo.create_tag(name, commits[v.number][0], tag_message(v, lb, settings.repo_id), tagger)

    notes_before = repo.notes_head()
    for v in published:
        sha, message = commits[v.number]
        want = note_text(v, commit_body(message))
        have = normalize(repo.note(sha))
        if want == have:
            continue
        if want:
            repo.set_note(sha, want, _ident(settings))
        else:
            repo.remove_note(sha, _ident(settings))
        result.notes_changed.append(v.number)

    repo.push_refs([f":refs/tags/{name}" for name in to_delete])
    updates = [f"refs/tags/{name}" for name in to_create]
    notes_after = repo.notes_head()
    if notes_after and notes_after != notes_before:
        updates.append("refs/notes/git1c")
    repo.push_refs(updates)

    result.tags_created, result.tags_deleted = to_create, to_delete
    if to_create or to_delete or result.notes_changed:
        log.info(
            "метаданные: тегов создано %s, удалено %s; заметки изменены у версий %s",
            len(to_create), len(to_delete), result.notes_changed,
        )  # fmt: skip
    return result
