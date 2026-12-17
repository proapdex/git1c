"""Справка для сайта документации: полнота описаний в коде и ``git1c docs-export``."""

import argparse
import json
import re
from pathlib import Path

import pytest

from git1c import __version__, cli, docs
from git1c.db.migrate import head_revision
from git1c.failures import KINDS
from git1c.model import Git1cError
from git1c.settings import Settings
from git1c.web.app import OPENAPI_TAGS

CHANGELOG = """# Изменения

## Не выпущено

## 1.2.3 — 2026-12-31

Ревизия схемы базы данных: `0011` (без миграций).

### Исправлено

- Значение `{x}` и <тег> в тексте; путь `<каталог>/<версия>`.
  - вложенный пункт {y}

## 1.2.2 — 2026-12-01

### Добавлено

- прошлый выпуск
"""


@pytest.fixture(scope="module")
def schema():
    return docs.openapi_schema()


def test_every_setting_is_described():
    missing = [name for name, field in Settings.model_fields.items() if not (field.description or "").strip()]
    assert missing == []


def test_every_failure_kind_is_described():
    for kind in KINDS.values():
        assert kind.title.strip() and kind.hint.strip().endswith("."), kind.key


def test_every_cli_command_and_argument_is_described():
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    helps = {a.dest: a.help for a in sub._choices_actions}
    for name, command in sub.choices.items():
        assert helps.get(name), name
        for action in command._actions:
            if not isinstance(action, argparse._HelpAction):
                assert action.help, f"{name} {action.dest}"


def test_every_api_operation_is_described(schema):
    tags = {t["name"]: t for t in schema["tags"]}
    assert [t["name"] for t in OPENAPI_TAGS] == list(tags)
    assert all(t.get("description") and t.get("x-displayName") for t in tags.values())
    for path, ops in schema["paths"].items():
        for method, op in ops.items():
            where = f"{method.upper()} {path}"
            assert op.get("tags") and op["tags"][0] in tags, where
            # Сводка задана явно: сгенерированная FastAPI («Gitlab List») — английская.
            assert op.get("summary") and not op["summary"].isascii(), where


# Схемы, которые создаёт сам FastAPI (ответ 422).
FASTAPI_SCHEMAS = {"HTTPValidationError", "ValidationError"}


def test_every_api_field_and_parameter_is_described(schema):
    missing = [
        f"{name}.{field}"
        for name, model in schema["components"]["schemas"].items()
        if name not in FASTAPI_SCHEMAS
        for field, prop in model.get("properties", {}).items()
        if not prop.get("description")
    ]
    for path, ops in schema["paths"].items():
        for method, op in ops.items():
            missing += [
                f"{method.upper()} {path} {p['name']}"
                for p in op.get("parameters", [])
                if p["in"] != "path" and not p.get("description")
            ]
    assert missing == []


def test_patch_schema_keeps_descriptions(schema):
    patch = schema["components"]["schemas"]["RepositoryCreatePatch"]["properties"]
    full = schema["components"]["schemas"]["RepositoryCreate"]["properties"]
    assert patch["timezone"]["description"] == full["timezone"]["description"]


def test_mdx_escaping_outside_code():
    assert docs.text("a <b> {c}\n  `x<y>{z}` \\") == "a \\<b\\> \\{c\\} `x<y>{z}` \\\\"
    assert docs.cell("a | b `c|d`") == "a \\| b `c\\|d`"


def test_changelog_section():
    heading, body = docs.changelog_section(CHANGELOG, "1.2.3")
    assert heading == "1.2.3 — 2026-12-31"
    assert "прошлый выпуск" not in body and body.startswith("Ревизия схемы")
    with pytest.raises(Git1cError, match=r"нет раздела версии 9\.9\.9"):
        docs.changelog_section(CHANGELOG, "9.9.9")


def test_changes_page_escapes_and_demotes_headings():
    page = docs.changes_page(CHANGELOG, "1.2.3")
    assert 'title: "Изменения в 1.2.3"' in page
    assert "\n## Исправлено\n" in page
    assert "- Значение `{x}` и \\<тег\\> в тексте; путь `<каталог>/<версия>`." in page
    assert "\n  - вложенный пункт \\{y\\}\n" in page


