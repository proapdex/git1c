"""Сборка базы из проектов группы GitLab (команда ``git1c build-base``, ADR 0005).

Выполняется в задании CI проекта ``build``:

1. Определяет состав и ссылки: снимок базы (указанный или последний) и переопределения
   ``CONFIG_REF`` / ``EXT_<ПУТЬ>_REF``.
2. Получает каждый проект на своей ссылке (поверхностно) токеном задания.
3. Создаёт чистую файловую базу ibcmd, загружает конфигурацию и расширения из XML,
   проверяет и применяет их.
4. Сохраняет cf и cfe и ``manifest.json`` (проекты, ссылки, коммиты, платформа).

Лицензия 1С не нужна.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import logging
import re
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path

from defusedxml import ElementTree

from . import proc, vendors
from .exporter import ibcmd_base
from .model import Git1cError
from .platforms import find_program
from .snapshots import PREFIX, TRAILER

log = logging.getLogger(__name__)


@dataclasses.dataclass
class Member:
    path: str  # путь проекта в группе базы
    ref: str  # ссылка, на которой берётся проект
    is_config: bool
    platform: str = ""
    commit: str = ""
    name: str = ""  # имя конфигурации или расширения из выгрузки
    source: str = ""  # откуда ссылка: снимок или переменная
    vendors: list[str] = dataclasses.field(default_factory=list)  # восстановленные выпуски поставщиков


def ref_variable(project_path: str) -> str:
    """Имя переменной ссылки расширения: ``EXT_<ПУТЬ>_REF``."""
    return "EXT_" + re.sub(r"[^A-Za-z0-9]", "_", project_path).upper() + "_REF"


class Git:
    """git с доступом к GitLab по токену задания (``CI_JOB_TOKEN``) или токену ``BUILD_TOKEN``."""

    def __init__(self, server: str, group: str, *, job_token: str = "", token: str = ""):
        self.base = f"{server.rstrip('/')}/{group.strip('/')}"
        user, secret = ("oauth2", token) if token else ("gitlab-ci-token", job_token)
        self.secrets: list[str] = []
        self.env = {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "0"}
        if secret:
            basic = base64.b64encode(f"{user}:{secret}".encode()).decode("ascii")
            self.env |= {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"http.{server.rstrip('/')}/.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
            }
            self.secrets = [secret, basic]

    def url(self, project: str) -> str:
        return f"{self.base}/{project.strip('/')}.git"

    def run(self, *args: str, cwd: Path | None = None) -> str:
        return proc.run(
            ["git", *args], env=self.env, cwd=cwd, secrets=self.secrets, timeout=3600
        ).stdout.strip()

    def latest_snapshot(self, project: str) -> str | None:
        out = self.run("ls-remote", "--tags", "--refs", self.url(project), f"refs/tags/{PREFIX}*")
        names = sorted(line.split("refs/tags/", 1)[1] for line in out.splitlines() if "refs/tags/" in line)
        return names[-1] if names else None

    def tag_message(self, project: str, tag: str) -> str:
        with tempfile.TemporaryDirectory(prefix="git1c-tag-") as d:
            self.run("init", "-q", "--bare", d)
            self.run(
                "-C", d, "fetch", "-q", "--depth=1", self.url(project), f"refs/tags/{tag}:refs/tags/{tag}"
            )
            return self.run("-C", d, "for-each-ref", "--format=%(contents)", f"refs/tags/{tag}")

    def checkout(self, project: str, ref: str, target: Path) -> str:
        target.mkdir(parents=True, exist_ok=True)
        self.run("init", "-q", str(target))
        self.run("-C", str(target), "fetch", "-q", "--depth=1", self.url(project), ref)
        self.run("-C", str(target), "checkout", "-q", "--detach", "FETCH_HEAD")
        return self.run("-C", str(target), "rev-parse", "HEAD")


def parse_snapshot(message: str) -> dict[str, tuple[str, str]]:
    """Путь проекта → (коммит, версия платформы) из сообщения тега снимка."""
    result = {}
    for line in message.splitlines():
        if line.startswith(f"{TRAILER}:"):
            parts = line.split(":", 1)[1].split()
            if len(parts) >= 2:
                result[parts[0]] = (parts[1], parts[3] if len(parts) > 3 else "")
    return result


def plan_members(git: Git, config_project: str, env: Mapping[str, str]) -> tuple[list[Member], str | None]:
    """Состав сборки: проекты снимка с переопределёнными ссылками."""
    snapshot = env.get("SNAPSHOT", "").strip() or git.latest_snapshot(config_project)
    members: list[Member] = []
    if snapshot:
        listed = parse_snapshot(git.tag_message(config_project, snapshot))
        if config_project not in listed:
            raise Git1cError(f"снимок {snapshot} не содержит проект конфигурации {config_project}")
        for path, (commit, platform) in listed.items():
            members.append(Member(path, commit, path == config_project, platform, source=snapshot))
    else:
        log.warning("снимков нет: собирается только конфигурация с основной ветки")
        members.append(Member(config_project, "HEAD", True, source="HEAD"))
    for m in members:
        var = "CONFIG_REF" if m.is_config else ref_variable(m.path)
        if env.get(var, "").strip():
            m.ref, m.source = env[var].strip(), var
    members.sort(key=lambda m: (not m.is_config, m.path))
    return members, snapshot


def restore_vendors(git: Git, ibcmd, project: str, checkout: Path, work: Path) -> list[str]:
    """Восстанавливает недостающие cf поставщиков из тегов выпусков (ADR 0007)."""
    src = checkout / "src"
    configs = vendors.read_parent_configurations(src)
    missing = [pc for pc in configs if not (src / vendors.PARENT_DIR / f"{pc.name}.cf").is_file()]
    if not missing:
        return []
    listed = git.run(
        "-C", str(checkout), "log", "-1", f"--format=%(trailers:key={vendors.TRAILER},valueonly)"
    )  # fmt: skip
    releases = {name: (slug, version) for slug, version, name in vendors.parse_trailers(listed)}
    restored = []
    for pc in missing:
        if pc.name not in releases:
            raise Git1cError(
                f"{project}: нет cf поставщика {pc.name} {pc.version} "
                f"и ссылки на его выпуск ({vendors.TRAILER})"
            )
        slug, version = releases[pc.name]
        tag = vendors.tag_name(slug, version)
        vendor_checkout = work / re.sub(r"[^\w.-]", "_", tag)
        git.checkout(project, f"refs/tags/{tag}", vendor_checkout)
        target = src / vendors.PARENT_DIR / f"{pc.name}.cf"
        target.parent.mkdir(parents=True, exist_ok=True)
        log.info("%s: восстановление cf поставщика %s из %s", project, pc.name, tag)
        ibcmd.restore_vendor(vendor_checkout / "src", target)
        shutil.rmtree(vendor_checkout, ignore_errors=True)
        restored.append(tag)
    return restored


def configuration_name(src: Path) -> str:
    """Имя конфигурации или расширения из ``Configuration.xml`` выгрузки."""
    root = ElementTree.parse(src / "Configuration.xml").getroot()
    for el in root.iter():
        if el.tag.endswith("Properties"):
            for child in el:
                if child.tag.endswith("}Name") or child.tag == "Name":
                    return (child.text or "").strip()
    raise Git1cError(f"{src}/Configuration.xml: не найдено имя конфигурации")


class Ibcmd:
    def __init__(self, program: Path, db: Path, env: Mapping[str, str]):
        self.program = str(program)
        self.db = db
        self.env = dict(env)

    def restore_vendor(self, xml_dir: Path, target: Path) -> None:
        """cf поставщика из выгрузки его ветки (ADR 0007): отдельная служебная база."""
        db = self.db.with_name(self.db.name + "-vendor")
        proc.run([self.program, "infobase", "create", *ibcmd_base(db)], env=self.env, timeout=3600)
        try:
            for args in (("config", "import", str(xml_dir)), ("config", "save", str(target))):
                proc.run([self.program, "infobase", *args, *ibcmd_base(db)], env=self.env, timeout=3600)
        finally:
            shutil.rmtree(db, ignore_errors=True)
            shutil.rmtree(db.with_name(db.name + ".data"), ignore_errors=True)

    def __call__(self, *args: str) -> None:
        proc.run([self.program, *args, *ibcmd_base(self.db)], env=self.env, timeout=3600)

    def build(self, members: list[Member], sources: dict[str, Path], out: Path) -> list[Path]:
        proc.run([self.program, "infobase", "create", *ibcmd_base(self.db)], env=self.env, timeout=3600)
        files = []
        for m in members:
            ext = [] if m.is_config else [f"--extension={m.name}"]
            log.info("загрузка %s %s (%s)", "конфигурации" if m.is_config else "расширения", m.name, m.path)
            self("infobase", "config", "import", *ext, str(sources[m.path]))
            self("infobase", "config", "check", *ext)
            self("infobase", "config", "apply", "--force", *ext)
            target = out / (f"{m.name}.cf" if m.is_config else f"{m.name}.cfe")
            self("infobase", "config", "save", *ext, str(target))
            files.append(target)
        return files


def build_base(
    env: Mapping[str, str],
    out: Path,
    *,
    platforms_dir: Path | None,
    platform_env: Mapping[str, str],
    ibcmd_factory=Ibcmd,
) -> dict:
    """Собирает базу по переменным окружения задания CI. Возвращает манифест."""
    for var in ("CI_SERVER_URL", "CI_PROJECT_NAMESPACE", "BUILD_CONFIG_PROJECT"):
        if not env.get(var):
            raise Git1cError(f"не задана переменная {var}")
    config_project = env["BUILD_CONFIG_PROJECT"].strip("/")
    git = Git(
        env["CI_SERVER_URL"],
        env["CI_PROJECT_NAMESPACE"],
        job_token=env.get("CI_JOB_TOKEN", ""),
        token=env.get("BUILD_TOKEN", ""),
    )
    members, snapshot = plan_members(git, config_project, env)
    config = members[0]
    platform = env.get("PLATFORM_VERSION", "").strip() or config.platform
    if not platform:
        raise Git1cError("версия платформы неизвестна: задайте PLATFORM_VERSION")
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="git1c-build-") as tmp:
        work = Path(tmp)
        sources = {}
        ibcmd = ibcmd_factory(find_program(platforms_dir, platform, "ibcmd"), work / "ib", platform_env)
        for m in members:
            repo = work / "src" / re.sub(r"[^\w.-]", "_", m.path)
            m.commit = git.checkout(m.path, m.ref, repo)
            sources[m.path] = repo / "src"
            m.name = configuration_name(sources[m.path])
            log.info("%s: %s (%s) → %s", m.path, m.ref, m.source, m.commit[:12])
            m.vendors = restore_vendors(git, ibcmd, m.path, repo, work / "vendors")
        files = ibcmd.build(members, sources, out)
    manifest = {
        "snapshot": snapshot,
        "platform": platform,
        "projects": [
            {
                "path": m.path,
                "kind": "configuration" if m.is_config else "extension",
                "name": m.name,
                "ref": m.ref,
                "source": m.source,
                "commit": m.commit,
                "vendors": m.vendors,
            }
            for m in members
        ],
        "files": [f.name for f in files],
    }
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest
