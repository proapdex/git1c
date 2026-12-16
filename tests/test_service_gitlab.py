"""Этап 5: API GitLab, ошибки без повторов, подтверждение публикации, снимки базы."""

import json
import re
from urllib.parse import unquote

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from test_service_runner import add_repo, cfg, fake_plan, tools, worker  # noqa: F401 — фикстуры
from test_sync import TREES, FakeSource, git, remote_log

from git1c import queue, snapshots
from git1c.db.models import Base1c, Job, Repository
from git1c.gitlab import GitlabClient, GitlabError
from git1c.gitrepo import classify_git_error
from git1c.model import AccessError, ConflictError
from git1c.proc import CommandError, Result
from git1c.worker import WorkerService


class FakeGitlab:
    """Минимальный GitLab: группы, проекты, ветки, теги."""

    def __init__(self, groups=("onec",)):
        self.groups = {g: {"id": i + 1, "full_path": g} for i, g in enumerate(groups)}
        self.projects: dict[str, dict] = {}
        self.heads: dict[tuple[int, str], str] = {}
        self.tags: dict[int, list[dict]] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail: dict[str, int] = {}
        self.commits: list[tuple[int, dict]] = []
        self.allowlist: dict[int, list[int]] = {}
        self.project_names: list[str] = []
        self.redirects: dict[str, int] = {}  # старый путь → id (переименованный проект)
        self._id = 100

    def next_id(self):
        self._id += 1
        return self._id

    def add_project(self, path):
        p = {"id": self.next_id(), "path_with_namespace": path}
        self.projects[path] = p
        return p

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().split("?")[0].split("/api/v4", 1)[1]
        self.calls.append((request.method, unquote(path)))
        for prefix, code in self.fail.items():
            if unquote(path).startswith(prefix):
                return httpx.Response(code, json={"message": "nope"})
        parts = path.strip("/").split("/")
        body = json.loads(request.content) if request.content else {}
        if parts[0] == "groups" and request.method == "GET":
            g = self.groups.get(unquote(parts[1]))
            return httpx.Response(200, json=g) if g else httpx.Response(404, json={"message": "404"})
        if parts[0] == "groups" and request.method == "POST":
            parent = next(g for g in self.groups.values() if g["id"] == body["parent_id"])
            full = f"{parent['full_path']}/{body['path']}"
            self.groups[full] = {"id": self.next_id(), "full_path": full}
            return httpx.Response(201, json=self.groups[full])
        if parts[0] == "projects" and len(parts) == 2 and request.method == "GET":
            if unquote(parts[1]) in self.redirects:
                where = f"https://gitlab.example.com/api/v4/projects/{self.redirects[unquote(parts[1])]}"
                return httpx.Response(301, headers={"Location": where}, json={"message": "moved"})
            p = self.projects.get(unquote(parts[1]))
            return httpx.Response(200, json=p) if p else httpx.Response(404, json={"message": "404"})
        if parts[0] == "projects" and len(parts) == 1 and request.method == "POST":
            self.project_names.append(body["name"])
            # Правило GitLab для названия проекта: иначе 400, как на настоящем сервере.
            if not re.fullmatch(r"[\w][\w.+\- ]*", body["name"]):
                return httpx.Response(400, json={"message": {"name": ["can contain only letters, ..."]}})
            ns = next(g for g in self.groups.values() if g["id"] == body["namespace_id"])
            self.redirects.pop(f"{ns['full_path']}/{body['path']}", None)  # GitLab снимает перенаправление
            return httpx.Response(201, json=self.add_project(f"{ns['full_path']}/{body['path']}"))
        if parts[0] == "projects" and parts[2:4] == ["repository", "branches"]:
            head = self.heads.get((int(parts[1]), unquote(parts[4])))
            return (
                httpx.Response(200, json={"commit": {"id": head}}) if head else httpx.Response(404, json={})
            )
        if parts[0] == "projects" and parts[2:4] == ["repository", "commits"] and request.method == "POST":
            self.commits.append((int(parts[1]), body))
            return httpx.Response(201, json={"id": "c0ffee"})
        if parts[0] == "projects" and parts[2:4] == ["job_token_scope", "allowlist"]:
            allowed = self.allowlist.setdefault(int(parts[1]), [])
            if request.method == "POST":
                allowed.append(body["target_project_id"])
                return httpx.Response(201, json={})
            return httpx.Response(200, json=[{"id": i} for i in allowed])
        if parts[0] == "projects" and parts[2:4] == ["repository", "tags"]:
            pid = int(parts[1])
            if request.method == "POST":
                tag = {"name": body["tag_name"], "target": body["ref"], "message": body["message"]}
                self.tags.setdefault(pid, []).insert(0, tag)
                return httpx.Response(201, json=tag)
            search = request.url.params.get("search", "").lstrip("^")
            return httpx.Response(
                200, json=[t for t in self.tags.get(pid, []) if t["name"].startswith(search)]
            )
        return httpx.Response(500, json={"message": f"не поддержано: {request.method} {path}"})

    def client(self, url="https://gitlab.example.com", token="t", ca_file=None):
        return GitlabClient(url, token, ca_file=ca_file, transport=httpx.MockTransport(self))


