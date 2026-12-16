"""Приложение api: веб-интерфейс администратора, REST API, проверки здоровья и метрики."""

from __future__ import annotations

import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import Engine, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from .. import __version__, metrics
from ..db import create_db_engine, ping, session_factory
from ..db.migrate import is_up_to_date
from ..db.models import Job, Worker
from ..settings import Settings
from . import auth, ui
from .api import build_router
from .deps import Db
from .service import Service, ServiceError, ValidationFailed

log = logging.getLogger(__name__)
HERE = Path(__file__).parent


# Группы REST API в порядке показа: в /api/docs и в справке (git1c docs-export);
# x-displayName — заголовок группы в справке.
OPENAPI_TAGS = [
    {
        "name": "service",
        "x-displayName": "Сервис",
        "description": "Текущий пользователь и состояние сервиса: worker, задания.",
    },
    {
        "name": "gitlab",
        "x-displayName": "Подключения GitLab",
        "description": "Подключения GitLab: адрес, токен, корневая группа, коммиттер, сертификаты.",
    },
    {
        "name": "licenses",
        "x-displayName": "Источники лицензий",
        "description": "Источники лицензий 1С и число одновременных запусков конфигуратора.",
    },
    {
        "name": "platforms",
        "x-displayName": "Платформы 1С",
        "description": "Версии платформы 1С; версии из GIT1C_PLATFORMS_DIR добавляются сами.",
    },
    {
        "name": "storages",
        "x-displayName": "Хранилища",
        "description": "Хранилища — серверы и каталоги хранилищ конфигураций: версия платформы и адреса.",
    },
    {
        "name": "service-infobases",
        "x-displayName": "Служебные базы",
        "description": "Служебные базы конфигуратора: строка подключения, пользователь, источник лицензий.",
    },
    {
        "name": "bases",
        "x-displayName": "Проекты 1С",
        "description": "Проекты 1С — группы GitLab с репозиториями конфигурации и расширений.",
    },
    {
        "name": "repositories",
        "x-displayName": "Хранилища конфигурации",
        "description": "Хранилища конфигурации и их проекты GitLab: источник версий, опрос, версии.",
    },
    {
        "name": "files",
        "x-displayName": "Файлы cf и cfe",
        "description": "Файлы cf и cfe: загрузка в проект 1С и файлы каталога GIT1C_DROP_DIR.",
    },
    {
        "name": "vendors",
        "x-displayName": "Поставщики",
        "description": "Конфигурации поставщиков и ветки vendor/<slug>.",
    },
    {
        "name": "authors",
        "x-displayName": "Авторы",
        "description": "Авторы коммитов: логин хранилища → имя и email.",
    },
    {
        "name": "settings",
        "x-displayName": "Настройки",
        "description": "Настройки сервиса: название своей организации.",
    },
    {
        "name": "jobs",
        "x-displayName": "Задания",
        "description": "Задания очереди и их попытки; отмена задания.",
    },
]


class RevalidatedStatic(StaticFiles):
    """Статика интерфейса: браузер сверяет файл с сервером (ETag) перед использованием.
    Без этого после обновления сервиса браузер выполнял закэшированный скрипт прошлой версии."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(settings: Settings, engine: Engine | None = None) -> FastAPI:
    engine = engine or create_db_engine(settings)
    sessions = session_factory(engine)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if settings.admin_password is not None:
            _ensure_admin(sessions, settings.admin_user, settings.admin_password.get_secret_value())
        yield

    app = FastAPI(
        title="git1c",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
        openapi_tags=OPENAPI_TAGS,
    )
    secret = settings.secret_key.get_secret_value() if settings.secret_key else secrets.token_urlsafe(32)
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        session_cookie="git1c_session",
        same_site="lax",
        https_only=settings.cookie_secure,
        max_age=12 * 3600,
    )
    app.mount("/static", RevalidatedStatic(directory=HERE / "static"), name="static")
    app.state.sessions = sessions
    # --- здоровье и метрики ---

    @app.get("/health/live", include_in_schema=False)
    def live() -> dict:
        return {"status": "ok"}

    @app.get("/health/ready", include_in_schema=False)
    def ready() -> JSONResponse:
        try:
            ping(engine)
            migrated = is_up_to_date(engine)
        except SQLAlchemyError as e:
            log.warning("проверка готовности: база данных недоступна: %s", type(e).__name__)
            return JSONResponse({"status": "unavailable", "database": "error"}, status_code=503)
        if not migrated:
            return JSONResponse({"status": "unavailable", "database": "migrations pending"}, status_code=503)
        return JSONResponse({"status": "ok"})

    @app.get("/metrics", include_in_schema=False)
    def metrics_endpoint(request: Request, db: Db) -> Response:
        auth.metrics_allowed(request, db, settings.metrics_auth)
        db.commit()  # время последнего использования токена
        return Response(metrics.render(engine), media_type=metrics.CONTENT_TYPE)

    # --- REST API ---

    @app.get("/api/v1/me", tags=["service"], summary="Текущий пользователь")
    def api_me(request: Request, db: Db) -> dict:
        user = auth.api_user(request, db)
        return {"username": user.username}

    @app.get("/api/v1/status", tags=["service"], summary="Состояние сервиса")
    def api_status(request: Request, db: Db) -> dict:
        auth.api_user(request, db)
        return _status(db)

    svc = Service(settings)
    app.state.service = svc

    @app.exception_handler(ServiceError)
    def service_error(_request: Request, exc: ServiceError) -> JSONResponse:
        if isinstance(exc, ValidationFailed):
            return JSONResponse({"detail": jsonable_encoder(exc.errors)}, status_code=exc.status)
        return JSONResponse({"detail": exc.message}, status_code=exc.status)

    app.include_router(build_router(settings, svc))

    ui.install(app, settings, svc)

    return app


def _status(db: Session) -> dict:
    workers = [
        {"id": w.id, "state": w.state, "heartbeat_at": w.heartbeat_at.isoformat(), "version": w.version}
        for w in db.scalars(select(Worker).order_by(Worker.id))
    ]
    jobs = {state: n for state, n in db.execute(select(Job.state, func.count()).group_by(Job.state))}
    return {"version": __version__, "workers": workers, "jobs": jobs}


def _ensure_admin(sessions, username: str, password: str) -> None:
    with sessions() as db:
        if auth.users_exist(db):
            return
        auth.create_user(db, username, password)
        db.commit()
        log.info("создан администратор %s из настроек", username)
