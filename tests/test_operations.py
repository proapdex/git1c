"""Этап 8: параллельность worker, проверка окружения, откат схемы."""

import datetime as dt
import sys
import threading
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session
from test_service_runner import VERSION, add_repo, cfg, fake_plan, tools, versions  # noqa: F401 — фикстуры
from test_sync import TREES, FakeSource, git, remote_log

from git1c import cli, doctor, proc, queue, scheduler
from git1c.db.migrate import current_revision, downgrade, head_revision
from git1c.db.models import Job, Repository, Worker
from git1c.runner import SyncHandler
from git1c.sources import designer
from git1c.worker import WorkerService, is_alive

# --- параллельность worker ---


def run_until(w: WorkerService, condition, timeout=20.0):
    t = threading.Thread(target=w.run)
    t.start()
    deadline = time.monotonic() + timeout
    try:
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        w.stop.set()
        t.join(timeout)
    assert not t.is_alive()


def states(engine):
    with engine.connect() as conn:
        return dict(conn.execute(select(Job.id, Job.state)).all())


def test_worker_runs_jobs_in_parallel(engine):
    w = WorkerService(engine, worker_id="w1", schedule=None, poll=0.05, concurrency=3)
    barrier = threading.Barrier(3, timeout=10)
    owners = []

    def handler(ctx):
        owners.append(ctx.worker_id)
        barrier.wait()  # три задания одновременно, иначе BrokenBarrierError

    w.handlers["sync"] = handler
    ids = [queue.enqueue(engine, "sync") for _ in range(3)]
    run_until(w, lambda: all(s == "done" for s in states(engine).values()))
    assert [states(engine)[i] for i in ids] == ["done"] * 3
    assert sorted(owners) == ["w1/1", "w1/2", "w1/3"]


def test_single_executor_by_default(engine):
    w = WorkerService(engine, worker_id="w1", schedule=None)
    assert w.owners() == ["w1"]


def test_heartbeat_continues_during_long_job(engine):
    """Один исполнитель: пока идёт долгий перенос, worker продолжает отмечаться (проверка
    здоровья контейнера и «Нет связи» в интерфейсе). Найдено на пилоте 0.3.0."""
    w = WorkerService(engine, worker_id="w1", schedule=None, poll=0.05, heartbeat=0.05)
    release = threading.Event()
    w.handlers["sync"] = lambda ctx: release.wait(10)
    queue.enqueue(engine, "sync")

    def beat():
        with engine.connect() as conn:
            return conn.scalar(select(Worker.heartbeat_at).where(Worker.id == "w1"))

    t = threading.Thread(target=w.run)
    t.start()
    try:
        deadline = time.monotonic() + 10
        # Исполнители стартуют раньше первого heartbeat основного потока: ждём и задание, и отметку.
        while time.monotonic() < deadline and ("running" not in states(engine).values() or beat() is None):
            time.sleep(0.02)
        first = beat()
        assert first is not None
        time.sleep(0.5)
        assert "running" in states(engine).values()
        assert beat() > first  # задание ещё выполняется, а heartbeat обновился
        assert is_alive(engine, "w1", dt.timedelta(seconds=0.4))
    finally:
        release.set()
        w.stop.set()
        t.join(10)


def test_stop_returns_running_jobs_to_queue(engine):
    w = WorkerService(engine, worker_id="w1", schedule=None, poll=0.05, concurrency=2)
    started = threading.Semaphore(0)

    def handler(ctx):
        started.release()
        while not ctx.should_stop:
            time.sleep(0.02)
        ctx.interrupt()

    w.handlers["sync"] = handler
    for _ in range(2):
        queue.enqueue(engine, "sync")
    t = threading.Thread(target=w.run)
    t.start()
    assert started.acquire(timeout=10) and started.acquire(timeout=10)
    w.stop.set()
    t.join(20)
    assert set(states(engine).values()) == {"queued"}


