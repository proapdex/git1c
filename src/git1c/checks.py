"""Проверка подключения: GitLab (сразу, из api) и хранилища (заданием в worker).

Хранилище проверяется в worker: копия каталога хранилища, платформы и служебные базы
есть только там. Проверка ничего не меняет: читает историю источника, ищет программы
платформы, смотрит группу и проект в GitLab. Итог — список пунктов «что проверено —
получилось ли — подробности» в ``jobs.result``.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from . import queue
from .db.models import Base1c, Repository
from .gitlab import GitlabClient, GitlabError
from .model import Git1cError
from .platforms import find_program
from .settings import Settings

log = logging.getLogger(__name__)

CHECK = "check"


@dataclasses.dataclass
class Item:
    name: str
    ok: bool
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _error(e: Exception) -> str:
    return str(e) if isinstance(e, Git1cError) else f"{type(e).__name__}: {e}"


def check_gitlab(
    url: str,
    token: str | None,
    ca_file: str | None,
    group: str | None = None,
    root_group: str | None = None,
    **kw,
) -> list[Item]:
    """Доступность GitLab, действительность токена; ``root_group`` — корневая группа подключения
    (должна существовать), ``group`` — группа проекта 1С (создаётся при первом переносе)."""
    if not token:
        return [Item("Токен", False, "Токен не задан: без него проекты не создаются и не публикуются.")]
    items: list[Item] = []
    try:
        with GitlabClient(url, token, ca_file=ca_file, timeout=15.0, **kw) as gl:
            version = gl._request("GET", "/version") or {}
            items.append(Item("GitLab", True, f"Доступен, версия {version.get('version', 'неизвестна')}."))
            user = gl._request("GET", "/user") or {}
            items.append(Item("Токен", True, f"Действителен, пользователь {user.get('username', '?')}."))
            if root_group:
                found = gl.group(root_group)
                items.append(
                    Item("Корневая группа", True, f"Группа {root_group} есть.")
                    if found
                    else Item(
                        "Корневая группа",
                        False,
                        f"Группы {root_group} нет или токену она недоступна: создайте её в GitLab "
                        "(группу верхнего уровня сервис создать не может) и выдайте токену роль Maintainer.",
                    )
                )
            if group:
                found = gl.group(group)
                items.append(
                    Item("Группа", True, f"Группа {group} есть.")
                    if found
                    else Item("Группа", True, f"Группы {group} нет: она будет создана при первом переносе.")
                )
    except (GitlabError, OSError) as e:
        items.append(Item("Токен" if items else "GitLab", False, _error(e)))
    return items


def submit(engine: Engine, repo: Repository) -> tuple[int, bool]:
    """Ставит проверку хранилища. Ключ общий с переносом: одновременно с переносом
    проверка не выполняется (они используют одну служебную базу)."""
    from .scheduler import repository_key

    license_source = repo.license_source_id if repo.source_kind == "designer" else None
    return queue.submit(
        engine,
        CHECK,
        {"repository_id": repo.id},
        repository_id=repo.id,
        dedup_key=repository_key(repo.id),
        license_source_id=license_source,
        max_attempts=1,
    )


class CheckHandler:
    """Обработчик заданий ``check`` для ``WorkerService``."""

    def __init__(self, engine: Engine, settings: Settings, plan_factory=None):
        from .runner import build_plan

        self.engine = engine
        self.settings = settings
        self.plan_factory = plan_factory or build_plan

    def __call__(self, ctx) -> None:
        items = self.run(ctx.job.repository_id or ctx.job.payload.get("repository_id"))
        queue.set_result(self.engine, ctx.job.id, ctx.worker_id, {"checks": [i.as_dict() for i in items]})
        failed = [i.name for i in items if not i.ok]
        log.info(
            "проверка хранилища %s: %s",
            ctx.job.repository_id,
            "ошибки: " + ", ".join(failed) if failed else "успешно",
            extra={"job_id": ctx.job.id},
        )

    def run(self, repository_id: int) -> list[Item]:
        items: list[Item] = []
        with Session(self.engine) as db:
            repo = db.get(Repository, repository_id)
            if repo is None:
                raise Git1cError(f"хранилище {repository_id} не найдено")
            base = db.get(Base1c, repo.base_id)
            programs = ["ibcmd"] + (["1cv8"] if repo.source_kind == "designer" else [])
            for program in programs:
                try:
                    path = find_program(self.settings.platforms_dir, repo.platform_version, program)
                    items.append(Item(f"Платформа: {program}", True, f"{repo.platform_version}: {path}"))
                except Git1cError as e:
                    items.append(Item(f"Платформа: {program}", False, _error(e)))
            try:
                plan = self.plan_factory(db, repo, self.settings)
            except Exception as e:  # настройки источника или секреты
                items.append(Item("Настройки", False, _error(e)))
                return items
            group, project = base.group_path, f"{base.group_path}/{repo.project_path}"
        items.append(self._source(plan))
        if plan.gitlab is None:
            items.append(Item("GitLab", False, "У подключения GitLab нет токена: публикация невозможна."))
        else:
            items += check_gitlab(plan.gitlab.url, plan.gitlab.token, plan.gitlab.ca_file, group)
            if all(i.ok for i in items if i.name in ("GitLab", "Токен")):
                items.append(self._project(plan, project))
        return items

    @staticmethod
    def _source(plan) -> Item:
        from .sources.files import FilesSource

        if isinstance(plan.source, FilesSource):
            path = plan.source.path
            if not path.is_file():
                return Item("Источник версий", False, f"Файла {path.name} нет в каталоге базы.")
            return Item("Источник версий", True, f"Файл {path.name}: {path.stat().st_size} байт.")
        start = plan.start_version
        try:
            last_version = getattr(plan.source, "last_version", None)
            if last_version is not None:
                # Конфигуратор: отчёт только по последней версии, а не по всей истории.
                last = last_version()
                count = last.number - start + 1 if last is not None else 0
            else:
                versions = plan.source.history(start)
                last, count = (versions[-1] if versions else None), len(versions)
        except Exception as e:  # ошибка источника — итог проверки
            text = _error(e)
            if getattr(plan.source, "repository_password", None) == "":
                text += " Пароль хранилища не задан: если он нужен, укажите его в настройках хранилища."
            return Item("Источник версий", False, text)
        if last is None or count <= 0:
            tail = f", последняя — {last.number}" if last is not None else ""
            return Item("Источник версий", True, f"Доступен; версий начиная с {start} нет{tail}.")
        return Item(
            "Источник версий",
            True,
            f"Доступен; версий с {start}: {count}, последняя — {last.number}"
            f" ({last.date:%d.%m.%Y %H:%M}, {last.user}).",
        )

    @staticmethod
    def _project(plan, project: str) -> Item:
        try:
            with plan.gitlab.client() as gl:
                found = gl.project(project)
        except GitlabError as e:
            return Item("Проект", False, _error(e))
        if found is None:
            return Item("Проект", True, f"Проекта {project} нет: он будет создан при первом переносе.")
        try:
            with plan.gitlab.client() as gl:
                commit = gl.branch_commit(found["id"], plan.repo.branch)
        except GitlabError as e:
            return Item("Проект", False, _error(e))
        return Item("Проект", *CheckHandler._branch_state(plan, project, commit))

    @staticmethod
    def _branch_state(plan, project: str, commit: dict | None) -> tuple[bool, str]:
        """Что перенос сделает с веткой проекта GitLab (подсказка до первого переноса)."""
        from .gitrepo import HeadInfo
        from .sync import same_history

        branch = plan.repo.branch
        if not commit:
            return True, (
                f"Проект {project} есть, ветки {branch} нет: перенос начнётся с версии {plan.start_version}."
            )
        head = HeadInfo.from_commit(
            commit["id"],
            commit.get("message") or "",
            f"{commit.get('author_name', '')} <{commit.get('author_email', '')}>",
            commit.get("authored_date") or "",
        )
        if head.repo_id == plan.commit.repo_id and head.version is not None:
            return True, f"Проект {project}: перенесено до версии {head.version}, перенос продолжится."
        try:
            same = same_history(head, plan.source, plan.commit)
        except Exception:  # источник недоступен — его ошибка уже в проверке источника
            same = False
        if same:
            return True, (
                f"Проект {project}: в ветке {branch} — перенос этого хранилища до версии {head.version} "
                f"(хранилище добавлялось раньше), перенос продолжится с версии {head.version + 1}."
            )
        return False, (
            f"Проект {project}: в ветке {branch} другая история (последний коммит {head.sha[:12]} "
            f"«{head.subject}»). Перенос остановится и предложит перенести историю хранилища поверх неё; "
            "или укажите другую группу или путь проекта."
        )
