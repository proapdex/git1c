"""Снимки базы (ADR 0004, ADR 0005).

Снимок — одноимённый аннотированный тег ``snapshot/<ГГГГММДДTЧЧММССZ>`` на вершине ветки
каждого проекта базы. Теги создаются через API GitLab: сначала в проектах расширений,
последним — в проекте основной конфигурации. Снимок полный, только если его тег есть в
проекте конфигурации.

В сообщении тега для каждого проекта — строка ``Snapshot-Project: <путь> <коммит>
<версия хранилища> <версия платформы>``. По ней проект сборки (``build``) получает
согласованный набор и версию платформы.

Задание снимка ставится после опроса, который опубликовал новые версии, с задержкой:
изменения конфигурации и расширений, опубликованные за это время, попадают в один снимок.
Если вершины веток не изменились с прошлого снимка, новый не создаётся.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import logging

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from . import queue
from .catalog import BUILD_PROJECT
from .db.models import Base1c, GitlabConnection, Repository, RepositoryVersion, utcnow
from .gitlab import GitlabClient, GitlabError
from .model import Git1cError
from .security import SecretBox
from .settings import Settings
from .worker import JobContext

log = logging.getLogger(__name__)

SNAPSHOT = "snapshot"
PREFIX = "snapshot/"
DELAY = dt.timedelta(minutes=2)
TRAILER = "Snapshot-Project"


def base_key(base_id: int) -> str:
    return f"base:{base_id}"


def submit(engine: Engine, base_id: int, *, delay: dt.timedelta = DELAY) -> tuple[int, bool]:
    return queue.submit(
        engine,
        SNAPSHOT,
        {"base_id": base_id},
        dedup_key=base_key(base_id),
        not_before=utcnow() + delay,
    )


def tag_name(now: dt.datetime) -> str:
    return PREFIX + now.astimezone(dt.UTC).strftime("%Y%m%dT%H%M%SZ")


@dataclasses.dataclass(frozen=True)
class Member:
    path: str  # путь проекта в группе базы
    project_id: int
    commit: str
    version: int | None
    platform: str
    is_extension: bool


def message(name: str, members: list[Member]) -> str:
    lines = [
        f"{TRAILER}: {m.path} {m.commit} {m.version if m.version is not None else '-'} {m.platform}"
        for m in sorted(members, key=lambda m: (m.is_extension, m.path))
    ]
    return f"Снимок базы {name}\n\n" + "\n".join(lines) + "\n"


def parse_commits(text: str) -> dict[str, str]:
    """Путь проекта → коммит из сообщения тега снимка."""
    result = {}
    for line in text.splitlines():
        if line.startswith(f"{TRAILER}:"):
            parts = line.split(":", 1)[1].split()
            if len(parts) >= 2:
                result[parts[0]] = parts[1]
    return result


class SnapshotHandler:
    """Обработчик заданий ``snapshot`` для ``WorkerService``."""

    def __init__(self, engine: Engine, settings: Settings, client_factory=GitlabClient):
        self.engine = engine
        self.settings = settings
        self.client_factory = client_factory

    def __call__(self, ctx: JobContext) -> None:
        base_id = ctx.job.payload["base_id"]
        with Session(self.engine) as db:
            base = db.get(Base1c, base_id)
            if base is None or not base.snapshots:
                log.info("база %s: снимки отключены", base_id, extra={"job_id": ctx.job.id})
                return
            conn = db.get(GitlabConnection, base.gitlab_connection_id)
            if conn.token_enc is None:
                raise Git1cError("для снимков нужен токен GitLab в подключении")
            if self.settings.encryption_key is None:
                raise Git1cError("не задан ключ шифрования (GIT1C_ENCRYPTION_KEY)")
            token = SecretBox(self.settings.encryption_key.get_secret_value()).decrypt(conn.token_enc)
            repos = list(db.scalars(select(Repository).where(Repository.base_id == base_id)))
            pushed = dict(
                db.execute(
                    select(RepositoryVersion.repository_id, func.max(RepositoryVersion.number))
                    .where(RepositoryVersion.pushed_at.is_not(None))
                    .group_by(RepositoryVersion.repository_id)
                ).all()
            )
            group = base.group_path
            conn_url, ca_file = conn.url, conn.ca_file
            template_project = template_project_path(conn)
            template = (template_project, conn.ci_template_ref) if base.build_project else None
        with self.client_factory(conn_url, token, ca_file=ca_file) as gl:
            if template and template[0]:
                try:
                    ensure_template_project(gl, template[0], template[1])
                    ensure_build_project(gl, group, repos, *template)
                except GitlabError as e:
                    if e.retryable:
                        raise
                    log.warning("проект сборки базы %s не настроен: %s", base_id, e)
            created = create_snapshot(gl, group, repos, pushed)
        if created:
            log.info("база %s: снимок %s", base_id, created, extra={"job_id": ctx.job.id})


def create_snapshot(gl, group: str, repos: list[Repository], pushed: dict[int, int]) -> str | None:
    """Создаёт снимок или возвращает ``None``, если создавать нечего."""
    members: list[Member] = []
    config: Member | None = None
    for repo in repos:
        project = gl.project(f"{group}/{repo.project_path}")
        head = gl.branch_head(project["id"], repo.branch) if project else None
        if head is None:
            log.info("снимок: проект %s ещё не опубликован, пропущен", repo.project_path)
            continue
        m = Member(
            repo.project_path,
            project["id"],
            head,
            pushed.get(repo.id),
            repo.platform_version,
            repo.is_extension,
        )
        members.append(m)
        if not repo.is_extension:
            config = m
    if config is None:
        log.info("снимок: проект основной конфигурации не опубликован — снимок не создаётся")
        return None
    previous = gl.tags(config.project_id, prefix=PREFIX, limit=1)
    if previous and parse_commits(previous[0].get("message") or "") == {m.path: m.commit for m in members}:
        log.info("снимок: с прошлого снимка %s изменений нет", previous[0]["name"])
        return None
    name = tag_name(utcnow())
    text = message(name, members)
    # Расширения первыми, конфигурация последней: снимок полный, когда тег есть в конфигурации.
    for m in sorted(members, key=lambda m: not m.is_extension):
        gl.create_tag(m.project_id, name, m.commit, text)
    return name


TEMPLATE_PROJECT = "ci-templates"


def template_project_path(conn: GitlabConnection) -> str | None:
    """Проект шаблонов CI: заданный в подключении или <корневая группа>/ci-templates."""
    if conn.ci_template_project:
        return conn.ci_template_project
    if conn.root_group:
        return f"{conn.root_group.strip('/')}/{TEMPLATE_PROJECT}"
    return None


def template_text() -> str:
    from importlib.resources import files

    return files("git1c").joinpath("templates/ci/build.yml").read_text(encoding="utf-8")


def ensure_template_project(gl, path: str, ref: str) -> None:
    """Проект шаблонов CI: если его нет — создаётся с ``build.yml`` этой версии git1c.
    Существующий проект не меняется: шаблоном дальше владеет команда."""
    group, _, name = path.strip("/").rpartition("/")
    project, created = gl.ensure_project(group, name, name="Шаблоны CI git1c")
    if created:
        gl.commit_files(project["id"], ref, "ci: шаблон сборки базы git1c", {"build.yml": template_text()})
        log.info("создан проект шаблонов CI %s", path)


def build_ci_yaml(template_project: str, template_ref: str, config_project: str) -> str:
    """``.gitlab-ci.yml`` проекта сборки: подключение общего шаблона git1c (ADR 0005)."""
    q = json.dumps  # строка JSON — допустимая строка YAML
    return (
        "# Сборка базы git1c: шаблон подключается из центрального проекта шаблонов.\n"
        "# Запуск — вручную (CI/CD → Run pipeline), переменные описаны в шаблоне.\n"
        "include:\n"
        f"  - project: {q(template_project)}\n"
        f"    ref: {q(template_ref)}\n"
        '    file: "/build.yml"\n'
        "\n"
        "variables:\n"
        f"  BUILD_CONFIG_PROJECT: {q(config_project)}\n"
    )


def ensure_build_project(gl, group: str, repos: list[Repository], template_project: str, template_ref: str):
    """Проект ``build`` в группе базы: создаётся один раз, дальше им владеет команда.

    Токену задания проекта сборки разрешается доступ к проектам базы.
    Возвращает id проекта сборки или ``None``, если в базе нет основной конфигурации.
    """
    config = next((r for r in repos if not r.is_extension), None)
    if config is None:
        return None
    project, created = gl.ensure_project(group, BUILD_PROJECT, name="Сборка базы")
    if created:
        gl.commit_files(
            project["id"],
            "main",
            "ci: сборка базы git1c",
            {".gitlab-ci.yml": build_ci_yaml(template_project, template_ref, config.project_path)},
        )
        log.info("создан проект сборки %s/%s", group, BUILD_PROJECT)
    for repo in repos:
        target = gl.project(f"{group}/{repo.project_path}")
        if target is not None and gl.allow_job_token(target["id"], project["id"]):
            log.info("проекту сборки разрешён доступ к %s/%s", group, repo.project_path)
    return project["id"]
