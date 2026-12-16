"""Сборка базы из проектов группы (git1c build-base) на локальных репозиториях."""

import json
import subprocess
from pathlib import Path

import pytest

from git1c import build
from git1c.model import Git1cError

CONFIG_XML = """<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject xmlns="http://v8.1c.ru/8.3/MDClasses" version="2.17">
  <Configuration uuid="1">
    <Properties><Name>{name}</Name><Synonym/></Properties>
  </Configuration>
</MetaDataObject>
"""


def git(*args, cwd=None):
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    import os

    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True, env={**os.environ, **env}
    ).stdout.strip()


class Group:
    """Группа «GitLab» из голых репозиториев: <корень>/<группа>/<проект>.git."""

    def __init__(self, root: Path, group="g"):
        self.root, self.group = root, group
        self.work = root / "work"

    def project(self, path, name, versions=1):
        bare = self.root / self.group / f"{path}.git"
        git("init", "-q", "--bare", "-b", "master", str(bare))
        git("-C", str(bare), "config", "uploadpack.allowAnySHA1InWant", "true")
        w = self.work / path
        git("clone", "-q", str(bare), str(w))
        commits = []
        for n in range(1, versions + 1):
            (w / "src").mkdir(parents=True, exist_ok=True)
            (w / "src" / "Configuration.xml").write_text(CONFIG_XML.format(name=name), encoding="utf-8")
            (w / "src" / "version.txt").write_text(str(n))
            git("add", "-A", cwd=w)
            git("commit", "-q", "-m", f"v{n}", cwd=w)
            commits.append(git("rev-parse", "HEAD", cwd=w))
        git("push", "-q", "origin", "HEAD:master", cwd=w)
        return commits

    def snapshot(self, name, members: dict[str, tuple[str, str]]):
        lines = "\n".join(f"Snapshot-Project: {p} {c} 1 {plat}" for p, (c, plat) in members.items())
        for path, (commit, _) in members.items():
            w = self.work / path
            git("tag", "-a", name, commit, "-m", f"Снимок базы {name}\n\n{lines}", cwd=w)
            git("push", "-q", "origin", name, cwd=w)

    def env(self, **kw):
        return {
            "CI_SERVER_URL": self.root.as_uri(),
            "CI_PROJECT_NAMESPACE": self.group,
            "BUILD_CONFIG_PROJECT": "config",
        } | kw


class FakeIbcmd:
    calls: list = []  # noqa: RUF012 — общий журнал вызовов в тесте

    def __init__(self, program, db, env):
        self.program, self.db, self.env = program, db, env

    def build(self, members, sources, out):
        files = []
        for m in members:
            target = out / (f"{m.name}.cf" if m.is_config else f"{m.name}.cfe")
            version = (sources[m.path] / "version.txt").read_text()
            target.write_text(f"{m.path}@{version}")
            files.append(target)
            FakeIbcmd.calls.append((m.path, m.name, version, self.program.parts[-2]))
        return files


@pytest.fixture
def platforms(tmp_path):
    for v in ("8.3.27.1936", "8.5.1.100"):
        p = tmp_path / "platforms" / v / "ibcmd"
        p.parent.mkdir(parents=True)
        p.write_text("")
    return tmp_path / "platforms"


@pytest.fixture
def grp(tmp_path):
    FakeIbcmd.calls = []
    return Group(tmp_path / "gitlab")


def run(grp, platforms, out, **env):
    return build.build_base(
        grp.env(**env), out, platforms_dir=platforms, platform_env={}, ibcmd_factory=FakeIbcmd
    )


def test_latest_snapshot_with_extension(grp, platforms, tmp_path):
    c = grp.project("config", "Бухгалтерия", versions=3)
    e = grp.project("ext-dorabotki", "Доработки", versions=2)
    grp.snapshot(
        "snapshot/20261101T000000Z", {"config": (c[0], "8.3.27.1936"), "ext-dorabotki": (e[0], "8.3.27.1936")}
    )
    grp.snapshot(
        "snapshot/20261130T000000Z", {"config": (c[1], "8.3.27.1936"), "ext-dorabotki": (e[1], "8.3.27.1936")}
    )
    out = tmp_path / "out"
    manifest = run(grp, platforms, out)
    assert manifest["snapshot"] == "snapshot/20261130T000000Z" and manifest["platform"] == "8.3.27.1936"
    assert FakeIbcmd.calls == [
        ("config", "Бухгалтерия", "2", "8.3.27.1936"),
        ("ext-dorabotki", "Доработки", "2", "8.3.27.1936"),
    ]
    assert sorted(p.name for p in out.iterdir()) == ["manifest.json", "Бухгалтерия.cf", "Доработки.cfe"]
    saved = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert saved["projects"][1] == {
        "path": "ext-dorabotki",
        "kind": "extension",
        "name": "Доработки",
        "ref": e[1],
        "source": "snapshot/20261130T000000Z",
        "commit": e[1],
        "vendors": [],
    }