# --- клиент ---


def test_ensure_group_and_project():
    gl = FakeGitlab()
    with gl.client() as c:
        project, created = c.ensure_project("onec/buh", "ext/dorabotki", name="Доработки")
        assert created and project["path_with_namespace"] == "onec/buh/ext/dorabotki"
        assert {"onec/buh", "onec/buh/ext"} <= set(gl.groups)
        again, created = c.ensure_project("onec/buh", "ext/dorabotki")
        assert not created and again["id"] == project["id"]
        with pytest.raises(GitlabError, match="верхнего уровня") as e:
            c.ensure_group("missing")
        assert e.value.retryable is False


def test_project_path_of_deleted_project_is_free():
    """Удалённый проект GitLab переименовывает в ``<путь>-deleted-<id>`` и перенаправляет старый
    путь: перенос не должен публиковать в удаляемый проект (найдено на пилоте 0.4.0)."""
    gl = FakeGitlab()
    old = gl.add_project("onec/config-deleted-12")
    gl.redirects["onec/config"] = old["id"]
    with gl.client() as c:
        project, created = c.ensure_project("onec", "config")
    assert created and project["id"] != old["id"] and project["path_with_namespace"] == "onec/config"


def test_project_marked_for_deletion_is_an_error():
    gl = FakeGitlab()
    gl.add_project("onec/config")["marked_for_deletion_on"] = "2026-12-04"
    with gl.client() as c, pytest.raises(GitlabError, match="помечен на удаление") as e:
        c.ensure_project("onec", "config")
    assert e.value.retryable is False


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("CICD, основная конфигурация", "CICD основная конфигурация"),
        ("Бухгалтерия (основная)", "Бухгалтерия основная"),
        ("«Печатные формы»: доработки", "Печатные формы доработки"),
        ("-- ,,,", "config"),
        (None, "config"),
    ],
)
def test_project_name_follows_gitlab_rules(name, expected):
    gl = FakeGitlab()
    with gl.client() as c:
        _, created = c.ensure_project("onec", "config", name=name)
    assert created and gl.project_names == [expected]


@pytest.mark.parametrize(
    ("code", "retryable"), [(401, False), (403, False), (404, False), (500, True), (429, True)]
)
def test_api_errors(code, retryable):
    gl = FakeGitlab()
    gl.fail["/projects"] = code
    with gl.client() as c, pytest.raises(GitlabError) as e:
        c.create_tag(1, "x", "abc", "m")
    assert e.value.retryable is retryable and e.value.status == code
    if code in (401, 403):
        assert "токен" in str(e.value)


def test_network_error_is_retryable():
    def boom(request):
        raise httpx.ConnectError("нет связи")

    with (
        GitlabClient("https://h", "t", transport=httpx.MockTransport(boom)) as c,
        pytest.raises(GitlabError) as e,
    ):
        c.project("a/b")
    assert e.value.retryable and "недоступен" in str(e.value)


