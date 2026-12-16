"""Испытание на реальном хранилище: tool1cd + ibcmd.

Запуск: задайте переменные окружения и выполните ``pytest -m integration``.

- GIT1C_IT_TOOL1CD — путь к ctool1cd;
- GIT1C_IT_DEPOT — путь к копии файла хранилища 1cv8ddb.1CD;
- GIT1C_IT_IBCMD — путь к ibcmd;
- GIT1C_IT_ENV — дополнительные переменные окружения для ibcmd, ``ИМЯ=значение;...`` (необязательно).

Проверяется, что каждая версия становится одним коммитом и что дерево каждого коммита,
полученное инкрементальной выгрузкой, совпадает с полной выгрузкой той же версии.
"""

import filecmp
import os
import subprocess
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from git1c.exporter import IbcmdExporter
from git1c.gitrepo import Author, CommitSettings, GitRepo
from git1c.sources import Tool1cdSource
from git1c.sync import sync

pytestmark = pytest.mark.integration

REQUIRED = ("GIT1C_IT_TOOL1CD", "GIT1C_IT_DEPOT", "GIT1C_IT_IBCMD")


def _env():
    missing = [v for v in REQUIRED if not os.environ.get(v)]
    if missing:
        pytest.skip(f"не заданы {', '.join(missing)}")
    extra = dict(item.split("=", 1) for item in os.environ.get("GIT1C_IT_ENV", "").split(";") if "=" in item)
    return os.environ["GIT1C_IT_TOOL1CD"], os.environ["GIT1C_IT_DEPOT"], os.environ["GIT1C_IT_IBCMD"], extra


def _same_tree(a: Path, b: Path) -> list[str]:
    diffs = []
    cmp = filecmp.dircmp(a, b, ignore=[".git", ".gitignore", "ConfigDumpInfo.xml"])

    def walk(c, prefix=""):
        diffs.extend(prefix + n for n in c.left_only + c.right_only + c.diff_files)
        for name, sub in c.subdirs.items():
            walk(sub, f"{prefix}{name}/")

    walk(cmp)
    return diffs


def test_incremental_history_matches_full_exports(tmp_path):
    tool, depot, ibcmd, extra = _env()
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    source = Tool1cdSource(tool, depot)
    exporter = IbcmdExporter(ibcmd, tmp_path / "ib", extra_env=extra)
    repo = GitRepo(tmp_path / "git", str(remote), "master")
    settings = CommitSettings("it", ZoneInfo("UTC"), Author("git1c", "git1c@localhost"))

    history = source.history()
    res = sync(source, exporter, repo, settings, tmp_path / "tmp")
    assert res.processed == [v.number for v in history]

    full = IbcmdExporter(ibcmd, tmp_path / "ib-full", extra_env=extra)
    check = tmp_path / "check"
    subprocess.run(["git", "clone", "-q", "-b", "master", str(remote), str(check)], check=True)
    for v in history:
        rev = subprocess.run(
            ["git", "-C", str(check), "log", "master", "--format=%H", f"--grep=^Repo-Version: {v.number}$"],
            capture_output=True, text=True, check=True,
        ).stdout.split()  # fmt: skip
        assert len(rev) == 1, f"версия {v.number}: ожидался один коммит, найдено {len(rev)}"
        subprocess.run(["git", "-C", str(check), "checkout", "-q", rev[0]], check=True)
        cf = tmp_path / "v.cf"
        source.dump(v.number, cf)
        ref = tmp_path / f"full-{v.number}"
        full.export(cf, ref)
        assert _same_tree(check / "src", ref) == [], f"версия {v.number}: выгрузки различаются"
