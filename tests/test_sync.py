"""Логика переноса на поддельных источнике и выгрузке (без платформы 1С)."""

import dataclasses
import datetime as dt
import json
import shutil
import subprocess
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from git1c.gitrepo import Author, CommitSettings, GitRepo, slug
from git1c.metadata import tag_base
from git1c.model import Git1cError, Label, Version
from git1c.sync import ForeignHistoryError, SyncHooks, sync

REPO_ID = "demo"


class FakeSource:
    """Версии задаются словарями «файл → содержимое»; dump пишет их в «cf» как JSON."""

    def __init__(self, trees: list[dict[str, str]], comments: dict[int, str] | None = None):
        self.trees = trees
        self.comments = comments or {}
        self.labels: dict[int, tuple[Label, ...]] = {2: (Label("1.0", "Выпуск 1.0"),)}
        self.dumped: list[int] = []
        self.fail_on: int | None = None
        self.users: dict[int, str] = {}

    def history(self, begin=1):
        return [
            Version(
                number=n,
                user=self.users.get(n, "Иванов" if n % 2 else "Петров"),
                date=dt.datetime(2024, 1, n, 10, 0, 0),
                comment=self.comments.get(n, ""),
                labels=self.labels.get(n, ()),
            )
            for n in range(begin, len(self.trees) + 1)
        ]

    def dump(self, number, target: Path):
        if number == self.fail_on:
            raise Git1cError(f"сбой получения версии {number}")
        self.dumped.append(number)
        target.write_text(json.dumps(self.trees[number - 1]), encoding="utf-8")


class FakeExporter:
    """Полная выгрузка: каталог очищается и записывается заново, как у ibcmd без --sync."""

    def export(self, cf: Path, target: Path) -> str:
        tree = json.loads(cf.read_text(encoding="utf-8"))
        if target.exists():
            shutil.rmtree(target)
        for name, content in tree.items():
            p = target / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        (target / "ConfigDumpInfo.xml").write_text("state", encoding="utf-8")
        return "full"


TREES = [
    {"Catalogs/A.xml": "a1", "CommonModules/M/Ext/Module.bsl": "m1"},
    {"Catalogs/A.xml": "a2", "CommonModules/M/Ext/Module.bsl": "m1", "Catalogs/B.xml": "b1"},
    {"Catalogs/A.xml": "a2", "CommonModules/M/Ext/Module.bsl": "m1", "Catalogs/B.xml": "b1"},  # без изменений
    {"Catalogs/A.xml": "a3", "CommonModules/M/Ext/Module.bsl": "m2"},  # B удалён
]


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def env(tmp_path):
    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(remote))
    settings = CommitSettings(
        repo_id=REPO_ID,
        timezone=ZoneInfo("Europe/Moscow"),
        committer=Author("git1c", "git1c@localhost"),
        authors={"Петров": Author("Пётр Петров", "petrov@example.com")},
    )
    return tmp_path, remote, settings


def run_sync(tmp_path, remote, settings, source, **kw):
    repo = GitRepo(tmp_path / "work" / "git", str(remote), "master")
    return sync(source, FakeExporter(), repo, settings, tmp_path / "work" / "tmp", **kw)


def remote_log(remote, fmt="%(trailers:key=Repo-Version,valueonly)"):
    if not git("--git-dir", str(remote), "branch", "--list", "master").strip():
        return []
    out = git("--git-dir", str(remote), "log", "--reverse", f"--format={fmt}", "master")
    return [line for line in out.splitlines() if line.strip()]


def remote_tree(remote, version):
    rev = git("--git-dir", str(remote), "log", "--format=%H", f"--grep=^Repo-Version: {version}$", "master")
    files = git("--git-dir", str(remote), "ls-tree", "-r", "--name-only", rev.strip()).split()
    return sorted(f for f in files if f.startswith("src/"))


def test_one_commit_per_version_including_empty(env):
    tmp_path, remote, settings = env
    res = run_sync(tmp_path, remote, settings, FakeSource(TREES))
    assert res.processed == [1, 2, 3, 4]
    assert remote_log(remote) == ["1", "2", "3", "4"]
    # удалённый объект исчезает из дерева, ConfigDumpInfo.xml в Git не попадает
    assert remote_tree(remote, 2) == [
        "src/Catalogs/A.xml",
        "src/Catalogs/B.xml",
        "src/CommonModules/M/Ext/Module.bsl",
    ]
    assert remote_tree(remote, 4) == ["src/Catalogs/A.xml", "src/CommonModules/M/Ext/Module.bsl"]