def test_explicit_snapshot_refs_and_platform(grp, platforms, tmp_path):
    c = grp.project("config", "Бухгалтерия", versions=3)
    e = grp.project("ext.x", "Расш", versions=2)
    grp.snapshot("snapshot/1", {"config": (c[0], "8.3.27.1936"), "ext.x": (e[0], "8.3.27.1936")})
    grp.snapshot("snapshot/2", {"config": (c[1], "8.3.27.1936"), "ext.x": (e[1], "8.3.27.1936")})
    manifest = run(
        grp,
        platforms,
        tmp_path / "out",
        SNAPSHOT="snapshot/1",
        CONFIG_REF="master",
        EXT_EXT_X_REF=e[1],
        PLATFORM_VERSION="8.5.1.100",
    )
    assert manifest["snapshot"] == "snapshot/1" and manifest["platform"] == "8.5.1.100"
    assert FakeIbcmd.calls == [
        ("config", "Бухгалтерия", "3", "8.5.1.100"),
        ("ext.x", "Расш", "2", "8.5.1.100"),
    ]
    assert [p["source"] for p in manifest["projects"]] == ["CONFIG_REF", "EXT_EXT_X_REF"]


def test_without_snapshot_builds_configuration_from_head(grp, platforms, tmp_path):
    grp.project("config", "Бухгалтерия", versions=2)
    with pytest.raises(Git1cError, match="PLATFORM_VERSION"):
        run(grp, platforms, tmp_path / "out")
    manifest = run(grp, platforms, tmp_path / "out", PLATFORM_VERSION="8.3.27.1936")
    assert manifest["snapshot"] is None and FakeIbcmd.calls == [("config", "Бухгалтерия", "2", "8.3.27.1936")]


def test_errors(grp, platforms, tmp_path):
    c = grp.project("config", "Бухгалтерия")
    e = grp.project("ext", "Расш")
    grp.snapshot("snapshot/1", {"ext": (e[0], "8.3.27.1936")})
    # тег есть только в расширении — в проекте конфигурации снимка нет
    manifest_env = grp.env(SNAPSHOT="snapshot/1")
    with pytest.raises(Exception, match="snapshot/1"):
        build.build_base(
            manifest_env, tmp_path / "o", platforms_dir=platforms, platform_env={}, ibcmd_factory=FakeIbcmd
        )
    with pytest.raises(Git1cError, match="BUILD_CONFIG_PROJECT"):
        build.build_base(
            {"CI_SERVER_URL": "x", "CI_PROJECT_NAMESPACE": "g"}, tmp_path, platforms_dir=None, platform_env={}
        )
    with pytest.raises(Git1cError, match=r"8\.9\.9\.9"):
        run(grp, platforms, tmp_path / "out", PLATFORM_VERSION="8.9.9.9", CONFIG_REF=c[0])


def test_ref_variable_and_configuration_name(tmp_path):
    assert build.ref_variable("ext-dorabotki") == "EXT_EXT_DORABOTKI_REF"
    assert build.ref_variable("sub/ext.v2") == "EXT_SUB_EXT_V2_REF"
    (tmp_path / "Configuration.xml").write_text(CONFIG_XML.format(name="Доработки"), encoding="utf-8")
    assert build.configuration_name(tmp_path) == "Доработки"


def test_job_token_auth_env():
    g = build.Git("https://gitlab.example.com/", "grp", job_token="jt")
    assert g.env["GIT_CONFIG_KEY_0"] == "http.https://gitlab.example.com/.extraHeader"
    assert g.url("p") == "https://gitlab.example.com/grp/p.git"
    import base64

    assert base64.b64encode(b"gitlab-ci-token:jt").decode() in g.env["GIT_CONFIG_VALUE_0"]
    assert "jt" in g.secrets
    assert (
        build.Git("https://h", "g", job_token="jt", token="pt")
        .env["GIT_CONFIG_VALUE_0"]
        .endswith(base64.b64encode(b"oauth2:pt").decode())
    )


def test_ci_template_cli(capsys):
    from git1c.cli import main

    assert main(["ci-template"]) == 0
    text = capsys.readouterr().out
    assert "git1c build-base" in text and '$CI_PIPELINE_SOURCE == "web"' in text
