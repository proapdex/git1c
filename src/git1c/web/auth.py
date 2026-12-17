"""Аутентификация.

- Веб-интерфейс: вход по логину и паролю, сессия в подписанной cookie, CSRF-токен в формах.
  Сессия привязана к паролю: после смены или сброса пароля прежние сессии пользователя
  завершаются. Заблокированный пользователь не входит, его сессии и токены не действуют.
- REST API: Basic (логин и пароль) или ``Authorization: Bearer <токен>`` с правом ``api``.
- ``/metrics``: режим из настроек — без авторизации, Basic или токен с правом ``metrics``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import secrets

from fastapi import HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import security
from ..db.models import ApiToken, User, utcnow
from ..settings import MetricsAuth

SESSION_USER = "uid"
SESSION_CSRF = "csrf"
SESSION_STAMP = "pw"
MIN_PASSWORD = 8


def users_exist(db: Session) -> bool:
    return db.scalar(select(func.count()).select_from(User)) > 0


def _check_password_rules(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"пароль: не короче {MIN_PASSWORD} символов")


def create_user(db: Session, username: str, password: str) -> User:
    username = username.strip()
    if not username or len(username) > 64:
        raise ValueError("имя пользователя: от 1 до 64 символов")
    _check_password_rules(password)
    if db.scalar(select(User).where(User.username == username)) is not None:
        raise ValueError("пользователь с таким именем уже есть")
    user = User(username=username, password_hash=security.hash_password(password), is_active=True)
    db.add(user)
    db.flush()
    return user


def set_password(user: User, password: str) -> None:
    """Новый пароль. Сессии пользователя с прежним паролем перестают действовать."""
    _check_password_rules(password)
    user.password_hash = security.hash_password(password)


def set_active(db: Session, actor: User, user: User, active: bool) -> None:
    """Блокировка и разблокировка. Себя и последнего активного пользователя заблокировать
    нельзя: сервис останется без администратора."""
    if active or not user.is_active:
        user.is_active = active
        return
    if user.id == actor.id:
        raise ValueError("нельзя заблокировать себя")
    active_count = db.scalar(select(func.count()).select_from(User).where(User.is_active.is_(True)))
    if active_count <= 1:
        raise ValueError("это последний активный пользователь")
    user.is_active = False


def _stamp(user: User) -> str:
    """Отпечаток хеша пароля в сессии: смена пароля завершает прежние сессии."""
    return hashlib.sha256(user.password_hash.encode()).hexdigest()[:16]


def check_password(db: Session, username: str, password: str) -> User | None:
    user = db.scalar(select(User).where(User.username == username))
    if user is None:
        # Одинаковое время ответа для существующих и несуществующих пользователей.
        security.verify_password(_DUMMY_HASH, password)
        return None
    if not user.is_active or not security.verify_password(user.password_hash, password):
        return None
    if security.needs_rehash(user.password_hash):
        user.password_hash = security.hash_password(password)
    return user


_DUMMY_HASH = security.hash_password(secrets.token_urlsafe(16))


def check_token(db: Session, token: str, scope: str) -> User | None:
    row = db.scalar(select(ApiToken).where(ApiToken.token_hash == security.token_hash(token)))
    if row is None or row.revoked_at is not None or not row.has_scope(scope) or not row.user.is_active:
        return None
    row.last_used_at = utcnow()
    return row.user


def _basic(request: Request) -> tuple[str, str] | None:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("basic "):
        return None
    try:
        decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    username, sep, password = decoded.partition(":")
    return (username, password) if sep else None


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip() or None
    return None


def _unauthorized(schemes: list[str]) -> HTTPException:
    headers = {"WWW-Authenticate": ", ".join(schemes)} if schemes else None
    return HTTPException(status.HTTP_401_UNAUTHORIZED, "требуется аутентификация", headers=headers)


def api_user(request: Request, db: Session) -> User:
    """Пользователь REST API: Basic или токен с правом api."""
    if (creds := _basic(request)) is not None:
        if (user := check_password(db, *creds)) is not None:
            return user
    elif (token := _bearer(request)) is not None and (user := check_token(db, token, "api")) is not None:
        return user
    raise _unauthorized(['Basic realm="git1c"', "Bearer"])


def metrics_allowed(request: Request, db: Session, mode: MetricsAuth) -> None:
    if mode == MetricsAuth.NONE:
        return
    if mode == MetricsAuth.BASIC:
        creds = _basic(request)
        if creds is not None and check_password(db, *creds) is not None:
            return
        raise _unauthorized(['Basic realm="git1c metrics"'])
    token = _bearer(request)
    if token is not None and check_token(db, token, "metrics") is not None:
        return
    raise _unauthorized(["Bearer"])


def session_user(request: Request, db: Session) -> User | None:
    uid = request.session.get(SESSION_USER)
    if uid is None:
        return None
    user = db.get(User, uid)
    stamp = request.session.get(SESSION_STAMP)
    if (
        user is None
        or not user.is_active
        or stamp is None
        or not security.constant_time_equal(stamp, _stamp(user))
    ):
        request.session.clear()
        return None
    return user


def login_session(request: Request, user: User) -> None:
    request.session.clear()
    request.session[SESSION_USER] = user.id
    request.session[SESSION_STAMP] = _stamp(user)
    request.session[SESSION_CSRF] = secrets.token_urlsafe(32)
    user.last_login_at = utcnow()


def renew_session(request: Request, user: User) -> None:
    """Текущая сессия остаётся действительной после смены своего пароля."""
    request.session[SESSION_STAMP] = _stamp(user)


def csrf_token(request: Request) -> str:
    token = request.session.get(SESSION_CSRF)
    if token is None:
        token = request.session[SESSION_CSRF] = secrets.token_urlsafe(32)
    return token


def check_csrf(request: Request, submitted: str | None) -> None:
    expected = request.session.get(SESSION_CSRF)
    if not expected or not submitted or not security.constant_time_equal(expected, submitted):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "недействительная форма, обновите страницу")