def test_commit_metadata(env):
    tmp_path, remote, settings = env
    source = FakeSource(TREES, comments={1: "Первая строка\n\n// служебная строка"})
    run_sync(tmp_path, remote, settings, source)
    fmt = "%an|%ae|%aI|%cn|%ce"
    meta = remote_log(remote, fmt)
    assert meta[0] == f"Иванов|{slug('Иванов')}@repo.1c.local|2024-01-01T10:00:00+03:00|git1c|git1c@localhost"
    assert meta[1].startswith("Пётр Петров|petrov@example.com|2024-01-02T10:00:00+03:00")
    body = git("--git-dir", str(remote), "log", "--reverse", "--format=%B%x00", "master").split("\x00")
    assert (
        body[0].strip().startswith("Первая строка\n\n// служебная строка\n\nRepo-Id: demo\nRepo-Version: 1")
    )
    assert "Версия хранилища 2" in body[1]
    assert "Repo-Label: 1.0" in body[1]


def test_resume_after_interruption_without_duplicates(env):
    tmp_path, remote, settings = env
    source = FakeSource(TREES)
    source.fail_on = 3
    with pytest.raises(Git1cError):
        run_sync(tmp_path, remote, settings, source)
    assert remote_log(remote) == ["1", "2"]
    source.fail_on = None
    res = run_sync(tmp_path, remote, settings, source)
    assert res.processed == [3, 4]
    assert remote_log(remote) == ["1", "2", "3", "4"]
    assert run_sync(tmp_path, remote, settings, source).processed == []


def test_unpushed_local_commits_are_discarded_and_redone(env):
    tmp_path, remote, settings = env
    source = FakeSource(TREES)
    source.fail_on = 4
    with pytest.raises(Git1cError):
        run_sync(tmp_path, remote, settings, source, push_every=10)
    assert remote_log(remote) == []  # ничего не опубликовано
    source.fail_on = None
    run_sync(tmp_path, remote, settings, source, push_every=10)
    assert remote_log(remote) == ["1", "2", "3", "4"]


def test_lost_workspace_is_rebuilt_from_remote(env):
    tmp_path, remote, settings = env
    source = FakeSource(TREES[:2])
    run_sync(tmp_path, remote, settings, source)
    shutil.rmtree(tmp_path / "work")
    source.trees = TREES
    assert run_sync(tmp_path, remote, settings, source).processed == [3, 4]
    assert remote_log(remote) == ["1", "2", "3", "4"]


def test_deleted_remote_restarts_transfer(env):
    """Проект в GitLab удалили и создали заново пустым: перенос идёт с начала, а не считает
    версии опубликованными по локальной копии (найдено на пилоте 0.4.0)."""
    tmp_path, remote, settings = env
    run_sync(tmp_path, remote, settings, FakeSource(TREES))
    shutil.rmtree(remote)
    git("init", "-q", "--bare", str(remote))
    published = []
    hooks = SyncHooks(on_published=published.append)
    res = run_sync(tmp_path, remote, settings, FakeSource(TREES), hooks=hooks)
    assert published == [0]
    assert res.processed == [1, 2, 3, 4]
    assert remote_log(remote) == ["1", "2", "3", "4"]


def test_start_version_creates_initial_snapshot(env):
    tmp_path, remote, settings = env
    source = FakeSource(TREES)
    res = run_sync(tmp_path, remote, settings, source, start_version=3)
    assert res.processed == [3, 4]
    assert remote_log(remote) == ["3", "4"]


def test_limit(env):
    tmp_path, remote, settings = env
    assert run_sync(tmp_path, remote, settings, FakeSource(TREES), limit=2).processed == [1, 2]
    assert remote_log(remote) == ["1", "2"]


def test_foreign_commit_on_branch_stops_publication(env):
    tmp_path, remote, settings = env
    run_sync(tmp_path, remote, settings, FakeSource(TREES[:1]))
    other = tmp_path / "other"
    git("clone", "-q", "-b", "master", str(remote), str(other))
    (other / "README.md").write_text("x", encoding="utf-8")
    git("add", ".", cwd=other)
    git("-c", "user.name=x", "-c", "user.email=x@example.com", "commit", "-qm", "manual", cwd=other)
    git("push", "-q", "origin", "master", cwd=other)
    with pytest.raises(ForeignHistoryError, match="созданные не переносом") as e:
        run_sync(tmp_path, remote, settings, FakeSource(TREES))
    assert e.value.head.subject == "manual" and e.value.head.repo_id == ""
    assert e.value.retryable is False


