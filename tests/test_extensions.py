"""Хранилища расширений: слот в служебной базе, имя расширения (этап 4б)."""

from pathlib import Path

import pytest
from sqlalchemy.orm import Session
from test_service_runner import add_repo, cfg, tools  # noqa: F401 — фикстуры
from test_sync import FakeExporter, FakeSource, remote_log

from git1c import queue
from git1c.db.models import Repository
from git1c.model import Git1cError
from git1c.runner import SyncHandler, build_plan, extension_slot
from git1c.sources.designer import NO_EXTENSION, DesignerSource
from git1c.worker import WorkerService


class Recorder(DesignerSource):
    """Конфигуратор без платформы: первая операция — «нет расширения», дальше успех."""

    def __init__(self, missing=True, **kw):
        super().__init__("1cv8", "/ib", "tcp://h/r", "u", "p", display_wrapper=[], **kw)
        self.calls: list[list[str]] = []
        self.missing = missing

    def _run(self, command, *, repository=True, watch=()):
        self.calls.append(command)
        if command[0] == "/LoadCfg":
            assert repository is False  # слот загружается без параметров хранилища
            self.missing = False
            return ""
        if self.missing:
            raise Git1cError(f"конфигуратор завершился с кодом 1: {NO_EXTENSION}")
        if command[0] == "/ConfigurationRepositoryDumpCfg":
            Path(command[1]).write_text("cfe")
        return ""


def test_slot_created_on_first_use(tmp_path):
    made = []
    src = Recorder(extension="git1c_5", extension_stub=lambda p: (made.append(p.name), p.write_text("stub")))
    src.dump(3, tmp_path / "v3.cfe")
    assert made == ["slot.cfe"]
    assert [c[0] for c in src.calls] == [
        "/ConfigurationRepositoryDumpCfg",
        "/LoadCfg",
        "/ConfigurationRepositoryDumpCfg",
    ]
    assert src.calls[1][2:] == ["-Extension", "git1c_5"]
    assert src.calls[2][1:] == [str(tmp_path / "v3.cfe"), "-v", "3", "-Extension", "git1c_5"]
    # Слот уже есть — повторно не создаётся.
    src.dump(4, tmp_path / "v4.cfe")
    assert made == ["slot.cfe"]


def test_other_errors_and_configurations_are_not_retried(tmp_path):
    src = Recorder(extension="", extension_stub=lambda p: p.write_text("stub"))
    with pytest.raises(Git1cError, match=NO_EXTENSION):
        src.dump(1, tmp_path / "x.cf")
    assert [c[0] for c in src.calls] == ["/ConfigurationRepositoryDumpCfg"]


def test_designer_extension_plan(engine, cfg, tmp_path):  # noqa: F811
    repo_id, _ = add_repo(engine, cfg, tmp_path, source_kind="designer", extension="Доработки")
    with Session(engine) as db:
        plan = build_plan(db, db.get(Repository, repo_id), cfg)
    assert plan.source.extension == extension_slot(repo_id) == f"git1c_{repo_id}"
    assert plan.source.extension_stub is not None
    assert plan.exporter.extension is True and plan.vendors is None


def test_extension_name_follows_dump(engine, cfg, tmp_path):  # noqa: F811
    repo_id, remote = add_repo(engine, cfg, tmp_path, extension="Временное")
    xml = "<Configuration><Properties><Name>ТестРасширения</Name></Properties></Configuration>"
    trees = [{"Configuration.xml": xml, "DataProcessors/X.xml": "x"}]

    def factory(db, repo, settings):
        plan = build_plan(db, repo, settings)
        plan.source, plan.exporter = FakeSource(trees), FakeExporter()
        return plan

    w = WorkerService(engine, worker_id="w", schedule=None, periodic=[])
    w.handlers["sync"] = SyncHandler(engine, cfg, plan_factory=factory)
    queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    assert remote_log(remote) == ["1"]
    with Session(engine) as db:
        assert db.get(Repository, repo_id).extension_name == "ТестРасширения"


def test_last_version_reports_only_the_last(tmp_path):
    """Проверка подключения не строит отчёт по всей истории: ``-NBegin -1`` — последняя версия."""
    fixture = Path(__file__).parent / "fixtures" / "report_ru.txt"

    class Report(Recorder):
        def _run(self, command, *, repository=True, watch=()):
            self.calls.append(command)
            Path(command[1]).write_bytes(fixture.read_bytes())
            return ""

    src = Report(missing=False)
    assert src.last_version().number == 4
    assert src.calls[0][0] == "/ConfigurationRepositoryReport"
    assert src.calls[0][src.calls[0].index("-NBegin") + 1] == "-1"