# --- ошибки git ---


def _cmd_error(stderr):
    return CommandError("код 1: git push", Result(["git", "push"], 1, "", stderr))


@pytest.mark.parametrize(
    ("stderr", "kind"),
    [
        (" ! [rejected]        HEAD -> master (fetch first)", ConflictError),
        ("error: failed to push some refs (non-fast-forward)", ConflictError),
        ("remote: HTTP Basic: Access denied\nfatal: Authentication failed for", AccessError),
        ("fatal: unable to access: The requested URL returned error: 403", AccessError),
        ("fatal: unable to access: Could not resolve host", CommandError),
    ],
)
def test_classify_git_error(stderr, kind):
    err = classify_git_error(_cmd_error(stderr))
    assert type(err) is kind
    assert err.retryable is (kind is CommandError)


def test_non_retryable_error_fails_immediately(engine):
    w = WorkerService(engine, worker_id="w", schedule=None)
    job_id = queue.enqueue(engine, "x", max_attempts=5)

    def handler(ctx):
        raise ConflictError("ветка изменена не переносом")

    w.handlers["x"] = handler
    w.run_one()
    with engine.connect() as conn:
        row = conn.execute(select(Job.state, Job.attempts, Job.last_error).where(Job.id == job_id)).one()
    assert row.state == "failed" and row.attempts == 1 and "не переносом" in row.last_error


def test_foreign_commit_stops_publication_without_retries(engine, cfg, tmp_path):  # noqa: F811
    repo_id, remote = add_repo(engine, cfg, tmp_path)
    w = worker(engine, cfg, FakeSource(TREES[:2]))
    queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    # Посторонний коммит в ветке.
    clone = tmp_path / "clone"
    git("clone", "-q", "-b", "master", str(remote), str(clone))
    git(
        "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q", "--allow-empty", "-m", "чужой", cwd=clone
    )
    git("push", "-q", "origin", "master", cwd=clone)
    job_id = queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    with engine.connect() as conn:
        row = conn.execute(select(Job.state, Job.attempts, Job.last_error).where(Job.id == job_id)).one()
    assert row.state == "failed" and row.attempts == 1
    assert "созданные не переносом" in row.last_error
    # После подтверждения перенос продолжается после своей последней версии, а не с начала.
    head = git("--git-dir", str(remote), "rev-parse", "master").strip()
    with engine.begin() as conn:
        conn.execute(update(Repository).where(Repository.id == repo_id).values(accept_head=head))
    w = worker(engine, cfg, FakeSource(TREES))
    job_id = queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    assert remote_log(remote) == ["1", "2", "3", "4"]


# --- обработчик: проект в GitLab и снимок ---


def test_runner_creates_project_and_queues_snapshot(engine, cfg, tmp_path):  # noqa: F811
    repo_id, _remote = add_repo(engine, cfg, tmp_path)
    gl = FakeGitlab(groups=("g",))

    class Access:
        def client(self):
            return gl.client()

    def factory(db, repo, settings):
        plan = fake_plan(FakeSource(TREES))(db, repo, settings)
        plan.gitlab = Access()
        return plan

    from git1c.runner import SyncHandler

    w = WorkerService(engine, worker_id="w1", schedule=None)
    w.handlers["sync"] = SyncHandler(engine, cfg, plan_factory=factory)
    queue.enqueue(engine, "sync", {"repository_id": repo_id}, repository_id=repo_id)
    w.run_one()
    assert "g/p" in gl.projects
    with engine.connect() as conn:
        snap = conn.execute(select(Job.kind, Job.dedup_key, Job.state).where(Job.kind == "snapshot")).one()
    assert snap.dedup_key.startswith("base:") and snap.state == "queued"


# --- снимки ---


