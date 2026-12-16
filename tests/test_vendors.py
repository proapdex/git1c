"""Ветки поставщиков и восстановление cf поставщика (ADR 0004, ADR 0007)."""

import json
import shutil

import pytest
from test_sync import FakeExporter, FakeSource, env, git, remote_log  # noqa: F401 — фикстура env

from git1c import vendors
from git1c.catalog import default_vendor_kind, vendor_slug
from git1c.gitrepo import GITIGNORE_BASE, GITIGNORE_VENDORS, GitRepo
from git1c.sync import sync

U1 = "71230cc2-f9b0-45be-a551-38e39836e0fb"
U2 = "d89f6c6b-9d90-4002-9870-d5330cdffc57"
OWN1 = "ae183573-f896-4343-9e8c-28df4edbd2e6"


def esc(text):
    return text.replace('"', '""')


def parent_bin(*entries):
    """ParentConfigurations.bin в формате платформы: (версия, поставщик, имя)."""
    body = ",".join(
        f'{U1 if i == 0 else OWN1},0,{U2},"{ver}","{esc(vendor)}","{name}",{10 + i},0,0'
        for i, (ver, vendor, name) in enumerate(entries)
    )
    return "﻿{6,0," + str(len(entries)) + "," + body + "}"


def main_tree(bp_version, vendor_tree, own):
    """Выгрузка основной конфигурации: код поставщика + свой + cf поставщика."""
    return {
        **vendor_tree,
        "CommonModules/Своё/Ext/Module.bsl": own,
        "Ext/ParentConfigurations.bin": parent_bin((bp_version, 'Фирма "1С"', "БухгалтерияПредприятия")),
        "Ext/ParentConfigurations/БухгалтерияПредприятия.cf": json.dumps(vendor_tree),
    }


BP1 = {"Catalogs/A.xml": "строка 1\nстрока 2\n", "Catalogs/B.xml": "b1\n"}
BP2 = {"Catalogs/A.xml": "строка 1 новая\nстрока 2\n", "Catalogs/B.xml": "b1\n"}
TREES = [
    main_tree("3.0.1", BP1, "своё 1\n"),
    main_tree("3.0.1", {**BP1, "Catalogs/B.xml": "b1 доработано\n"}, "своё 2\n"),
    main_tree("3.0.2", {**BP2, "Catalogs/B.xml": "b1 доработано\n"}, "своё 2\n"),
]
SLUG = vendor_slug('Фирма "1С"', "БухгалтерияПредприятия")


def run(tmp_path, remote, settings, trees, **kw):
    repo = GitRepo(
        tmp_path / "work" / "git", str(remote), "master", gitignore=GITIGNORE_BASE + GITIGNORE_VENDORS
    )
    vb = vendors.VendorBranches(
        repo,
        tmp_path / "work",
        lambda infobase: FakeExporter(),
        lambda vendor, name: vendors.VendorInfo(vendor_slug(vendor, name), default_vendor_kind(vendor)),
        settings.committer,
    )
    return sync(
        FakeSource(trees), FakeExporter(), repo, settings, tmp_path / "work" / "tmp", vendors=vb, **kw
    )


def rgit(remote, *args):
    return git("--git-dir", str(remote), *args)


def test_parse_parent_configurations():
    text = parent_bin(
        ("3.0.203.18", 'Фирма "1С"', "БухгалтерияПредприятия"), ("2.4.4.8", 'ООО "ПроАпдекс"', "апОснастка")
    )
    pcs = vendors.parse_parent_configurations(text)
    assert [(p.version, p.vendor, p.name, p.objects) for p in pcs] == [
        ("3.0.203.18", 'Фирма "1С"', "БухгалтерияПредприятия", 10),
        ("2.4.4.8", 'ООО "ПроАпдекс"', "апОснастка", 11),
    ]
    assert vendors.parse_trailers("firma-1s/bp 3.0.1 Бухгалтерия Предприятия\nплохо\n") == [
        ("firma-1s/bp", "3.0.1", "Бухгалтерия Предприятия")
    ]


def test_vendor_branches(env):  # noqa: F811
    tmp_path, remote, settings = env
    run(tmp_path, remote, settings, TREES)
    assert remote_log(remote) == ["1", "2", "3"]
    # cf поставщика не попадает в основную ветку, сведения о поддержке — попадают.
    files = rgit(remote, "ls-tree", "-r", "--name-only", "master").split("\n")
    assert "src/Ext/ParentConfigurations.bin" in files
    assert not [f for f in files if f.endswith(".cf")]
    assert "/src/Ext/ParentConfigurations/*.cf" in rgit(remote, "show", "master:.gitignore")
    # Ветка и теги выпусков.
    assert rgit(remote, "log", "--format=%s", f"vendor/{SLUG}").splitlines() == [
        "БухгалтерияПредприятия 3.0.2",
        "БухгалтерияПредприятия 3.0.1",
    ]
    tags = rgit(remote, "tag", "-l", "vendor/*").split()
    assert tags == [f"vendor/{SLUG}/3.0.1", f"vendor/{SLUG}/3.0.2"]
    tag_msg = rgit(remote, "tag", "-l", "--format=%(contents)", tags[1])
    assert 'Vendor-Name: Фирма "1С"' in tag_msg and "Vendor-Kind: typical" in tag_msg
    assert rgit(remote, "show", f"{tags[1]}:src/Catalogs/A.xml") == "строка 1 новая\nстрока 2\n"
    # Родители коммитов основной ветки: выпуск добавляется, когда появляется впервые.
    parents = rgit(remote, "log", "--first-parent", "--format=%P", "master").splitlines()
    # Первый коммит основной ветки продолжает ветку поставщика (единственный родитель — выпуск),
    # v3 добавляет выпуск 3.0.2 вторым родителем.
    assert [len(p.split()) for p in parents] == [2, 1, 1, 0]
    v1 = rgit(remote, "log", "-1", "--format=%B", "--grep=^Repo-Version: 1$", "master")
    assert f"Repo-Vendor: {SLUG} 3.0.1 БухгалтерияПредприятия" in v1
    # git blame: неизменённые строки — поставщику, доработанные — версии хранилища.
    clone = tmp_path / "clone"
    git("clone", "-q", "-b", "master", str(remote), str(clone))
    blame = git("blame", "--line-porcelain", "src/Catalogs/A.xml", cwd=clone)
    authors = [line[7:] for line in blame.splitlines() if line.startswith("author ")]
    assert authors == ["Фирма «1С»", "Фирма «1С»"]
    blame_b = git("blame", "--line-porcelain", "src/Catalogs/B.xml", cwd=clone)
    assert [line[7:] for line in blame_b.splitlines() if line.startswith("author ")] == ["Пётр Петров"]


