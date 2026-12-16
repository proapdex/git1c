"""Окружение Alembic. Подключение передаёт git1c.db.migrate через config.attributes."""

from alembic import context

from git1c.db.models import Base

config = context.config
connection = config.attributes["connection"]
context.configure(
    connection=connection,
    target_metadata=Base.metadata,
    # SQLite не умеет ALTER для большинства изменений: пакетный режим пересоздаёт таблицу.
    render_as_batch=connection.dialect.name == "sqlite",
    compare_type=True,
)
with context.begin_transaction():
    context.run_migrations()
