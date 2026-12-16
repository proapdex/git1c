"""Локальный Git-репозиторий переноса.

Связь коммита с версией хранилища хранится в служебных строках (git trailers) сообщения:
``Repo-Id`` и ``Repo-Version``. Последняя перенесённая версия определяется по удалённой
ветке, поэтому после сбоя между push и записью состояния повтор не создаёт дублей.
"""

from __future__ import annotations

import dataclasses
import logging
import re
import shutil
from pathlib import Path
from zoneinfo import ZoneInfo

from . import proc
from .model import AccessError, ConflictError, Git1cError, Version

log = logging.getLogger(__name__)

NOTES_REF = "refs/notes/git1c"
# Временные ветки загрузки частями: refs/heads/git1c-upload/<ветка>.
UPLOAD_PREFIX = "git1c-upload/"
# Размер части, если лимит GitLab неизвестен (лимит прокси, HTTP 413).
DEFAULT_PART_BYTES = 50 << 20
# Локальная ссылка на последнюю часть: держит её объекты на время публикации.
UPLOAD_REF = "refs/git1c/upload"

SOURCE_DIR = "src"
GITIGNORE_BASE = f"/{SOURCE_DIR}/ConfigDumpInfo.xml\n"
# cf поставщиков хранятся как выгрузка в ветках vendor/… и восстанавливаются при сборке (ADR 0007).
GITIGNORE_VENDORS = f"/{SOURCE_DIR}/Ext/ParentConfigurations/*.cf\n"
GITIGNORE = GITIGNORE_BASE


@dataclasses.dataclass(frozen=True)
class Author:
    name: str
    email: str


@dataclasses.dataclass
class CommitSettings:
    repo_id: str
    timezone: ZoneInfo
    committer: Author
    email_domain: str = "repo.1c.local"
    authors: dict[str, Author] = dataclasses.field(default_factory=dict)

    def author_for(self, login: str) -> Author:
        if login in self.authors:
            return self.authors[login]
        return Author(login or "unknown", f"{slug(login)}@{self.email_domain}")


_TRANSLIT = str.maketrans(
    {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
        "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
        "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts",
        "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
        "я": "ya",
    }
)  # fmt: skip


def slug(login: str) -> str:
    s = login.lower().translate(_TRANSLIT)
    return re.sub(r"[^a-z0-9._-]+", "-", s).strip("-.") or "user"


def commit_message(v: Version, repo_id: str, extra_trailers: list[str] | tuple[str, ...] = ()) -> str:
    body = v.comment.strip() or f"Версия хранилища {v.number}"
    trailers = [f"Repo-Id: {repo_id}", f"Repo-Version: {v.number}", f"Repo-User: {v.user}"]
    trailers += [f"Repo-Label: {label.name}" for label in v.labels]
    if v.platform:
        trailers.append(f"Repo-Platform: {v.platform}")
    if v.source_hash:
        trailers.append(f"Repo-Source-Hash: {v.source_hash}")
    trailers += list(extra_trailers)
    return f"{body}\n\n" + "\n".join(trailers) + "\n"


@dataclasses.dataclass
class HeadInfo:
    """Вершина ветки GitLab: чья это история и до какой версии хранилища."""

    sha: str
    subject: str
    author: str
    date: str  # ISO 8601 с часовым поясом (дата автора)
    repo_id: str = ""  # Repo-Id: пусто — коммит создан не переносом
    version: int | None = None  # Repo-Version
    user: str = ""  # Repo-User

    @classmethod
    def from_commit(cls, sha: str, message: str, author: str, date: str) -> HeadInfo:
        trailers = parse_trailers(message)
        ver = trailers.get("Repo-Version", "")
        return cls(
            sha=sha,
            subject=message.strip().splitlines()[0] if message.strip() else "",
            author=author,
            date=date,
            repo_id=trailers.get("Repo-Id", ""),
            version=int(ver) if ver.isdigit() else None,
            user=trailers.get("Repo-User", ""),
        )

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