def test_executor_survives_unexpected_error(engine, monkeypatch):
    w = WorkerService(engine, worker_id="w1", schedule=None, poll=0.01, concurrency=2)
    calls = []
    real = w.run_one

    def flaky(owner=None):
        calls.append(owner)
        if len(calls) <= 2:
            raise RuntimeError("сбой")
        return real(owner)

    monkeypatch.setattr(w, "run_one", flaky)
    w.handlers["sync"] = lambda ctx: None
    job_id = queue.enqueue(engine, "sync")
    run_until(w, lambda: states(engine)[job_id] == "done")
    assert states(engine)[job_id] == "done"


def test_two_repositories_sync_in_parallel(engine, cfg, tmp_path):  # noqa: F811
    """Два хранилища переносятся одновременно разными исполнителями, без смешивания."""
    repo1, remote1 = add_repo(engine, cfg, tmp_path)
    remote2 = tmp_path / "gitlab" / "g" / "p2.git"
    git("init", "-q", "--bare", str(remote2))
    with Session(engine) as db:
        first = db.get(Repository, repo1)
        second = Repository(
            base_id=first.base_id,
            name="Расширение",
            repo_key="demo-ext",
            extension_name="Ext",
            project_path="p2",
            branch="master",
            source_kind="tool1cd",
            storage=first.storage,
            storage_name="r2",
            timezone="Europe/Moscow",
        )
        db.add(second)
        db.commit()
        repo2 = second.id
    overlap = threading.Barrier(2, timeout=10)

    class Slow(FakeSource):
        def history(self, begin=1):
            overlap.wait()  # оба хранилища читают историю одновременно
            return super().history(begin)

    sources = {repo1: Slow(TREES), repo2: Slow(TREES)}

    def factory(db, repo, settings):
        return fake_plan(sources[repo.id])(db, repo, settings)

    w = WorkerService(engine, worker_id="w1", schedule=None, poll=0.05, concurrency=2)
    w.handlers["sync"] = SyncHandler(engine, cfg, plan_factory=factory)
    with Session(engine) as db:
        jobs = [scheduler.submit_sync(engine, db.get(Repository, r))[0] for r in (repo1, repo2)]
    run_until(w, lambda: all(states(engine)[j] in ("done", "failed") for j in jobs))
    assert [states(engine)[j] for j in jobs] == ["done", "done"]
    assert remote_log(remote1) == remote_log(remote2) == ["1", "2", "3", "4"]
    assert all(v.pushed_at for r in (repo1, repo2) for v in versions(engine, r))


# --- конфигуратор: одна служебная база — по очереди ---


def test_designer_runs_serialized_per_infobase(monkeypatch):
    active, peak = [], []
    lock = threading.Lock()

    def fake_run(args, **kw):
        with lock:
            active.append(1)
            peak.append(len(active))
        time.sleep(0.1)
        with lock:
            active.pop()
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(designer.proc, "run", fake_run)

    def source(ib):
        return designer.DesignerSource("1cv8", ib, "tcp://h/r", "u", "p", display_wrapper=[])

    same = [source("srv:h\\IB"), source("SRV:H\\ib")]
    threads = [threading.Thread(target=s._run, args=(["/X"],)) for s in same]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert max(peak) == 1
    peak.clear()
    other = [source("srv:h\\a"), source("srv:h\\b")]
    threads = [threading.Thread(target=s._run, args=(["/X"],)) for s in other]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert max(peak) == 2  # разные базы — параллельно


# --- git1c doctor ---


def statuses(checks):
    return {c.name: c.status for c in checks}


def test_doctor_ok(engine, cfg, tmp_path):  # noqa: F811
    add_repo(engine, cfg, tmp_path, source_kind="designer")
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    checks = doctor.run_checks(cfg.model_copy(update={"min_free_mb": 1}), engine)
    st = statuses(checks)
    assert st["База данных"] == st["Схема базы"] == st["Ключ шифрования"] == "ok"
    assert st[f"Платформа {VERSION}: ibcmd"] == st[f"Платформа {VERSION}: 1cv8"] == "ok"
    assert st["Каталог платформ"] == "ok" and st["Каталог данных"] == "ok" and st["Git"] == "ok"
    assert st["Служебная база: ib"] == "ok"
    assert not any(c.status == doctor.FAIL for c in checks), doctor.report(checks)