def test_vendor_release_reused_after_restart(env):  # noqa: F811
    tmp_path, remote, settings = env
    run(tmp_path, remote, settings, TREES[:1])
    shutil.rmtree(tmp_path / "work")  # рабочий каталог потерян
    run(tmp_path, remote, settings, TREES)
    assert remote_log(remote) == ["1", "2", "3"]
    assert len(rgit(remote, "log", "--format=%H", f"vendor/{SLUG}").split()) == 2


def test_missing_vendor_cf_is_error(env):  # noqa: F811
    tmp_path, remote, settings = env
    tree = dict(TREES[0])
    del tree["Ext/ParentConfigurations/БухгалтерияПредприятия.cf"]
    with pytest.raises(Exception, match="нет файла поставщика"):
        run(tmp_path, remote, settings, [tree])
    assert remote_log(remote) == []


# --- сборка: восстановление cf поставщика ---


def test_build_restores_vendor_cf(env, tmp_path):  # noqa: F811
    from test_build import FakeIbcmd, Group

    from git1c import build

    _, remote, settings = env
    run(tmp_path, remote, settings, TREES)
    grp = Group(tmp_path / "gl")
    target = grp.root / grp.group / "config.git"
    target.parent.mkdir(parents=True)
    git("clone", "-q", "--bare", str(remote), str(target))
    git("-C", str(target), "config", "uploadpack.allowAnySHA1InWant", "true")
    git("-C", str(target), "symbolic-ref", "HEAD", "refs/heads/master")
    (tmp_path / "work" / "git" / "src" / "Configuration.xml").write_text(
        "<Configuration><Properties><Name>БухгалтерияПредприятия</Name></Properties></Configuration>"
    )
    restored = []

    class Ibcmd(FakeIbcmd):
        def restore_vendor(self, xml_dir, out):
            restored.append((xml_dir.joinpath("Catalogs/A.xml").read_text(), out.name))
            out.write_text("cf")

        def build(self, members, sources, out):
            assert (
                sources["config"] / "Ext/ParentConfigurations/БухгалтерияПредприятия.cf"
            ).read_text() == "cf"
            return []

    # Configuration.xml нужен сборке: добавим его коммитом в основную ветку через клон.
    clone = tmp_path / "c2"
    git("clone", "-q", "-b", "master", str(target), str(clone))
    (clone / "src" / "Configuration.xml").write_text(
        "<Configuration><Properties><Name>БухгалтерияПредприятия</Name></Properties></Configuration>"
    )
    head_msg = git("log", "-1", "--format=%B", cwd=clone)
    git("add", "-A", cwd=clone)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", head_msg, cwd=clone)
    git("push", "-q", "origin", "master", cwd=clone)
    platforms = tmp_path / "pl" / "8.3.27.1936"
    platforms.mkdir(parents=True)
    (platforms / "ibcmd").write_text("")
    manifest = build.build_base(
        grp.env(BUILD_CONFIG_PROJECT="config", PLATFORM_VERSION="8.3.27.1936"),
        tmp_path / "out",
        platforms_dir=tmp_path / "pl",
        platform_env={},
        ibcmd_factory=Ibcmd,
    )
    assert restored == [("строка 1 новая\nстрока 2\n", "БухгалтерияПредприятия.cf")]
    assert manifest["projects"][0]["vendors"] == [f"vendor/{SLUG}/3.0.2"]


def test_vendor_resolver_uses_catalog(engine):
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from git1c.db.models import ServiceSetting, Vendor
    from git1c.runner import VendorResolver

    with Session(engine) as db:
        db.add(ServiceSetting(key="own_vendor_name", value='ООО "ПроАпдекс"'))
        db.add(Vendor(vendor_name="Партнёр", config_name="Отрасль", kind="other", slug="partner/x"))
        db.commit()
    resolve = VendorResolver(engine)
    assert resolve("Партнёр", "Отрасль") == vendors.VendorInfo("partner/x", "other")
    typical = resolve('Фирма "1С"', "БухгалтерияПредприятия")
    own = resolve('ООО "ПроАпдекс"', "апОснасткаКонфигурации")
    assert typical.kind == "typical" and own.kind == "own"
    assert resolve('Фирма "1С"', "БухгалтерияПредприятия") == typical
    with Session(engine) as db:
        assert (
            db.scalar(select(Vendor.slug).where(Vendor.config_name == "БухгалтерияПредприятия"))
            == typical.slug
        )
        assert len(db.scalars(select(Vendor)).all()) == 3