def test_export_writes_reference(tmp_path, schema):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(CHANGELOG.replace("1.2.3", __version__), encoding="utf-8")
    out = tmp_path / "ref"
    assert cli.main(["docs-export", str(out), "--changelog", str(changelog)]) == 0
    names = sorted(p.name for p in out.iterdir())
    assert names == sorted(
        [
            "_category_.json",
            "index.md",
            "settings.md",
            "cli.md",
            "api.md",
            "openapi.json",
            "failures.md",
            "changes.md",
        ]
    )
    assert json.loads((out / "openapi.json").read_text(encoding="utf-8"))["info"]["version"] == __version__
    index = (out / "index.md").read_text(encoding="utf-8")
    assert f"Справка git1c {__version__}" in index and f"`{head_revision()}`" in index
    assert "| `GIT1C_ENCRYPTION_KEY` (файл) | — |" in (out / "settings.md").read_text(encoding="utf-8")
    assert "| `push_too_large` |" in (out / "failures.md").read_text(encoding="utf-8")
    assert "## docs-export" in (out / "cli.md").read_text(encoding="utf-8")
    api = (out / "api.md").read_text(encoding="utf-8")
    assert api.split("---\n", 2)[2].startswith("\nimport spec from './openapi.json';\n\nREST API ")
    used = {op["tags"][0] for ops in schema["paths"].values() for op in ops.values()}
    tags = [t["name"] for t in schema["tags"] if t["name"] in used]
    assert re.findall(r'<OpenApi spec=\{spec\} tag="([^"]+)" />', api) == tags
    for tag in schema["tags"]:
        if tag["name"] in used:
            assert f"\n## {docs.text(tag['x-displayName'])}\n\n{docs.text(tag['description'])}\n" in api
    assert api.endswith("\n## Схемы\n\n<OpenApiSchemas spec={spec} />\n")

    # Повторный экспорт той же версии не меняет файлы.
    before = {p.name: p.read_bytes() for p in out.iterdir()}
    docs.export(out, changelog)
    assert {p.name: p.read_bytes() for p in out.iterdir()} == before


def test_export_without_version_section_writes_nothing(tmp_path):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Изменения\n\n## Не выпущено\n", encoding="utf-8")
    out = tmp_path / "ref"
    assert cli.main(["docs-export", str(out), "--changelog", str(changelog)]) == 2
    assert not out.exists()


# --- Источник сайта docs/site ---
# В публичный выпуск docs/site не входит: без каталога проверки пропускаются.

SITE = Path(__file__).resolve().parent.parent / "docs" / "site"
PAGES_DIR = SITE / "docs"
SCREENS_DIR = SITE / "assets" / "screens"
# Страницы раздела reference/, которые создаёт docs-export при переносе.
REFERENCE = {"index", "settings", "cli", "api", "failures", "changes"}
# Сайт публичный: в адресах на страницах — только учебные домены и известные публичные сайты.
PUBLIC_HOSTS = {"github.com", "semver.org", "developercert.org", "127.0.0.1", "localhost"}
# Публичный адрес проекта: во внешней документации — только он.
PUBLIC_REPO = "https://github.com/proapdex/git1c"
HOST = re.compile(r"\b(?:https?|tcp)://([^/\s:)`'\"]+)")
LINK = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)")


def _manifest_items(items, section=None):
    for item in items:
        if "page" in item:
            yield section, item
        else:
            yield from _manifest_items(item.get("items", []), item["section"])


site_only = pytest.mark.skipif(not (SITE / "site.json").exists(), reason="нет docs/site")