def test_doctor_service_infobase_problems(engine, cfg, tmp_path):  # noqa: F811
    from git1c.db.models import Repository, ServiceInfobase

    repo_id, _ = add_repo(engine, cfg, tmp_path, source_kind="designer")
    with engine.begin() as c:
        c.execute(update(ServiceInfobase).values(license_source_id=None))
    st = statuses(doctor.run_checks(cfg, engine))
    assert st["Служебная база: ib"] == "fail"
    with engine.begin() as c:
        c.execute(update(Repository).where(Repository.id == repo_id).values(service_infobase_id=None))
    st = statuses(doctor.run_checks(cfg, engine))
    assert st["Служебная база"] == "fail"


def test_doctor_finds_problems(engine, cfg, tmp_path):  # noqa: F811
    add_repo(engine, cfg, tmp_path, platform_version="8.5.1.1000")
    other_key = SecretStr(Fernet.generate_key().decode())
    checks = doctor.run_checks(
        cfg.model_copy(update={"encryption_key": other_key, "min_free_mb": 10**12}), engine
    )
    st = statuses(checks)
    assert st["Ключ шифрования"] == "fail"
    assert st["Платформа 8.5.1.1000: ibcmd"] == "fail"
    assert st["Каталог данных"] == "fail"  # нет каталога или мало места
    assert st["Копия хранилища: Основная"] == "fail"
    text = doctor.report(checks)
    assert "ОШИБКА" in text and "не расшифровываются 2 из 2" in text and "нужна для: Основная" in text


def test_doctor_outdated_schema_and_missing_database(settings, raw_engine, tmp_path):
    from git1c.db.migrate import upgrade

    upgrade(raw_engine, "0006")
    st = statuses(doctor.run_checks(settings, raw_engine))
    assert st["Схема базы"] == "fail" and "Хранилища" not in st
    broken = create_engine(f"sqlite:///{tmp_path}/missing/dir/x.db")
    st = statuses(doctor.run_checks(settings, broken))
    assert st["База данных"] == "fail"


def test_schema_newer_than_code(settings, raw_engine):
    """База обновлена более новой версией (пилот 0.5.0: api обновлён, worker остался из образа
    0.3.0): ошибка говорит обновить git1c, а не «выполните git1c migrate»."""
    from sqlalchemy import text

    from git1c.db.migrate import is_newer_than_code, upgrade
    from git1c.model import Git1cError

    upgrade(raw_engine)
    with raw_engine.begin() as conn:
        conn.execute(text("update alembic_version set version_num = '9999'"))
    assert is_newer_than_code("9999") and not is_newer_than_code(head_revision())
    with pytest.raises(Git1cError, match="новее этой версии git1c"):
        cli._require_schema(raw_engine)
    st = doctor.run_checks(settings, raw_engine)
    schema = next(c for c in st if c.name == "Схема базы")
    assert "более новой версией git1c" in schema.detail


