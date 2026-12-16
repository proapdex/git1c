"""Перешифрование сохранённых секретов первым ключом из GIT1C_ENCRYPTION_KEY."""

from sqlalchemy import Engine, select, update

from ..security import SecretBox
from .models import GitlabConnection, Repository, ServiceInfobase

# Таблица и столбцы с зашифрованными значениями.
ENCRYPTED = [
    (GitlabConnection.__table__, ("token_enc",)),
    (Repository.__table__, ("repository_password_enc",)),
    (ServiceInfobase.__table__, ("password_enc",)),
]


def rotate_secrets(engine: Engine, box: SecretBox) -> int:
    """Перешифровывает все секреты в одной транзакции. Возвращает число значений."""
    count = 0
    with engine.begin() as conn:
        for table, columns in ENCRYPTED:
            rows = conn.execute(select(table.c.id, *(table.c[c] for c in columns))).all()
            for row in rows:
                values = {c: box.rotate(getattr(row, c)) for c in columns if getattr(row, c) is not None}
                if values:
                    conn.execute(update(table).where(table.c.id == row.id).values(**values))
                    count += len(values)
    return count