def parse_trailers(message: str) -> dict[str, str]:
    """Служебные строки ``Ключ: значение`` последнего абзаца сообщения коммита."""
    blocks = [b for b in message.strip().split("\n\n") if b.strip()]
    if len(blocks) < 2:
        return {}
    result: dict[str, str] = {}
    for line in blocks[-1].splitlines():
        key, sep, value = line.partition(": ")
        if not sep or not re.fullmatch(r"[A-Za-z0-9-]+", key):
            return {}
        result.setdefault(key, value.strip())
    return result


class GitRepo:
    def __init__(
        self,
        path: Path,
        remote: str,
        branch: str,
        *,
        timeout: float = 3600,
        env: dict[str, str] | None = None,
        secrets: list[str] | None = None,
        gitignore: str = GITIGNORE,
    ):
        self.path = path
        self.remote = remote
        self.branch = branch
        self.timeout = timeout
        # Переменные окружения для каждого вызова git (например, доступ к GitLab). Зависшая
        # передача по HTTP (меньше 1 КБ/с дольше 2 минут) прерывается, не дожидаясь тайм-аута.
        self.env = NETWORK_ENV | dict(env or {})
        self.secrets = list(secrets or [])
        self.gitignore = gitignore
        # Размер части при загрузке частями; None — половина лимита из ответа GitLab.
        self.push_part_bytes: int | None = None

    @property
    def source_dir(self) -> Path:
        return self.path / SOURCE_DIR

    def git(self, *args: str, env: dict | None = None, input_text: str | None = None, check=True) -> str:
        try:
            res = proc.run(
                ["git", "-C", str(self.path), *args],
                env=self.env | (env or {}),
                secrets=self.secrets,
                input_text=input_text,
                timeout=self.timeout,
                check=check,
            )
        except proc.CommandError as e:
            raise classify_git_error(e) from e
        return res.stdout.strip()

    def prepare(self) -> None:
        """Создаёт репозиторий при необходимости и приводит рабочую копию к опубликованной ветке."""
        if not (self.path / ".git").exists():
            self.path.mkdir(parents=True, exist_ok=True)
            self.git("init", "-q", "-b", self.branch)
            self.git("remote", "add", "origin", self.remote)
        for key, value in (
            ("core.quotepath", "false"),
            ("core.autocrlf", "false"),
            ("core.safecrlf", "false"),
            ("commit.gpgsign", "false"),
        ):
            self.git("config", key, value)
        self.git("remote", "set-url", "origin", self.remote)
        # теги и заметки берутся только из удалённого репозитория: локальные остатки
        # прерванного запуска удаляются
        stale = self.git("for-each-ref", "--format=delete %(refname)", "refs/tags", "refs/notes")
        if stale:
            self.git("update-ref", "--stdin", input_text=stale + "\n")
        refspecs = [
            "+refs/tags/*:refs/tags/*",
            "+refs/notes/*:refs/notes/*",
            "+refs/heads/vendor/*:refs/remotes/origin/vendor/*",
        ]
        has_branch = bool(self.git("ls-remote", "--heads", "origin", self.branch))
        if not has_branch and self.head_exists():
            # Опубликованная история — в GitLab. Ветки там нет (проект удалён или пересоздан):
            # локальные коммиты не опубликованы, перенос начинается заново с чистой копии.
            log.warning("ветки %s нет в GitLab: локальная копия сброшена, перенос — заново", self.branch)
            shutil.rmtree(self.path)
            self.prepare()
            return
        if has_branch:
            refspecs.insert(0, f"+refs/heads/{self.branch}:refs/remotes/origin/{self.branch}")
        self.git("fetch", "-q", "--no-tags", "origin", *refspecs)
        if has_branch:
            self.git("checkout", "-q", "-B", self.branch, f"origin/{self.branch}")
            self.git("reset", "-q", "--hard", f"origin/{self.branch}")
            # ConfigDumpInfo.xml не хранится в Git, но нужен для инкрементальной выгрузки
            # cf поставщиков тоже: без них выгрузка не загружается, а --sync их не пересоздаёт.
            keep = [f"/{SOURCE_DIR}/ConfigDumpInfo.xml", f"/{SOURCE_DIR}/Ext/ParentConfigurations/"]
            self.git("clean", "-qfdx", *(arg for path in keep for arg in ("-e", path)))
        (self.path / ".gitignore").write_text(self.gitignore, encoding="utf-8")

    def head_exists(self) -> bool:
        return bool(self.git("rev-parse", "-q", "--verify", "HEAD", check=False))

    def last_version(self, repo_id: str) -> int:
        """Номер версии хранилища в последнем коммите ветки; 0, если коммитов нет."""
        if not self.head_exists():
            return 0
        fmt = "%(trailers:key=Repo-Id,valueonly,separator=%x1f)%x1e%(trailers:key=Repo-Version,valueonly)"
        rid, _, ver = self.git("log", "-1", f"--format={fmt}").partition("\x1e")
        if rid.strip() != repo_id or not ver.strip().isdigit():
            raise ConflictError(
                f"последний коммит ветки {self.branch} не создан переносом хранилища {repo_id}; "
                "публикация остановлена: уберите посторонний коммит из ветки или укажите другую ветку"
            )
        return int(ver.strip())

    def head_info(self) -> HeadInfo | None:
        """Вершина ветки (после ``prepare`` — опубликованная); None — коммитов нет."""
        if not self.head_exists():
            return None
        sha, author, date, message = self.git("log", "-1", "--format=%H%x1f%an <%ae>%x1f%aI%x1f%B").split(
            "\x1f", 3
        )
        return HeadInfo.from_commit(sha, message, author, date)

    def clear_tree(self) -> None:
        """Убирает из рабочей копии все файлы: следующий коммит — только выгрузка версии
        (перенос поверх чужой истории; сами коммиты истории остаются)."""
        self.git("rm", "-r", "-q", "-f", "--ignore-unmatch", "--", ".")
        self.git("clean", "-q", "-f", "-d", "-x")
        (self.path / ".gitignore").write_text(self.gitignore, encoding="utf-8")

    def last_trailer(self, key: str) -> str:
        """Значение служебной строки ``key`` в последнем коммите ветки ('' — нет коммитов или строки)."""
        if not self.head_exists():
            return ""
        return self.git("log", "-1", f"--format=%(trailers:key={key},valueonly)").strip()

    def tag_commit(self, tag: str) -> str:
        """Коммит, на который указывает тег ('' — тега нет)."""
        return self.git("rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}", check=False)

    def branch_commit(self, branch: str) -> str:
        """Вершина ветки: локальная, иначе полученная из удалённого репозитория ('' — нет)."""
        for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
            sha = self.git("rev-parse", "-q", "--verify", f"{ref}^{{commit}}", check=False)
            if sha:
                return sha
        return ""

    def write_tree_from(self, directory: Path) -> str:
        """Дерево Git из каталога (с его .gitignore) без изменения рабочей копии и индекса."""
        index = self.path / ".git" / "git1c-tree.index"
        index.unlink(missing_ok=True)
        env = {"GIT_INDEX_FILE": str(index)}
        try:
            self.git("--work-tree", str(directory), "add", "-A", ".", env=env)
            return self.git("write-tree", env=env)
        finally:
            index.unlink(missing_ok=True)

    def commit_tree(self, tree: str, parents: list[str], message: str, ident: dict[str, str]) -> str:
        args = ["commit-tree", tree]
        for p in parents:
            args += ["-p", p]
        return self.git(*args, "-F", "-", env=ident, input_text=message)

    def commit(
        self,
        v: Version,
        settings: CommitSettings,
        *,
        extra_parents: list[str] | tuple[str, ...] = (),
        extra_trailers: list[str] | tuple[str, ...] = (),
    ) -> str:
        """Коммит версии; возвращает его хеш. ``extra_parents`` — выпуски поставщиков."""
        self.git("add", "-A")
        author = settings.author_for(v.user)
        env = {
            "GIT_AUTHOR_NAME": author.name,
            "GIT_AUTHOR_EMAIL": author.email,
            "GIT_AUTHOR_DATE": v.date.replace(tzinfo=settings.timezone).isoformat(),
            "GIT_COMMITTER_NAME": settings.committer.name,
            "GIT_COMMITTER_EMAIL": settings.committer.email,
        }
        message = commit_message(v, settings.repo_id, extra_trailers)
        if not extra_parents:
            self.git(
                "commit", "-q", "--allow-empty", "--no-verify", "--cleanup=verbatim", "-F", "-",
                env=env,
                input_text=message,
            )  # fmt: skip
            return self.git("rev-parse", "HEAD")
        # Коммит слияния с выпусками поставщиков: дерево — выгрузка версии хранилища.
        tree = self.git("write-tree")
        head = self.git("rev-parse", "-q", "--verify", "HEAD", check=False)
        commit = self.commit_tree(tree, ([head] if head else []) + list(extra_parents), message, env)
        self.git("update-ref", "HEAD", commit)
        return commit

    def remote_head(self) -> str:
        """Хеш вершины ветки в удалённом репозитории ('' — ветки нет)."""
        out = self.git("ls-remote", "--heads", "origin", f"refs/heads/{self.branch}")
        return out.split()[0] if out else ""

    def confirm_published(self) -> str:
        """Проверяет, что удалённая ветка указывает на локальный HEAD; возвращает хеш."""
        if not self.head_exists():
            return ""
        local, remote = self.git("rev-parse", "HEAD"), self.remote_head()
        if local != remote:
            raise ConflictError(
                f"публикация не подтверждена: ветка {self.branch} в GitLab — {remote[:12] or 'нет'}, "
                f"локально — {local[:12]}"
            )
        return local

    def push(self) -> None:
        """Публикует ветку без принудительной перезаписи; расхождение с удалённой веткой — ошибка."""
        self.push_refs([f"HEAD:refs/heads/{self.branch}"])

    def version_commits(self, repo_id: str) -> dict[int, tuple[str, str]]:
        """Коммиты ветки, созданные переносом хранилища: номер версии → (хеш, сообщение)."""
        if not self.head_exists():
            return {}
        fmt = "%H%x1f%(trailers:key=Repo-Id,valueonly)%x1f%(trailers:key=Repo-Version,valueonly)%x1f%B%x1e"
        result: dict[int, tuple[str, str]] = {}
        # Только первые родители: коммиты веток поставщиков в учёт версий не попадают (ADR 0004).
        for rec in self.git("log", "--first-parent", f"--format={fmt}").split("\x1e"):
            parts = rec.strip("\n").split("\x1f")
            if len(parts) != 4:
                continue
            sha, rid, ver, message = parts
            if rid.strip() == repo_id and ver.strip().isdigit():
                result.setdefault(int(ver.strip()), (sha, message))
        return result

    def tags(self) -> dict[str, tuple[str, str]]:
        """Теги: имя → (тип объекта, сообщение аннотированного тега)."""
        fmt = "%(refname:strip=2)%1f%(objecttype)%1f%(contents)%1e"
        result = {}
        for rec in self.git("for-each-ref", f"--format={fmt}", "refs/tags").split("\x1e"):
            parts = rec.strip("\n").split("\x1f")
            if len(parts) == 3:
                result[parts[0]] = (parts[1], parts[2])
        return result

    def create_tag(self, name: str, commit: str, message: str, tagger: dict[str, str]) -> None:
        self.git("tag", "-a", "--cleanup=verbatim", "-F", "-", name, commit, env=tagger, input_text=message)

    def delete_tag(self, name: str) -> None:
        self.git("tag", "-d", name)

    def note(self, commit: str) -> str:
        res = proc.run(
            ["git", "-C", str(self.path), "notes", f"--ref={NOTES_REF}", "show", commit],
            env=self.env or None,
            secrets=self.secrets,
            timeout=self.timeout,
            check=False,
        )
        return res.stdout if res.returncode == 0 else ""

    def set_note(self, commit: str, text: str, committer: dict[str, str]) -> None:
        self.git("notes", f"--ref={NOTES_REF}", "add", "-f", "-F", "-", commit,
                 env=committer, input_text=text)  # fmt: skip

    def remove_note(self, commit: str, committer: dict[str, str]) -> None:
        self.git("notes", f"--ref={NOTES_REF}", "remove", "--ignore-missing", commit, env=committer)

    def notes_head(self) -> str:
        return self.git("rev-parse", "-q", "--verify", NOTES_REF, check=False)

    def push_refs(self, refspecs: list[str]) -> None:
        """Атомарно публикует ссылки без принудительной перезаписи (``:ref`` — удаление).

        Если GitLab отклоняет push по размеру (Maximum push size), объекты загружаются
        частями через временную ветку (:meth:`upload_in_parts`), затем ссылки публикуются снова.
        """
        if not refspecs:
            return
        try:
            self._push(refspecs)
        except PushTooLargeError as e:
            log.warning("push больше лимита GitLab %s: загрузка частями", _size(e.limit) if e.limit else "—")
            try:
                sources = [r.partition(":")[0] for r in refspecs if not r.startswith(":")]
                self.upload_in_parts(sources, e.limit)
                self._push(refspecs)
            except PushTooLargeError as again:
                raise PushTooLargeError(
                    f"GitLab отклонил push по размеру и при загрузке частями: увеличьте Maximum push "
                    f"size в GitLab (и лимит тела запроса прокси перед ним). {again}",
                    again.limit,
                ) from again
            finally:
                try:
                    self._delete_upload_branch()
                except Git1cError as cleanup:  # не заслоняет ошибку публикации; удалится при следующей
                    log.warning("временная ветка %s не удалена: %s", self.upload_branch, cleanup)

    def _push(self, refspecs: list[str]) -> None:
        self.git("-c", "pack.useBitmaps=true", "-c", "push.useBitmaps=true",
                 "push", "-q", "--atomic", "origin", *refspecs)  # fmt: skip

    @property
    def upload_branch(self) -> str:
        return f"{UPLOAD_PREFIX}{self.branch}"

    def upload_in_parts(self, sources: list[str], limit: int | None = None) -> None:
        """Загружает в GitLab содержимое файлов, недостающее для ``sources``, частями меньше лимита.

        Части — цепочка служебных коммитов во временной ветке (без запуска CI): дерево части —
        плоский список файлов, поэтому каждый push передаёт только новые файлы. После загрузки
        ветка остаётся, пока не опубликованы настоящие ссылки: по ней и по индексу достижимости
        git понимает, что файлы на сервере уже есть. Удаляет ветку вызывающий
        (:meth:`_delete_upload_branch`).
        """
        budget = self.push_part_bytes or (limit // 2 if limit else DEFAULT_PART_BYTES)
        self._delete_upload_branch()
        known = self._remote_commits()
        # Обычный обход git исключает из push только объекты, достижимые через общую историю:
        # файлы веток GitLab, не связанных с публикуемой (другие ветки, части загрузки), ушли бы
        # заново. Индекс достижимости (bitmap) по всем ссылкам даёт точную разность.
        self.git("repack", "-q", "-a", "-d", "-b")
        listing = self.git(
            "rev-list", "--objects", "--no-object-names", "--use-bitmap-index",
            *sources, "--not", *known, "--",
        )  # fmt: skip
        objects = listing.split()
        if not objects:
            return
        sizes = self.git(
            "cat-file", "--batch-check=%(objecttype) %(objectname) %(objectsize:disk)",
            input_text="\n".join(objects) + "\n",
        )  # fmt: skip
        parts: list[list[str]] = [[]]
        used = 0
        for line in sizes.splitlines():
            kind, sha, size = line.split()
            if kind != "blob":
                continue  # деревья и коммиты небольшие и уходят с настоящими ссылками
            if parts[-1] and used + int(size) > budget:
                parts.append([])
                used = 0
            parts[-1].append(sha)
            used += int(size)
        parent = ""
        ident = {
            "GIT_AUTHOR_NAME": "git1c", "GIT_AUTHOR_EMAIL": "git1c@localhost",
            "GIT_COMMITTER_NAME": "git1c", "GIT_COMMITTER_EMAIL": "git1c@localhost",
        }  # fmt: skip
        for n, blobs in enumerate(p for p in parts if p):
            tree = self.git("mktree", input_text="".join(f"100644 blob {b}\t{b}\n" for b in blobs))
            message = f"git1c: загрузка части {n + 1} из {len(parts)} (временная ветка)\n"
            parent = self.commit_tree(tree, [parent] if parent else [], message, ident)
            log.info("загрузка части %s из %s: %s файлов", n + 1, len(parts), len(blobs))
            self._push_skip_ci(f"{parent}:refs/heads/{self.upload_branch}")
            self.git("update-ref", UPLOAD_REF, parent)
        # Индекс достижимости заново — теперь и по частям, иначе итоговый push отправит их файлы.
        self.git("repack", "-q", "-a", "-d", "-b")

    def _push_skip_ci(self, refspec: str) -> None:
        """Push служебной ветки без запуска CI в GitLab (push option ci.skip)."""
        try:
            self.git("push", "-q", "-o", "ci.skip", "origin", refspec)
        except proc.CommandError as e:
            if "does not support push options" not in (e.result.output if e.result else str(e)):
                raise
            self.git("push", "-q", "origin", refspec)

    def _remote_commits(self) -> list[str]:
        """Коммиты, на которые указывают ссылки GitLab и которые есть локально."""
        shas = {line.split()[0] for line in self.git("ls-remote", "origin").splitlines() if line.strip()}
        if not shas:
            return []
        out = self.git(
            "cat-file", "--batch-check=%(objectname) %(objecttype)", input_text="\n".join(sorted(shas)) + "\n"
        )
        rows = (line.split() for line in out.splitlines())
        return [r[0] for r in rows if len(r) == 2 and r[1] in ("commit", "tag")]

    def _delete_upload_branch(self) -> None:
        self.git("update-ref", "-d", UPLOAD_REF)
        if self.git("ls-remote", "--heads", "origin", f"refs/heads/{self.upload_branch}"):
            self.git("push", "-q", "origin", f":refs/heads/{self.upload_branch}")


class PushTooLargeError(Git1cError):
    """GitLab отклонил push: размер больше лимита (Maximum push size или лимит прокси)."""

    kind = "push_too_large"
    retryable = False

    def __init__(self, message: str, limit: int | None = None):
        super().__init__(message)
        self.limit = limit


_TOO_LARGE = ("pack exceeds maximum allowed size", "the requested url returned error: 413")
_LIMIT = re.compile(r"pack exceeds maximum allowed size \(([\d.]+) (bytes|KiB|MiB|GiB)\)")
_UNITS = {"bytes": 1, "KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30}


def _size(n: int) -> str:
    return f"{n / (1 << 20):.0f} МиБ"


_CONFLICT = ("[rejected]", "non-fast-forward", "fetch first", "stale info", "already exists")
_ACCESS = (
    "authentication failed",
    "could not read username",
    "http basic: access denied",
    "the requested url returned error: 401",
    "the requested url returned error: 403",
    "permission denied",
    "not allowed to push",
    "you are not allowed",
)


NETWORK_ENV = {"GIT_HTTP_LOW_SPEED_LIMIT": "1000", "GIT_HTTP_LOW_SPEED_TIME": "120"}


def classify_git_error(e: proc.CommandError) -> Git1cError:
    """Отказ GitLab в доступе и отклонённая публикация не исправляются повтором."""
    raw = e.result.output if e.result else str(e)
    text = raw.lower()
    if any(m in text for m in _TOO_LARGE):
        found = _LIMIT.search(raw)
        limit = int(float(found.group(1)) * _UNITS[found.group(2)]) if found else None
        return PushTooLargeError(
            f"GitLab отклонил push по размеру{f' (лимит {_size(limit)})' if limit else ''}: {e}", limit
        )
    if any(m in text for m in _ACCESS):
        return AccessError(f"нет доступа к удалённому репозиторию: проверьте токен и права. {e}")
    if any(m in text for m in _CONFLICT):
        return ConflictError(f"удалённый репозиторий отклонил публикацию (ветка изменена не переносом): {e}")
    return e
