"""Обработчик задания ``sync``: перенос версий хранилища по настройкам из базы сервиса.

Настройки хранилища, базы и подключения GitLab читаются в начале задания. Перенос
выполняет общий конвейер ``git1c.sync`` (тот же, что у ``git1c sync``); по его точкам
наблюдения в базе ведётся учёт версий: обнаружена, закоммичена, опубликована.

Рабочий каталог хранилища — ``<GIT1C_DATA_DIR>/repositories/<id>``: локальный
Git-репозиторий и служебная файловая база для выгрузки. Его можно удалить: состояние
переноса восстанавливается по удалённой ветке.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import logging
import shlex
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, or_, select, update
from sqlalchemy.orm import Session

from . import catalog, drops, failures, snapshots
from .build import configuration_name
from .db.models import (
    Author as AuthorRow,
)
from .db.models import (
    Base1c,
    DropItem,
    GitlabConnection,
    Repository,
    RepositoryVersion,
    ServiceSetting,
    utcnow,
)
from .db.models import Vendor as VendorRow
from .exporter import IbcmdExporter, extension_stub
from .gitlab import GitlabClient
from .gitrepo import GITIGNORE_BASE, GITIGNORE_VENDORS, Author, CommitSettings, GitRepo, HeadInfo
from .model import ConflictError, Git1cError, Version
from .platforms import find_program
from .security import SecretBox
from .settings import Settings
from .sources import DesignerSource, Tool1cdSource
from .sources.base import VersionSource
from .sources.files import FilesSource, UploadInfo
from .sync import ForeignHistoryError, SyncHooks, SyncInterrupted, sync
from .vendors import VendorBranches, VendorInfo
from .worker import JobContext

# Файл базы данных хранилища в его каталоге: его читает tool1cd.
DEPOT_FILE = "1cv8ddb.1CD"

log = logging.getLogger(__name__)


@dataclasses.dataclass
class Plan:
    """Всё, что нужно для переноса одного хранилища."""

    repository_id: int
    source: VersionSource
    exporter: IbcmdExporter
    repo: GitRepo
    commit: CommitSettings
    work_dir: Path
    start_version: int
    # Публикация в GitLab: проект создаётся через API, если его нет (нужен токен).
    base_id: int = 0
    group_path: str = ""
    project_path: str = ""
    project_name: str = ""
    gitlab: GitlabAccess | None = None
    snapshots: bool = False
    # Метки и заметки: у источника «каталог файлов» их нет.
    metadata: bool = True
    # Расширение из каталога файлов, ещё не опубликованное: имя уточняется по выгрузке.
    resolve_extension_name: bool = False
    # Ветки поставщиков (ADR 0004, ADR 0007).
    vendors: VendorBranches | None = None


@dataclasses.dataclass(frozen=True)
class GitlabAccess:
    url: str
    token: str = dataclasses.field(repr=False)
    ca_file: str | None = None

    def client(self) -> GitlabClient:
        return GitlabClient(self.url, self.token, ca_file=self.ca_file)


def extension_slot(repository_id: int) -> str:
    """Имя расширения-слота в служебной базе для хранилища расширения."""
    return f"git1c_{repository_id}"


def contained(root: Path, *parts: str) -> Path:
    """Путь внутри каталога ``root``; выход за его пределы (``..``, абсолютный путь) — ошибка."""
    path = root.joinpath(*parts).resolve()
    if not path.is_relative_to(root.resolve()):
        raise Git1cError(f"путь {'/'.join(parts)} выходит за пределы каталога файлов")
    return path


def remote_url(conn_url: str, group_path: str, project_path: str) -> str:
    return f"{conn_url.rstrip('/')}/{group_path.strip('/')}/{project_path.strip('/')}.git"


def git_auth_env(conn_url: str, token: str | None, ca_file: str | None) -> tuple[dict[str, str], list[str]]:
    """Доступ к GitLab для git: заголовок авторизации только для адреса GitLab.

    Токен передаётся через переменные окружения ``GIT_CONFIG_*``, а не в адресе
    репозитория или аргументах команды: он не попадает в ``.git/config``, список
    процессов и журналы.
    """
    pairs: list[tuple[str, str]] = []
    secrets: list[str] = []
    if token:
        basic = base64.b64encode(f"oauth2:{token}".encode()).decode("ascii")
        pairs.append((f"http.{conn_url.rstrip('/')}/.extraHeader", f"Authorization: Basic {basic}"))
        secrets += [token, basic]
    if ca_file:
        pairs.append(("http.sslCAInfo", ca_file))
    env = {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": str(len(pairs))}
    for i, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env, secrets


def build_plan(db: Session, repo: Repository, settings: Settings) -> Plan:
    base = db.get(Base1c, repo.base_id)
    conn = db.get(GitlabConnection, base.gitlab_connection_id)
    box = SecretBox(settings.encryption_key.get_secret_value()) if settings.encryption_key else None

    def secret(value: str | None) -> str:
        if value is None:
            return ""
        if box is None:
            raise Git1cError("не задан ключ шифрования (GIT1C_ENCRYPTION_KEY): секреты не расшифровать")
        return box.decrypt(value)

    work_dir = settings.data_dir / "repositories" / str(repo.id)
    env = dict(settings.platform_env)
    timeout = settings.tool_timeout
    source: VersionSource | None = None
    drop_path = base_cf = None
    if repo.source_kind == "files":
        if settings.drop_dir is None or not base.drop_dir or not repo.drop_file:
            raise Git1cError("каталог файлов не настроен (GIT1C_DROP_DIR, каталог базы, имя файла)")
        drop_path = contained(settings.drop_dir, base.drop_dir, repo.drop_file)
        if repo.is_extension:
            cf = db.scalar(
                select(Repository.drop_file).where(
                    Repository.base_id == base.id,
                    Repository.extension_name == "",
                    Repository.source_kind == "files",
                )
            )
            base_cf = contained(settings.drop_dir, base.drop_dir, cf) if cf else None
    elif repo.source_kind == "tool1cd":
        if settings.tool1cd is None:
            raise Git1cError("не задан путь к tool1cd (GIT1C_TOOL1CD)")
        if not repo.depot_path:
            raise Git1cError("у хранилища нет файлового адреса: источник tool1cd читает каталог хранилища")
        source = Tool1cdSource(
            settings.tool1cd, catalog.storage_address("file", repo.depot_path, DEPOT_FILE), timeout=timeout
        )
    else:
        infobase = repo.service_infobase
        addresses = [address for _, address in repo.storage_addresses()]
        if not addresses:
            raise Git1cError("у хранилища конфигурации не выбрано хранилище или не задано имя")
        if infobase is None:
            raise Git1cError("у хранилища не выбрана служебная база (источник «конфигуратор»)")
        source = DesignerSource(
            find_program(settings.platforms_dir, repo.platform_version, "1cv8"),
            infobase.connection,
            addresses,
            repo.repository_user,
            secret(repo.repository_password_enc),
            infobase_user=infobase.user or "",
            infobase_password=secret(infobase.password_enc),
            display_wrapper=shlex.split(settings.display_wrapper) or None,
            extra_env=env,
            timeout=timeout,
            stall_seconds=settings.tool_idle_timeout,
            # Хранилище расширения: слот git1c_<id> в служебной базе создаётся при первом обращении.
            extension=extension_slot(repo.id) if repo.is_extension else "",
            extension_stub=extension_stub(
                find_program(settings.platforms_dir, repo.platform_version, "ibcmd"),
                extension_slot(repo.id),
                f"g1c{repo.id}_",
                env,
            )
            if repo.is_extension
            else None,
        )
    exporter = IbcmdExporter(
        find_program(settings.platforms_dir, repo.platform_version, "ibcmd"),
        work_dir / "infobase",
        extra_env=env,
        timeout=timeout,
        extension=repo.is_extension,
        base_cf=base_cf,
    )
    token = secret(conn.token_enc) or None
    git_env, git_secrets = git_auth_env(conn.url, token, conn.ca_file)
    use_vendors = base.vendor_branches and not repo.is_extension
    git = GitRepo(
        work_dir / "git",
        remote_url(conn.url, base.group_path, repo.project_path),
        repo.branch,
        env=git_env,
        secrets=git_secrets,
        gitignore=GITIGNORE_BASE + (GITIGNORE_VENDORS if use_vendors else ""),
    )
    if drop_path is not None:
        uploads = {
            i.upload_sha256: UploadInfo(i.upload_author or base.drop_author, i.upload_comment or "")
            for i in db.scalars(
                select(DropItem).where(DropItem.repository_id == repo.id, DropItem.upload_sha256.is_not(None))
            )
        }
        source = FilesSource(
            drop_path,
            timezone=ZoneInfo(repo.timezone),
            default_author=base.drop_author,
            last_hash=lambda: git.last_trailer("Repo-Source-Hash"),
            upload_info=uploads.get,
        )
    authors = {a.login: Author(a.name, a.email) for a in db.scalars(select(AuthorRow))}
    commit = CommitSettings(
        repo_id=repo.repo_key,
        timezone=ZoneInfo(repo.timezone),
        committer=Author(conn.committer_name, conn.committer_email),
        authors=authors,
    )
    api = GitlabAccess(conn.url, token, conn.ca_file) if token and conn.url.startswith("http") else None
    return Plan(
        repo.id,
        source,
        exporter,
        git,
        commit,
        work_dir,
        repo.start_version,
        base_id=base.id,
        group_path=base.group_path,
        project_path=repo.project_path,
        project_name=repo.name,
        gitlab=api,
        snapshots=base.snapshots,
        metadata=repo.source_kind != "files",
        vendors=VendorBranches(
            git,
            work_dir,
            lambda infobase: IbcmdExporter(exporter.ibcmd, infobase, extra_env=env, timeout=timeout),
            VendorResolver(db.get_bind()),
            Author(conn.committer_name, conn.committer_email),
        )
        if use_vendors
        else None,
        resolve_extension_name=repo.source_kind == "files"
        and repo.is_extension
        and not drops.started(db, repo.id),
    )


class VendorResolver:
    """slug ветки и вид слоя поставщика из справочника; новый поставщик добавляется в него."""

    def __init__(self, engine: Engine):
        self.engine = engine

    def __call__(self, vendor: str, name: str) -> VendorInfo:
        with Session(self.engine) as db:
            row = db.scalar(
                select(VendorRow).where(VendorRow.vendor_name == vendor, VendorRow.config_name == name)
            )
            if row is None:
                own = db.scalar(
                    select(ServiceSetting.value).where(ServiceSetting.key == catalog.SETTING_OWN_VENDOR)
                )
                slug = catalog.vendor_slug(vendor, name)
                taken = set(db.scalars(select(VendorRow.slug)))
                candidate, n = slug, 2
                while candidate in taken:
                    candidate, n = f"{slug}-{n}", n + 1
                row = VendorRow(
                    vendor_name=vendor,
                    config_name=name,
                    kind=catalog.default_vendor_kind(vendor, own or ""),
                    slug=candidate,
                )
                db.add(row)
                db.commit()
                log.info("новый поставщик в справочнике: %s / %s → vendor/%s", vendor, name, row.slug)
            return VendorInfo(row.slug, row.kind)


class VersionLog:
    """Учёт версий хранилища в базе по точкам наблюдения конвейера."""

    def __init__(self, engine: Engine, repository_id: int):
        self.engine = engine
        self.repository_id = repository_id
        self._v = RepositoryVersion.__table__

    def history(self, versions: list[Version]) -> None:
        v = self._v
        with self.engine.begin() as conn:
            known = {
                row.number: row
                for row in conn.execute(
                    select(v.c.number, v.c.comment, v.c.label).where(v.c.repository_id == self.repository_id)
                )
            }
            for ver in versions:
                label = ver.labels[0].name if ver.labels else None
                row = known.get(ver.number)
                if row is None:
                    conn.execute(
                        v.insert().values(
                            repository_id=self.repository_id,
                            number=ver.number,
                            author_login=ver.user,
                            stored_at=ver.date,
                            comment=ver.comment,
                            label=label,
                            discovered_at=utcnow(),
                            source_hash=ver.source_hash or None,
                        )
                    )
                elif (row.comment, row.label) != (ver.comment, label):
                    conn.execute(
                        update(v)
                        .where(v.c.repository_id == self.repository_id, v.c.number == ver.number)
                        .values(comment=ver.comment, label=label)
                    )

    def committed(self, version: Version, sha: str) -> None:
        v = self._v
        with self.engine.begin() as conn:
            conn.execute(
                update(v)
                .where(v.c.repository_id == self.repository_id, v.c.number == version.number)
                .values(commit_sha=sha, committed_at=utcnow())
            )

    def published(self, number: int) -> None:
        """Версии после ``number`` в GitLab не опубликованы (ветку удалили или пересоздали):
        отметки о коммите и публикации у них снимаются, перенос повторит их."""
        v = self._v
        with self.engine.begin() as conn:
            conn.execute(
                update(v)
                .where(
                    v.c.repository_id == self.repository_id,
                    v.c.number > number,
                    or_(v.c.commit_sha.is_not(None), v.c.pushed_at.is_not(None)),
                )
                .values(commit_sha=None, committed_at=None, pushed_at=None)
            )

    def pushed(self, number: int) -> None:
        v = self._v
        now = utcnow()
        with self.engine.begin() as conn:
            conn.execute(
                update(v)
                .where(v.c.repository_id == self.repository_id, v.c.number <= number, v.c.pushed_at.is_(None))
                .values(pushed_at=now)
            )


class SyncHandler:
    """Обработчик заданий ``sync`` для ``WorkerService``."""

    def __init__(self, engine: Engine, settings: Settings, plan_factory=build_plan):
        self.engine = engine
        self.settings = settings
        self.plan_factory = plan_factory

    def __call__(self, ctx: JobContext) -> None:
        repository_id = ctx.job.repository_id or ctx.job.payload.get("repository_id")
        with Session(self.engine) as db:
            repo = db.get(Repository, repository_id)
            if repo is None:
                raise Git1cError(f"хранилище {repository_id} не найдено")
            if not repo.active:
                log.info("хранилище %s отключено: опрос пропущен", repo.id, extra={"job_id": ctx.job.id})
                return
            failures.check_free_space(self.settings.data_dir, self.settings.min_free_mb)
            plan = self.plan_factory(db, repo, self.settings)
            if plan.resolve_extension_name:
                plan = self._resolve_extension_name(db, repo, plan)
            accept_head = repo.accept_head
        if plan.gitlab is not None:
            with plan.gitlab.client() as gl:
                _, created = gl.ensure_project(plan.group_path, plan.project_path, name=plan.project_name)
            if created:
                log.info("создан проект GitLab %s/%s", plan.group_path, plan.project_path)
        versions = VersionLog(self.engine, plan.repository_id)
        hooks = SyncHooks(
            should_stop=lambda: ctx.should_stop,
            on_history=versions.history,
            on_commit=versions.committed,
            on_push=versions.pushed,
            on_published=versions.published,
            on_adopt=lambda repo_key: self._adopt(plan.repository_id, repo_key),
        )
        try:
            result = sync(
                plan.source,
                plan.exporter,
                plan.repo,
                plan.commit,
                plan.work_dir / "tmp",
                start_version=plan.start_version,
                metadata=plan.metadata,
                vendors=plan.vendors,
                hooks=hooks,
                accept_head=accept_head,
            )
        except ForeignHistoryError as e:
            self._history_conflict(plan.repository_id, e.head)
            raise
        except SyncInterrupted:
            ctx.interrupt()
        self._history_conflict(plan.repository_id, None)
        head = plan.repo.confirm_published()
        self._sync_extension_name(plan)
        if result.processed and plan.snapshots:
            snapshots.submit(self.engine, plan.base_id)
        log.info(
            "хранилище %s: опубликовано до версии %s (%s), перенесено версий: %s",
            plan.repository_id,
            result.published_after,
            head[:12] or "пусто",
            len(result.processed),
            extra={"job_id": ctx.job.id},
        )

    def _history_conflict(self, repository_id: int, head: HeadInfo | None) -> None:
        """Запоминает чужую историю ветки GitLab (страница хранилища предлагает перенос поверх
        неё) или, после успешного переноса, снимает отметку и подтверждение."""
        value = json.dumps(head.as_dict(), ensure_ascii=False) if head else None
        with Session(self.engine) as db:
            repo = db.get(Repository, repository_id)
            if repo is None or (repo.history_conflict is None and head is None and repo.accept_head is None):
                return
            repo.history_conflict = value
            if head is None:
                repo.accept_head = None
            db.commit()

    def _adopt(self, repository_id: int, repo_key: str) -> None:
        """Ветка GitLab — перенос этого же хранилища, добавленного в сервис раньше: хранилище
        берёт его идентификатор (Repo-Id), чтобы продолжить историю."""
        with Session(self.engine) as db:
            owner = db.scalar(
                select(Repository.name).where(Repository.repo_key == repo_key, Repository.id != repository_id)
            )
            if owner is not None:
                raise ConflictError(
                    f"в проект GitLab переносится хранилище «{owner}» этого сервиса: "
                    "укажите другую группу или путь проекта"
                )
            repo = db.get(Repository, repository_id)
            log.info("хранилище %s продолжает перенос, начатый раньше (Repo-Id %s)", repository_id, repo_key)
            repo.repo_key = repo_key
            db.commit()

    def _resolve_extension_name(self, db: Session, repo: Repository, plan: Plan) -> Plan:
        """Имя расширения и путь проекта — по внутреннему имени из выгрузки (ADR 0006).

        Выполняется до первой публикации: выгрузка файла во временный каталог.
        """
        peek = plan.work_dir / "peek"
        source_file = plan.work_dir / "peek.cfe"
        source_file.parent.mkdir(parents=True, exist_ok=True)
        plan.source.dump(0, source_file)
        try:
            plan.exporter.export(source_file, peek)
            name = configuration_name(peek)
        finally:
            source_file.unlink(missing_ok=True)
        if not name or name == repo.extension_name:
            return plan
        taken = db.scalar(
            select(Repository.id).where(
                Repository.base_id == repo.base_id,
                Repository.extension_name == name,
                Repository.id != repo.id,
            )
        )
        if taken is not None:
            raise Git1cError(f"в проекте 1С уже есть расширение {name}: файл {repo.drop_file} пропущен")
        project = f"ext/{catalog.slugify(name)}"
        if db.scalar(
            select(Repository.id).where(
                Repository.base_id == repo.base_id,
                Repository.project_path == project,
                Repository.id != repo.id,
            )
        ):
            project = repo.project_path
        log.info("расширение %s: имя %s, проект %s", repo.drop_file, name, project)
        repo.extension_name, repo.project_path = name, project
        repo.repo_key = f"files:{db.get(Base1c, repo.base_id).drop_dir}/{project}"
        db.commit()
        return self.plan_factory(db, repo, self.settings)

    def _sync_extension_name(self, plan: Plan) -> None:
        """Имя расширения в настройках — по внутреннему имени из выгрузки (если оно свободно)."""
        config = plan.repo.source_dir / "Configuration.xml"
        if not config.is_file():
            return
        with Session(self.engine) as db:
            repo = db.get(Repository, plan.repository_id)
            if repo is None or not repo.is_extension:
                return
            name = configuration_name(plan.repo.source_dir)
            if not name or name == repo.extension_name:
                return
            clash = db.scalar(
                select(Repository.id).where(
                    Repository.base_id == repo.base_id,
                    Repository.extension_name == name,
                    Repository.id != repo.id,
                )
            )
            if clash is not None:
                log.warning("расширение %s: внутреннее имя %s уже занято в базе", repo.extension_name, name)
                return
            log.info("расширение %s: внутреннее имя %s", repo.extension_name, name)
            repo.extension_name = name
            db.commit()