def test_doctor_command_exit_code(settings, raw_engine, monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("GIT1C_DATABASE_URL", settings.database_url.get_secret_value())
    monkeypatch.setenv("GIT1C_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GIT1C_MIN_FREE_MB", "1")
    monkeypatch.setenv("GIT1C_ENCRYPTION_KEY", settings.encryption_key.get_secret_value())
    monkeypatch.setenv("GIT1C_SECRET_KEY", "x" * 32)
    assert cli.main(["doctor"]) == 1  # схемы нет
    assert "выполните git1c migrate" in capsys.readouterr().out
    assert cli.main(["migrate"]) == 0
    assert cli.main(["doctor"]) == 0
    assert "ОШИБКА" not in capsys.readouterr().out


# --- откат схемы ---


@pytest.mark.parametrize("target", ["0006", "0001"])
def test_migrate_revision_downgrades(settings, raw_engine, monkeypatch, target):
    monkeypatch.setenv("GIT1C_DATABASE_URL", settings.database_url.get_secret_value())
    assert cli.main(["migrate"]) == 0
    assert current_revision(raw_engine) == head_revision()
    assert cli.main(["migrate", "--revision", target]) == 0
    assert current_revision(raw_engine) == target
    assert cli.main(["migrate"]) == 0
    assert current_revision(raw_engine) == head_revision()
    downgrade(raw_engine, "base")


# --- временный каталог worker ---


def test_worker_tmpdir_created_and_cleaned(tmp_path, monkeypatch):
    import os

    data = tmp_path / "data"
    tmp = data / "tmp"
    monkeypatch.setenv("TMPDIR", str(tmp))
    cli._ensure_tmpdir(data)
    assert tmp.is_dir()
    stale, fresh = tmp / "v8_old.tmp", tmp / "git1c-v8-new"
    stale.write_text("x")
    fresh.mkdir()
    os.utime(stale, (0, 0))
    cli._ensure_tmpdir(data)
    assert not stale.exists() and fresh.exists()
    outside = tmp_path / "system-tmp"
    outside.mkdir()
    (outside / "keep").write_text("x")
    os.utime(outside / "keep", (0, 0))
    monkeypatch.setenv("TMPDIR", str(outside))
    cli._ensure_tmpdir(data)  # вне каталога данных ничего не удаляется
    assert (outside / "keep").exists()


# --- tool1cd: свой временный каталог на каждый запуск ---


def test_tool1cd_runs_with_private_tmpdir(monkeypatch, tmp_path):
    from pathlib import Path

    from git1c.sources import tool1cd

    seen = []

    def fake_run(args, env=None, **kw):
        assert Path(env["TMPDIR"]).is_dir() and env["TMP"] == env["TEMP"] == env["TMPDIR"]
        seen.append(env["TMPDIR"])
        Path(args[-1]).write_bytes(b"cf")
        return None

    monkeypatch.setattr(tool1cd.proc, "run", fake_run)
    src = tool1cd.Tool1cdSource("ctool1cd", "/depot/1cv8ddb.1CD")
    src.dump(1, tmp_path / "v1.cf")
    src.dump(2, tmp_path / "v2.cf")
    assert len(set(seen)) == 2 and not any(Path(d).exists() for d in seen)


# --- ibcmd: свой каталог данных сервера у каждой служебной базы ---


def test_ibcmd_gets_own_server_data_dir(monkeypatch, tmp_path):
    from git1c import exporter

    calls = []
    monkeypatch.setattr(exporter.proc, "run", lambda args, **kw: calls.append(args))
    exp = exporter.IbcmdExporter("ibcmd", tmp_path / "r1" / "infobase")
    exp.ensure_infobase()
    assert calls[-1][-2:] == [
        f"--db-path={tmp_path / 'r1' / 'infobase'}",
        f"--data={tmp_path / 'r1' / 'infobase.data'}",
    ]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="память читается из /proc")
def test_designer_stalled_in_dialog(tmp_path):
    """Пилот 0.5.0: конфигуратор без пароля хранилища ждал в невидимом окне час до тайм-аута.
    Теперь он останавливается, когда не меняются ни лог, ни память, с подсказкой о причине."""
    from git1c import failures

    v8 = tmp_path / "1cv8"
    v8.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n")
    v8.chmod(0o755)
    src = designer.DesignerSource(
        v8, "/ib", "tcp://h/r", "u", "", display_wrapper=[], timeout=50, stall_seconds=1
    )
    started = time.monotonic()
    with pytest.raises(proc.StalledError) as e:
        src.history(1)
    assert time.monotonic() - started < 10
    assert "неверный пользователь или пароль" in str(e.value)
    assert failures.classify(e.value).key == "stalled"


