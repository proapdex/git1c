"""Пароли пользователей, токены доступа и шифрование секретов источников.

- Пароли пользователей хранятся как хеш argon2id и не восстанавливаются.
- Токены показываются один раз при создании; в базе хранится SHA-256 от токена
  (токен — 256 бит случайных данных, медленный хеш для него не нужен) и короткий префикс
  для отображения.
- Пароли хранилищ и токены GitLab нужны сервису в открытом виде, поэтому шифруются
  (Fernet). Ключей может быть несколько: первым шифруется, остальными расшифровываются.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from .model import Git1cError

TOKEN_PREFIX = "g1c_"  # noqa: S105 — префикс, не секрет
_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    if not password:
        raise Git1cError("пароль не может быть пустым")
    return _hasher.hash(password)


def verify_password(stored_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(stored_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(stored_hash: str) -> bool:
    return _hasher.check_needs_rehash(stored_hash)


def new_token() -> str:
    """Новый токен доступа: префикс и 43 символа base64url (256 бит)."""
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def token_display_prefix(token: str) -> str:
    """Начало токена для списка токенов: достаточно, чтобы узнать, недостаточно, чтобы использовать."""
    return token[: len(TOKEN_PREFIX) + 6]


def constant_time_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class SecretBox:
    """Шифрование секретов источников (Fernet с поддержкой ротации ключей)."""

    def __init__(self, keys: str):
        parts = [k.strip() for k in keys.split(",") if k.strip()]
        if not parts:
            raise Git1cError("не задан ключ шифрования (GIT1C_ENCRYPTION_KEY)")
        try:
            self._fernet = MultiFernet([Fernet(k.encode("ascii")) for k in parts])
        except (ValueError, UnicodeEncodeError) as e:
            raise Git1cError("ключ шифрования должен быть ключом Fernet (32 байта в base64url)") from e

    @staticmethod
    def generate_key() -> str:
        return Fernet.generate_key().decode("ascii")

    def encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt(self, value: str) -> str:
        try:
            return self._fernet.decrypt(value.encode("ascii")).decode("utf-8")
        except InvalidToken as e:
            raise Git1cError("не удалось расшифровать секрет: неверный ключ шифрования") from e

    def rotate(self, value: str) -> str:
        """Перешифровывает значение первым ключом."""
        return self._fernet.rotate(value.encode("ascii")).decode("ascii")
