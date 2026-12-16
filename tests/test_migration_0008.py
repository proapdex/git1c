"""Миграция 0008: служебные базы переносятся из хранилищ в справочник без потери настроек."""

import datetime as dt

from sqlalchemy import MetaData, Table, insert, select

from git1c.db.migrate import downgrade, upgrade
from git1c.runner import build_plan
from git1c.security import SecretBox


def _tables(engine):
    meta = MetaData()
    return {name: Table(name, meta, autoload_with=engine) for name in ("repositories", "service_infobases")}


def _seed_0007(engine, box):
    """Настройки версии 0.3.0: служебная база и источник лицензий — поля хранилища."""
    meta = MetaData()
    names = ("gitlab_connections", "bases", "license_sources", "repositories")
    t = {name: Table(name, meta, autoload_with=engine) for name in names}
    now = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
    stamps = {"created_at": now, "updated_at": now}
    with engine.begin() as c:
        conn_id = c.execute(
            insert(t["gitlab_connections"]).values(
                name="gl",
                url="https://gl",
                committer_name="g",
                committer_email="g@x",
                ci_template_ref="main",
                **stamps,
            )
        ).inserted_primary_key[0]
        base_id = c.execute(
            insert(t["bases"]).values(
                name="b",
                gitlab_connection_id=conn_id,
                group_path="g",
                vendor_branches=True,
                snapshots=True,
                **stamps,
            )
        ).inserted_primary_key[0]
        lic = c.execute(
            insert(t["license_sources"]).values(
                name="srv1c", kind="cluster", max_concurrent=1, description="", **stamps
            )
        ).inserted_primary_key[0]
        lic2 = c.execute(
            insert(t["license_sources"]).values(
                name="hasp", kind="hasp", max_concurrent=1, description="", **stamps
            )
        ).inserted_primary_key[0]

        def repo(
            key, *, infobase=None, user=None, password=None, license_id=None, kind="designer", updated=now
        ):
            return c.execute(
                insert(t["repositories"]).values(
                    base_id=base_id,
                    name=key,
                    repo_key=key,
                    extension_name="" if key == "main" else key,
                    project_path=key,
                    branch="master",
                    source_kind=kind,
                    depot_path="/depots/x" if kind == "tool1cd" else None,
                    repository_address="tcp://h/r",
                    repository_user="reader",
                    repository_password_enc=box.encrypt(f"repo-{key}"),
                    infobase=infobase,
                    infobase_user=user,
                    infobase_password_enc=box.encrypt(password) if password else None,
                    license_source_id=license_id,
                    platform_version="8.3.27.1936",
                    timezone="Europe/Moscow",
                    start_version=1,
                    poll_interval_minutes=60,
                    active=True,
                    created_at=now,
                    updated_at=updated,
                )
            ).inserted_primary_key[0]

        later = now + dt.timedelta(hours=1)
        ids = {
            # Одна база и пользователь в двух хранилищах: одна запись, пароль — последнего изменённого.
            "main": repo("main", infobase="srv:srv1c\\svcbase", user="svc", password="old", license_id=lic),
            "ext1": repo(
                "ext1",
                infobase=" SRV:srv1c\\svcbase ",
                user="svc",
                password="new",
                license_id=lic,
                updated=later,
            ),
            # Та же база, другой источник лицензий — отдельная запись с другим именем.
            "ext2": repo("ext2", infobase="srv:srv1c\\svcbase", user="svc", license_id=lic2),
            # Файловая база без пароля.
            "ext3": repo("ext3", infobase="/data/ib", license_id=lic),
            # tool1cd без служебной базы.
            "ext4": repo("ext4", kind="tool1cd"),
        }
    return ids, lic, lic2


def test_upgrade_moves_infobases(raw_engine, settings):
    box = SecretBox(settings.encryption_key.get_secret_value())
    upgrade(raw_engine, "0007")
    _, lic, lic2 = _seed_0007(raw_engine, box)
    upgrade(raw_engine, "0008")

    t = _tables(raw_engine)
    assert not {"infobase", "infobase_user", "infobase_password_enc", "license_source_id"} & set(
        t["repositories"].c.keys()
    )
    with raw_engine.connect() as c:
        infobases = {r.id: r for r in c.execute(select(t["service_infobases"]))}
        link = dict(
            c.execute(select(t["repositories"].c.repo_key, t["repositories"].c.service_infobase_id)).all()
        )
    assert len(infobases) == 3
    main = infobases[link["main"]]
    assert link["ext1"] == link["main"]
    assert (main.connection, main.user, main.license_source_id) == ("srv:srv1c\\svcbase", "svc", lic)
    assert main.name == "srv1c\\svcbase"
    assert box.decrypt(main.password_enc) == "new"  # из последнего изменённого хранилища
    other = infobases[link["ext2"]]
    assert (
        other.license_source_id == lic2 and other.name == "srv1c\\svcbase (2)" and other.password_enc is None
    )
    file_ib = infobases[link["ext3"]]
    assert (file_ib.connection, file_ib.user, file_ib.name) == ("/data/ib", None, "/data/ib")
    assert link["ext4"] is None


def test_migrated_repository_works(raw_engine, settings, tmp_path):
    """После миграции worker собирает план конфигуратора из справочника."""
    from sqlalchemy.orm import Session

    from git1c.db.models import Repository

    box = SecretBox(settings.encryption_key.get_secret_value())
    upgrade(raw_engine, "0007")
    ids, lic, _ = _seed_0007(raw_engine, box)
    upgrade(raw_engine)
    platforms = tmp_path / "platforms" / "8.3.27.1936"
    platforms.mkdir(parents=True)
    for name in ("1cv8", "ibcmd"):
        (platforms / name).write_text("")
    cfg = settings.model_copy(update={"platforms_dir": tmp_path / "platforms"})
    with Session(raw_engine) as db:
        repo = db.get(Repository, ids["main"])
        assert repo.license_source_id == lic
        plan = build_plan(db, repo, cfg)
    source = plan.source
    assert source.infobase == "srv:srv1c\\svcbase"
    assert source.infobase_user == "svc" and source.infobase_password == "new"


def test_downgrade_restores_fields(raw_engine, settings):
    box = SecretBox(settings.encryption_key.get_secret_value())
    upgrade(raw_engine, "0007")
    _, lic, lic2 = _seed_0007(raw_engine, box)
    upgrade(raw_engine, "0008")
    downgrade(raw_engine, "0007")

    meta = MetaData()
    repos = Table("repositories", meta, autoload_with=raw_engine)
    with raw_engine.connect() as c:
        rows = {r.repo_key: r for r in c.execute(select(repos))}
    assert "service_infobase_id" not in repos.c
    assert (rows["main"].infobase, rows["main"].infobase_user, rows["main"].license_source_id) == (
        "srv:srv1c\\svcbase",
        "svc",
        lic,
    )
    # Пароль — общий для базы после миграции (последний изменённый).
    assert box.decrypt(rows["main"].infobase_password_enc) == "new"
    assert rows["ext2"].license_source_id == lic2 and rows["ext3"].infobase == "/data/ib"
    assert rows["ext4"].infobase is None and rows["ext4"].license_source_id is None
    upgrade(raw_engine)  # и снова вперёд