@pytest.fixture(scope="module")
def manifest():
    return json.loads((SITE / "site.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def pages(manifest):
    return {item["page"]: item for _, item in _manifest_items(manifest["items"])}


def _front_matter(text):
    assert text.startswith("---\n"), "нет front matter"
    head, body = text[4:].split("\n---\n", 1)
    fields = {}
    for line in head.splitlines():
        key, value = line.split(": ", 1)
        fields[key] = json.loads(value)
    return fields, body


def _prose(body):
    """Текст страницы без огороженных блоков кода и кода в строке."""
    lines, fenced = [], False
    for line in body.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            lines.append(re.sub(r"`[^`]*`", "", line))
    return "\n".join(lines)


@site_only
def test_site_manifest_structure(manifest, pages):
    assert manifest["schema"] == 1
    sections = [i for i in manifest["items"] if "section" in i]
    for sec in sections:
        assert sec.get("title"), sec["section"]
        if sec.get("generated"):
            assert sec["generated"] == "docs-export" and "items" not in sec, sec["section"]
        else:
            assert sec["items"], sec["section"]
    assert [s["section"] for s in sections if s.get("generated")] == ["reference"]
    ids = [item["page"] for _, item in _manifest_items(manifest["items"])]
    assert len(ids) == len(set(ids))
    for section, item in _manifest_items(manifest["items"]):
        assert item.get("title"), item["page"]
        if section:
            assert item["page"].startswith(f"{section}/"), item["page"]
        else:
            assert "/" not in item["page"], item["page"]
        assert all(r in pages for r in item.get("related", [])), item["page"]
        assert all((SCREENS_DIR / name).is_file() for name in item.get("screens", [])), item["page"]


@site_only
def test_site_pages_match_manifest(pages):
    files = {p.relative_to(PAGES_DIR).with_suffix("").as_posix() for p in PAGES_DIR.rglob("*.md")}
    assert files == set(pages)
    assert not (PAGES_DIR / "reference").exists(), "справку создаёт docs-export, в репозитории её нет"
    assert not [p for p in PAGES_DIR.rglob("*") if p.is_file() and p.suffix != ".md"]


@site_only
def test_site_front_matter(pages):
    for page, item in pages.items():
        fields, body = _front_matter((PAGES_DIR / f"{page}.md").read_text(encoding="utf-8"))
        assert fields["title"] == item["title"], page
        assert set(fields) <= {"title", "description"}, page
        assert not re.search(r"^# ", _prose(body), re.M), f"{page}: заголовок страницы — в title"


@site_only
def test_site_links_resolve(pages):
    used_screens = set()
    for page in pages:
        path = PAGES_DIR / f"{page}.md"
        for target in LINK.findall(path.read_text(encoding="utf-8")):
            if target.startswith(("https://", "http://", "mailto:")):
                continue
            target = target.split("#", 1)[0]
            resolved = (path.parent / target).resolve()
            if "assets/screens/" in target:
                assert resolved.is_file(), f"{page}: {target}"
                used_screens.add(resolved.name)
                continue
            assert target.endswith(".md"), f"{page}: {target} — ссылка на страницу ведёт на файл .md"
            rel = resolved.relative_to(PAGES_DIR).with_suffix("").as_posix()
            ok = rel in pages or (rel.startswith("reference/") and rel.split("/", 1)[1] in REFERENCE)
            assert ok, f"{page}: {target}"
    for item in pages.values():
        used_screens |= set(item.get("screens", []))
    if SCREENS_DIR.exists():
        assert {p.name for p in SCREENS_DIR.iterdir()} <= used_screens, "скриншот не используется"


@site_only
def test_site_pages_are_mdx_safe(pages):
    for page in pages:
        _, body = _front_matter((PAGES_DIR / f"{page}.md").read_text(encoding="utf-8"))
        prose = _prose(body)
        bad = re.findall(r"(?<!\\)[{}]|(?<!\\)<(?!br />|img )", prose)
        assert not bad, f"{page}: {bad} — экранируйте или возьмите в код"
        assert "<br>" not in prose, page


@site_only
def test_site_has_only_public_hosts():
    for path in SITE.rglob("*"):
        if path.is_file() and path.suffix in {".md", ".json"}:
            hosts = set(HOST.findall(path.read_text(encoding="utf-8").lower()))
            bad = [
                h
                for h in hosts
                if h not in PUBLIC_HOSTS
                and h != "example.com"
                and not h.endswith(".example.com")
                and "<" not in h
            ]
            assert not bad, f"{path.name}: {bad}"


def test_public_repo_address():
    """Ссылки на проект во внешней документации ведут на один адрес: PUBLIC_REPO[.git|/…]."""
    root = SITE.parent.parent
    files = [*SITE.rglob("*.md"), root / "README.md", root / "docs" / "operations.md"]
    own = re.compile(r"https?://(?:www\.)?github\.com/proapdex[^\s)`'\"]*", re.IGNORECASE)
    for path in files:
        if not path.is_file():
            continue
        for url in own.findall(path.read_text(encoding="utf-8")):
            assert url == PUBLIC_REPO + ".git" or url == PUBLIC_REPO or url.startswith(PUBLIC_REPO + "/"), (
                f"{path.name}: {url}"
            )