def test_ibcmd_recreates_infobase_with_supported_config(monkeypatch, tmp_path):
    """Пилот 0.5.2: типовая конфигурация (на поддержке, изменения запрещены) загружена в
    служебную базу; следующая ``config load`` отказывает «требуется разблокировать все объекты».
    База создаётся заново, загрузка повторяется; другие ошибки не скрываются."""
    from git1c import exporter

    ib = tmp_path / "r1" / "infobase"
    calls = []
    refusals = []

    def run(args, **kw):
        calls.append(args[1:3])
        if args[1:3] == ["infobase", "create"]:
            ib.mkdir(parents=True, exist_ok=True)
            (ib / "1Cv8.1CD").write_text("")
        if args[1:3] == ["config", "load"] and refusals:
            raise proc.CommandError(refusals.pop())
        if args[1:3] == ["config", "export"]:
            target = Path(args[-3])
            target.mkdir(parents=True, exist_ok=True)
            (target / exporter.DUMP_INFO).write_text("")
        return proc.Result(args, 0, "", "")

    monkeypatch.setattr(exporter.proc, "run", run)
    exp = exporter.IbcmdExporter("ibcmd", ib)
    exp.ensure_infobase()
    (ib.with_name("infobase.data")).mkdir()
    (ib / "old").write_text("прежняя конфигурация")
    refusals.append(
        "код 1: ibcmd config load v.cf\n[ERROR] Операция невозможна: для выполнения команды "
        "требуется разблокировать все объекты"
    )
    calls.clear()
    assert exp.export(tmp_path / "v.cf", tmp_path / "dump") == "full"
    assert calls[:3] == [["config", "load"], ["infobase", "create"], ["config", "load"]]
    assert not (ib / "old").exists() and not ib.with_name("infobase.data").exists()

    # cf поставщика поверх прошлого выпуска (ветки поставщиков) — так же.
    refusals.append(
        "код 1: ibcmd config load БухгалтерияПредприятия.cf\n[ERROR] Операция невозможна: конфигурация "
        "находится на поддержке без возможности редактирования в одном из проектов"
    )
    calls.clear()
    assert exp.export(tmp_path / "v.cf", tmp_path / "dump") == "sync"
    assert calls[:3] == [["config", "load"], ["infobase", "create"], ["config", "load"]]

    refusals.append("код 1: ibcmd config load\n[ERROR] Файл не найден")
    with pytest.raises(proc.CommandError, match="Файл не найден"):
        exp.export(tmp_path / "v.cf", tmp_path / "dump")


def test_ibcmd_recreated_infobase_reloads_base_for_extension(monkeypatch, tmp_path):
    from git1c import exporter

    ib = tmp_path / "r1" / "infobase"
    base_cf = tmp_path / "base.cf"
    base_cf.write_text("основная")
    loads, refusals = [], []

    def run(args, **kw):
        if args[1:3] == ["infobase", "create"]:
            ib.mkdir(parents=True, exist_ok=True)
            (ib / "1Cv8.1CD").write_text("")
        if args[1:3] == ["config", "load"]:
            loads.append(args[3:-2])
            if refusals:
                raise proc.CommandError(refusals.pop())
        if args[1:3] == ["config", "export"]:
            target = Path(args[-3])
            target.mkdir(parents=True, exist_ok=True)
            (target / exporter.DUMP_INFO).write_text("")
        return proc.Result(args, 0, "", "")

    monkeypatch.setattr(exporter.proc, "run", run)
    exp = exporter.IbcmdExporter("ibcmd", ib, extension=True, base_cf=base_cf)
    exp.export(tmp_path / "e.cfe", tmp_path / "dump")
    loads.clear()
    refusals.append(
        "[ERROR] Операция невозможна: для выполнения команды требуется разблокировать все объекты"
    )
    exp.export(tmp_path / "e.cfe", tmp_path / "dump")
    ext = ["--extension=git1c", str(tmp_path / "e.cfe")]
    # Основная не менялась — не загружается; после пересоздания базы — снова.
    assert loads == [ext, [str(base_cf)], ext]