def _repos(engine, cfg, tmp_path):  # noqa: F811
    repo_id, _ = add_repo(engine, cfg, tmp_path)
    with Session(engine) as db:
        cfg_repo = db.get(Repository, repo_id)
        ext = Repository(
            base_id=cfg_repo.base_id,
            name="Доработки",
            repo_key="ext",
            extension_name="Доработки",
            project_path="ext",
            branch="master",
            source_kind="tool1cd",
            storage=cfg_repo.storage,
            storage_name="d",
            timezone="UTC",
        )
        db.add(ext)
        db.commit()
        return list(db.scalars(select(Repository).order_by(Repository.id))), cfg_repo.base_id


def test_create_snapshot(engine, cfg, tmp_path):  # noqa: F811
    repos, _ = _repos(engine, cfg, tmp_path)
    gl = FakeGitlab(groups=("g",))
    pc, pe = gl.add_project("g/p"), gl.add_project("g/ext")
    gl.heads[(pc["id"], "master")] = "c1"
    with gl.client() as c:
        # Расширение ещё не опубликовано: в снимок входит только конфигурация.
        name = snapshots.create_snapshot(c, "g", repos, {repos[0].id: 4})
        assert name.startswith("snapshot/") and len(gl.tags[pc["id"]]) == 1
        assert gl.tags[pc["id"]][0]["message"].endswith("Snapshot-Project: p c1 4 8.3.27.1936\n")
        # Без изменений новый снимок не создаётся.
        assert snapshots.create_snapshot(c, "g", repos, {repos[0].id: 4}) is None
        gl.heads[(pe["id"], "master")] = "e1"
        gl.calls.clear()
        name2 = snapshots.create_snapshot(c, "g", repos, {repos[0].id: 4, repos[1].id: 2})
    tag_posts = [p for m, p in gl.calls if m == "POST"]
    assert tag_posts == [f"/projects/{pe['id']}/repository/tags", f"/projects/{pc['id']}/repository/tags"]
    text = gl.tags[pc["id"]][0]["message"]
    assert snapshots.parse_commits(text) == {"p": "c1", "ext": "e1"}
    assert gl.tags[pe["id"]][0]["name"] == name2


def test_snapshot_needs_published_configuration(engine, cfg, tmp_path):  # noqa: F811
    repos, _ = _repos(engine, cfg, tmp_path)
    gl = FakeGitlab(groups=("g",))
    pe = gl.add_project("g/ext")
    gl.heads[(pe["id"], "master")] = "e1"
    with gl.client() as c:
        assert snapshots.create_snapshot(c, "g", repos, {}) is None
    assert gl.tags == {}


def test_snapshot_handler(engine, cfg, tmp_path):  # noqa: F811
    _repos_list, base_id = _repos(engine, cfg, tmp_path)
    gl = FakeGitlab(groups=("g",))
    pc = gl.add_project("g/p")
    gl.heads[(pc["id"], "master")] = "c1"
    w = WorkerService(engine, worker_id="w", schedule=None)
    w.handlers["snapshot"] = snapshots.SnapshotHandler(engine, cfg, client_factory=gl.client)
    job_id, created = snapshots.submit(engine, base_id, delay=__import__("datetime").timedelta(0))
    assert created and snapshots.submit(engine, base_id)[1] is False  # одно задание на базу
    w.run_one()
    with engine.connect() as conn:
        assert conn.scalar(select(Job.state).where(Job.id == job_id)) == "done"
    assert len(gl.tags[pc["id"]]) == 1
    # Снимки отключены — задание ничего не делает.
    with engine.begin() as conn:
        conn.execute(update(Base1c.__table__).values(snapshots=False))
    snapshots.submit(engine, base_id, delay=__import__("datetime").timedelta(0))
    w.run_one()
    assert len(gl.tags[pc["id"]]) == 1


# --- проект сборки ---


