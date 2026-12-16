"""Настройки переноса одного хранилища из файла TOML.

Пароли в файле не хранятся: указывается имя переменной окружения (``*_env``)
или путь к файлу с паролем (``*_file``).
"""

from __future__ import annotations

import dataclasses
import os
import tomllib
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .catalog import default_vendor_kind, vendor_slug
from .exporter import IbcmdExporter
from .gitrepo import GITIGNORE_BASE, GITIGNORE_VENDORS, Author, CommitSettings, GitRepo
from .model import Git1cError
from .sources import DesignerSource, Tool1cdSource
from .sources.base import VersionSource
from .vendors import VendorBranches, VendorInfo


@dataclasses.dataclass
class Settings:
    source: VersionSource
    exporter: IbcmdExporter
    repo: GitRepo
    commit: CommitSettings
    work_dir: Path
    start_version: int
    push_every: int
    metadata: bool = True
    vendors: VendorBranches | None = None


def _secret(section: dict, name: str, where: str) -> str:
    if f"{name}_env" in section:
        var = section[f"{name}_env"]
        if var not in os.environ:
            raise Git1cError(f"{where}: переменная окружения {var} не задана")
        return os.environ[var]
    if f"{name}_file" in section:
        return Path(section[f"{name}_file"]).read_text(encoding="utf-8").rstrip("\r\n")
    return ""


def _require(section: dict, key: str, where: str):
    if key not in section or section[key] in ("", None):
        raise Git1cError(f"{where}: не задан параметр {key}")
    return section[key]


def load(path: Path) -> Settings:
    with path.open("rb") as f:
        data = tomllib.load(f)
    repo_cfg = data.get("repository", {})
    src_cfg = data.get("source", {})
    exp_cfg = data.get("export", {})
    git_cfg = data.get("git", {})

    if repo_cfg.get("kind", "configuration") != "configuration":
        raise Git1cError("repository.kind: перенос хранилищ расширений пока не поддерживается")
    tz_name = _require(repo_cfg, "timezone", "repository")
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as e:
        raise Git1cError(f"repository.timezone: неизвестный часовой пояс {tz_name}") from e
    work_dir = Path(_require(repo_cfg, "work_dir", "repository"))

    kind = _require(src_cfg, "type", "source")
    timeout = float(src_cfg.get("timeout", 3600))
    source: VersionSource
    if kind == "tool1cd":
        source = Tool1cdSource(
            _require(src_cfg, "tool1cd", "source"),
            _require(src_cfg, "depot_file", "source"),
            timeout=timeout,
        )
    elif kind == "designer":
        source = DesignerSource(
            _require(src_cfg, "v8", "source"),
            _require(src_cfg, "infobase", "source"),
            _require(src_cfg, "repository", "source"),
            _require(src_cfg, "repository_user", "source"),
            _secret(src_cfg, "repository_password", "source"),
            infobase_user=src_cfg.get("infobase_user", ""),
            infobase_password=_secret(src_cfg, "infobase_password", "source"),
            display_wrapper=src_cfg.get("display_wrapper"),
            extra_env=src_cfg.get("extra_env"),
            timeout=timeout,
            stall_seconds=float(src_cfg.get("idle_timeout", 600)),
        )
    else:
        raise Git1cError(f"source.type: неизвестный источник {kind} (tool1cd или designer)")

    exporter = IbcmdExporter(
        _require(exp_cfg, "ibcmd", "export"),
        work_dir / "infobase",
        extra_env=exp_cfg.get("extra_env"),
        timeout=float(exp_cfg.get("timeout", 3600)),
    )
    use_vendors = bool(git_cfg.get("vendor_branches", True))
    repo = GitRepo(
        work_dir / "git",
        _require(git_cfg, "remote", "git"),
        git_cfg.get("branch", "master"),
        gitignore=GITIGNORE_BASE + (GITIGNORE_VENDORS if use_vendors else ""),
    )
    authors = {
        login: Author(a.get("name", login), _require(a, "email", f"authors.{login}"))
        for login, a in data.get("authors", {}).items()
    }
    commit = CommitSettings(
        repo_id=_require(repo_cfg, "id", "repository"),
        timezone=tz,
        committer=Author(
            git_cfg.get("committer_name", "git1c"),
            git_cfg.get("committer_email", "git1c@localhost"),
        ),
        email_domain=git_cfg.get("email_domain", "repo.1c.local"),
        authors=authors,
    )
    own_vendor = git_cfg.get("own_vendor_name", "")

    def resolve(vendor: str, name: str) -> VendorInfo:
        return VendorInfo(vendor_slug(vendor, name), default_vendor_kind(vendor, own_vendor))

    vendors = (
        VendorBranches(
            repo,
            work_dir,
            lambda infobase: IbcmdExporter(exporter.ibcmd, infobase, extra_env=exporter.extra_env),
            resolve,
            commit.committer,
        )
        if use_vendors
        else None
    )
    return Settings(
        source=source,
        exporter=exporter,
        repo=repo,
        commit=commit,
        work_dir=work_dir,
        start_version=int(repo_cfg.get("start_version", 1)),
        push_every=int(git_cfg.get("push_every", 1)),
        metadata=bool(git_cfg.get("metadata", True)),
        vendors=vendors,
    )
