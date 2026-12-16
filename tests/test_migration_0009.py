"""Миграция 0009: корневая группа подключения GitLab по группам его баз."""

import datetime as dt

from sqlalchemy import MetaData, Table, insert, select

from git1c.db.migrate import downgrade, upgrade


def test_root_group_from_bases(raw_engine):
    upgrade(raw_engine, "0008")
    meta = MetaData()
    conns = Table("gitlab_connections", meta, autoload_with=raw_engine)
    bases = Table("bases", meta, autoload_with=raw_engine)
    now = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
    common = {"committer_name": "g", "committer_email": "g@x", "ci_template_ref": "main"}
    with raw_engine.begin() as c:
        ids = [
            c.execute(
                insert(conns).values(name=n, url="https://gl", created_at=now, updated_at=now, **common)
            ).inserted_primary_key[0]
            for n in ("pilot", "main", "empty")
        ]
        for conn_id, group in (
            (ids[0], "gits1c"),
            (ids[1], "1c/buh"),
            (ids[1], "1c/zup"),
            (ids[1], "other/x"),
        ):
            c.execute(
                insert(bases).values(
                    name=f"{conn_id}-{group}",
                    gitlab_connection_id=conn_id,
                    group_path=group,
                    vendor_branches=True,
                    snapshots=True,
                    created_at=now,
                    updated_at=now,
                )
            )
    upgrade(raw_engine, "0009")
    conns = Table("gitlab_connections", MetaData(), autoload_with=raw_engine)
    with raw_engine.connect() as c:
        roots = dict(c.execute(select(conns.c.name, conns.c.root_group)).all())
    assert roots == {"pilot": "gits1c", "main": "1c", "empty": None}
    downgrade(raw_engine, "0008")
    assert "root_group" not in Table("gitlab_connections", MetaData(), autoload_with=raw_engine).c
    upgrade(raw_engine)
