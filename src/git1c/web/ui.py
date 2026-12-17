"""Веб-интерфейс администратора: страницы и формы.

Серверная отрисовка (Jinja2) с частичным обновлением через htmx. Все изменения — POST
с CSRF-токеном; операции и проверки — общие с REST API (:mod:`.service`).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import zoneinfo
from collections.abc import Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from .. import __version__, catalog, checks, security
from ..db.models import (
    ApiToken,
    Base1c,
    DropItem,
    GitlabConnection,
    Job,
    JobAttempt,
    LicenseSource,
    Platform,
    Repository,
    RepositoryVersion,
    ServiceInfobase,
    Storage,
    User,
    Worker,
    utcnow,
)
from ..scheduler import SYNC
from ..settings import Settings
from . import auth, forms, ui_catalog, view
from . import schemas as s
from .deps import Db
from .forms import Field, Section
from .forms import Form as FormSpec
from .service import BASE_LOCKED, REPOSITORY_LOCKED, Invalid, Service, ServiceError, ValidationFailed

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
SERVICE = "git1c"
TOKEN_SCOPES = {"api": "REST API", "metrics": "метрики (/metrics)"}
LOCKED_HINT = "Перенос уже начат: поле нельзя изменить"
WORKER_STALE = dt.timedelta(minutes=2)
# Сколько последних заданий просматривается для списка «последних по объектам».
LATEST_JOBS_SCAN = 5000

NAV = [
    ("overview", "/", "Обзор", "layout-dashboard"),
    ("bases", "/bases", "Проекты 1С", "database"),
    ("jobs", "/jobs", "Задания", "list-checks"),
    ("settings", "/settings", "Настройки", "settings"),
]
SETTINGS_TABS = [
    ("gitlab", "/settings/gitlab", "Подключения GitLab"),
    ("storages", "/settings/storages", "Хранилища"),
    ("platforms", "/settings/platforms", "Платформы"),
    ("licenses", "/settings/licenses", "Источники лицензий"),
    ("infobases", "/settings/infobases", "Служебные базы"),
    ("vendors", "/settings/vendors", "Поставщики"),
    ("authors", "/settings/authors", "Авторы"),
    ("params", "/settings/params", "Параметры"),
    ("users", "/settings/users", "Пользователи"),
    ("tokens", "/settings/tokens", "Токены API"),
]


class Redirect(Exception):
    def __init__(self, url: str):
        self.url = url


def _safe_next(url: str | None) -> str:
    """Адрес возврата после входа: только путь этого сервиса.

    Отклоняются схема и хост, ``//`` в начале, обратная косая черта и управляющие символы:
    браузеры вырезают табуляцию и переводы строк, и ``/<TAB>/host`` превращается в ``//host``.
    """
    if not url or not url.startswith("/") or "\\" in url or any(ord(c) < 32 or ord(c) == 127 for c in url):
        return "/"
    parts = urlsplit(url)
    if parts.scheme or parts.netloc or url.startswith("//"):
        return "/"
    return url


# --- постраничный вывод ---


class Pager:
    sizes = (25, 50, 100)

    def __init__(self, request: Request, total: int, sort: str = "", default_size: int = 50):
        self.params = {k: v for k, v in request.query_params.items()}
        try:
            size = int(self.params.get("size", default_size))
        except ValueError:
            size = default_size
        self.size = size if size in self.sizes else default_size
        self.total = total
        self.pages = max(1, math.ceil(total / self.size))
        try:
            page = int(self.params.get("page", 1))
        except ValueError:
            page = 1
        self.page = min(max(page, 1), self.pages)
        self.sort = self.params.get("sort", sort) or sort
        self.offset = (self.page - 1) * self.size
        self.first = self.offset + 1 if total else 0
        self.last = min(self.offset + self.size, total)

    def url(self, **changes: Any) -> str:
        params = {k: v for k, v in (self.params | {k: str(v) for k, v in changes.items()}).items() if v}
        return "?" + urlencode(params) if params else "?"

    def window(self) -> list[int | None]:
        pages = sorted({1, self.pages, *range(self.page - 2, self.page + 3)} & set(range(1, self.pages + 1)))
        result: list[int | None] = []
        for n in pages:
            if result and n - (result[-1] or 0) > 1:
                result.append(None)
            result.append(n)
        return result

    def slice(self, items: list) -> list:
        return items[self.offset : self.offset + self.size]


# --- сведения о хранилищах для списков ---


def repo_states(db: Session, ids: Iterable[int]) -> dict[int, s.RepositoryState]:
    v = RepositoryVersion
    ids = list(ids)
    result = {i: s.RepositoryState() for i in ids}
    if not ids:
        return result
    rows = db.execute(
        select(
            v.repository_id,
            func.max(v.number),
            func.max(v.number).filter(or_(v.commit_sha.is_not(None), v.pushed_at.is_not(None))),
            func.max(v.number).filter(v.pushed_at.is_not(None)),
        )
        .where(v.repository_id.in_(ids))
        .group_by(v.repository_id)
    )
    for rid, discovered, committed, pushed in rows:
        result[rid] = s.RepositoryState(discovered=discovered, committed=committed, pushed=pushed)
    return result


def last_jobs(db: Session, ids: Iterable[int]) -> dict[int, Job]:
    ids = list(ids)
    if not ids:
        return {}
    latest = (
        select(func.max(Job.id))
        .where(Job.kind == SYNC, Job.repository_id.in_(ids))
        .group_by(Job.repository_id)
        .scalar_subquery()
    )
    return {j.repository_id: j for j in db.scalars(select(Job).where(Job.id.in_(latest)))}


def last_done(db: Session, ids: Iterable[int]) -> dict[int, dt.datetime]:
    ids = list(ids)
    if not ids:
        return {}
    rows = db.execute(
        select(Job.repository_id, func.max(Job.finished_at))
        .where(Job.kind == SYNC, Job.state == "done", Job.repository_id.in_(ids))
        .group_by(Job.repository_id)
    )
    return dict(rows.all())


def repo_rows(db: Session, repos: list[Repository]) -> list[dict[str, Any]]:
    ids = [r.id for r in repos]
    states, jobs, done = repo_states(db, ids), last_jobs(db, ids), last_done(db, ids)
    return [
        {
            "repo": r,
            "state": states[r.id],
            "job": jobs.get(r.id),
            "done_at": done.get(r.id),
            "status": view.repo_status(r.active, jobs.get(r.id), states[r.id]),
        }
        for r in repos
    ]


# --- формы ---


def _options(db: Session, model: type, label: Any = None) -> list[tuple[int, str]]:
    rows = db.scalars(select(model).order_by(model.name))
    return [(r.id, label(r) if label else r.name) for r in rows]


def gitlab_form() -> FormSpec:
    return FormSpec(
        [
            Section(
                "Подключение",
                [
                    Field("name", "Название", required=True, help="Например, «Основной GitLab»."),
                    Field(
                        "url",
                        "Адрес GitLab",
                        required=True,
                        mono=True,
                        help="Например, https://gitlab.example.com.",
                    ),
                    Field(
                        "token",
                        "Токен доступа",
                        kind="password",
                        autocomplete="off",
                        help="Токен с правом api: сервис создаёт группы и проекты и публикует ветки.",
                    ),
                    Field(
                        "root_group",
                        "Корневая группа",
                        required=True,
                        mono=True,
                        help="Группа GitLab, в которой сервис создаёт группы проектов 1С и проект "
                        "шаблонов CI, например 1c. Создайте её заранее и выдайте токену роль Maintainer.",
                    ),
                    Field(
                        "ca_file",
                        "Сертификаты удостоверяющего центра",
                        mono=True,
                        help="Путь к файлу на машине worker, если GitLab использует внутренний УЦ.",
                    ),
                ],
            ),
            Section(
                "Коммиттер",
                [
                    Field("committer_name", "Имя", required=True),
                    Field("committer_email", "Почта", required=True, mono=True),
                ],
                help="Служебная учётная запись в коммитах; авторы коммитов — пользователи хранилища.",
            ),
            Section(
                "Шаблон сборки",
                [
                    Field(
                        "ci_template_project",
                        "Проект шаблона CI",
                        mono=True,
                        help=(
                            "Пусто — <корневая группа>/ci-templates: сервис создаст его сам с шаблоном "
                            "build.yml этой версии git1c."
                        ),
                    ),
                    Field(
                        "ci_template_ref", "Ветка или тег шаблона", required=True, mono=True, width="short"
                    ),
                ],
            ),
        ]
    )


def license_form() -> FormSpec:
    return FormSpec(
        [
            Section(
                "Источник лицензий",
                [
                    Field("name", "Название", required=True),
                    Field(
                        "kind", "Вид", kind="select", required=True, options=list(view.LICENSE_KINDS.items())
                    ),
                    Field(
                        "max_concurrent",
                        "Одновременных запусков",
                        kind="number",
                        required=True,
                        width="short",
                        help="Сколько конфигураторов работает одновременно. Ключ HASP на одно место — 1.",
                    ),
                    Field("description", "Описание", kind="textarea", empty=""),
                ],
            )
        ]
    )


def infobase_form(db: Session) -> FormSpec:
    return FormSpec(
        [
            Section(
                "Служебная база",
                [
                    Field("name", "Название", required=True, help="Например, «srv1c, 8.3.27»."),
                    Field(
                        "connection",
                        "Строка подключения",
                        required=True,
                        mono=True,
                        help=r"srv:<сервер>\<база> для серверной базы или путь к каталогу файловой базы "
                        "на машине worker.",
                    ),
                    Field("user", "Пользователь", help="Если в базе включена аутентификация."),
                    Field("password", "Пароль", kind="password", autocomplete="new-password"),
                    Field(
                        "license_source_id",
                        "Источник лицензий",
                        kind="select",
                        required=True,
                        options=lambda: _options(db, LicenseSource),
                        help="Откуда конфигуратор в этой базе получает лицензию; ограничивает число "
                        "одновременных запусков.",
                    ),
                    Field("description", "Описание", kind="textarea", empty=""),
                ],
                help="Через служебную базу конфигуратор читает хранилища конфигураций. Одна база обслуживает "
                "хранилища конфигураций разных проектов на той же версии платформы; запуски в ней "
                "выполняются "
                "по очереди.",
            )
        ]
    )


def base_form(db: Session) -> FormSpec:
    return FormSpec(
        [
            Section("Проект 1С", [Field("name", "Название", required=True, help="Например, «Бухгалтерия».")]),
            Section(
                "GitLab",
                [
                    Field(
                        "gitlab_connection_id",
                        "Подключение GitLab",
                        kind="select",
                        required=True,
                        options=lambda: _options(db, GitlabConnection),
                    ),
                    Field(
                        "group_path",
                        "Группа",
                        mono=True,
                        help="Пусто — <корневая группа>/<название латиницей>, например 1c/buh. "
                        "В ней — проекты конфигурации, расширений и сборки; группу сервис создаст сам.",
                    ),
                ],
            ),
            Section(
                "Состав",
                [
                    Field(
                        "vendor_branches",
                        "Ветки поставщиков",
                        kind="checkbox",
                        help=(
                            "Выпуски конфигураций поставщиков — в ветках vendor/…;"
                            " cf поставщиков не хранятся в основной ветке."
                        ),
                    ),
                    Field(
                        "snapshots",
                        "Снимки проекта",
                        kind="checkbox",
                        help="После переноса новых версий — тег snapshot/… во всех репозиториях проекта 1С.",
                    ),
                    Field(
                        "build_project",
                        "Проект сборки build",
                        kind="checkbox",
                        help="Репозиторий build с CI, который собирает базу 1С по снимку.",
                    ),
                ],
            ),
            Section(
                "Каталог файлов",
                [
                    Field(
                        "drop_dir",
                        "Каталог на томе файлов",
                        mono=True,
                        help="Каталог проекта на томе файлов: cf и cfe, положенные туда, переносятся сами. "
                        "Пусто — задаётся при первой загрузке файла со страницы проекта.",
                    ),
                    Field(
                        "drop_author",
                        "Автор версий из файлов",
                        required=True,
                        help="Автор коммитов для файлов, положенных на том без интерфейса; при загрузке "
                        "со страницы проекта автор — кто загрузил.",
                    ),
                ],
            ),
        ]
    )


SOURCE_FIELDS = ("tool1cd", "designer", "files")


def _storage_label(st: Storage) -> str:
    kinds = {"tcp": "TCP", "http": "HTTP", "file": "каталог"}
    return f"{st.name} ({', '.join(kinds[k] for k, _ in st.addresses())}; {st.platform_version})"


def repo_form(db: Session) -> FormSpec:
    designer = ("source_kind", ("designer",))
    storage = ("source_kind", ("designer", "tool1cd"))
    return FormSpec(
        [
            Section(
                "Хранилище конфигурации",
                [
                    Field(
                        "base_id",
                        "Проект 1С",
                        kind="select",
                        required=True,
                        options=lambda: _options(db, Base1c),
                    ),
                    Field(
                        "name",
                        "Название",
                        required=True,
                        help="Например, «Бухгалтерия, основная конфигурация».",
                    ),
                    Field(
                        "kind",
                        "Что переносится",
                        kind="radio",
                        required=True,
                        options=[("main", "Основная конфигурация"), ("extension", "Расширение")],
                        help="В проекте 1С одна основная конфигурация; остальные хранилища конфигураций — "
                        "расширения. "
                        "Имя расширения определяется по выгрузке при первом переносе.",
                    ),
                ],
            ),
            Section(
                "Источник версий",
                [
                    Field(
                        "source_kind",
                        "Источник",
                        kind="radio",
                        required=True,
                        options=list(view.SOURCE_KINDS.items()),
                    ),
                    Field(
                        "storage_id",
                        "Хранилище",
                        shown_required=True,
                        kind="select",
                        show_if=storage,
                        options=lambda: _options(db, Storage, _storage_label),
                        help="Сервер или каталог хранилищ — «Настройки → Хранилища». Для tool1cd нужен "
                        "каталог файлов у хранилища; лицензия не нужна.",
                    ),
                    Field(
                        "storage_name",
                        "Имя хранилища конфигурации",
                        shown_required=True,
                        mono=True,
                        show_if=storage,
                        help="Имя на сервере хранилищ или каталог, например buh: полный адрес — "
                        "адрес хранилища и имя.",
                    ),
                    Field(
                        "repository_user",
                        "Пользователь хранилища",
                        shown_required=True,
                        show_if=designer,
                        help="Нужны только права на чтение.",
                    ),
                    Field(
                        "repository_password",
                        "Пароль хранилища",
                        kind="password",
                        show_if=designer,
                        autocomplete="new-password",
                    ),
                    Field(
                        "service_infobase_id",
                        "Служебная база",
                        shown_required=True,
                        kind="select",
                        show_if=designer,
                        options=lambda: _options(db, ServiceInfobase),
                        help="Через неё конфигуратор читает хранилище конфигурации; лицензия — от источника "
                        "базы. "
                        "Справочник — «Настройки → Служебные базы».",
                    ),
                    Field(
                        "drop_file",
                        "Файл в каталоге проекта",
                        shown_required=True,
                        mono=True,
                        show_if=("source_kind", ("files",)),
                        help="Имя файла cf или cfe, например buh.cf.",
                    ),
                    Field(
                        "platform_version",
                        "Версия платформы",
                        shown_required=True,
                        mono=True,
                        width="short",
                        mask="version",
                        datalist="platform-versions",
                        show_if=("source_kind", ("files",)),
                        help="Версией выгружаются файлы, например 8.3.27.1936. У хранилищ конфигураций "
                        "версия "
                        "берётся у хранилища («Настройки → Хранилища»).",
                    ),
                ],
            ),
            Section(
                "GitLab",
                [
                    Field(
                        "project_path",
                        "Проект",
                        required=True,
                        mono=True,
                        help="Путь репозитория внутри группы проекта 1С, например config или ext/printforms.",
                    ),
                    Field("branch", "Ветка", required=True, mono=True, width="short"),
                ],
            ),
            Section(
                "Перенос",
                [
                    Field(
                        "timezone",
                        "Часовой пояс",
                        required=True,
                        width="short",
                        datalist="timezones",
                        help="Пояс сервера хранилища: время версий записывается без пояса. Например, "
                        "Europe/Moscow.",
                    ),
                    Field(
                        "start_version",
                        "Начальная версия",
                        kind="number",
                        required=True,
                        width="short",
                        help="С неё начинается перенос; более ранняя история не переносится.",
                    ),
                    Field(
                        "poll_interval_minutes",
                        "Интервал опроса, мин",
                        kind="number",
                        required=True,
                        width="short",
                        help="От 1 до 1440.",
                    ),
                    Field(
                        "active",
                        "Опрашивать хранилище конфигурации",
                        kind="checkbox",
                        help="Выключите, чтобы приостановить перенос.",
                    ),
                ],
            ),
        ]
    )


def _secrets(row: Any, names: Iterable[str]) -> dict[str, bool]:
    return {n: getattr(row, f"{n}_enc", None) is not None for n in names}


# --- установка маршрутов ---


def install(app: FastAPI, settings: Settings, svc: Service) -> None:
    templates = Jinja2Templates(directory=HERE / "templates")
    env = templates.env
    env.globals["version"] = __version__
    env.filters.update(view.FILTERS)
    env.globals["SOURCE_KINDS"] = view.SOURCE_KINDS
    env.globals["JOB_KINDS"] = view.JOB_KINDS
    env.globals["LICENSE_KINDS"] = view.LICENSE_KINDS
    env.globals["VENDOR_KINDS"] = view.VENDOR_KINDS
    env.globals["job_status"] = view.job_status
    env.globals["attempt_status"] = view.attempt_status
    env.globals["failure"] = view.failure

    # --- общие помощники ---

    def flash(request: Request, kind: str, text: str) -> None:
        request.session.setdefault("flash", []).append([kind, text])

    def render(
        request: Request,
        name: str,
        *,
        user: User | None = None,
        section: str = "",
        title: Iterable[str] = (),
        status_code: int = 200,
        **ctx: Any,
    ) -> HTMLResponse:
        nav_label = next((label for key, _, label, _ in NAV if key == section), "")
        parts = [p for p in (*title, nav_label, SERVICE) if p]
        partial = (
            request.headers.get("HX-Request") == "true" and request.headers.get("HX-Target") == "dialog-body"
        )
        ctx.update(
            user=user,
            section=section,
            nav=NAV,
            title_parts=list(dict.fromkeys(parts)),
            csrf=auth.csrf_token(request),
            flashes=request.session.pop("flash", []) if user is not None or name == "login.html" else [],
            layout="partial.html" if partial else "base.html",
        )
        ctx.setdefault("breadcrumbs", [])
        ctx["ui_tz"] = ui_timezone(request)
        return templates.TemplateResponse(request, name, ctx, status_code=status_code)

    def ui_timezone(request: Request) -> str:
        try:
            with request.app.state.sessions() as db:
                return svc.ui_timezone(db)
        except SQLAlchemyError:  # страница «база недоступна» тоже рисуется
            return catalog.DEFAULT_UI_TIMEZONE

    def require_user(request: Request, db: Session) -> User:
        user = auth.session_user(request, db)
        if user is None:
            target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            raise Redirect("/login" if target == "/" else "/login?" + urlencode({"next": target}))
        return user

    def back(url: str) -> RedirectResponse:
        return RedirectResponse(url, status.HTTP_303_SEE_OTHER)

    def form_error(request: Request, db: Session, spec: FormSpec, form: Any, exc: ServiceError) -> None:
        db.rollback()
        spec.values = forms.keep(form, spec)
        if isinstance(exc, ValidationFailed):
            spec.fail(exc)
        else:
            spec.summary.append(forms._cap(exc.message))

    @app.exception_handler(SQLAlchemyError)
    def database_unavailable(request: Request, exc: SQLAlchemyError) -> Response:
        """База данных сервиса недоступна: 503 и страница с кнопкой «Повторить»."""
        if not isinstance(exc, (OperationalError, DBAPIError)) or isinstance(exc, IntegrityError):
            raise exc
        log.warning("база данных недоступна: %s %s: %s", request.method, request.url.path, type(exc).__name__)
        if request.url.path.startswith(("/api/", "/metrics", "/health")):
            return JSONResponse(
                {"detail": "база данных сервиса недоступна, повторите запрос позже"},
                status_code=503,
                headers={"Retry-After": "30"},
            )
        return templates.TemplateResponse(
            request,
            "unavailable.html",
            {
                "layout": "base.html",
                "user": None,
                "nav": NAV,
                "title_parts": ["Сервис недоступен", SERVICE],
                "flashes": [],
                "breadcrumbs": [],
                "csrf": "",
                "retry": request.url.path,
            },
            status_code=503,
            headers={"Retry-After": "30"},
        )

    @app.exception_handler(Redirect)
    def redirect_handler(request: Request, exc: Redirect) -> Response:
        if request.headers.get("HX-Request") == "true":
            return Response(status_code=200, headers={"HX-Redirect": exc.url})
        return RedirectResponse(exc.url, status.HTTP_303_SEE_OTHER)

    # --- первый вход, вход и выход ---

    @app.get("/setup", response_class=HTMLResponse, include_in_schema=False)
    def setup_form(request: Request, db: Db):
        if auth.users_exist(db):
            return back("/login")
        return render(request, "setup.html", title=["Первый запуск"], username=settings.admin_user)

    @app.post("/setup", include_in_schema=False)
    def setup(
        request: Request,
        db: Db,
        username: Annotated[str, Form()],
        password: Annotated[str, Form()],
        password2: Annotated[str, Form()],
        csrf: Annotated[str, Form()],
    ):
        auth.check_csrf(request, csrf)
        # Первый пользователь создаётся формой без дополнительной проверки.
        if auth.users_exist(db):
            return back("/login")
        if password != password2:
            return render(
                request,
                "setup.html",
                status_code=400,
                title=["Первый запуск"],
                username=username,
                errors={"password2": "Пароли не совпадают: введите пароль ещё раз"},
            )
        try:
            user = auth.create_user(db, username, password)
        except ValueError as e:
            field = "password" if "пароль" in str(e) else "username"
            return render(
                request,
                "setup.html",
                status_code=400,
                title=["Первый запуск"],
                username=username,
                errors={field: forms._cap(str(e))},
            )
        log.info("создан первый пользователь %s", user.username)
        auth.login_session(request, user)
        return back("/")

    @app.get("/login", response_class=HTMLResponse, include_in_schema=False)
    def login_form(request: Request, db: Db, next: str = "/"):
        if not auth.users_exist(db):
            return back("/setup")
        return render(request, "login.html", title=["Вход"], next=_safe_next(next))

    @app.post("/login", include_in_schema=False)
    def login(
        request: Request,
        db: Db,
        username: Annotated[str, Form()],
        password: Annotated[str, Form()],
        csrf: Annotated[str, Form()],
        next: Annotated[str, Form()] = "/",
    ):
        auth.check_csrf(request, csrf)
        user = auth.check_password(db, username, password)
        if user is None:
            log.info("неудачный вход: %s", username[:64])
            return render(
                request,
                "login.html",
                status_code=401,
                title=["Вход"],
                username=username,
                next=_safe_next(next),
                error="Неверное имя пользователя или пароль. Проверьте раскладку и повторите.",
            )
        auth.login_session(request, user)
        return back(_safe_next(next))

    @app.post("/logout", include_in_schema=False)
    def logout(request: Request, csrf: Annotated[str, Form()]):
        auth.check_csrf(request, csrf)
        request.session.clear()
        return back("/login")

    # --- обзор ---

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def overview(request: Request, db: Db):
        if not auth.users_exist(db):
            return back("/setup")
        user = require_user(request, db)
        repos = list(db.scalars(select(Repository).order_by(Repository.name)))
        rows = repo_rows(db, repos)
        jobs = dict(db.execute(select(Job.state, func.count()).group_by(Job.state)).all())
        attention = [
            r for r in rows if r["status"].tone in ("danger", "warning") and r["status"].key != "behind"
        ]
        now = utcnow()
        workers = list(db.scalars(select(Worker).order_by(Worker.heartbeat_at.desc()).limit(20)))
        worker_rows = [
            {
                "w": w,
                "status": view.Status("stale", "Нет связи", "warning", "triangle-alert")
                if w.state == "running" and now - _aware(w.heartbeat_at) > WORKER_STALE
                else (
                    view.Status("running", "Работает", "success", "circle-check")
                    if w.state == "running"
                    else view.Status("stopped", "Остановлен", "disabled", "circle-pause")
                ),
            }
            for w in workers
        ]
        # Файлы на томе, которые не приняты: каталог без проекта 1С, вторая основная конфигурация.
        rejected = list(
            db.scalars(
                select(DropItem)
                .where(DropItem.state == "discovered", DropItem.error.is_not(None))
                .order_by(DropItem.dir, DropItem.file)
                .limit(20)
            )
        )
        return render(
            request,
            "overview.html",
            user=user,
            section="overview",
            repos_total=len(repos),
            repos_active=sum(1 for r in repos if r.active),
            errors=sum(1 for r in rows if r["status"].tone == "danger"),
            jobs=jobs,
            attention=attention,
            workers=worker_rows,
            no_worker=not any(w["status"].key == "running" for w in worker_rows),
            # Worker другой версии (например, api обновлён, а worker остался из старого образа):
            # работающие и, если работающих нет, — последний отметившийся.
            other_versions=sorted(
                {
                    w["w"].version
                    for i, w in enumerate(worker_rows)
                    if w["w"].version != __version__
                    and (w["status"].key == "running" or (i == 0 and w["status"].key != "running"))
                }
            ),
            rejected=rejected,
            has_bases=db.scalar(select(func.count()).select_from(Base1c)) > 0,
            has_gitlab=db.scalar(select(func.count()).select_from(GitlabConnection)) > 0,
        )

    # --- базы ---

    @app.get("/bases", response_class=HTMLResponse, include_in_schema=False)
    def bases(request: Request, db: Db):
        user = require_user(request, db)
        counts = dict(db.execute(select(Repository.base_id, func.count()).group_by(Repository.base_id)).all())
        rows = list(db.scalars(select(Base1c).order_by(Base1c.name)))
        conns = {c.id: c for c in db.scalars(select(GitlabConnection))}
        return render(
            request,
            "bases.html",
            user=user,
            section="bases",
            bases=rows,
            counts=counts,
            conns=conns,
            has_gitlab=bool(conns),
        )

    def base_defaults(db: Session) -> dict[str, Any]:
        conns = _options(db, GitlabConnection)
        return {
            "gitlab_connection_id": conns[0][0] if len(conns) == 1 else None,
            "vendor_branches": True,
            "snapshots": True,
            "build_project": True,
            "drop_author": "Загрузка файлов",
        }

    @app.get("/bases/new", response_class=HTMLResponse, include_in_schema=False)
    def base_new(request: Request, db: Db):
        user = require_user(request, db)
        spec = base_form(db)
        spec.values = base_defaults(db)
        return render(
            request,
            "form.html",
            user=user,
            section="bases",
            title=["Новый проект 1С"],
            form=spec,
            heading="Новый проект 1С",
            action="/bases/new",
            submit="Создать проект 1С",
            cancel="/bases",
            breadcrumbs=[("/bases", "Проекты 1С"), (None, "Новый проект 1С")],
            prerequisite=None
            if spec.field("gitlab_connection_id").choices()
            else (
                "Сначала добавьте подключение GitLab: в нём создаются группа и репозитории проекта 1С.",
                "/settings/gitlab/new",
                "Добавить подключение GitLab",
            ),
        )

    @app.post("/bases/new", response_class=HTMLResponse, include_in_schema=False)
    async def base_create(request: Request, db: Db):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        spec = base_form(db)
        try:
            row = svc.base_save(db, Base1c(), forms.parse(form, spec))
        except ServiceError as e:
            form_error(request, db, spec, form, e)
            return render(
                request,
                "form.html",
                user=user,
                section="bases",
                title=["Новый проект 1С"],
                form=spec,
                heading="Новый проект 1С",
                action="/bases/new",
                submit="Создать проект 1С",
                cancel="/bases",
                breadcrumbs=[("/bases", "Проекты 1С"), (None, "Новый проект 1С")],
                status_code=422,
            )
        flash(request, "success", f"Проект 1С «{row.name}» создан")
        return back(f"/bases/{row.id}")

    @app.get("/bases/{base_id}", response_class=HTMLResponse, include_in_schema=False)
    def base_page(request: Request, db: Db, base_id: int):
        user = require_user(request, db)
        base = _get(db, Base1c, base_id)
        repos = list(
            db.scalars(
                select(Repository).where(Repository.base_id == base_id).order_by(Repository.extension_name)
            )
        )
        return render(
            request,
            "base_page.html",
            user=user,
            section="bases",
            title=[base.name],
            base=base,
            conn=db.get(GitlabConnection, base.gitlab_connection_id),
            rows=(rows := repo_rows(db, repos)),
            live=any(r["job"] is not None and r["job"].state in view.ACTIVE_JOB for r in rows),
            drop_enabled=settings.drop_dir is not None,
            file_errors=list(
                db.scalars(
                    select(DropItem).where(
                        DropItem.dir == base.drop_dir,
                        DropItem.error.is_not(None),
                        DropItem.state != "missing",
                    )
                )
            )
            if base.drop_dir
            else [],
        )

    # --- загрузка cf и cfe в проект 1С ---

    def upload_form(db: Session, base: Base1c) -> FormSpec:
        extensions = [
            (r.id, f"{r.name} ({r.drop_file})")
            for r in db.scalars(
                select(Repository)
                .where(
                    Repository.base_id == base.id,
                    Repository.source_kind == "files",
                    Repository.extension_name != "",
                )
                .order_by(Repository.name)
            )
        ]
        fields = [
            Field(
                "kind",
                "Что загружается",
                kind="radio",
                required=True,
                options=[("main", "Основная конфигурация (.cf)"), ("extension", "Расширение (.cfe)")],
            ),
            Field(
                "repository_id",
                "Расширение",
                kind="select",
                show_if=("kind", ("extension",)),
                options=[(None, "Новое расширение"), *extensions],
                help="Новая версия существующего расширения или новое расширение (имя — по внутреннему "
                "имени из файла).",
            ),
        ]
        if not db.scalar(select(func.count()).where(Repository.base_id == base.id)):
            fields.append(
                Field(
                    "platform_version",
                    "Версия платформы",
                    mono=True,
                    width="short",
                    mask="version",
                    datalist="platform-versions",
                    help="Платформа, которой выгружается файл. Пусто — самая новая установленная.",
                )
            )
        fields += [
            Field("author", "Автор версии", required=True, help="Автор коммита в Git."),
            Field("comment", "Комментарий", kind="textarea", empty="", help="Пусто — имя файла и его хеш."),
        ]
        return FormSpec([Section("Файл", fields)])

    def upload_page(
        request: Request, db: Session, user: User, base: Base1c, spec: FormSpec, status: int = 200, **ctx
    ):
        return render(
            request,
            "project_upload.html",
            user=user,
            section="bases",
            title=["Загрузка", base.name],
            base=base,
            form=spec,
            drop_dir=settings.drop_dir,
            max_mb=settings.upload_max_mb,
            status_code=status,
            breadcrumbs=[
                ("/bases", "Проекты 1С"),
                (f"/bases/{base.id}", base.name),
                (None, "Загрузка cf или cfe"),
            ],
            **repo_form_ctx(db),
            **ctx,
        )

    @app.get("/bases/{base_id}/upload", response_class=HTMLResponse, include_in_schema=False)
    def project_upload_form(request: Request, db: Db, base_id: int, kind: str = ""):
        user = require_user(request, db)
        base = _get(db, Base1c, base_id)
        spec = upload_form(db, base)
        if kind not in ("main", "extension"):
            kind = "extension" if _has_config(db, base_id) else "main"
        spec.values = {"kind": kind, "author": user.username}
        return upload_page(request, db, user, base, spec)

    @app.post("/bases/{base_id}/upload", response_class=HTMLResponse, include_in_schema=False)
    async def project_upload(request: Request, db: Db, base_id: int):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        base = _get(db, Base1c, base_id)
        spec = upload_form(db, base)
        values = forms.parse(form, spec)
        file = form.get("file")
        if file is None or not getattr(file, "filename", ""):
            spec.values = forms.keep(form, spec)
            return upload_page(request, db, user, base, spec, 422, file_error="Выберите файл .cf или .cfe")
        try:
            forms.require(spec, values, {"author": "автор"})
            if spec.errors:
                raise Invalid("укажите автора версии")
            repo = await svc.project_upload(
                db,
                base,
                file,
                kind=values.get("kind") or "",
                repository_id=int(values["repository_id"])
                if values.get("kind") == "extension" and str(values.get("repository_id") or "").isdigit()
                else None,
                author=values["author"],
                comment=values.get("comment") or "",
                platform_version=values.get("platform_version"),
            )
        except ServiceError as e:
            form_error(request, db, spec, form, e)
            return upload_page(request, db, user, base, spec, 422)
        flash(request, "success", f"Файл загружен: перенос «{repo.name}» поставлен в очередь")
        return back(f"/repositories/{repo.id}")

    def base_edit_ctx(db: Session, base: Base1c) -> dict[str, Any]:
        return {
            "title": ["Изменение", base.name],
            "heading": f"Изменение проекта 1С «{base.name}»",
            "action": f"/bases/{base.id}/edit",
            "submit": "Сохранить",
            "cancel": f"/bases/{base.id}",
            "breadcrumbs": [("/bases", "Проекты 1С"), (f"/bases/{base.id}", base.name), (None, "Изменение")],
        }

    def base_locks(db: Session, base: Base1c) -> dict[str, str]:
        return {f: LOCKED_HINT for f in BASE_LOCKED} if svc.base_started(db, base.id) else {}

    @app.get("/bases/{base_id}/edit", response_class=HTMLResponse, include_in_schema=False)
    def base_edit(request: Request, db: Db, base_id: int):
        user = require_user(request, db)
        base = _get(db, Base1c, base_id)
        spec = base_form(db)
        spec.values = {f.name: getattr(base, f.name) for f in spec.fields()}
        spec.locked = base_locks(db, base)
        return render(request, "form.html", user=user, section="bases", form=spec, **base_edit_ctx(db, base))

    @app.post("/bases/{base_id}/edit", response_class=HTMLResponse, include_in_schema=False)
    async def base_update(request: Request, db: Db, base_id: int):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        base = _get(db, Base1c, base_id)
        spec = base_form(db)
        spec.locked = base_locks(db, base)
        ctx = base_edit_ctx(db, base)
        try:
            svc.base_save(db, base, forms.parse(form, spec))
        except ServiceError as e:
            form_error(request, db, spec, form, e)
            return render(request, "form.html", user=user, section="bases", form=spec, status_code=422, **ctx)
        flash(request, "success", "Изменения сохранены")
        return back(f"/bases/{base_id}")

    @app.get("/bases/{base_id}/delete", response_class=HTMLResponse, include_in_schema=False)
    def base_delete_confirm(request: Request, db: Db, base_id: int):
        user = require_user(request, db)
        base = _get(db, Base1c, base_id)
        return render(
            request,
            "confirm.html",
            user=user,
            section="bases",
            title=["Удаление", base.name],
            heading=f"Удалить проект 1С «{base.name}»?",
            text="Удаляются настройки проекта 1С, его хранилищ конфигураций и учёт перенесённых версий в "
            "сервисе. "
            "Группа и проекты в GitLab не меняются: если добавить проект и хранилища конфигураций снова с "
            "теми же "
            "путями, перенос продолжится в существующие проекты. Задания в очереди отменяются.",
            action=f"/bases/{base_id}/delete",
            button="Удалить проект 1С",
            back_url=f"/bases/{base_id}",
            confirm_name=base.name,
        )

    @app.post("/bases/{base_id}/delete", include_in_schema=False)
    async def base_delete(request: Request, db: Db, base_id: int):
        require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        base = _get(db, Base1c, base_id)
        if str(form.get("confirm_name", "")).strip() != base.name:
            flash(request, "error", "Название не совпало: проект 1С не удалён.")
            return back(f"/bases/{base_id}")
        try:
            svc.base_delete(db, base)
        except ServiceError as e:
            db.rollback()
            flash(request, "error", forms._cap(e.message))
            return back(f"/bases/{base_id}")
        flash(request, "success", f"Проект 1С «{base.name}» удалён")
        return back("/bases")

    # --- хранилища ---

    REPO_SORTS = {
        "name": lambda r: r["repo"].name.lower(),
        "base": lambda r: r["repo"].base.name.lower(),
        "status": lambda r: r["status"].label,
        "versions": lambda r: r["state"].pushed or 0,
        "last": lambda r: _aware(r["done_at"]) if r["done_at"] else dt.datetime.min.replace(tzinfo=dt.UTC),
    }
    STATUS_FILTER = [
        ("error", "Ошибка"),
        ("running", "Выполняется"),
        ("queued", "В очереди"),
        ("retry", "Повтор"),
        ("behind", "Есть новые версии"),
        ("ok", "Перенесено"),
        ("new", "Не переносилось"),
        ("disabled", "Отключено"),
    ]

    @app.get("/repositories", response_class=HTMLResponse, include_in_schema=False)
    def repositories(request: Request, db: Db):
        user = require_user(request, db)
        p = request.query_params
        q = select(Repository).join(Base1c)
        text = (p.get("q") or "").strip()
        if text:
            like = f"%{text}%"
            q = q.where(or_(Repository.name.ilike(like), Repository.project_path.ilike(like)))
        base_id = _int(p.get("base"))
        if base_id:
            q = q.where(Repository.base_id == base_id)
        source = p.get("source") or ""
        if source in view.SOURCE_KINDS:
            q = q.where(Repository.source_kind == source)
        rows = repo_rows(db, list(db.scalars(q)))
        st = p.get("status") or ""
        if st:
            rows = [
                r
                for r in rows
                if r["status"].key == st or (st == "running" and r["status"].key == "cancelling")
            ]
        pager = Pager(request, len(rows), sort="name")
        key = pager.sort.lstrip("-")
        rows.sort(key=REPO_SORTS.get(key, REPO_SORTS["name"]), reverse=pager.sort.startswith("-"))
        filtered = bool(text or base_id or source or st)
        total = db.scalar(select(func.count()).select_from(Repository))
        return render(
            request,
            "repositories.html",
            user=user,
            section="bases",
            rows=pager.slice(rows),
            pager=pager,
            filters={"q": text, "base": base_id, "source": source, "status": st},
            filtered=filtered,
            bases=_options(db, Base1c),
            statuses=STATUS_FILTER,
            total=total,
        )

    def repo_form_ctx(db: Session) -> dict[str, Any]:
        svc.platforms_sync(db)
        versions = sorted(db.scalars(select(Platform.version)), reverse=True)
        return {"platform_versions": versions, "timezones": sorted(zoneinfo.available_timezones())}

    def repo_defaults(db: Session, base_id: int | None, kind: str | None = None) -> dict[str, Any]:
        bases_ = _options(db, Base1c)
        base_id = base_id or (bases_[0][0] if len(bases_) == 1 else None)
        if kind not in ("main", "extension"):
            kind = "extension" if base_id and _has_config(db, base_id) else "main"
        return {
            "base_id": base_id,
            "kind": kind,
            "name": "Основная конфигурация" if kind == "main" else "",
            "source_kind": "designer",
            "branch": "master",
            "start_version": 1,
            "poll_interval_minutes": 60,
            "active": True,
            "project_path": "config" if kind == "main" else "",
        }

    @app.get("/repositories/new", response_class=HTMLResponse, include_in_schema=False)
    def repo_new(request: Request, db: Db, base_id: int | None = None, kind: str | None = None):
        user = require_user(request, db)
        spec = repo_form(db)
        spec.values = repo_defaults(db, base_id, kind)
        back_url = f"/bases/{base_id}" if base_id else "/bases"
        crumbs = (
            [("/bases", "Проекты 1С"), (back_url, _base_name(db, base_id))]
            if base_id
            else [("/bases", "Проекты 1С")]
        )
        return render(
            request,
            "form.html",
            user=user,
            section="bases",
            title=["Новое хранилище конфигурации"],
            form=spec,
            heading="Новое хранилище конфигурации",
            action="/repositories/new",
            submit="Создать хранилище конфигурации",
            cancel=back_url,
            breadcrumbs=[*crumbs, (None, "Новое хранилище конфигурации")],
            **repo_form_ctx(db),
            prerequisite=None
            if spec.field("base_id").choices()
            else (
                "Сначала создайте проект 1С: хранилище конфигурации входит в него и публикуется в его "
                "группу GitLab.",
                "/bases/new",
                "Создать проект 1С",
            ),
        )

    @app.post("/repositories/new", response_class=HTMLResponse, include_in_schema=False)
    async def repo_create(request: Request, db: Db):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        spec = repo_form(db)
        changes = forms.parse(form, spec)
        try:
            _repo_kind(spec, changes)
            row = svc.repo_save(db, Repository(), changes)
        except ServiceError as e:
            form_error(request, db, spec, form, e)
            _require_source(spec, changes)
            return render(
                request,
                "form.html",
                user=user,
                section="bases",
                title=["Новое хранилище конфигурации"],
                form=spec,
                heading="Новое хранилище конфигурации",
                action="/repositories/new",
                submit="Создать хранилище конфигурации",
                cancel=f"/bases/{changes['base_id']}" if changes.get("base_id") else "/bases",
                breadcrumbs=[("/bases", "Проекты 1С"), (None, "Новое хранилище конфигурации")],
                status_code=422,
                **repo_form_ctx(db),
            )
        flash(request, "success", f"Хранилище конфигурации «{row.name}» создано")
        return back(f"/repositories/{row.id}")

    @app.get("/repositories/{repo_id}", response_class=HTMLResponse, include_in_schema=False)
    def repo_page(request: Request, db: Db, repo_id: int, tab: str = "versions"):
        user = require_user(request, db)
        repo = _get(db, Repository, repo_id)
        row = repo_rows(db, [repo])[0]
        tab = tab if tab in ("versions", "jobs") else "versions"
        ctx: dict[str, Any] = {}
        if tab == "versions":
            total = db.scalar(
                select(func.count())
                .select_from(RepositoryVersion)
                .where(RepositoryVersion.repository_id == repo_id)
            )
            pager = Pager(request, total, default_size=50)
            ctx["versions"] = list(
                db.scalars(
                    select(RepositoryVersion)
                    .where(RepositoryVersion.repository_id == repo_id)
                    .order_by(RepositoryVersion.number.desc())
                    .offset(pager.offset)
                    .limit(pager.size)
                )
            )
        else:
            total = db.scalar(select(func.count()).select_from(Job).where(Job.repository_id == repo_id))
            pager = Pager(request, total, default_size=25)
            ctx["jobs"] = list(
                db.scalars(
                    select(Job)
                    .where(Job.repository_id == repo_id)
                    .order_by(Job.id.desc())
                    .offset(pager.offset)
                    .limit(pager.size)
                )
            )
            ctx["job_starts"] = _job_starts(db, ctx["jobs"])
        base = repo.base
        conn = db.get(GitlabConnection, base.gitlab_connection_id)
        started = row["state"].committed is not None
        return render(
            request,
            "repository.html",
            user=user,
            section="bases",
            title=[repo.name],
            breadcrumbs=[
                ("/bases", "Проекты 1С"),
                (f"/bases/{repo.base_id}", repo.base.name),
                (None, repo.name),
            ],
            repo=repo,
            row=row,
            base=base,
            conn=conn,
            tab=tab,
            pager=pager,
            started=started,
            conflict=svc.history_conflict(repo),
            infobase=repo.service_infobase,
            license=db.get(LicenseSource, repo.license_source_id) if repo.license_source_id else None,
            project_url=f"{conn.url}/{base.group_path}/{repo.project_path}" if conn else None,
            secrets=_secrets(repo, s.REPOSITORY_SECRETS),
            live=row["job"] is not None and row["job"].state in view.ACTIVE_JOB,
            **ctx,
        )

    def repo_edit_ctx(db: Session, repo: Repository) -> dict[str, Any]:
        return {
            "title": ["Изменение", repo.name],
            "heading": f"Изменение хранилища конфигурации «{repo.name}»",
            "action": f"/repositories/{repo.id}/edit",
            "submit": "Сохранить",
            "cancel": f"/repositories/{repo.id}",
            "breadcrumbs": [
                ("/bases", "Проекты 1С"),
                (f"/bases/{repo.base_id}", repo.base.name),
                (f"/repositories/{repo.id}", repo.name),
                (None, "Изменение"),
            ],
            **repo_form_ctx(db),
        }

    def repo_locks(db: Session, repo: Repository) -> dict[str, str]:
        if not svc.repo_started(db, repo.id):
            return {}
        return {f: LOCKED_HINT for f in REPOSITORY_LOCKED if f != "repo_key"}

    @app.get("/repositories/{repo_id}/edit", response_class=HTMLResponse, include_in_schema=False)
    def repo_edit(request: Request, db: Db, repo_id: int):
        user = require_user(request, db)
        repo = _get(db, Repository, repo_id)
        spec = repo_form(db)
        spec.values = {f.name: getattr(repo, f.name, None) for f in spec.fields() if f.kind != "password"}
        spec.values["kind"] = "extension" if repo.is_extension else "main"
        spec.locked = repo_locks(db, repo)
        spec.secrets_set = _secrets(repo, s.REPOSITORY_SECRETS)
        return render(request, "form.html", user=user, section="bases", form=spec, **repo_edit_ctx(db, repo))

    @app.post("/repositories/{repo_id}/edit", response_class=HTMLResponse, include_in_schema=False)
    async def repo_update(request: Request, db: Db, repo_id: int):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        repo = _get(db, Repository, repo_id)
        spec = repo_form(db)
        spec.locked = repo_locks(db, repo)
        spec.secrets_set = _secrets(repo, s.REPOSITORY_SECRETS)
        ctx = repo_edit_ctx(db, repo)
        changes = forms.parse(form, spec)
        try:
            if "kind" in spec.locked:  # перенос начат: вид не меняется
                changes.pop("kind", None)
            else:
                _repo_kind(spec, changes)
            svc.repo_save(db, repo, changes)
        except ServiceError as e:
            form_error(request, db, spec, form, e)
            _require_source(spec, changes)
            return render(request, "form.html", user=user, section="bases", form=spec, status_code=422, **ctx)
        flash(request, "success", "Изменения сохранены")
        return back(f"/repositories/{repo_id}")

    async def _repo_action(request: Request, db: Session, repo_id: int) -> Repository:
        require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        return _get(db, Repository, repo_id)

    @app.post("/repositories/{repo_id}/sync", include_in_schema=False)
    async def repo_sync(request: Request, db: Db, repo_id: int):
        repo = await _repo_action(request, db, repo_id)
        try:
            job_id, created = svc.repo_sync(db, repo)
        except ServiceError as e:
            db.rollback()
            flash(request, "error", forms._cap(e.message))
        else:
            flash(
                request,
                "success" if created else "info",
                f"Перенос поставлен в очередь: задание №{job_id}"
                if created
                else f"Перенос уже в очереди: задание №{job_id}",
            )
        return back(f"/repositories/{repo_id}")

    @app.post("/repositories/{repo_id}/check", include_in_schema=False)
    async def repo_check(request: Request, db: Db, repo_id: int):
        repo = await _repo_action(request, db, repo_id)
        try:
            job_id, _ = svc.repo_check(db, repo)
        except ServiceError as e:
            db.rollback()
            flash(request, "error", forms._cap(e.message))
            return back(f"/repositories/{repo_id}")
        flash(request, "info", f"Проверка поставлена в очередь: задание №{job_id}")
        return back(f"/jobs/{job_id}")

    @app.post("/repositories/{repo_id}/pause", include_in_schema=False)
    async def repo_pause(request: Request, db: Db, repo_id: int):
        repo = await _repo_action(request, db, repo_id)
        svc.repo_set_active(db, repo, False)
        flash(request, "success", "Опрос приостановлен. Выполняющийся перенос завершится.")
        return back(f"/repositories/{repo_id}")

    @app.post("/repositories/{repo_id}/resume", include_in_schema=False)
    async def repo_resume(request: Request, db: Db, repo_id: int):
        repo = await _repo_action(request, db, repo_id)
        svc.repo_set_active(db, repo, True)
        flash(request, "success", "Опрос возобновлён")
        return back(f"/repositories/{repo_id}")

    @app.get("/repositories/{repo_id}/delete", response_class=HTMLResponse, include_in_schema=False)
    def repo_delete_confirm(request: Request, db: Db, repo_id: int):
        user = require_user(request, db)
        repo = _get(db, Repository, repo_id)
        return render(
            request,
            "confirm.html",
            user=user,
            section="bases",
            title=["Удаление", repo.name],
            heading=f"Удалить хранилище конфигурации «{repo.name}»?",
            text="Удаляются настройки хранилища конфигурации и учёт перенесённых версий в сервисе. Проект в "
            "GitLab "
            "не меняется: если добавить хранилище конфигурации снова с тем же путём проекта, перенос "
            "продолжится "
            "в существующий проект. Задания в очереди отменяются.",
            action=f"/repositories/{repo_id}/delete",
            button="Удалить хранилище конфигурации",
            back_url=f"/repositories/{repo_id}",
            confirm_name=repo.name,
        )

    @app.post("/repositories/{repo_id}/delete", include_in_schema=False)
    async def repo_delete(request: Request, db: Db, repo_id: int):
        repo = await _repo_action(request, db, repo_id)
        form = await request.form()
        if str(form.get("confirm_name", "")).strip() != repo.name:
            flash(request, "error", "Название не совпало: хранилище конфигурации не удалено.")
            return back(f"/repositories/{repo_id}")
        base_id, name = repo.base_id, repo.name
        try:
            svc.repo_delete(db, repo)
        except ServiceError as e:
            db.rollback()
            flash(request, "error", forms._cap(e.message))
            return back(f"/repositories/{repo_id}")
        flash(request, "success", f"Хранилище конфигурации «{name}» удалено")
        return back(f"/bases/{base_id}")

    # --- перенос поверх чужой истории в GitLab ---

    def accept_page(request: Request, db: Session, repo: Repository, user):
        conflict = svc.history_conflict(repo)
        if conflict is None:
            flash(request, "error", "Перенос не останавливался из-за истории в GitLab: подтверждать нечего.")
            return back(f"/repositories/{repo.id}")
        base = repo.base
        whose = (
            f"перенос другого хранилища конфигурации (до версии {conflict.version})"
            if conflict.repo_id and conflict.version is not None
            else "коммиты, созданные не переносом"
        )
        return render(
            request,
            "confirm.html",
            user=user,
            section="bases",
            title=["Перенос поверх истории", repo.name],
            heading="Перенести историю хранилища конфигурации поверх истории в GitLab?",
            text=f"В ветке {repo.branch} проекта {base.group_path}/{repo.project_path} — {whose}; "
            f"последний коммит {conflict.sha[:12]} «{conflict.subject}», {conflict.author}. "
            "Эти коммиты останутся в истории ветки, а версии хранилища конфигурации будут добавлены поверх "
            "них: "
            "после последней версии, уже перенесённой в эту ветку, или, если таких нет, с версии "
            f"{repo.start_version}. Файлы ветки заменятся выгрузкой хранилища конфигурации. "
            "Ничего не перезаписывается, но вернуть ветку к прежнему виду можно только вручную. "
            "Если проект выбран по ошибке, укажите другую группу или путь проекта.",
            action=f"/repositories/{repo.id}/accept-history",
            button="Перенести поверх истории",
            back_url=f"/repositories/{repo.id}",
            confirm_name=svc.accept_code(repo, conflict.sha),
            confirm_label="Для подтверждения введите код",
            extra_hidden={"head": conflict.sha},
        )

    @app.get("/repositories/{repo_id}/accept-history", response_class=HTMLResponse, include_in_schema=False)
    def repo_accept_confirm(request: Request, db: Db, repo_id: int):
        user = require_user(request, db)
        return accept_page(request, db, _get(db, Repository, repo_id), user)

    @app.post("/repositories/{repo_id}/accept-history", include_in_schema=False)
    async def repo_accept(request: Request, db: Db, repo_id: int):
        repo = await _repo_action(request, db, repo_id)
        form = await request.form()
        head = str(form.get("head", ""))
        if str(form.get("confirm_name", "")).strip() != svc.accept_code(repo, head):
            flash(request, "error", "Код не совпал: перенос поверх истории не подтверждён.")
            return back(f"/repositories/{repo_id}")
        try:
            svc.repo_accept_history(db, repo, head)
        except ServiceError as e:
            db.rollback()
            flash(request, "error", forms._cap(e.message))
            return back(f"/repositories/{repo_id}")
        flash(request, "success", "Перенос поверх истории в GitLab подтверждён и поставлен в очередь")
        return back(f"/repositories/{repo_id}")

    # --- задания ---

    JOB_FILTER = [
        ("queued", "В очереди"),
        ("running", "Выполняется"),
        ("failed", "Ошибка"),
        ("done", "Выполнено"),
        ("cancelled", "Отменено"),
    ]

    @app.get("/jobs", response_class=HTMLResponse, include_in_schema=False)
    def jobs(request: Request, db: Db):
        """Последние задания: одно на объект (хранилище конфигурации или проект 1С) и вид."""
        user = require_user(request, db)
        p = request.query_params
        st = p.get("state") or ""
        kind = p.get("kind") or ""
        base_filter = _int(p.get("base"))
        repos = {r.id: r for r in db.scalars(select(Repository))}
        bases = {b.id: b for b in db.scalars(select(Base1c))}
        groups: dict[tuple, dict[str, Any]] = {}
        for j in db.scalars(select(Job).order_by(Job.id.desc()).limit(LATEST_JOBS_SCAN)):
            repo = repos.get(j.repository_id) if j.repository_id else None
            base_id = repo.base_id if repo else _payload(j).get("base_id")
            if base_id not in bases:  # проект 1С удалён: задания удалённых объектов — одной строкой
                base_id = None
            key = (j.kind, repo.id if repo else None, None if repo else base_id)
            if key in groups:
                groups[key]["count"] += 1
                continue
            query = {"kind": j.kind} | (
                {"repository": repo.id} if repo else {"base": base_id} if base_id else {}
            )
            groups[key] = {
                "job": j,
                "repo": repo,
                "base": bases.get(base_id) if base_id else None,
                "count": 1,
                "history_url": "/jobs/history?" + urlencode(query),
            }
        items = [
            it
            for it in groups.values()
            if (not st or it["job"].state == st)
            and (not kind or it["job"].kind == kind)
            and (not base_filter or (it["base"] is not None and it["base"].id == base_filter))
        ]
        pager = Pager(request, len(items), default_size=50)
        items = pager.slice(items)
        page_jobs = [it["job"] for it in items]
        return render(
            request,
            "jobs.html",
            user=user,
            section="jobs",
            items=items,
            pager=pager,
            filters={"state": st, "kind": kind, "base": base_filter},
            filtered=bool(st or kind or base_filter),
            states=JOB_FILTER,
            base_options=_options(db, Base1c),
            job_starts=_job_starts(db, page_jobs),
            live=True,
        )

    @app.get("/jobs/history", response_class=HTMLResponse, include_in_schema=False)
    def jobs_history(request: Request, db: Db):
        """История заданий объекта и вида (или все задания) — с номерами."""
        user = require_user(request, db)
        p = request.query_params
        q = select(Job)
        kind = p.get("kind") or ""
        if kind in view.JOB_KINDS:
            q = q.where(Job.kind == kind)
        st = p.get("state") or ""
        if st in dict(JOB_FILTER):
            q = q.where(Job.state == st)
        repo_id, base_id = _int(p.get("repository")), _int(p.get("base"))
        repo = db.get(Repository, repo_id) if repo_id else None
        base = repo.base if repo else (db.get(Base1c, base_id) if base_id else None)
        if repo_id:
            q = q.where(Job.repository_id == repo_id)
        elif base_id:
            # Задания проекта 1С (снимки): base_id в параметрах задания.
            q = q.where(
                Job.repository_id.is_(None),
                or_(
                    Job.payload.like(f'%"base_id": {base_id}}}%'),
                    Job.payload.like(f'%"base_id": {base_id},%'),
                ),
            )
        total = db.scalar(select(func.count()).select_from(q.subquery()))
        pager = Pager(request, total, default_size=50)
        rows = list(db.scalars(q.order_by(Job.id.desc()).offset(pager.offset).limit(pager.size)))
        what = [x for x in (base.name if base else "", repo.name if repo else "") if x]
        title = " · ".join([view.JOB_KINDS.get(kind, "Все задания") if kind else "Все задания", *what])
        return render(
            request,
            "jobs_history.html",
            user=user,
            section="jobs",
            title=["История", title],
            heading=title,
            jobs=rows,
            pager=pager,
            filters={"state": st},
            filtered=bool(st),
            states=JOB_FILTER,
            repos={r.id: r for r in db.scalars(select(Repository))},
            bases={b.id: b for b in db.scalars(select(Base1c))},
            payloads={j.id: _payload(j) for j in rows},
            job_starts=_job_starts(db, rows),
            live=any(j.state in view.ACTIVE_JOB for j in rows) or not st,
            breadcrumbs=[("/jobs", "Задания"), (None, "История")],
        )

    @app.get("/jobs/{job_id}", response_class=HTMLResponse, include_in_schema=False)
    def job_page(request: Request, db: Db, job_id: int):
        user = require_user(request, db)
        job = _get(db, Job, job_id)
        attempts = list(
            db.scalars(
                select(JobAttempt).where(JobAttempt.job_id == job_id).order_by(JobAttempt.attempt.desc())
            )
        )
        repo = db.get(Repository, job.repository_id) if job.repository_id else None
        payload = _payload(job)
        base = db.get(Base1c, payload["base_id"]) if isinstance(payload.get("base_id"), int) else None
        return render(
            request,
            "job.html",
            user=user,
            section="jobs",
            title=[f"Задание №{job.id}"],
            job=job,
            attempts=attempts,
            repo=repo,
            base=base,
            payload=payload,
            status_obj=view.job_status(job),
            live=job.state in view.ACTIVE_JOB,
            started_at=attempts[-1].started_at if attempts else None,
            can_cancel=job.state in view.ACTIVE_JOB and not job.cancel_requested,
            result=_json(job.result),
        )

    @app.get("/jobs/{job_id}/cancel", response_class=HTMLResponse, include_in_schema=False)
    def job_cancel_confirm(request: Request, db: Db, job_id: int):
        user = require_user(request, db)
        job = _get(db, Job, job_id)
        text = (
            "Задание ещё не начато и будет снято с очереди."
            if job.state == "queued"
            else "Исполнитель остановит задание на безопасной границе; опубликованные коммиты останутся."
        )
        return render(
            request,
            "confirm.html",
            user=user,
            section="jobs",
            title=["Отмена", f"Задание №{job_id}"],
            heading=f"Отменить задание №{job_id}?",
            text=text,
            action=f"/jobs/{job_id}/cancel",
            button="Отменить задание",
            back_url=f"/jobs/{job_id}",
            cancel_label="Не отменять",
        )

    @app.post("/jobs/{job_id}/cancel", include_in_schema=False)
    async def job_cancel(request: Request, db: Db, job_id: int):
        require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        state = svc.job_cancel(db, _get(db, Job, job_id))
        messages = {
            "cancelled": "Задание отменено",
            "cancelling": "Задание отменяется: исполнитель остановит его",
        }
        flash(request, "success", messages.get(state, "Задание уже завершено"))
        return back(f"/jobs/{job_id}")

    # --- настройки: подключения GitLab ---

    @app.get("/settings", include_in_schema=False)
    def settings_index(request: Request, db: Db):
        require_user(request, db)
        return back("/settings/gitlab")

    def settings_render(request: Request, user: User, tab: str, name: str, **ctx: Any) -> HTMLResponse:
        label = next(lbl for key, _, lbl in SETTINGS_TABS if key == tab)
        ctx.setdefault("title", [label])
        return render(request, name, user=user, section="settings", tabs=SETTINGS_TABS, tab=tab, **ctx)

    @app.get("/settings/gitlab", response_class=HTMLResponse, include_in_schema=False)
    def gitlab_list(request: Request, db: Db):
        user = require_user(request, db)
        rows = list(db.scalars(select(GitlabConnection).order_by(GitlabConnection.name)))
        used = dict(
            db.execute(
                select(Base1c.gitlab_connection_id, func.count()).group_by(Base1c.gitlab_connection_id)
            ).all()
        )
        return settings_render(request, user, "gitlab", "settings_gitlab.html", rows=rows, used=used)

    def simple_form_page(
        request: Request,
        user: User,
        tab: str,
        spec: FormSpec,
        heading: str,
        action: str,
        submit: str,
        cancel: str,
        status_code: int = 200,
        delete_url: str = "",
        **extra: Any,
    ) -> HTMLResponse:
        label = next(lbl for key, _, lbl in SETTINGS_TABS if key == tab)
        return render(
            request,
            "form.html",
            user=user,
            section="settings",
            title=[heading, label],
            form=spec,
            heading=heading,
            action=action,
            submit=submit,
            cancel=cancel,
            status_code=status_code,
            delete_url=delete_url,
            **extra,
            breadcrumbs=[("/settings", "Настройки"), (cancel, label), (None, heading)],
        )

    @app.get("/settings/gitlab/new", response_class=HTMLResponse, include_in_schema=False)
    def gitlab_new(request: Request, db: Db):
        user = require_user(request, db)
        spec = gitlab_form()
        spec.values = {
            "committer_name": "git1c",
            "committer_email": "git1c@localhost",
            "ci_template_ref": "main",
        }
        return simple_form_page(
            request,
            user,
            "gitlab",
            spec,
            "Новое подключение",
            "/settings/gitlab/new",
            "Добавить подключение",
            "/settings/gitlab",
        )

    @app.post("/settings/gitlab/new", response_class=HTMLResponse, include_in_schema=False)
    async def gitlab_create(request: Request, db: Db):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        spec = gitlab_form()
        try:
            row = svc.gitlab_save(db, GitlabConnection(), forms.parse(form, spec))
        except ServiceError as e:
            form_error(request, db, spec, form, e)
            return simple_form_page(
                request,
                user,
                "gitlab",
                spec,
                "Новое подключение",
                "/settings/gitlab/new",
                "Добавить подключение",
                "/settings/gitlab",
                status_code=422,
            )
        flash(request, "success", f"Подключение «{row.name}» добавлено")
        return back("/settings/gitlab")

    @app.get("/settings/gitlab/{conn_id}", response_class=HTMLResponse, include_in_schema=False)
    def gitlab_edit(request: Request, db: Db, conn_id: int):
        user = require_user(request, db)
        row = _get(db, GitlabConnection, conn_id)
        spec = gitlab_form()
        spec.values = {f.name: getattr(row, f.name, None) for f in spec.fields() if f.kind != "password"}
        spec.secrets_set = {"token": row.token_enc is not None}
        return simple_form_page(
            request,
            user,
            "gitlab",
            spec,
            row.name,
            f"/settings/gitlab/{conn_id}",
            "Сохранить",
            "/settings/gitlab",
            delete_url=f"/settings/gitlab/{conn_id}/delete",
            check_url=f"/settings/gitlab/{conn_id}/check",
        )

    @app.post("/settings/gitlab/{conn_id}/check", response_class=HTMLResponse, include_in_schema=False)
    async def gitlab_check(request: Request, db: Db, conn_id: int):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        row = _get(db, GitlabConnection, conn_id)
        try:
            items = svc.gitlab_check(row)
        except ServiceError as e:
            items = [checks.Item("Токен", False, forms._cap(e.message))]
        spec = gitlab_form()
        spec.values = {f.name: getattr(row, f.name, None) for f in spec.fields() if f.kind != "password"}
        spec.secrets_set = {"token": row.token_enc is not None}
        return simple_form_page(
            request,
            user,
            "gitlab",
            spec,
            row.name,
            f"/settings/gitlab/{conn_id}",
            "Сохранить",
            "/settings/gitlab",
            delete_url=f"/settings/gitlab/{conn_id}/delete",
            check_url=f"/settings/gitlab/{conn_id}/check",
            checks=items,
        )

    @app.post("/settings/gitlab/{conn_id}", response_class=HTMLResponse, include_in_schema=False)
    async def gitlab_update(request: Request, db: Db, conn_id: int):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        row = _get(db, GitlabConnection, conn_id)
        spec = gitlab_form()
        spec.secrets_set = {"token": row.token_enc is not None}
        name = row.name
        try:
            svc.gitlab_save(db, row, forms.parse(form, spec))
        except ServiceError as e:
            form_error(request, db, spec, form, e)
            return simple_form_page(
                request,
                user,
                "gitlab",
                spec,
                name,
                f"/settings/gitlab/{conn_id}",
                "Сохранить",
                "/settings/gitlab",
                status_code=422,
                delete_url=f"/settings/gitlab/{conn_id}/delete",
            )
        flash(request, "success", "Изменения сохранены")
        return back("/settings/gitlab")

    @app.get("/settings/gitlab/{conn_id}/delete", response_class=HTMLResponse, include_in_schema=False)
    def gitlab_delete_confirm(request: Request, db: Db, conn_id: int):
        user = require_user(request, db)
        row = _get(db, GitlabConnection, conn_id)
        return render(
            request,
            "confirm.html",
            user=user,
            section="settings",
            title=["Удаление", row.name],
            heading=f"Удалить подключение «{row.name}»?",
            text="Сохранённый токен будет удалён.",
            action=f"/settings/gitlab/{conn_id}/delete",
            button="Удалить подключение",
            back_url=f"/settings/gitlab/{conn_id}",
        )

    @app.post("/settings/gitlab/{conn_id}/delete", include_in_schema=False)
    async def gitlab_delete(request: Request, db: Db, conn_id: int):
        require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        row = _get(db, GitlabConnection, conn_id)
        name = row.name
        try:
            svc.gitlab_delete(db, row)
        except ServiceError as e:
            db.rollback()
            flash(
                request,
                "error",
                forms._cap(e.message) + ": сначала переключите проекты 1С на другое подключение.",
            )
            return back(f"/settings/gitlab/{conn_id}")
        flash(request, "success", f"Подключение «{name}» удалено")
        return back("/settings/gitlab")

    # --- настройки: источники лицензий ---

    @app.get("/settings/licenses", response_class=HTMLResponse, include_in_schema=False)
    def license_list(request: Request, db: Db):
        user = require_user(request, db)
        rows = list(db.scalars(select(LicenseSource).order_by(LicenseSource.name)))
        used = dict(
            db.execute(
                select(ServiceInfobase.license_source_id, func.count()).group_by(
                    ServiceInfobase.license_source_id
                )
            ).all()
        )
        busy = dict(
            db.execute(
                select(Job.license_source_id, func.count())
                .where(Job.state == "running", Job.license_slot.is_not(None))
                .group_by(Job.license_source_id)
            ).all()
        )
        return settings_render(
            request, user, "licenses", "settings_licenses.html", rows=rows, used=used, busy=busy
        )

    @app.get("/settings/licenses/new", response_class=HTMLResponse, include_in_schema=False)
    def license_new(request: Request, db: Db):
        user = require_user(request, db)
        spec = license_form()
        spec.values = {"max_concurrent": 1}
        return simple_form_page(
            request,
            user,
            "licenses",
            spec,
            "Новый источник",
            "/settings/licenses/new",
            "Добавить источник",
            "/settings/licenses",
        )

    @app.post("/settings/licenses/new", response_class=HTMLResponse, include_in_schema=False)
    async def license_create(request: Request, db: Db):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        spec = license_form()
        try:
            row = svc.license_save(db, LicenseSource(), forms.parse(form, spec))
        except ServiceError as e:
            form_error(request, db, spec, form, e)
            return simple_form_page(
                request,
                user,
                "licenses",
                spec,
                "Новый источник",
                "/settings/licenses/new",
                "Добавить источник",
                "/settings/licenses",
                status_code=422,
            )
        flash(request, "success", f"Источник «{row.name}» добавлен")
        return back("/settings/licenses")

    @app.get("/settings/licenses/{src_id}", response_class=HTMLResponse, include_in_schema=False)
    def license_edit(request: Request, db: Db, src_id: int):
        user = require_user(request, db)
        row = _get(db, LicenseSource, src_id)
        spec = license_form()
        spec.values = {f.name: getattr(row, f.name) for f in spec.fields()}
        return simple_form_page(
            request,
            user,
            "licenses",
            spec,
            row.name,
            f"/settings/licenses/{src_id}",
            "Сохранить",
            "/settings/licenses",
            delete_url=f"/settings/licenses/{src_id}/delete",
        )

    @app.post("/settings/licenses/{src_id}", response_class=HTMLResponse, include_in_schema=False)
    async def license_update(request: Request, db: Db, src_id: int):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        row = _get(db, LicenseSource, src_id)
        spec = license_form()
        name = row.name
        try:
            svc.license_save(db, row, forms.parse(form, spec))
        except ServiceError as e:
            form_error(request, db, spec, form, e)
            return simple_form_page(
                request,
                user,
                "licenses",
                spec,
                name,
                f"/settings/licenses/{src_id}",
                "Сохранить",
                "/settings/licenses",
                status_code=422,
                delete_url=f"/settings/licenses/{src_id}/delete",
            )
        flash(request, "success", "Изменения сохранены")
        return back("/settings/licenses")

    @app.get("/settings/licenses/{src_id}/delete", response_class=HTMLResponse, include_in_schema=False)
    def license_delete_confirm(request: Request, db: Db, src_id: int):
        user = require_user(request, db)
        row = _get(db, LicenseSource, src_id)
        return render(
            request,
            "confirm.html",
            user=user,
            section="settings",
            title=["Удаление", row.name],
            heading=f"Удалить источник лицензий «{row.name}»?",
            text="Служебные базы с этим источником должны быть перенастроены заранее.",
            action=f"/settings/licenses/{src_id}/delete",
            button="Удалить источник",
            back_url=f"/settings/licenses/{src_id}",
        )

    @app.post("/settings/licenses/{src_id}/delete", include_in_schema=False)
    async def license_delete(request: Request, db: Db, src_id: int):
        require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        row = _get(db, LicenseSource, src_id)
        name = row.name
        try:
            svc.license_delete(db, row)
        except ServiceError as e:
            db.rollback()
            flash(request, "error", forms._cap(e.message) + ": сначала выберите для них другой источник.")
            return back(f"/settings/licenses/{src_id}")
        flash(request, "success", f"Источник «{name}» удалён")
        return back("/settings/licenses")

    # --- настройки: служебные базы ---

    def infobase_page(
        request: Request,
        user: User,
        db: Session,
        spec: FormSpec,
        heading: str,
        action: str,
        submit: str,
        status_code: int = 200,
        delete_url: str = "",
    ) -> HTMLResponse:
        return simple_form_page(
            request,
            user,
            "infobases",
            spec,
            heading,
            action,
            submit,
            "/settings/infobases",
            status_code=status_code,
            delete_url=delete_url,
            prerequisite=None
            if spec.field("license_source_id").choices()
            else (
                "Сначала добавьте источник лицензий: конфигуратор в служебной базе получает лицензию "
                "от него.",
                "/settings/licenses/new",
                "Добавить источник",
            ),
        )

    @app.get("/settings/infobases", response_class=HTMLResponse, include_in_schema=False)
    def infobase_list(request: Request, db: Db):
        user = require_user(request, db)
        rows = list(db.scalars(select(ServiceInfobase).order_by(ServiceInfobase.name)))
        used = dict(
            db.execute(
                select(Repository.service_infobase_id, func.count()).group_by(Repository.service_infobase_id)
            ).all()
        )
        licenses = {r.id: r.name for r in db.scalars(select(LicenseSource))}
        return settings_render(
            request, user, "infobases", "settings_infobases.html", rows=rows, used=used, licenses=licenses
        )

    @app.get("/settings/infobases/new", response_class=HTMLResponse, include_in_schema=False)
    def infobase_new(request: Request, db: Db):
        user = require_user(request, db)
        spec = infobase_form(db)
        choices = spec.field("license_source_id").choices()
        spec.values = {"license_source_id": choices[0][0] if len(choices) == 1 else None}
        return infobase_page(
            request,
            user,
            db,
            spec,
            "Новая служебная база",
            "/settings/infobases/new",
            "Добавить служебную базу",
        )

    @app.post("/settings/infobases/new", response_class=HTMLResponse, include_in_schema=False)
    async def infobase_create(request: Request, db: Db):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        spec = infobase_form(db)
        try:
            row = svc.infobase_save(db, ServiceInfobase(), forms.parse(form, spec))
        except ServiceError as e:
            form_error(request, db, spec, form, e)
            return infobase_page(
                request,
                user,
                db,
                spec,
                "Новая служебная база",
                "/settings/infobases/new",
                "Добавить служебную базу",
                status_code=422,
            )
        flash(request, "success", f"Служебная база «{row.name}» добавлена")
        return back("/settings/infobases")

    @app.get("/settings/infobases/{ib_id}", response_class=HTMLResponse, include_in_schema=False)
    def infobase_edit(request: Request, db: Db, ib_id: int):
        user = require_user(request, db)
        row = _get(db, ServiceInfobase, ib_id)
        spec = infobase_form(db)
        spec.values = {f.name: getattr(row, f.name) for f in spec.fields() if f.name != "password"}
        spec.secrets_set = {"password": row.password_enc is not None}
        return infobase_page(
            request,
            user,
            db,
            spec,
            row.name,
            f"/settings/infobases/{ib_id}",
            "Сохранить",
            delete_url=f"/settings/infobases/{ib_id}/delete",
        )

    @app.post("/settings/infobases/{ib_id}", response_class=HTMLResponse, include_in_schema=False)
    async def infobase_update(request: Request, db: Db, ib_id: int):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        row = _get(db, ServiceInfobase, ib_id)
        spec = infobase_form(db)
        spec.secrets_set = {"password": row.password_enc is not None}
        name = row.name
        try:
            svc.infobase_save(db, row, forms.parse(form, spec))
        except ServiceError as e:
            form_error(request, db, spec, form, e)
            return infobase_page(
                request,
                user,
                db,
                spec,
                name,
                f"/settings/infobases/{ib_id}",
                "Сохранить",
                status_code=422,
                delete_url=f"/settings/infobases/{ib_id}/delete",
            )
        flash(request, "success", "Изменения сохранены")
        return back("/settings/infobases")

    @app.get("/settings/infobases/{ib_id}/delete", response_class=HTMLResponse, include_in_schema=False)
    def infobase_delete_confirm(request: Request, db: Db, ib_id: int):
        user = require_user(request, db)
        row = _get(db, ServiceInfobase, ib_id)
        return render(
            request,
            "confirm.html",
            user=user,
            section="settings",
            title=["Удаление", row.name],
            heading=f"Удалить служебную базу «{row.name}»?",
            text="Удаляется только запись в справочнике; сама база 1С не меняется. "
            "Хранилища конфигураций с этой базой должны быть перенастроены заранее.",
            action=f"/settings/infobases/{ib_id}/delete",
            button="Удалить служебную базу",
            back_url=f"/settings/infobases/{ib_id}",
        )

    @app.post("/settings/infobases/{ib_id}/delete", include_in_schema=False)
    async def infobase_delete(request: Request, db: Db, ib_id: int):
        require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        row = _get(db, ServiceInfobase, ib_id)
        name = row.name
        try:
            svc.infobase_delete(db, row)
        except ServiceError as e:
            db.rollback()
            flash(request, "error", forms._cap(e.message) + ": сначала выберите для них другую базу.")
            return back(f"/settings/infobases/{ib_id}")
        flash(request, "success", f"Служебная база «{name}» удалена")
        return back("/settings/infobases")

    ui_catalog.install(
        app,
        SimpleNamespace(
            render=render,
            flash=flash,
            require_user=require_user,
            back=back,
            form_error=form_error,
            settings_render=settings_render,
            simple_form_page=simple_form_page,
            svc=svc,
            settings=settings,
        ),
    )

    # --- настройки: пользователи ---

    def _users(db: Session) -> list[User]:
        return list(db.scalars(select(User).order_by(User.username)))

    def users_render(request: Request, user: User, db: Session, status_code: int = 200, **ctx: Any):
        return settings_render(
            request,
            user,
            "users",
            "settings_users.html",
            status_code=status_code,
            users=_users(db),
            min_password=auth.MIN_PASSWORD,
            **ctx,
        )

    @app.get("/settings/users", response_class=HTMLResponse, include_in_schema=False)
    def users_page(request: Request, db: Db):
        user = require_user(request, db)
        return users_render(request, user, db)

    @app.post("/settings/users", response_class=HTMLResponse, include_in_schema=False)
    async def user_create(request: Request, db: Db):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        username = str(form.get("username", "")).strip()
        password, password2 = str(form.get("password", "")), str(form.get("password2", ""))
        errors = {}
        if password != password2:
            errors["password2"] = "Пароли не совпадают: введите пароль ещё раз"
        else:
            try:
                auth.create_user(db, username, password)
            except ValueError as e:
                errors["password" if "пароль" in str(e) else "username"] = forms._cap(str(e))
        if errors:
            db.rollback()
            return users_render(request, user, db, status_code=422, errors=errors, username=username)
        log.info("пользователь %s создал пользователя %s", user.username, username)
        flash(request, "success", f"Пользователь «{username}» создан")
        return back("/settings/users")

    def password_page(
        request: Request, user: User, target: User, status_code: int = 200, errors: dict | None = None
    ) -> HTMLResponse:
        own = target.id == user.id
        heading = "Смена пароля" if own else f"Новый пароль для «{target.username}»"
        return render(
            request,
            "user_password.html",
            user=user,
            section="settings",
            status_code=status_code,
            title=[heading],
            heading=heading,
            own=own,
            target=target,
            errors=errors or {},
            min_password=auth.MIN_PASSWORD,
            action="/account/password" if own else f"/settings/users/{target.id}/password",
            cancel="/" if own else "/settings/users",
            breadcrumbs=[(None, heading)]
            if own
            else [("/settings", "Настройки"), ("/settings/users", "Пользователи"), (None, heading)],
        )

    async def password_submit(request: Request, db: Session, user: User, target: User) -> Response:
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        own = target.id == user.id
        password, password2 = str(form.get("password", "")), str(form.get("password2", ""))
        errors = {}
        if own and auth.check_password(db, user.username, str(form.get("current", ""))) is None:
            errors["current"] = "Неверный текущий пароль"
        elif password != password2:
            errors["password2"] = "Пароли не совпадают: введите пароль ещё раз"
        else:
            try:
                auth.set_password(target, password)
            except ValueError as e:
                errors["password"] = forms._cap(str(e))
        if errors:
            db.rollback()
            return password_page(request, user, target, status_code=422, errors=errors)
        if own:
            auth.renew_session(request, user)
            log.info("пользователь %s сменил пароль", user.username)
            flash(request, "success", "Пароль изменён. Другие сеансы входа завершены.")
            return back("/")
        log.info("пользователь %s задал новый пароль пользователю %s", user.username, target.username)
        flash(
            request,
            "success",
            f"Пароль пользователя «{target.username}» изменён. Его сеансы входа завершены.",
        )
        return back("/settings/users")

    @app.get("/account/password", response_class=HTMLResponse, include_in_schema=False)
    def own_password_form(request: Request, db: Db):
        user = require_user(request, db)
        return password_page(request, user, user)

    @app.post("/account/password", response_class=HTMLResponse, include_in_schema=False)
    async def own_password(request: Request, db: Db):
        user = require_user(request, db)
        return await password_submit(request, db, user, user)

    @app.get("/settings/users/{user_id}/password", response_class=HTMLResponse, include_in_schema=False)
    def user_password_form(request: Request, db: Db, user_id: int):
        user = require_user(request, db)
        target = _get(db, User, user_id)
        if target.id == user.id:
            return back("/account/password")
        return password_page(request, user, target)

    @app.post("/settings/users/{user_id}/password", response_class=HTMLResponse, include_in_schema=False)
    async def user_password(request: Request, db: Db, user_id: int):
        user = require_user(request, db)
        target = _get(db, User, user_id)
        if target.id == user.id:
            return back("/account/password")
        return await password_submit(request, db, user, target)

    @app.get("/settings/users/{user_id}/{action}", response_class=HTMLResponse, include_in_schema=False)
    def user_block_confirm(request: Request, db: Db, user_id: int, action: str):
        user = require_user(request, db)
        target = _get(db, User, user_id)
        if action not in ("block", "unblock"):
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        block = action == "block"
        return render(
            request,
            "confirm.html",
            user=user,
            section="settings",
            title=["Блокировка" if block else "Разблокировка", target.username],
            heading=f"Заблокировать «{target.username}»?"
            if block
            else f"Разблокировать «{target.username}»?",
            text="Пользователь не сможет войти, его сеансы входа и токены API перестанут действовать. "
            "Разблокировка вернёт доступ с прежним паролем и токенами."
            if block
            else "Пользователь снова сможет войти с прежним паролем, его токены API снова начнут "
            "действовать.",
            action=f"/settings/users/{target.id}/{action}",
            button="Заблокировать" if block else "Разблокировать",
            back_url="/settings/users",
        )

    @app.post("/settings/users/{user_id}/{action}", include_in_schema=False)
    async def user_block(request: Request, db: Db, user_id: int, action: str):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        target = _get(db, User, user_id)
        if action not in ("block", "unblock"):
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        block = action == "block"
        try:
            auth.set_active(db, user, target, not block)
        except ValueError as e:
            flash(request, "error", forms._cap(str(e)) + ".")
            return back("/settings/users")
        log.info(
            "пользователь %s %s пользователя %s",
            user.username,
            "заблокировал" if block else "разблокировал",
            target.username,
        )
        flash(
            request,
            "success",
            f"Пользователь «{target.username}» {'заблокирован' if block else 'разблокирован'}",
        )
        return back("/settings/users")

    # --- настройки: токены API ---

    def _tokens(db: Session, user: User) -> list[ApiToken]:
        return list(
            db.scalars(select(ApiToken).where(ApiToken.user_id == user.id).order_by(ApiToken.id.desc()))
        )

    @app.get("/tokens", include_in_schema=False)
    def tokens_old(request: Request, db: Db):
        require_user(request, db)
        return back("/settings/tokens")

    @app.get("/settings/tokens", response_class=HTMLResponse, include_in_schema=False)
    def tokens_page(request: Request, db: Db):
        user = require_user(request, db)
        return settings_render(
            request, user, "tokens", "settings_tokens.html", tokens=_tokens(db, user), scopes=TOKEN_SCOPES
        )

    @app.post("/settings/tokens", response_class=HTMLResponse, include_in_schema=False)
    async def token_create(request: Request, db: Db):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        scopes = [sc for sc in form.getlist("scope") if sc in TOKEN_SCOPES]
        name = str(form.get("name", "")).strip()[:100]
        errors = {}
        if not name:
            errors["name"] = "Укажите название, например prometheus"
        if not scopes:
            errors["scope"] = "Выберите хотя бы одно право"
        if errors:
            return settings_render(
                request,
                user,
                "tokens",
                "settings_tokens.html",
                status_code=422,
                tokens=_tokens(db, user),
                scopes=TOKEN_SCOPES,
                errors=errors,
                name=name,
                chosen=scopes,
            )
        value = security.new_token()
        db.add(
            ApiToken(
                user_id=user.id,
                name=name,
                prefix=security.token_display_prefix(value),
                token_hash=security.token_hash(value),
                scopes=",".join(scopes),
            )
        )
        db.flush()
        # Значение токена показывается один раз и нигде не сохраняется.
        return settings_render(
            request,
            user,
            "tokens",
            "settings_tokens.html",
            tokens=_tokens(db, user),
            scopes=TOKEN_SCOPES,
            new_token=value,
            new_name=name,
        )

    @app.get("/settings/tokens/{token_id}/revoke", response_class=HTMLResponse, include_in_schema=False)
    def token_revoke_confirm(request: Request, db: Db, token_id: int):
        user = require_user(request, db)
        row = db.get(ApiToken, token_id)
        if row is None or row.user_id != user.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        return render(
            request,
            "confirm.html",
            user=user,
            section="settings",
            title=["Отзыв токена", row.name],
            heading=f"Отозвать токен «{row.name}»?",
            text="Запросы с этим токеном перестанут приниматься. Вернуть токен нельзя.",
            action=f"/settings/tokens/{token_id}/revoke",
            button="Отозвать токен",
            back_url="/settings/tokens",
        )

    @app.post("/settings/tokens/{token_id}/revoke", include_in_schema=False)
    async def token_revoke(request: Request, db: Db, token_id: int):
        user = require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        row = db.get(ApiToken, token_id)
        if row is None or row.user_id != user.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        if row.revoked_at is None:
            row.revoked_at = utcnow()
        flash(request, "success", f"Токен «{row.name}» отозван")
        return back("/settings/tokens")

    # Совместимость с адресом формы из прежней версии интерфейса.
    @app.post("/tokens/{token_id}/revoke", include_in_schema=False)
    async def token_revoke_old(request: Request, db: Db, token_id: int):
        return await token_revoke(request, db, token_id)


# --- мелкие помощники ---


def _get(db: Session, model: type, obj_id: int) -> Any:
    row = db.get(model, obj_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "не найдено")
    return row


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value else None
    except ValueError:
        return None


def _aware(value: dt.datetime) -> dt.datetime:
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value


def _json(text: str | None) -> dict[str, Any] | None:
    try:
        data = json.loads(text) if text else None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _job_starts(db: Session, jobs: list[Job]) -> dict[int, dt.datetime]:
    """Начало выполнения заданий — первая попытка (задание могло долго ждать в очереди)."""
    ids = [j.id for j in jobs]
    if not ids:
        return {}
    q = select(JobAttempt.job_id, func.min(JobAttempt.started_at)).where(JobAttempt.job_id.in_(ids))
    return dict(db.execute(q.group_by(JobAttempt.job_id)).all())


def _payload(job: Job) -> dict[str, Any]:
    try:
        data = json.loads(job.payload or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _base_name(db: Session, base_id: int | None) -> str:
    base = db.get(Base1c, base_id) if base_id else None
    return base.name if base else "Проект 1С"


def _has_config(db: Session, base_id: int) -> bool:
    return (
        db.scalar(
            select(func.count())
            .select_from(Repository)
            .where(Repository.base_id == base_id, Repository.extension_name == "")
        )
        > 0
    )


def _repo_kind(spec: FormSpec, changes: dict[str, Any]) -> None:
    """Поле формы «Что переносится» — в вид API: основная конфигурация или расширение."""
    kind = changes.pop("kind", None)
    if kind in ("main", "extension"):
        changes["kind"] = "configuration" if kind == "main" else "extension"


def _require_source(spec: FormSpec, changes: dict[str, Any]) -> None:
    kind = changes.get("source_kind")
    if kind in s.SOURCE_REQUIRED:
        before = set(spec.errors)
        forms.require(spec, changes, s.SOURCE_REQUIRED[kind])
        if set(spec.errors) - before or any(name in spec.errors for name in s.SOURCE_REQUIRED[kind]):
            spec.summary = [m for m in spec.summary if not m.lower().startswith("для источника")]