def test_accepted_foreign_history_is_kept_under_transfer(env):
    """Подтверждённый перенос поверх чужой истории: коммиты GitLab остаются в истории,
    дерево версии — только выгрузка хранилища, без принудительной перезаписи."""
    tmp_path, remote, settings = env
    other = tmp_path / "other"
    git("init", "-q", "-b", "master", str(other))
    (other / "README.md").write_text("x", encoding="utf-8")
    git("add", ".", cwd=other)
    git("-c", "user.name=x", "-c", "user.email=x@example.com", "commit", "-qm", "manual", cwd=other)
    git("push", "-q", str(remote), "master", cwd=other)
    foreign = git("rev-parse", "HEAD", cwd=other).strip()
    with pytest.raises(ForeignHistoryError):
        run_sync(tmp_path, remote, settings, FakeSource(TREES))
    with pytest.raises(ForeignHistoryError):  # подтверждена другая вершина
        run_sync(tmp_path, remote, settings, FakeSource(TREES), accept_head="0" * 40)
    res = run_sync(tmp_path, remote, settings, FakeSource(TREES), accept_head=foreign)
    assert res.processed == [1, 2, 3, 4]
    assert remote_log(remote) == ["1", "2", "3", "4"]
    assert foreign in git("--git-dir", str(remote), "rev-list", "master")
    assert "README.md" not in git("--git-dir", str(remote), "ls-tree", "-r", "--name-only", "master")
    # Дальше — обычный перенос: вершина ветки уже своя.
    assert run_sync(tmp_path, remote, settings, FakeSource(TREES)).processed == []


def test_same_repository_added_again_continues(env):
    """Хранилище удалили из сервиса и добавили снова (новый Repo-Id): ветка — его же перенос,
    версии совпадают по автору и времени — перенос продолжается без подтверждения."""
    tmp_path, remote, settings = env
    run_sync(tmp_path, remote, settings, FakeSource(TREES[:2]))
    shutil.rmtree(tmp_path / "work")
    again = dataclasses.replace(settings, repo_id="demo-new")
    adopted = []
    hooks = SyncHooks(on_adopt=adopted.append)
    res = run_sync(tmp_path, remote, again, FakeSource(TREES), hooks=hooks)
    assert adopted == [REPO_ID] and res.processed == [3, 4]
    assert remote_log(remote) == ["1", "2", "3", "4"]
    assert remote_log(remote, "%(trailers:key=Repo-Id,valueonly)") == [REPO_ID] * 4


def test_other_repository_history_needs_confirmation(env):
    tmp_path, remote, settings = env
    run_sync(tmp_path, remote, settings, FakeSource(TREES[:2]))
    shutil.rmtree(tmp_path / "work")
    other = dataclasses.replace(settings, repo_id="other")
    source = FakeSource(TREES)
    source.users = {2: "Сидоров"}  # версия 2 другого автора: история другого хранилища
    with pytest.raises(ForeignHistoryError, match="перенос другого хранилища до версии 2"):
        run_sync(tmp_path, remote, other, source)


def test_slug():
    assert slug("Иванов") == "ivanov"
    assert slug("Щукин Ё.") == "shchukin-e"
    assert slug("") == "user"


# --- метки и изменённые комментарии (ADR 0002) ---


def remote_tags(remote):
    """Теги удалённого репозитория: имя → (номер версии коммита, первая строка сообщения тега)."""
    fmt = "%(refname:strip=2)|%(*objectname)|%(objectname)|%(contents:subject)"
    out = git("--git-dir", str(remote), "for-each-ref", f"--format={fmt}", "refs/tags")
    result = {}
    for line in out.splitlines():
        name, peeled, sha, subject = line.split("|", 3)
        sha = peeled or sha  # у лёгкого тега нет объекта тега
        ver = git(
            "--git-dir", str(remote), "log", "-1", "--format=%(trailers:key=Repo-Version,valueonly)", sha
        )
        result[name] = (int(ver.strip()), subject)
    return result


def remote_notes(remote):
    """Заметки refs/notes/git1c: номер версии → текст."""
    try:
        listing = git("--git-dir", str(remote), "notes", "--ref=refs/notes/git1c", "list")
    except subprocess.CalledProcessError:
        return {}
    result = {}
    for line in listing.splitlines():
        _, commit = line.split()
        ver = git(
            "--git-dir", str(remote), "log", "-1", "--format=%(trailers:key=Repo-Version,valueonly)", commit
        )
        text = git("--git-dir", str(remote), "notes", "--ref=refs/notes/git1c", "show", commit)
        result[int(ver.strip())] = text
    return result


def test_labels_become_tags_and_notes(env):
    tmp_path, remote, settings = env
    run_sync(tmp_path, remote, settings, FakeSource(TREES))
    assert remote_tags(remote) == {"1.0": (2, "Выпуск 1.0")}
    assert remote_notes(remote) == {2: "Метка: 1.0\nКомментарий метки:\nВыпуск 1.0\n"}


