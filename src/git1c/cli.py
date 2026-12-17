"""Командная строка git1c.

Перенос одного хранилища по файлу настроек: ``sync``, ``history``.
Сервис: ``api``, ``worker``, ``migrate``, ``create-user``, ``set-password``, ``backup``;
настройки сервиса — переменные окружения ``GIT1C_*`` (см. git1c.settings).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import getpass
import logging
import sys
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from . import __version__
from .model import Git1cError

log = logging.getLogger("git1c")


def _cmd_sync(args) -> int:
    from . import config
    from .sync import sync

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    s = config.load(args.config)
    if args.command == "history":
        for v in s.source.history(begin=args.begin):
            first_line = v.comment.splitlines()[0] if v.comment else ""
            print(f"{v.number}\t{v.date.isoformat(sep=' ')}\t{v.user}\t{first_line}")
        return 0
    res = sync(
        s.source,
        s.exporter,
        s.repo,
        s.commit,
        s.work_dir / "tmp",
        start_version=s.start_version,
        push_every=s.push_every,
        limit=args.limit,
        metadata=s.metadata,
        vendors=s.vendors,
    )
    log.info(
        "готово: опубликовано до версии %s (было %s), перенесено %s",
        res.published_after,
        res.published_before,
        len(res.processed),
    )
    if res.metadata and res.metadata.skipped:
        log.error("метки не опубликованы из-за посторонних тегов: %s", ", ".join(res.metadata.skipped))
        return 2
    return 0


def _service_settings():
    from . import logs
    from .settings import load_settings

    settings = load_settings()
    logs.setup(settings.log_level, settings.log_format, settings.log_file)
    for secret in (
        settings.database_url,
        settings.database_password,
        settings.secret_key,
        settings.encryption_key,
        settings.admin_password,
    ):
        if secret is not None:
            logs.register_secret(secret.get_secret_value())
    return settings


def _cmd_migrate(args) -> int:
    from .db import create_db_engine
    from .db.migrate import current_revision, downgrade, head_revision, upgrade

    engine = create_db_engine(_service_settings())
    before = current_revision(engine)
    if args.revision:
        # Откат при возврате к прежней версии git1c: схема прежней версии.
        downgrade(engine, args.revision)
        log.info("схема базы данных: %s → %s", before or "пусто", current_revision(engine) or "пусто")
        return 0
    upgrade(engine)
    log.info("схема базы данных: %s → %s", before or "пусто", head_revision())
    return 0


def _cmd_doctor(_args) -> int:
    from .db import create_db_engine
    from .doctor import FAIL, report, run_checks

    settings = _service_settings()
    logging.getLogger("alembic").setLevel(logging.WARNING)  # отчёт — без журнала в stdout
    checks = run_checks(settings, create_db_engine(settings))
    print(report(checks))
    return 1 if any(c.status == FAIL for c in checks) else 0


def _require_schema(engine, wait: float = 0.0) -> None:
    """Схема базы актуальна. Недоступную базу ждёт до ``wait`` секунд: при запуске
    в Compose или после перезагрузки сервер базы данных может подняться позже сервиса."""
    import time

    from .db.migrate import current_revision, head_revision, is_newer_than_code, is_up_to_date

    deadline = time.monotonic() + wait
    delay = 1.0
    while True:
        try:
            ok = is_up_to_date(engine)
            break
        except SQLAlchemyError as e:
            if time.monotonic() + delay > deadline:
                raise Git1cError(f"база данных недоступна: {_db_error(e)}") from e
            logging.getLogger("git1c").warning(
                "база данных недоступна (%s), повтор через %.0f с", _db_error(e), delay
            )
            time.sleep(delay)
            delay = min(delay * 2, 30.0)
    if not ok:
        current = current_revision(engine)
        if is_newer_than_code(current):
            raise Git1cError(
                f"схема базы данных {current} новее этой версии git1c ({__version__}, схема "
                f"{head_revision()}): базу обновила более новая версия — обновите git1c (в Compose "
                "образы api и worker должны быть одной версии)"
            )
        raise Git1cError("схема базы данных не обновлена: выполните git1c migrate")


def _cmd_api(args) -> int:
    import uvicorn

    from .db import create_db_engine
    from .web.app import create_app

    settings = _service_settings()
    engine = create_db_engine(settings)
    _require_schema(engine, settings.db_wait_seconds)
    app = create_app(settings, engine)
    uvicorn.run(
        app,
        host=args.host or settings.api_host,
        port=args.port or settings.api_port,
        log_config=None,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
    return 0


def _cmd_worker(args) -> int:
    from .checks import CHECK, CheckHandler
    from .db import create_db_engine
    from .drops import scan
    from .runner import SyncHandler
    from .scheduler import SYNC, schedule_due
    from .snapshots import SNAPSHOT, SnapshotHandler
    from .worker import WorkerService, default_worker_id, is_alive

    settings = _service_settings()
    engine = create_db_engine(settings)
    worker_id = settings.worker_id or default_worker_id()
    if args.check:
        max_age = dt.timedelta(seconds=settings.worker_heartbeat_seconds * 3)
        try:
            alive = is_alive(engine, worker_id, max_age)
        except SQLAlchemyError as e:
            print(f"worker {worker_id}: база данных недоступна ({_db_error(e)})", file=sys.stderr)
            return 1
        if alive:
            return 0
        print(f"worker {worker_id}: нет свежего heartbeat", file=sys.stderr)
        return 1
    _require_schema(engine, settings.db_wait_seconds)
    _ensure_tmpdir(settings.data_dir)
    periodic = [schedule_due]
    if settings.drop_dir is not None:
        periodic.append(
            lambda e: scan(
                e, settings.drop_dir, settings.drop_stable_seconds, platforms_dir=settings.platforms_dir
            )
        )
    service = WorkerService(
        engine,
        worker_id=worker_id,
        heartbeat=settings.worker_heartbeat_seconds,
        poll=settings.worker_poll_seconds,
        schedule=settings.worker_schedule_seconds or None,
        periodic=periodic,
        concurrency=settings.worker_concurrency,
    )
    service.handlers[SYNC] = SyncHandler(engine, settings)
    service.handlers[SNAPSHOT] = SnapshotHandler(engine, settings)
    service.handlers[CHECK] = CheckHandler(engine, settings)
    service.install_signal_handlers()
    service.run()
    return 0


def _cmd_create_user(args) -> int:
    from .db import create_db_engine, session_factory
    from .web import auth

    engine = create_db_engine(_service_settings())
    _require_schema(engine)
    password = getpass.getpass("Пароль: ")
    if password != getpass.getpass("Пароль ещё раз: "):
        raise Git1cError("пароли не совпадают")
    with session_factory(engine)() as db:
        try:
            auth.create_user(db, args.username, password)
        except ValueError as e:
            raise Git1cError(str(e)) from None
        db.commit()
    log.info("пользователь %s создан", args.username)
    return 0


def _cmd_set_password(args) -> int:
    """Новый пароль пользователя, например когда войти в интерфейс некому. Пользователь
    разблокируется: команда — способ вернуть доступ к сервису."""
    from sqlalchemy import select

    from .db import create_db_engine, session_factory
    from .db.models import User
    from .web import auth

    engine = create_db_engine(_service_settings())
    _require_schema(engine)
    with session_factory(engine)() as db:
        user = db.scalar(select(User).where(User.username == args.username))
        if user is None:
            raise Git1cError(f"пользователя {args.username} нет")
        password = getpass.getpass("Новый пароль: ")
        if password != getpass.getpass("Новый пароль ещё раз: "):
            raise Git1cError("пароли не совпадают")
        try:
            auth.set_password(user, password)
        except ValueError as e:
            raise Git1cError(str(e)) from None
        unblocked = not user.is_active
        user.is_active = True
        db.commit()
    log.info(
        "пароль пользователя %s изменён%s", args.username, ", пользователь разблокирован" if unblocked else ""
    )
    return 0


def _cmd_backup(args) -> int:
    from .db import create_db_engine
    from .db.backup import backup_sqlite

    settings = _service_settings()
    if not settings.is_sqlite:
        raise Git1cError("git1c backup — для SQLite; для PostgreSQL используйте pg_dump")
    backup_sqlite(create_db_engine(settings), args.target)
    log.info("резервная копия базы сохранена: %s", args.target)
    return 0


def _cmd_gen_secrets(args) -> int:
    """Создаёт недостающие файлы секретов: пароль БД, ключ сессий, ключ шифрования."""
    import secrets as pysecrets

    from .security import SecretBox

    target: Path = args.dir
    target.mkdir(parents=True, exist_ok=True)
    # Доступ ограничивается каталогом: файлы монтируются в контейнеры (postgres, git1c) с правами
    # с хоста и должны читаться пользователями контейнеров.
    with contextlib.suppress(OSError):  # Windows: права задаются ACL каталога
        target.chmod(0o700)
    generators = {
        "db_password": lambda: pysecrets.token_urlsafe(24),
        "secret_key": lambda: pysecrets.token_urlsafe(32),
        "encryption_key": SecretBox.generate_key,
    }
    for name, make in generators.items():
        path = target / name
        if path.exists():
            print(f"{path}: уже есть, не изменён")
            continue
        path.write_text(make() + "\n", encoding="utf-8")
        with contextlib.suppress(OSError):
            path.chmod(0o644)
        print(f"{path}: создан")
    print("Ключ шифрования храните в резервной копии: без него сохранённые пароли не расшифровать.")
    return 0


def _cmd_rotate_key(_args) -> int:
    """Перешифровывает секреты первым ключом из GIT1C_ENCRYPTION_KEY (ключи через запятую)."""
    from .db import create_db_engine
    from .db.rotate import rotate_secrets
    from .security import SecretBox

    settings = _service_settings()
    if settings.encryption_key is None:
        raise Git1cError("не задан ключ шифрования (GIT1C_ENCRYPTION_KEY)")
    engine = create_db_engine(settings)
    _require_schema(engine, settings.db_wait_seconds)
    count = rotate_secrets(engine, SecretBox(settings.encryption_key.get_secret_value()))
    log.info("перешифровано секретов: %d; старые ключи можно убрать из GIT1C_ENCRYPTION_KEY", count)
    return 0


def _cmd_build_base(args) -> int:
    """Сборка базы в задании CI проекта build."""
    import os

    from .build import build_base
    from .settings import load_settings

    _ensure_logging()
    settings = load_settings()
    manifest = build_base(
        dict(os.environ), args.out, platforms_dir=settings.platforms_dir, platform_env=settings.platform_env
    )
    log.info("собрано: %s (платформа %s, снимок %s)", ", ".join(manifest["files"]), manifest["platform"],
             manifest["snapshot"] or "—")  # fmt: skip
    return 0


def _cmd_ci_template(_args) -> int:
    """Печатает шаблон CI проекта сборки для центрального проекта шаблонов."""
    from importlib.resources import files

    sys.stdout.write(files("git1c").joinpath("templates/ci/build.yml").read_text(encoding="utf-8"))
    return 0


def _cmd_docs_export(args) -> int:
    from .docs import export

    for path in export(args.out, changelog=args.changelog):
        print(path)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="git1c", description="Перенос истории хранилищ 1С в Git")
    ap.add_argument("--version", action="version", version=f"git1c {__version__}")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("sync", help="перенести новые версии одного хранилища (файл настроек TOML)")
    p.add_argument("--config", type=Path, required=True, help="файл настроек TOML")
    p.add_argument("--limit", type=int, default=0, help="не больше N версий за запуск")
    p.set_defaults(func=_cmd_sync)
    p = sub.add_parser("history", help="показать историю хранилища (файл настроек TOML)")
    p.add_argument("--config", type=Path, required=True, help="файл настроек TOML")
    p.add_argument("--begin", type=int, default=1, help="с какой версии хранилища показать")
    p.set_defaults(func=_cmd_sync)

    p = sub.add_parser("migrate", help="создать или обновить схему базы данных сервиса")
    p.add_argument(
        "--revision", help="откатить схему до указанной ревизии (при возврате к прежней версии git1c)"
    )
    p.set_defaults(func=_cmd_migrate)
    p = sub.add_parser("doctor", help="проверить окружение: база, ключи, каталоги, платформы")
    p.set_defaults(func=_cmd_doctor)
    p = sub.add_parser("api", help="запустить api и веб-интерфейс")
    p.add_argument("--host", help="адрес вместо GIT1C_API_HOST")
    p.add_argument("--port", type=int, help="порт вместо GIT1C_API_PORT")
    p.set_defaults(func=_cmd_api)
    p = sub.add_parser("worker", help="запустить worker")
    p.add_argument("--check", action="store_true", help="проверка здоровья: свежий heartbeat (код 0 или 1)")
    p.set_defaults(func=_cmd_worker)
    p = sub.add_parser("create-user", help="создать пользователя (пароль запрашивается)")
    p.add_argument("username", help="имя пользователя")
    p.set_defaults(func=_cmd_create_user)
    p = sub.add_parser(
        "set-password", help="задать пользователю новый пароль и разблокировать его (пароль запрашивается)"
    )
    p.add_argument("username", help="имя пользователя")
    p.set_defaults(func=_cmd_set_password)
    p = sub.add_parser("gen-secrets", help="создать недостающие файлы секретов в каталоге")
    p.add_argument("--dir", type=Path, default=Path("secrets"), help="каталог файлов секретов")
    p.set_defaults(func=_cmd_gen_secrets)
    p = sub.add_parser(
        "rotate-key", help="перешифровать секреты новым ключом (первым в GIT1C_ENCRYPTION_KEY)"
    )
    p.set_defaults(func=_cmd_rotate_key)
    p = sub.add_parser("build-base", help="собрать базу из проектов группы (задание CI проекта build)")
    p.add_argument("--out", type=Path, default=Path("out"), help="каталог для cf, cfe и manifest.json")
    p.set_defaults(func=_cmd_build_base)
    p = sub.add_parser("ci-template", help="вывести шаблон CI проекта сборки (build.yml)")
    p.set_defaults(func=_cmd_ci_template)
    p = sub.add_parser("backup", help="резервная копия базы SQLite")
    p.add_argument("target", type=Path, help="файл резервной копии")
    p.set_defaults(func=_cmd_backup)
    p = sub.add_parser("docs-export", help="сформировать справку для сайта документации (Markdown)")
    p.add_argument("out", type=Path, help="каталог справки")
    p.add_argument(
        "--changelog", type=Path, default=Path("CHANGELOG.md"), help="файл изменений (раздел текущей версии)"
    )
    p.set_defaults(func=_cmd_docs_export)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except Git1cError as e:
        _ensure_logging()
        log.error("%s", e)
        return 2
    except SQLAlchemyError as e:
        _ensure_logging()
        log.error("ошибка базы данных: %s", _db_error(e))
        return 2


def _ensure_tmpdir(data_dir: Path) -> None:
    """Временные файлы платформы и git1c (cf версий — гигабайты для типовых конфигураций)
    пишутся в TMPDIR; в образе это каталог в томе данных, его создаёт worker. Если TMPDIR
    внутри каталога данных, остатки прерванных запусков старше суток удаляются."""
    import os
    import shutil
    import time

    tmp = os.environ.get("TMPDIR")
    if not tmp:
        return
    path = Path(tmp)
    path.mkdir(parents=True, exist_ok=True)
    if not path.resolve().is_relative_to(data_dir.resolve()):
        return
    old = time.time() - 86400
    for entry in path.iterdir():
        with contextlib.suppress(OSError):
            if entry.lstat().st_mtime < old:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink()


def _ensure_logging() -> None:
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def _db_error(e: SQLAlchemyError) -> str:
    """Первая строка исходной ошибки драйвера без SQL и параметров."""
    orig = getattr(e, "orig", None) or e
    return f"{type(orig).__name__}: {str(orig).splitlines()[0] if str(orig) else ''}"


if __name__ == "__main__":
    sys.exit(main())