def test_build_project_created_once(engine, cfg, tmp_path):  # noqa: F811
    import datetime as dt

    from git1c.db.models import GitlabConnection

    _repos_list, base_id = _repos(engine, cfg, tmp_path)
    with engine.begin() as conn:
        conn.execute(
            update(GitlabConnection.__table__).values(ci_template_project="tools/ci", ci_template_ref="v1")
        )
    gl = FakeGitlab(groups=("g", "tools"))
    pc, pe = gl.add_project("g/p"), gl.add_project("g/ext")
    gl.heads[(pc["id"], "master")] = "c1"
    w = WorkerService(engine, worker_id="w", schedule=None)
    w.handlers["snapshot"] = snapshots.SnapshotHandler(engine, cfg, client_factory=gl.client)
    snapshots.submit(engine, base_id, delay=dt.timedelta(0))
    w.run_one()
    build = gl.projects["g/build"]
    # Проекта шаблонов не было: сервис создал его с build.yml этой версии.
    (tpl_id, tpl), (pid, body) = gl.commits
    assert tpl_id == gl.projects["tools/ci"]["id"] and tpl["branch"] == "v1"
    assert tpl["actions"][0]["file_path"] == "build.yml"
    assert tpl["actions"][0]["content"] == snapshots.template_text()
    ci = body["actions"][0]["content"]
    assert (
        pid == build["id"]
        and body["branch"] == "main"
        and body["actions"][0]["file_path"] == ".gitlab-ci.yml"
    )
    assert '- project: "tools/ci"' in ci and 'ref: "v1"' in ci and 'BUILD_CONFIG_PROJECT: "p"' in ci
    assert gl.allowlist == {pc["id"]: [build["id"]], pe["id"]: [build["id"]]}
    # Повторный снимок не меняет проект сборки и не дублирует доступ.
    gl.heads[(pc["id"], "master")] = "c2"
    snapshots.submit(engine, base_id, delay=dt.timedelta(0))
    w.run_one()
    assert len(gl.commits) == 2 and gl.allowlist[pc["id"]] == [build["id"]]
    assert len(gl.tags[pc["id"]]) == 2


def test_template_project_defaults_to_root_group(engine, cfg, tmp_path):  # noqa: F811
    import datetime as dt

    from git1c.db.models import GitlabConnection

    _repos_list, base_id = _repos(engine, cfg, tmp_path)
    with engine.begin() as conn:
        conn.execute(update(GitlabConnection.__table__).values(root_group="g", ci_template_project=None))
    gl = FakeGitlab(groups=("g",))
    pc = gl.add_project("g/p")
    gl.heads[(pc["id"], "master")] = "c1"
    tpl = gl.add_project("g/ci-templates")  # уже есть: сервис его не меняет
    w = WorkerService(engine, worker_id="w", schedule=None)
    w.handlers["snapshot"] = snapshots.SnapshotHandler(engine, cfg, client_factory=gl.client)
    snapshots.submit(engine, base_id, delay=dt.timedelta(0))
    w.run_one()
    [(pid, body)] = gl.commits
    assert pid == gl.projects["g/build"]["id"] and pid != tpl["id"]
    assert '- project: "g/ci-templates"' in body["actions"][0]["content"]


def test_build_project_access_error_does_not_block_snapshot(engine, cfg, tmp_path):  # noqa: F811
    import datetime as dt

    from git1c.db.models import GitlabConnection

    _r, base_id = _repos(engine, cfg, tmp_path)
    with engine.begin() as conn:
        conn.execute(update(GitlabConnection.__table__).values(ci_template_project="tools/ci"))
    gl = FakeGitlab(groups=("g",))
    pc = gl.add_project("g/p")
    gl.heads[(pc["id"], "master")] = "c1"
    gl.fail["/projects/" + str(pc["id"]) + "/job_token_scope"] = 403
    w = WorkerService(engine, worker_id="w", schedule=None)
    w.handlers["snapshot"] = snapshots.SnapshotHandler(engine, cfg, client_factory=gl.client)
    snapshots.submit(engine, base_id, delay=dt.timedelta(0))
    w.run_one()
    assert len(gl.tags[pc["id"]]) == 1


def test_build_ci_yaml_quotes_values():
    text = snapshots.build_ci_yaml('tools/"ci"', "main", "конфигурация")
    assert 'project: "tools/\\"ci\\""' in text and 'BUILD_CONFIG_PROJECT: "\\u043a' in text
