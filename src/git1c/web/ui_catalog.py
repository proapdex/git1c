"""Страницы каталога файлов cf и cfe (ADR 0006) и справочников: поставщики, авторы,
параметры сервиса. Помощники (отрисовка, сообщения, вход) передаёт :func:`.ui.install`.
"""

from __future__ import annotations

import zoneinfo
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import Author, Platform, Storage, User, Vendor
from . import auth, forms, view
from . import schemas as s
from .deps import Db
from .forms import Field, Section
from .forms import Form as FormSpec
from .service import ServiceError, validate


def vendor_form() -> FormSpec:
    return FormSpec(
        [
            Section(
                "Конфигурация поставщика",
                [
                    Field("vendor_name", "Поставщик", required=True, help="Как в свойствах конфигурации."),
                    Field("config_name", "Конфигурация", required=True, help="Имя конфигурации поставщика."),
                    Field(
                        "kind",
                        "Вид слоя",
                        kind="select",
                        options=list(view.VENDOR_KINDS.items()),
                        help="Пусто — автоматически: «Фирма 1С» — типовая, своя организация — своя поставка.",
                    ),
                    Field(
                        "slug",
                        "Имя ветки",
                        mono=True,
                        help="Ветка vendor/<имя>. Пусто — по названиям. Меняйте только до первого выпуска.",
                    ),
                ],
            )
        ]
    )


def author_form() -> FormSpec:
    return FormSpec(
        [
            Section(
                "Автор",
                [
                    Field("login", "Пользователь хранилища", required=True, help="Как в хранилище 1С."),
                    Field("name", "Имя в коммитах", required=True, help="Например, Иван Петров."),
                    Field("email", "Почта", required=True, mono=True, help="Например, petrov@example.com."),
                ],
                help="Сопоставление общее для всех хранилищ.",
            )
        ]
    )


def platform_form() -> FormSpec:
    return FormSpec(
        [
            Section(
                "Версия платформы",
                [
                    Field(
                        "version",
                        "Версия",
                        required=True,
                        mono=True,
                        width="short",
                        mask="version",
                        help="Четыре числа через точку, например 8.3.27.1936.",
                    )
                ],
                help="Версии из каталога платформ (GIT1C_PLATFORMS_DIR) добавляются сами.",
            )
        ]
    )


def storage_form(db: Session) -> FormSpec:
    def versions():
        return [(v, v) for v in db.scalars(select(Platform.version).order_by(Platform.version.desc()))]

    return FormSpec(
        [
            Section(
                "Хранилище",
                [
                    Field("name", "Название", required=True, help="Например, «Сервер хранилищ 1c»."),
                    Field(
                        "platform_version",
                        "Версия платформы",
                        kind="select",
                        required=True,
                        options=versions,
                        help="Версия сервера хранилища: ею конфигуратор читает хранилища. "
                        "Справочник — «Настройки → Платформы».",
                    ),
                    Field("description", "Описание", kind="textarea", empty=""),
                ],
                help="Сервер или расположение хранилищ конфигураций. Пользователь, пароль и имя "
                "хранилища конфигурации задаются в проекте 1С.",
            ),
            Section(
                "Адреса",
                [
                    Field(
                        "tcp_address",
                        "TCP",
                        mono=True,
                        help="Например, tcp://repo-server или tcp://repo-server:1742.",
                    ),
                    Field(
                        "http_address",
                        "HTTP(S)",
                        mono=True,
                        help="Веб-публикация хранилищ, например http://server/repo/repository.1ccr.",
                    ),
                    Field(
                        "file_address",
                        "Каталог",
                        mono=True,
                        help="Каталог с каталогами хранилищ, как его видит worker, например /depots или "
                        "D:\\1C\\Хранилища. Нужен источнику tool1cd.",
                    ),
                ],
                help="Хотя бы один адрес. Перенос пробует их по порядку: TCP, HTTP(S), каталог; если "
                "хранилище недоступно или не найдено по адресу — следующий.",
            ),
        ]
    )


def params_form(db: Session) -> FormSpec:
    return FormSpec(
        [
            Section(
                "Интерфейс",
                [
                    Field(
                        "ui_timezone",
                        "Часовой пояс",
                        required=True,
                        width="short",
                        datalist="timezones",
                        help="Даты и время в интерфейсе для всех пользователей, например Europe/Moscow. "
                        "Время версий хранилища показывается в поясе хранилища.",
                    )
                ],
            ),
            Section(
                "Поставщики",
                [
                    Field(
                        "own_vendor_name",
                        "Своя организация",
                        empty="",
                        help="Поставщик с этим именем — «своя поставка» в справочнике поставщиков.",
                    )
                ],
            ),
        ]
    )


