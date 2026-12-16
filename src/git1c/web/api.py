"""REST API настроек переноса (этап 2): базы, хранилища, подключения GitLab, источники
лицензий, служебные базы, авторы, поставщики, настройки сервиса; просмотр версий и заданий.

Доступ — Basic или токен с правом ``api`` (ADR 0003). Секреты шифруются ключом
``GIT1C_ENCRYPTION_KEY`` и наружу не отдаются.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import (
    Author,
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
    Vendor,
)
from ..settings import Settings
from . import auth
from . import schemas as s
from .deps import Db
from .service import Service, get, row_dict


def _user(request: Request, db: Db) -> User:
    return auth.api_user(request, db)


ApiUser = Annotated[User, Depends(_user)]


def _changes(patch: BaseModel) -> dict[str, Any]:
    return patch.model_dump(exclude_unset=True)


def _out(row: Any, model: type[BaseModel], **extra: Any) -> Any:
    return model.model_validate({n: getattr(row, n) for n in model.model_fields if hasattr(row, n)} | extra)


def build_router(settings: Settings, svc: Service | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/v1")
    svc = svc or Service(settings)

    # --- подключения GitLab ---

    def gitlab_out(row: GitlabConnection) -> s.GitlabConnectionOut:
        return _out(row, s.GitlabConnectionOut, token_set=row.token_enc is not None)

    GitlabPatch = s.partial(s.GitlabConnectionIn)

    @router.get("/gitlab-connections", tags=["gitlab"], summary="Список подключений GitLab")
    def gitlab_list(db: Db, _: ApiUser) -> list[s.GitlabConnectionOut]:
        return [gitlab_out(r) for r in db.scalars(select(GitlabConnection).order_by(GitlabConnection.name))]

    @router.post(
        "/gitlab-connections", status_code=201, tags=["gitlab"], summary="Создать подключение GitLab"
    )
    def gitlab_create(db: Db, _: ApiUser, data: s.GitlabConnectionIn) -> s.GitlabConnectionOut:
        return gitlab_out(svc.gitlab_save(db, GitlabConnection(), data.model_dump()))

    @router.get("/gitlab-connections/{conn_id}", tags=["gitlab"], summary="Подключение GitLab")
    def gitlab_get(db: Db, _: ApiUser, conn_id: int) -> s.GitlabConnectionOut:
        return gitlab_out(get(db, GitlabConnection, conn_id, "подключение GitLab"))

    @router.patch("/gitlab-connections/{conn_id}", tags=["gitlab"], summary="Изменить подключение GitLab")
    def gitlab_update(db: Db, _: ApiUser, conn_id: int, patch: GitlabPatch) -> s.GitlabConnectionOut:  # type: ignore[valid-type]
        row = get(db, GitlabConnection, conn_id, "подключение GitLab")
        return gitlab_out(svc.gitlab_save(db, row, _changes(patch)))

    @router.post(
        "/gitlab-connections/{conn_id}/check", tags=["gitlab"], summary="Проверить подключение GitLab"
    )
    def gitlab_check(db: Db, _: ApiUser, conn_id: int) -> s.GitlabCheckOut:
        """Проверка подключения: доступность GitLab и действительность токена."""
        items = svc.gitlab_check(get(db, GitlabConnection, conn_id, "подключение GitLab"))
        return s.GitlabCheckOut(ok=all(i.ok for i in items), checks=[i.as_dict() for i in items])

    @router.delete(
        "/gitlab-connections/{conn_id}",
        status_code=204,
        tags=["gitlab"],
        summary="Удалить подключение GitLab",
    )
    def gitlab_delete(db: Db, _: ApiUser, conn_id: int) -> Response:
        svc.gitlab_delete(db, get(db, GitlabConnection, conn_id, "подключение GitLab"))
        return Response(status_code=204)

    # --- источники лицензий ---

    LicensePatch = s.partial(s.LicenseSourceIn)

    @router.get("/license-sources", tags=["licenses"], summary="Список источников лицензий")
    def license_list(db: Db, _: ApiUser) -> list[s.LicenseSourceOut]:
        rows = db.scalars(select(LicenseSource).order_by(LicenseSource.name))
        return [s.LicenseSourceOut.model_validate(r) for r in rows]

    @router.post("/license-sources", status_code=201, tags=["licenses"], summary="Создать источник лицензий")
    def license_create(db: Db, _: ApiUser, data: s.LicenseSourceIn) -> s.LicenseSourceOut:
        return s.LicenseSourceOut.model_validate(svc.license_save(db, LicenseSource(), data.model_dump()))

    @router.get("/license-sources/{src_id}", tags=["licenses"], summary="Источник лицензий")
    def license_get(db: Db, _: ApiUser, src_id: int) -> s.LicenseSourceOut:
        return s.LicenseSourceOut.model_validate(get(db, LicenseSource, src_id, "источник лицензий"))

    @router.patch("/license-sources/{src_id}", tags=["licenses"], summary="Изменить источник лицензий")
    def license_update(db: Db, _: ApiUser, src_id: int, patch: LicensePatch) -> s.LicenseSourceOut:  # type: ignore[valid-type]
        row = get(db, LicenseSource, src_id, "источник лицензий")
        return s.LicenseSourceOut.model_validate(svc.license_save(db, row, _changes(patch)))

    @router.delete(
        "/license-sources/{src_id}", status_code=204, tags=["licenses"], summary="Удалить источник лицензий"
    )
    def license_delete(db: Db, _: ApiUser, src_id: int) -> Response:
        svc.license_delete(db, get(db, LicenseSource, src_id, "источник лицензий"))
        return Response(status_code=204)

    # --- служебные базы (ADR 0008) ---

    InfobasePatch = s.partial(s.ServiceInfobaseCreate)

    def infobase_out(db: Session, row: ServiceInfobase) -> s.ServiceInfobaseOut:
        return _out(
            row,
            s.ServiceInfobaseOut,
            password_set=row.password_enc is not None,
            repositories=svc.infobase_usage(db, row.id),
        )

    @router.get("/service-infobases", tags=["service-infobases"], summary="Список служебных баз")
    def infobase_list(db: Db, _: ApiUser) -> list[s.ServiceInfobaseOut]:
        rows = db.scalars(select(ServiceInfobase).order_by(ServiceInfobase.name))
        return [infobase_out(db, r) for r in rows]

    @router.post(
        "/service-infobases", status_code=201, tags=["service-infobases"], summary="Создать служебную базу"
    )
    def infobase_create(db: Db, _: ApiUser, data: s.ServiceInfobaseCreate) -> s.ServiceInfobaseOut:
        return infobase_out(db, svc.infobase_save(db, ServiceInfobase(), data.model_dump()))

    @router.get("/service-infobases/{ib_id}", tags=["service-infobases"], summary="Служебная база")
    def infobase_get(db: Db, _: ApiUser, ib_id: int) -> s.ServiceInfobaseOut:
        return infobase_out(db, get(db, ServiceInfobase, ib_id, "служебная база"))

    @router.patch("/service-infobases/{ib_id}", tags=["service-infobases"], summary="Изменить служебную базу")
    def infobase_update(db: Db, _: ApiUser, ib_id: int, patch: InfobasePatch) -> s.ServiceInfobaseOut:  # type: ignore[valid-type]
        row = get(db, ServiceInfobase, ib_id, "служебная база")
        return infobase_out(db, svc.infobase_save(db, row, _changes(patch)))

    @router.delete(
        "/service-infobases/{ib_id}",
        status_code=204,
        tags=["service-infobases"],
        summary="Удалить служебную базу",
    )
    def infobase_delete(db: Db, _: ApiUser, ib_id: int) -> Response:
        svc.infobase_delete(db, get(db, ServiceInfobase, ib_id, "служебная база"))
        return Response(status_code=204)

    # --- платформы и хранилища (ADR 0011) ---

    def platform_out(db: Session, row: Platform) -> s.PlatformOut:
        storages, repos = svc.platform_usage(db, row.id)
        return _out(
            row,
            s.PlatformOut,
            installed=svc.platform_installed(row.version),
            storages=storages,
            repositories=repos,
        )

    @router.get("/platforms", tags=["platforms"], summary="Список версий платформы 1С")
    def platform_list(db: Db, _: ApiUser) -> list[s.PlatformOut]:
        svc.platforms_sync(db)
        return [platform_out(db, r) for r in db.scalars(select(Platform).order_by(Platform.version))]

    @router.post("/platforms", status_code=201, tags=["platforms"], summary="Добавить версию платформы 1С")
    def platform_create(db: Db, _: ApiUser, data: s.PlatformIn) -> s.PlatformOut:
        return platform_out(db, svc.platform_save(db, Platform(), data.model_dump()))

    @router.get("/platforms/{platform_id}", tags=["platforms"], summary="Версия платформы 1С")
    def platform_get(db: Db, _: ApiUser, platform_id: int) -> s.PlatformOut:
        return platform_out(db, get(db, Platform, platform_id, "версия платформы"))

    @router.delete(
        "/platforms/{platform_id}", status_code=204, tags=["platforms"], summary="Удалить версию платформы 1С"
    )
    def platform_delete(db: Db, _: ApiUser, platform_id: int) -> Response:
        svc.platform_delete(db, get(db, Platform, platform_id, "версия платформы"))
        return Response(status_code=204)

    StoragePatch = s.partial(s.StorageIn)

    def storage_out(db: Session, row: Storage) -> s.StorageOut:
        return _out(row, s.StorageOut, repositories=svc.storage_usage(db, row.id))

    @router.get("/storages", tags=["storages"], summary="Список хранилищ")
    def storage_list(db: Db, _: ApiUser) -> list[s.StorageOut]:
        return [storage_out(db, r) for r in db.scalars(select(Storage).order_by(Storage.name))]

    @router.post("/storages", status_code=201, tags=["storages"], summary="Создать хранилище")
    def storage_create(db: Db, _: ApiUser, data: s.StorageIn) -> s.StorageOut:
        return storage_out(db, svc.storage_save(db, Storage(), data.model_dump()))

    @router.get("/storages/{storage_id}", tags=["storages"], summary="Хранилище")
    def storage_get(db: Db, _: ApiUser, storage_id: int) -> s.StorageOut:
        return storage_out(db, get(db, Storage, storage_id, "хранилище"))

    @router.patch("/storages/{storage_id}", tags=["storages"], summary="Изменить хранилище")
    def storage_update(db: Db, _: ApiUser, storage_id: int, patch: StoragePatch) -> s.StorageOut:  # type: ignore[valid-type]
        row = get(db, Storage, storage_id, "хранилище")
        return storage_out(db, svc.storage_save(db, row, _changes(patch)))

    @router.delete("/storages/{storage_id}", status_code=204, tags=["storages"], summary="Удалить хранилище")
    def storage_delete(db: Db, _: ApiUser, storage_id: int) -> Response:
        svc.storage_delete(db, get(db, Storage, storage_id, "хранилище"))
        return Response(status_code=204)

    # --- базы ---

    BasePatch = s.partial(s.BaseIn)

    @router.get("/bases", tags=["bases"], summary="Список проектов 1С")
    def base_list(db: Db, _: ApiUser) -> list[s.BaseOut]:
        return [s.BaseOut.model_validate(r) for r in db.scalars(select(Base1c).order_by(Base1c.name))]

    @router.post("/bases", status_code=201, tags=["bases"], summary="Создать проект 1С")
    def base_create(db: Db, _: ApiUser, data: s.BaseIn) -> s.BaseOut:
        return s.BaseOut.model_validate(svc.base_save(db, Base1c(), data.model_dump()))

    @router.get("/bases/{base_id}", tags=["bases"], summary="Проект 1С")
    def base_get(db: Db, _: ApiUser, base_id: int) -> s.BaseOut:
        return s.BaseOut.model_validate(get(db, Base1c, base_id, "база"))

    @router.patch("/bases/{base_id}", tags=["bases"], summary="Изменить проект 1С")
    def base_update(db: Db, _: ApiUser, base_id: int, patch: BasePatch) -> s.BaseOut:  # type: ignore[valid-type]
        row = get(db, Base1c, base_id, "база")
        return s.BaseOut.model_validate(svc.base_save(db, row, _changes(patch)))

    @router.delete("/bases/{base_id}", status_code=204, tags=["bases"], summary="Удалить проект 1С")
    def base_delete(db: Db, _: ApiUser, base_id: int) -> Response:
        svc.base_delete(db, get(db, Base1c, base_id, "база"))
        return Response(status_code=204)

    # --- хранилища ---

    RepositoryPatch = s.partial(s.RepositoryCreate)

    def repo_out(db: Session, row: Repository) -> s.RepositoryOut:
        return _out(
            row,
            s.RepositoryOut,
            kind="extension" if row.is_extension else "configuration",
            repository_addresses=[a for _, a in row.storage_addresses()],
            repository_password_set=row.repository_password_enc is not None,
            state=svc.repo_state(db, row.id),
            history_conflict=svc.history_conflict(row),
        )

    @router.get("/repositories", tags=["repositories"], summary="Список хранилищ конфигурации")
    def repo_list(
        db: Db,
        _: ApiUser,
        base_id: Annotated[int | None, Query(description="только хранилища конфигурации проекта 1С")] = None,
    ) -> list[s.RepositoryOut]:
        q = select(Repository).order_by(Repository.base_id, Repository.extension_name)
        if base_id is not None:
            q = q.where(Repository.base_id == base_id)
        return [repo_out(db, r) for r in db.scalars(q)]

    @router.post(
        "/repositories", status_code=201, tags=["repositories"], summary="Создать хранилище конфигурации"
    )
    def repo_create(db: Db, _: ApiUser, data: s.RepositoryCreate) -> s.RepositoryOut:
        return repo_out(db, svc.repo_save(db, Repository(), data.model_dump()))

    @router.get("/repositories/{repo_id}", tags=["repositories"], summary="Хранилище конфигурации")
    def repo_get(db: Db, _: ApiUser, repo_id: int) -> s.RepositoryOut:
        return repo_out(db, get(db, Repository, repo_id, "хранилище"))

    @router.patch("/repositories/{repo_id}", tags=["repositories"], summary="Изменить хранилище конфигурации")
    def repo_update(db: Db, _: ApiUser, repo_id: int, patch: RepositoryPatch) -> s.RepositoryOut:  # type: ignore[valid-type]
        row = get(db, Repository, repo_id, "хранилище")
        return repo_out(db, svc.repo_save(db, row, _changes(patch)))

    @router.delete(
        "/repositories/{repo_id}",
        status_code=204,
        tags=["repositories"],
        summary="Удалить хранилище конфигурации",
    )
    def repo_delete(db: Db, _: ApiUser, repo_id: int) -> Response:
        svc.repo_delete(db, get(db, Repository, repo_id, "хранилище"))
        return Response(status_code=204)

    @router.post(
        "/repositories/{repo_id}/sync",
        status_code=202,
        tags=["repositories"],
        summary="Опросить хранилище конфигурации",
    )
    def repo_sync(db: Db, _: ApiUser, repo_id: int) -> s.SyncOut:
        """Ручной опрос хранилища. Если задание хранилища уже ждёт или выполняется,
        новое не создаётся (``created: false``)."""
        job_id, created = svc.repo_sync(db, get(db, Repository, repo_id, "хранилище"))
        return s.SyncOut(job_id=job_id, created=created)

    @router.post(
        "/repositories/{repo_id}/accept-history",
        status_code=202,
        tags=["repositories"],
        summary="Перенести поверх истории ветки GitLab",
    )
    def repo_accept_history(db: Db, _: ApiUser, repo_id: int, data: s.AcceptHistoryIn) -> s.SyncOut:
        """Перенос поверх истории ветки GitLab (``history_conflict``): коммиты в GitLab
        остаются, история хранилища добавляется поверх них. ``head`` — вершина из
        ``history_conflict.sha``: если ветка изменилась, подтверждение не принимается."""
        job_id, created = svc.repo_accept_history(db, get(db, Repository, repo_id, "хранилище"), data.head)
        return s.SyncOut(job_id=job_id, created=created)

    @router.post(
        "/repositories/{repo_id}/check",
        status_code=202,
        tags=["repositories"],
        summary="Проверить хранилище конфигурации",
    )
    def repo_check(db: Db, _: ApiUser, repo_id: int) -> s.SyncOut:
        """Проверка подключения хранилища заданием ``check`` в worker: платформа, источник
        версий, GitLab. Итог — в ``result`` задания."""
        job_id, created = svc.repo_check(db, get(db, Repository, repo_id, "хранилище"))
        return s.SyncOut(job_id=job_id, created=created)

    @router.get(
        "/repositories/{repo_id}/versions", tags=["repositories"], summary="Версии хранилища конфигурации"
    )
    def repo_versions(
        db: Db,
        _: ApiUser,
        repo_id: int,
        limit: Annotated[int, Query(ge=1, le=1000, description="сколько версий вернуть")] = 100,
        before: Annotated[int | None, Query(ge=1, description="версии с номером меньше этого")] = None,
    ) -> list[s.VersionOut]:
        get(db, Repository, repo_id, "хранилище")
        q = select(RepositoryVersion).where(RepositoryVersion.repository_id == repo_id)
        if before is not None:
            q = q.where(RepositoryVersion.number < before)
        q = q.order_by(RepositoryVersion.number.desc()).limit(limit)
        return [s.VersionOut.model_validate(r) for r in db.scalars(q)]

    # --- авторы ---

    AuthorPatch = s.partial(s.AuthorIn)

    @router.get("/authors", tags=["authors"], summary="Список авторов")
    def author_list(db: Db, _: ApiUser) -> list[s.AuthorOut]:
        return [s.AuthorOut.model_validate(r) for r in db.scalars(select(Author).order_by(Author.login))]

    @router.post("/authors", status_code=201, tags=["authors"], summary="Создать автора")
    def author_create(db: Db, _: ApiUser, data: s.AuthorIn) -> s.AuthorOut:
        return s.AuthorOut.model_validate(svc.author_save(db, Author(), data.model_dump()))

    @router.get("/authors/{obj_id}", tags=["authors"], summary="Автор")
    def author_get(db: Db, _: ApiUser, obj_id: int) -> s.AuthorOut:
        return s.AuthorOut.model_validate(get(db, Author, obj_id, "автор"))

    @router.patch("/authors/{obj_id}", tags=["authors"], summary="Изменить автора")
    def author_update(db: Db, _: ApiUser, obj_id: int, patch: AuthorPatch) -> s.AuthorOut:  # type: ignore[valid-type]
        row = get(db, Author, obj_id, "автор")
        return s.AuthorOut.model_validate(svc.author_save(db, row, _changes(patch)))

    @router.delete("/authors/{obj_id}", status_code=204, tags=["authors"], summary="Удалить автора")
    def author_delete(db: Db, _: ApiUser, obj_id: int) -> Response:
        svc.delete(db, get(db, Author, obj_id, "автор"))
        return Response(status_code=204)

    # --- поставщики ---

    VendorPatch = s.partial(s.VendorIn)

    def vendor_out(row: Vendor) -> s.VendorOut:
        return _out(row, s.VendorOut, branch=f"vendor/{row.slug}")

    @router.get("/vendors", tags=["vendors"], summary="Список поставщиков")
    def vendor_list(db: Db, _: ApiUser) -> list[s.VendorOut]:
        rows = db.scalars(select(Vendor).order_by(Vendor.vendor_name, Vendor.config_name))
        return [vendor_out(r) for r in rows]

    @router.post("/vendors", status_code=201, tags=["vendors"], summary="Создать поставщика")
    def vendor_create(db: Db, _: ApiUser, data: s.VendorIn) -> s.VendorOut:
        return vendor_out(svc.vendor_save(db, Vendor(), data.model_dump()))

    @router.get("/vendors/{vendor_id}", tags=["vendors"], summary="Поставщик")
    def vendor_get(db: Db, _: ApiUser, vendor_id: int) -> s.VendorOut:
        return vendor_out(get(db, Vendor, vendor_id, "поставщик"))

    @router.patch("/vendors/{vendor_id}", tags=["vendors"], summary="Изменить поставщика")
    def vendor_update(db: Db, _: ApiUser, vendor_id: int, patch: VendorPatch) -> s.VendorOut:  # type: ignore[valid-type]
        return vendor_out(svc.vendor_save(db, get(db, Vendor, vendor_id, "поставщик"), _changes(patch)))

    @router.delete("/vendors/{vendor_id}", status_code=204, tags=["vendors"], summary="Удалить поставщика")
    def vendor_delete(db: Db, _: ApiUser, vendor_id: int) -> Response:
        svc.delete(db, get(db, Vendor, vendor_id, "поставщик"))
        return Response(status_code=204)

    # --- настройки сервиса ---

    @router.get("/settings", tags=["settings"], summary="Настройки сервиса")
    def settings_get(db: Db, _: ApiUser) -> s.ServiceSettingsOut:
        return svc.settings_get(db)

    @router.put("/settings", tags=["settings"], summary="Изменить настройки сервиса")
    def settings_put(db: Db, _: ApiUser, data: s.ServiceSettingsIn) -> s.ServiceSettingsOut:
        return svc.settings_put(db, data)

    # --- каталог файлов cf и cfe (ADR 0006) ---

    def drop_out(db: Session, item: DropItem) -> s.DropItemOut:
        base_id = db.scalar(select(Base1c.id).where(Base1c.drop_dir == item.dir))
        return _out(item, s.DropItemOut, base_id=base_id)

    @router.get("/drop", tags=["files"], summary="Файлы каталога cf и cfe")
    def drop_list(
        db: Db,
        _: ApiUser,
        state: Annotated[
            str | None, Query(max_length=16, description="состояние: discovered, confirmed, ignored, missing")
        ] = None,
    ) -> list[s.DropItemOut]:
        q = select(DropItem).order_by(DropItem.dir, DropItem.file)
        if state:
            q = q.where(DropItem.state == state)
        return [drop_out(db, i) for i in db.scalars(q)]

    @router.post(
        "/bases/{base_id}/files", status_code=201, tags=["files"], summary="Загрузить cf или cfe в проект 1С"
    )
    async def project_upload(
        db: Db,
        user: ApiUser,
        base_id: int,
        file: Annotated[UploadFile, File(description="файл .cf или .cfe")],
        kind: Annotated[
            str, Form(description="main — основная конфигурация (.cf), extension — расширение (.cfe)")
        ],
        repository_id: Annotated[
            int | None, Form(description="обновляемое расширение; не задано — новое расширение")
        ] = None,
        platform_version: Annotated[
            str | None,
            Form(max_length=32, description="версия платформы 1С; по умолчанию — новейшая установленная"),
        ] = None,
        author: Annotated[
            str, Form(max_length=255, description="автор версии; пусто — пользователь API")
        ] = "",
        comment: Annotated[str, Form(max_length=4000, description="комментарий версии")] = "",
    ) -> s.RepositoryOut:
        """Загрузка cf или cfe в проект 1С: хранилище источника «каталог файлов» создаётся при
        первой загрузке, перенос ставится сразу; дата версии — время загрузки."""
        base = get(db, Base1c, base_id, "проект 1С")
        repo = await svc.project_upload(
            db,
            base,
            file,
            kind=kind,
            repository_id=repository_id,
            author=author.strip() or user.username,
            comment=comment,
            platform_version=platform_version or None,
        )
        return repo_out(db, repo)

    # --- задания ---

    @router.get("/jobs", tags=["jobs"], summary="Список заданий")
    def job_list(
        db: Db,
        _: ApiUser,
        state: Annotated[
            str | None,
            Query(max_length=16, description="состояние: queued, running, done, failed, cancelled"),
        ] = None,
        repository_id: Annotated[
            int | None, Query(description="только задания хранилища конфигурации")
        ] = None,
        limit: Annotated[
            int, Query(ge=1, le=500, description="сколько заданий вернуть, новые первыми")
        ] = 100,
    ) -> list[s.JobOut]:
        q = select(Job).order_by(Job.id.desc()).limit(limit)
        if state:
            q = q.where(Job.state == state)
        if repository_id is not None:
            q = q.where(Job.repository_id == repository_id)
        return [s.JobOut.model_validate(r) for r in db.scalars(q)]

    @router.post("/jobs/{job_id}/cancel", tags=["jobs"], summary="Отменить задание")
    def job_cancel(db: Db, _: ApiUser, job_id: int) -> s.CancelOut:
        """Отмена: ожидающее задание отменяется сразу, выполняемое — исполнителем
        (состояние ``cancelling``, затем ``cancelled``)."""
        return s.CancelOut(job_id=job_id, state=svc.job_cancel(db, get(db, Job, job_id, "задание")))

    @router.get("/jobs/{job_id}", tags=["jobs"], summary="Задание")
    def job_get(db: Db, _: ApiUser, job_id: int) -> s.JobDetailOut:
        job = get(db, Job, job_id, "задание")
        attempts = db.scalars(
            select(JobAttempt).where(JobAttempt.job_id == job_id).order_by(JobAttempt.attempt)
        )
        return s.JobDetailOut.model_validate(
            row_dict(job, s.JobOut) | {"attempt_log": [s.AttemptOut.model_validate(a) for a in attempts]}
        )

    return router
