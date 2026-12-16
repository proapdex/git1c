from pathlib import Path

import pytest

from git1c import config
from git1c.model import Git1cError
from git1c.sources import DesignerSource, Tool1cdSource

EXAMPLE = Path(__file__).parents[1] / "examples" / "sync.example.toml"


def test_example_config_loads():
    s = config.load(EXAMPLE)
    assert isinstance(s.source, Tool1cdSource)
    assert s.commit.repo_id == "demo"
    assert str(s.commit.timezone) == "Europe/Moscow"
    assert s.commit.author_for("Иванов").email == "ivanov@example.com"
    assert s.commit.author_for("Петров").email == "petrov@repo.1c.local"


def _write(tmp_path, text):
    p = tmp_path / "c.toml"
    p.write_text(text, encoding="utf-8")
    return p


BASE = """
[repository]
id = "x"
timezone = "UTC"
work_dir = "{work}"
[export]
ibcmd = "ibcmd"
[git]
remote = "r"
"""


def test_designer_password_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("T_REPO_PASS", "p@ss")
    text = BASE.format(work=tmp_path.as_posix()) + (
        '[source]\ntype = "designer"\nv8 = "1cv8"\ninfobase = "srv:s\\\\b"\n'
        'repository = "tcp://h/r"\nrepository_user = "u"\nrepository_password_env = "T_REPO_PASS"\n'
    )
    s = config.load(_write(tmp_path, text))
    assert isinstance(s.source, DesignerSource)
    assert s.source.repository_password == "p@ss"
    assert s.source._connection() == ["/S", "s\\b"]


def test_missing_env_is_reported(tmp_path):
    text = BASE.format(work=tmp_path.as_posix()) + (
        '[source]\ntype = "designer"\nv8 = "1cv8"\ninfobase = "/ib"\n'
        'repository = "tcp://h/r"\nrepository_user = "u"\nrepository_password_env = "T_NOT_SET_42"\n'
    )
    with pytest.raises(Git1cError, match="T_NOT_SET_42"):
        config.load(_write(tmp_path, text))


def test_unknown_timezone(tmp_path):
    text = BASE.format(work=tmp_path.as_posix()).replace('"UTC"', '"Mars/Base"')
    text += '[source]\ntype = "tool1cd"\ntool1cd = "t"\ndepot_file = "d"\n'
    with pytest.raises(Git1cError, match="часовой пояс"):
        config.load(_write(tmp_path, text))


def test_extensions_not_supported_yet(tmp_path):
    text = BASE.format(work=tmp_path.as_posix()).replace('id = "x"', 'id = "x"\nkind = "extension"')
    with pytest.raises(Git1cError, match="расширений"):
        config.load(_write(tmp_path, text))