def install(app: FastAPI, h: Any) -> None:
    svc, settings = h.svc, h.settings

    def lists(db: Session) -> dict[str, Any]:
        svc.platforms_sync(db)
        versions = set(db.scalars(select(Platform.version)))
        return {
            "platform_versions": sorted(versions, reverse=True),
            "timezones": sorted(zoneinfo.available_timezones()),
        }

    async def posted(request: Request, db: Session) -> tuple[User, Any]:
        user = h.require_user(request, db)
        form = await request.form()
        auth.check_csrf(request, form.get("csrf"))
        return user, form

    # --- справочники: поставщики и авторы ---

    def crud(
        tab: str,
        path: str,
        model: type,
        spec_factory,
        save,
        order,
        list_template: str,
        names: tuple[str, str, str],  # (новый, добавить, удалить)
        label,
        remove=None,
        list_ctx=None,
        confirm_text: str = "Запись будет удалена из справочника.",
        prerequisite=None,
    ) -> None:
        new_heading, add_label, delete_label = names

        @app.get(path, response_class=HTMLResponse, include_in_schema=False, name=f"{tab}_list")
        def list_page(request: Request, db: Db):
            user = h.require_user(request, db)
            rows = list(db.scalars(select(model).order_by(*order)))
            extra = list_ctx(db, rows) if list_ctx else {}
            return h.settings_render(request, user, tab, list_template, rows=rows, **extra)

        @app.get(path + "/new", response_class=HTMLResponse, include_in_schema=False, name=f"{tab}_new")
        def new_page(request: Request, db: Db):
            user = h.require_user(request, db)
            spec = spec_factory(db)
            return h.simple_form_page(
                request,
                user,
                tab,
                spec,
                new_heading,
                path + "/new",
                add_label,
                path,
                prerequisite=prerequisite(spec) if prerequisite else None,
            )

        @app.post(path + "/new", response_class=HTMLResponse, include_in_schema=False, name=f"{tab}_create")
        async def create(request: Request, db: Db):
            user, form = await posted(request, db)
            spec = spec_factory(db)
            try:
                row = save(db, model(), forms.parse(form, spec))
            except ServiceError as e:
                h.form_error(request, db, spec, form, e)
                return h.simple_form_page(
                    request, user, tab, spec, new_heading, path + "/new", add_label, path, status_code=422
                )
            h.flash(request, "success", f"«{label(row)}» добавлено в справочник")
            return h.back(path)

        @app.get(path + "/{obj_id}", response_class=HTMLResponse, include_in_schema=False, name=f"{tab}_edit")
        def edit_page(request: Request, db: Db, obj_id: int):
            from .ui import _get

            user = h.require_user(request, db)
            row = _get(db, model, obj_id)
            spec = spec_factory(db)
            spec.values = {f.name: getattr(row, f.name) for f in spec.fields()}
            return h.simple_form_page(
                request,
                user,
                tab,
                spec,
                label(row),
                f"{path}/{obj_id}",
                "Сохранить",
                path,
                delete_url=f"{path}/{obj_id}/delete",
            )

        @app.post(
            path + "/{obj_id}", response_class=HTMLResponse, include_in_schema=False, name=f"{tab}_update"
        )
        async def update(request: Request, db: Db, obj_id: int):
            from .ui import _get

            user, form = await posted(request, db)
            row = _get(db, model, obj_id)
            heading = label(row)
            spec = spec_factory(db)
            try:
                save(db, row, forms.parse(form, spec))
            except ServiceError as e:
                h.form_error(request, db, spec, form, e)
                return h.simple_form_page(
                    request,
                    user,
                    tab,
                    spec,
                    heading,
                    f"{path}/{obj_id}",
                    "Сохранить",
                    path,
                    status_code=422,
                    delete_url=f"{path}/{obj_id}/delete",
                )
            h.flash(request, "success", "Изменения сохранены")
            return h.back(path)

        @app.get(
            path + "/{obj_id}/delete",
            response_class=HTMLResponse,
            include_in_schema=False,
            name=f"{tab}_confirm",
        )
        def delete_confirm(request: Request, db: Db, obj_id: int):
            from .ui import _get

            user = h.require_user(request, db)
            row = _get(db, model, obj_id)
            return h.render(
                request,
                "confirm.html",
                user=user,
                section="settings",
                title=["Удаление", label(row)],
                heading=f"Удалить «{label(row)}»?",
                text=confirm_text,
                action=f"{path}/{obj_id}/delete",
                button=delete_label,
                back_url=f"{path}/{obj_id}",
            )

        @app.post(path + "/{obj_id}/delete", include_in_schema=False, name=f"{tab}_delete")
        async def delete(request: Request, db: Db, obj_id: int):
            from .ui import _get

            _, _form = await posted(request, db)
            row = _get(db, model, obj_id)
            name = label(row)
            try:
                (remove or svc.delete)(db, row)
            except ServiceError as e:
                db.rollback()
                h.flash(request, "error", forms._cap(e.message))
                return h.back(f"{path}/{obj_id}")
            h.flash(request, "success", f"«{name}» удалено из справочника")
            return h.back(path)

    crud(
        "vendors",
        "/settings/vendors",
        Vendor,
        lambda db: vendor_form(),
        svc.vendor_save,
        (Vendor.vendor_name, Vendor.config_name),
        "settings_vendors.html",
        ("Новый поставщик", "Добавить поставщика", "Удалить поставщика"),
        lambda r: f"{r.vendor_name}: {r.config_name}",
    )
    crud(
        "authors",
        "/settings/authors",
        Author,
        lambda db: author_form(),
        svc.author_save,
        (Author.login,),
        "settings_authors.html",
        ("Новый автор", "Добавить автора", "Удалить автора"),
        lambda r: r.login,
    )

    # --- платформы и хранилища (ADR 0011) ---

    def platform_ctx(db: Session, rows: list) -> dict[str, Any]:
        svc.platforms_sync(db)
        rows[:] = list(db.scalars(select(Platform).order_by(Platform.version.desc())))
        return {
            "usage": {r.id: svc.platform_usage(db, r.id) for r in rows},
            "installed": {r.id: svc.platform_installed(r.version) for r in rows},
        }

    crud(
        "platforms",
        "/settings/platforms",
        Platform,
        lambda db: platform_form(),
        svc.platform_save,
        (Platform.version.desc(),),
        "settings_platforms.html",
        ("Новая версия платформы", "Добавить версию", "Удалить версию"),
        lambda r: r.version,
        remove=svc.platform_delete,
        list_ctx=platform_ctx,
        confirm_text="Версия удаляется из справочника; платформа на worker не меняется.",
    )

    crud(
        "storages",
        "/settings/storages",
        Storage,
        storage_form,
        svc.storage_save,
        (Storage.name,),
        "settings_storages.html",
        ("Новое хранилище", "Добавить хранилище", "Удалить хранилище"),
        lambda r: r.name,
        remove=svc.storage_delete,
        list_ctx=lambda db, rows: {"used": {r.id: svc.storage_usage(db, r.id) for r in rows}},
        confirm_text="Удаляется только запись в справочнике; хранилища 1С не меняются. "
        "Хранилища конфигураций с этим хранилищем должны быть перенастроены заранее.",
        prerequisite=lambda spec: (
            None
            if spec.field("platform_version").choices()
            else (
                "Сначала добавьте версию платформы: хранилище читается конфигуратором этой версии.",
                "/settings/platforms/new",
                "Добавить версию",
            )
        ),
    )

    # --- параметры сервиса ---

    def params_page(request: Request, db: Session, user: User, spec: FormSpec, status_code: int = 200):
        return h.settings_render(
            request,
            user,
            "params",
            "settings_params.html",
            form=spec,
            status_code=status_code,
            drop_dir=settings.drop_dir,
            **lists(db),
        )

    @app.get("/settings/params", response_class=HTMLResponse, include_in_schema=False)
    def params(request: Request, db: Db):
        user = h.require_user(request, db)
        spec = params_form(db)
        spec.values = svc.settings_get(db).model_dump()
        return params_page(request, db, user, spec)

    @app.post("/settings/params", response_class=HTMLResponse, include_in_schema=False)
    async def params_save(request: Request, db: Db):
        user, form = await posted(request, db)
        spec = params_form(db)
        try:
            svc.settings_put(db, validate(s.ServiceSettingsIn, forms.parse(form, spec)))
        except ServiceError as e:
            h.form_error(request, db, spec, form, e)
            return params_page(request, db, user, spec, 422)
        h.flash(request, "success", "Параметры сохранены")
        return h.back("/settings/params")
