"""Корневая группа подключения GitLab.

У существующих подключений корневая группа — первый сегмент группы их баз (самый частый);
без баз остаётся пустой и задаётся при следующем изменении подключения.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-03
"""

from collections import Counter

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("gitlab_connections") as batch:
        batch.add_column(sa.Column("root_group", sa.String(255), nullable=True))
    bind = op.get_bind()
    conns = sa.table("gitlab_connections", sa.column("id", sa.Integer), sa.column("root_group", sa.String))
    bases = sa.table(
        "bases", sa.column("gitlab_connection_id", sa.Integer), sa.column("group_path", sa.String)
    )
    roots: dict[int, Counter] = {}
    for conn_id, group in bind.execute(sa.select(bases.c.gitlab_connection_id, bases.c.group_path)):
        top = (group or "").strip("/").split("/")[0]
        if top:
            roots.setdefault(conn_id, Counter())[top] += 1
    for conn_id, counter in roots.items():
        bind.execute(
            conns.update().where(conns.c.id == conn_id).values(root_group=counter.most_common(1)[0][0])
        )


def downgrade() -> None:
    with op.batch_alter_table("gitlab_connections") as batch:
        batch.drop_column("root_group")