def test_label_added_moved_removed(env):
    tmp_path, remote, settings = env
    source = FakeSource(TREES)
    run_sync(tmp_path, remote, settings, source)
    # метка поставлена на давнюю версию, другая перенесена на версию 3
    source.labels = {1: (Label("Новая метка (постфактум)", "Комментарий"),), 3: (Label("1.0", "Выпуск 1.0"),)}
    res = run_sync(tmp_path, remote, settings, source)
    assert res.processed == []
    assert remote_tags(remote) == {"Новая-метка-постфактум": (1, "Комментарий"), "1.0": (3, "Выпуск 1.0")}
    assert set(remote_notes(remote)) == {1, 3}
    # метки удалены
    source.labels = {}
    run_sync(tmp_path, remote, settings, source)
    assert remote_tags(remote) == {}
    assert remote_notes(remote) == {}


def test_label_comment_change_keeps_tag_updates_note(env):
    tmp_path, remote, settings = env
    source = FakeSource(TREES)
    run_sync(tmp_path, remote, settings, source)
    tag_before = git("--git-dir", str(remote), "rev-parse", "refs/tags/1.0")
    source.labels = {2: (Label("1.0", "Новый комментарий"),)}
    run_sync(tmp_path, remote, settings, source)
    assert git("--git-dir", str(remote), "rev-parse", "refs/tags/1.0") == tag_before
    assert remote_notes(remote)[2] == "Метка: 1.0\nКомментарий метки:\nНовый комментарий\n"


def test_changed_version_comment_goes_to_note(env):
    tmp_path, remote, settings = env
    source = FakeSource(TREES, comments={4: "Исходный"})
    source.labels = {}
    run_sync(tmp_path, remote, settings, source)
    assert remote_notes(remote) == {}
    source.comments = {4: "Исправленный\nв две строки", 1: "Добавлен позже"}
    run_sync(tmp_path, remote, settings, source)
    notes = remote_notes(remote)
    assert notes[4] == "Комментарий версии изменён в хранилище:\nИсправленный\nв две строки\n"
    assert notes[1] == "Комментарий версии изменён в хранилище:\nДобавлен позже\n"
    # комментарий версии 4 удалён, комментарий версии 1 вернулся к исходному (пустому)
    source.comments = {}
    run_sync(tmp_path, remote, settings, source)
    assert remote_notes(remote) == {4: "Комментарий версии изменён в хранилище:\n(пусто)\n"}
    # история заметок: два изменения во втором запуске и два в третьем
    history_len = git("--git-dir", str(remote), "rev-list", "--count", "refs/notes/git1c")
    assert int(history_len) == 4


def test_same_label_name_on_two_versions(env):
    tmp_path, remote, settings = env
    source = FakeSource(TREES)
    source.labels = {1: (Label("Релиз"),), 3: (Label("Релиз"),)}
    run_sync(tmp_path, remote, settings, source)
    assert remote_tags(remote) == {
        "Релиз-v1": (1, "Метка хранилища: Релиз"),
        "Релиз-v3": (3, "Метка хранилища: Релиз"),
    }


def test_foreign_tag_is_not_touched(env):
    tmp_path, remote, settings = env
    source = FakeSource(TREES)
    source.labels = {}
    run_sync(tmp_path, remote, settings, source)
    clone = tmp_path / "clone"
    git("clone", "-q", "-b", "master", str(remote), str(clone))
    git("-c", "user.name=x", "-c", "user.email=x@x", "tag", "-a", "-m", "чужой", "1.0", "HEAD~1", cwd=clone)
    git("tag", "manual", "HEAD", cwd=clone)
    git("push", "-q", "origin", "--tags", cwd=clone)
    source.labels = {2: (Label("1.0"),)}
    res = run_sync(tmp_path, remote, settings, source)
    assert res.metadata.skipped == ["1.0"]
    assert remote_tags(remote) == {"1.0": (3, "чужой"), "manual": (4, "Версия хранилища 4")}


def test_labels_of_unpublished_versions_wait(env):
    tmp_path, remote, settings = env
    source = FakeSource(TREES)
    source.labels = {4: (Label("4.0"),)}
    run_sync(tmp_path, remote, settings, source, limit=2)
    assert remote_tags(remote) == {}
    run_sync(tmp_path, remote, settings, source)
    assert remote_tags(remote) == {"4.0": (4, "Метка хранилища: 4.0")}


def test_metadata_disabled(env):
    tmp_path, remote, settings = env
    run_sync(tmp_path, remote, settings, FakeSource(TREES), metadata=False)
    assert remote_tags(remote) == {}
    assert remote_notes(remote) == {}


@pytest.mark.parametrize(
    ("name", "tag"),
    [
        ("Новая метка (постфактум)", "Новая-метка-постфактум"),
        ("1.0.3", "1.0.3"),
        ("..a..b..", "a.b"),
        ("x.lock", "x.lock-"),
        ("релиз/2024: «итог»?", "релиз-2024-итог"),
        ("   ", "label"),
    ],
)
def test_tag_base(name, tag):
    assert tag_base(name) == tag
    subprocess.run(["git", "check-ref-format", f"refs/tags/{tag}"], check=True)
