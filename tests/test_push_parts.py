"""Публикация больше лимита размера push GitLab: загрузка частями через временную ветку."""

import os
import subprocess

import pytest

from git1c import failures, proc
from git1c.gitrepo import UPLOAD_PREFIX, GitRepo, PushTooLargeError, classify_git_error

IDENT = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
}  # fmt: skip


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    remote = tmp_path / "remote.git"
    git("init", "-q", "--bare", str(remote))
    git("config", "receive.maxInputSize", "300k", cwd=remote)
    r = GitRepo(tmp_path / "work", str(remote), "main")
    r.prepare()
    r.push_part_bytes = 150_000
    return r, remote


def add_files(r: GitRepo, names: list[str], size: int = 100_000) -> str:
    for name in names:
        (r.path / name).write_bytes(os.urandom(size))
    r.git("add", "-A")
    r.git("commit", "-q", "-m", "версия", env=IDENT)
    return r.git("rev-parse", "HEAD")


def heads(remote) -> dict[str, str]:
    out = git("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads", "refs/tags", cwd=remote)
    return dict(line.split() for line in out.splitlines())


def test_large_push_goes_in_parts(repo):
    r, remote = repo
    head = add_files(r, [f"f{i}" for i in range(8)])  # ~800 КБ при лимите 300 КБ
    r.push()
    assert heads(remote) == {"refs/heads/main": head}  # временной ветки не осталось
    # Служебные коммиты частей не попали в историю ветки.
    assert git("rev-list", "--count", "main", cwd=remote) == "1"
    # Следующая небольшая версия публикуется обычным push.
    head = add_files(r, ["g"], 1000)
    r.push()
    assert heads(remote)["refs/heads/main"] == head


def test_branch_and_tag_in_parts(repo):
    r, remote = repo
    commit = add_files(r, [f"f{i}" for i in range(6)])
    r.git("tag", "-a", "-m", "выпуск", "vendor/x/1.0", commit, env=IDENT)
    r.push_refs([f"{commit}:refs/heads/vendor/x", "refs/tags/vendor/x/1.0:refs/tags/vendor/x/1.0"])
    refs = heads(remote)
    assert refs["refs/heads/vendor/x"] == commit
    assert "refs/tags/vendor/x/1.0" in refs
    assert not any(ref.startswith(f"refs/heads/{UPLOAD_PREFIX}") for ref in refs)


def test_file_larger_than_limit_fails_without_retry(repo):
    r, remote = repo
    add_files(r, ["big"], 400_000)
    with pytest.raises(PushTooLargeError) as info:
        r.push()
    assert "частями" in str(info.value)
    kind = failures.classify(info.value)
    assert kind.key == "push_too_large" and not failures.retryable(info.value)
    assert heads(remote) == {}


def test_stale_upload_branch_is_replaced(repo):
    r, remote = repo
    add_files(r, ["old"], 1000)
    git("push", "-q", str(remote), f"HEAD:refs/heads/{UPLOAD_PREFIX}main", cwd=r.path)
    r.git("reset", "-q", "--hard", "HEAD")
    r.git("checkout", "-q", "--orphan", "fresh")
    r.git("rm", "-rq", "--cached", ".")
    (r.path / "old").unlink()
    head = add_files(r, [f"f{i}" for i in range(5)])
    r.git("branch", "-M", "main")
    r.push()
    assert heads(remote) == {"refs/heads/main": head}


def test_limit_parsed_from_gitlab_message():
    out = (
        "remote: fatal: pack exceeds maximum allowed size (500.00 MiB)\n"
        "error: RPC failed; curl 92 HTTP/2 stream 5 was not closed cleanly: PROTOCOL_ERROR (err 1)\n"
        "error: remote unpack failed: index-pack abnormal exit\n"
    )
    err = proc.CommandError("код 1: git push", proc.Result(["git", "push"], 1, "", out))
    exc = classify_git_error(err)
    assert isinstance(exc, PushTooLargeError)
    assert exc.limit == 500 * 1024 * 1024
    assert failures.classify(exc).key == "push_too_large"


def test_files_already_in_other_branch_are_not_uploaded_again(repo, caplog):
    r, remote = repo
    git("config", "--unset", "receive.maxInputSize", cwd=remote)
    names = [f"f{i}" for i in range(8)]
    add_files(r, names)
    r.push()
    git("config", "receive.maxInputSize", "300k", cwd=remote)
    # Несвязанная история с теми же файлами (как ветка поставщика рядом с основной).
    r.git("checkout", "-q", "--orphan", "vendor/x")
    r.git("commit", "-q", "-m", "выпуск", env=IDENT)
    head = add_files(r, ["small"], 1000)
    caplog.set_level("INFO", logger="git1c.gitrepo")
    r.push_refs(["HEAD:refs/heads/vendor/x"])
    assert heads(remote)["refs/heads/vendor/x"] == head
    parts = [m for m in caplog.messages if m.startswith("загрузка части")]
    assert parts == ["загрузка части 1 из 1: 1 файлов"]
