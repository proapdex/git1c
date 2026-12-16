"""Справка для сайта документации (ADR 0012): ``git1c docs-export <каталог>``.

Справка формируется из кода, чтобы не отставать от него: переменные окружения — из модели
``Settings``, REST API — из OpenAPI, виды сбоев — из ``failures.KINDS``, команды — из разбора
аргументов CLI, изменения — из раздела текущей версии ``CHANGELOG.md``. Страницы — Markdown
для Docusaurus (MDX): фигурные и угловые скобки вне кода экранируются. Вывод не зависит от
времени и окружения, поэтому повторный экспорт той же версии не меняет файлы.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from . import __version__
from .model import Git1cError

# Переменные, которые читает не модель Settings.
EXTRA_VARIABLES = [
    (
        "TMPDIR",
        "системный (в Docker Compose — `/data/tmp`)",
        "Временные файлы worker и платформы, в том числе cf версий. Каталог внутри каталога данных "
        "worker создаёт сам и при запуске удаляет из него остатки старше суток.",
    ),
]

RESPONSES = {
    "200": "успешно",
    "201": "создано",
    "202": "принято, задание поставлено в очередь",
    "204": "удалено, ответ без тела",
    "422": "ошибка в данных запроса",
}
PARAM_PLACES = {"path": "путь", "query": "запрос", "header": "заголовок", "cookie": "cookie"}


def export(out: Path, changelog: Path = Path("CHANGELOG.md"), version: str = __version__) -> list[Path]:
    """Пишет страницы справки в каталог ``out`` и возвращает пути записанных файлов."""
    changes = changes_page(_read_changelog(changelog), version)  # до записи: нет раздела — ошибка
    schema = openapi_schema()
    pages = {
        "_category_.json": json.dumps({"label": "Справка", "position": 90}, ensure_ascii=False, indent=2),
        "index.md": index_page(version),
        "settings.md": settings_page(),
        "cli.md": cli_page(),
        "api.md": api_page(schema),
        "openapi.json": json.dumps(schema, ensure_ascii=False, indent=2),
        "failures.md": failures_page(),
        "changes.md": changes,
    }
    written = []
    try:
        out.mkdir(parents=True, exist_ok=True)
        for name, page in pages.items():
            path = out / name
            path.write_text(page.rstrip("\n") + "\n", encoding="utf-8")
            written.append(path)
    except OSError as e:
        raise Git1cError(f"не удалось записать справку в {out}: {e.strerror}") from e
    return written


# --- Markdown ---


def _front(title: str, position: int, description: str) -> str:
    # Значения в кавычках JSON — допустимые строки YAML с любыми знаками.
    def q(value: str) -> str:
        return json.dumps(value, ensure_ascii=False)

    return f"---\ntitle: {q(title)}\nsidebar_position: {position}\ndescription: {q(description)}\n---\n\n"


_CODE = re.compile(r"(`+)(.+?)\1")


def text(value: str) -> str:
    """Текст для MDX: строки склеиваются, скобки ``{}<>`` вне кода экранируются."""
    value = " ".join(value.split())
    parts, pos = [], 0
    for m in _CODE.finditer(value):
        parts.append(_escape(value[pos : m.start()]))
        parts.append(m.group(0))
        pos = m.end()
    parts.append(_escape(value[pos:]))
    return "".join(parts)


def _escape(value: str) -> str:
    return re.sub(r"([\\{}<>])", r"\\\1", value)


def cell(value: str) -> str:
    """Текст ячейки таблицы: как ``text`` и вертикальная черта экранирована."""
    return text(value).replace("|", "\\|")


def code(value: str) -> str:
    """Код в строке; обратные кавычки внутри значения не встречаются в справке."""
    return f"`{value}`"


def table(header: list[str], rows: Iterable[list[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines) + "\n"


# --- страницы ---


def index_page(version: str) -> str:
    from .db.migrate import head_revision

    return (
        _front("Справка", 1, f"Справка git1c {version}: настройки, команды, REST API, виды сбоев")
        + f"Справка git1c {text(version)} сформирована из кода сервиса командой `git1c docs-export`.\n\n"
        + f"Ревизия схемы базы данных: {code(head_revision())}.\n\n"
        + "- [Переменные окружения](./settings.md)\n"
        + "- [Команды](./cli.md)\n"
        + "- [REST API](./api.md)\n"
        + "- [Виды сбоев](./failures.md)\n"
        + f"- [Изменения в {text(version)}](./changes.md)\n"
    )


def settings_page() -> str:
    from .settings import FILE_VARIABLES, Settings

    rows = []
    for name, field in Settings.model_fields.items():
        var = f"GIT1C_{name.upper()}"
        mark = " (файл)" if name.upper() in FILE_VARIABLES else ""
        rows.append(
            [
                code(var) + mark,
                _default(field.get_default(call_default_factory=True)),
                cell(field.description or ""),
            ]
        )
    rows += [[code(var), cell(default), cell(desc)] for var, default, desc in EXTRA_VARIABLES]
    return (
        _front("Переменные окружения", 2, "Настройки api и worker git1c")
        + "Сервис (api и worker) настраивается переменными окружения с префиксом `GIT1C_`. "
        "Значения, отмеченные «файл», можно передать файлом: переменная `GIT1C_<ИМЯ>_FILE` "
        "с путём к файлу имеет приоритет над `GIT1C_<ИМЯ>` (так передаются Docker secrets и "
        "файлы служб Windows). Неизвестная переменная с префиксом `GIT1C_` — ошибка запуска.\n\n"
        + table(["Переменная", "По умолчанию", "Описание"], rows)
    )


def _default(value: Any) -> str:
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    if value is None or value in ("", {}, []):
        return "—"
    if isinstance(value, bool):
        return code(str(value).lower())
    if hasattr(value, "value"):  # перечисление
        value = value.value
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return code(str(value))


def cli_page() -> str:
    from .cli import build_parser

    parser = build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    helps = {a.dest: a.help or "" for a in sub._choices_actions}
    parts = [
        _front("Команды", 3, "Команды git1c"),
        "Команды запускаются как `git1c <команда>` (в контейнере — `docker compose exec api git1c …`). "
        "Настройки берутся из переменных окружения, см. [переменные окружения](./settings.md). "
        "Код возврата: 0 — успешно, 2 — ошибка настроек, окружения или базы данных.\n\n",
    ]
    for name, command in sub.choices.items():
        args = [a for a in command._actions if not isinstance(a, argparse._HelpAction)]
        parts.append(f"## {name}\n\n{text(_sentence(helps[name]))}\n\n")
        parts.append(f"```\n{_synopsis(name, args)}\n```\n\n")
        if args:
            rows = [[code(_arg_name(a)), _arg_default(a), cell(a.help or "")] for a in args]
            parts.append(table(["Параметр", "По умолчанию", "Описание"], rows) + "\n")
    return "".join(parts)


def _sentence(value: str) -> str:
    return value[:1].upper() + value[1:] + ("" if value.endswith(".") else ".")


def _arg_name(action: argparse.Action) -> str:
    if not action.option_strings:
        return f"<{action.dest}>"
    if action.nargs == 0:
        return action.option_strings[0]
    return f"{action.option_strings[0]} <{action.dest}>"


def _arg_default(action: argparse.Action) -> str:
    if not action.option_strings:
        return "обязательный"
    if action.required:
        return "обязательный"
    return _default(None if action.nargs == 0 else action.default)


def _synopsis(name: str, args: list[argparse.Action]) -> str:
    words = ["git1c", name]
    for a in args:
        words.append(_arg_name(a) if a.required or not a.option_strings else f"[{_arg_name(a)}]")
    return " ".join(words)


def openapi_schema() -> dict:
    """Схема OpenAPI приложения; база данных не нужна."""
    from sqlalchemy import create_engine

    from .settings import Settings
    from .web.app import create_app

    settings = Settings(database_url=SecretStr("sqlite://"), secret_key=SecretStr("docs-export"))
    engine = create_engine("sqlite://")
    try:
        return create_app(settings, engine).openapi()
    finally:
        engine.dispose()


def api_page(schema: dict) -> str:
    tags = schema.get("tags", [])
    by_tag: dict[str, list[tuple[str, str, dict]]] = {t["name"]: [] for t in tags}
    for path, ops in schema["paths"].items():
        for method, op in ops.items():
            by_tag.setdefault(op["tags"][0], []).append((method.upper(), path, op))
    described = {t["name"]: t.get("description", "") for t in tags}
    titles = {t["name"]: t.get("x-displayName", t["name"]) for t in tags}
    parts = [
        _front("REST API", 4, "REST API git1c"),
        "REST API `/api/v1/…` принимает и возвращает JSON. Доступ — Basic (пользователь git1c) "
        "или токен `Authorization: Bearer` с правом `api` (раздел «Настройки → Токены API»). "
        "На работающем сервисе описание открывается по адресу "
        "`/api/docs`; схема OpenAPI этой версии — [openapi.json](./openapi.json).\n\n",
    ]
    for tag, ops in by_tag.items():
        parts.append(f"## {text(titles.get(tag, tag))}\n\n{text(described.get(tag, ''))}\n\n")
        for method, path, op in ops:
            parts.append(_operation(method, path, op))
    parts.append("## Схемы\n\n")
    for name, model in schema.get("components", {}).get("schemas", {}).items():
        parts.append(_schema(name, model))
    return "".join(parts)


def _operation(method: str, path: str, op: dict) -> str:
    out = [f"### {text(op.get('summary', ''))}\n\n", f"```\n{method} {path}\n```\n\n"]
    if op.get("description"):
        out.append(text(op["description"]) + "\n\n")
    params = op.get("parameters", [])
    if params:
        rows = [
            [
                code(p["name"]),
                PARAM_PLACES.get(p["in"], p["in"]),
                _type(p.get("schema", {})),
                "да" if p.get("required") else "нет",
                cell(p.get("description", "")),
            ]
            for p in params
        ]
        out.append(table(["Параметр", "Где", "Тип", "Обязательный", "Описание"], rows) + "\n")
    body = op.get("requestBody")
    if body:
        for media, content in body.get("content", {}).items():
            out.append(f"Тело запроса ({code(media)}): {_type(content.get('schema', {}))}.\n\n")
    rows = []
    for status, resp in op.get("responses", {}).items():
        schemas = [c.get("schema", {}) for c in resp.get("content", {}).values()]
        rows.append([code(status), RESPONSES.get(status, ""), _type(schemas[0]) if schemas else "—"])
    out.append(table(["Код", "Ответ", "Тело"], rows) + "\n")
    return "".join(out)


def _schema(name: str, model: dict) -> str:
    out = [f"### {text(name)}\n\n"]
    if model.get("description"):
        out.append(text(model["description"]) + "\n\n")
    props = model.get("properties", {})
    if props:
        required = set(model.get("required", []))
        header = ["Поле", "Тип", "Обязательное"]
        rows = [[code(f), _type(p), "да" if f in required else "нет"] for f, p in props.items()]
        if any(p.get("description") for p in props.values()):
            header.append("Описание")
            for row, prop in zip(rows, props.values(), strict=True):
                row.append(cell(prop.get("description", "")))
        out.append(table(header, rows) + "\n")
    elif model.get("enum"):
        out.append("Значения: " + ", ".join(code(str(v)) for v in model["enum"]) + ".\n\n")
    return "".join(out)


def _anchor(name: str) -> str:
    """Якорь заголовка схемы, как его строит Docusaurus (github-slugger): имена схем состоят из
    латиницы, цифр и подчёркиваний, поэтому якорь — имя в нижнем регистре."""
    return name.lower()


def _type(s: dict) -> str:
    if "$ref" in s:
        name = s["$ref"].rsplit("/", 1)[-1]
        return f"[{name}](#{_anchor(name)})"
    if "anyOf" in s or "oneOf" in s:
        variants = [_type(v) for v in s.get("anyOf", s.get("oneOf", []))]
        return " или ".join(dict.fromkeys(variants))
    if "allOf" in s and len(s["allOf"]) == 1:
        return _type(s["allOf"][0])
    if "enum" in s:
        return " или ".join(code(json.dumps(v, ensure_ascii=False)) for v in s["enum"])
    kind = s.get("type")
    if kind == "array":
        return "список " + _type(s.get("items", {}))
    if kind == "null":
        return code("null")
    if kind == "object":
        return "объект"
    if kind:
        fmt = s.get("format")
        return code(f"{kind} ({fmt})" if fmt else kind)
    return "любой"


def failures_page() -> str:
    from .failures import KINDS

    rows = [
        [code(k.key), cell(k.title), "да" if k.retryable else "нет", cell(k.hint)] for k in KINDS.values()
    ]
    return (
        _front("Виды сбоев", 5, "Виды сбоев заданий git1c и что делать")
        + "Вид сбоя задания показывается в интерфейсе вместо технического текста и записывается в "
        "поле `error_kind` задания (REST API `/api/v1/jobs`); полный текст ошибки — в `last_error`. "
        "Повторяемые ошибки повторяются с растущим интервалом (до часа), не более пяти попыток; "
        "затем задание завершается ошибкой, а следующий опрос по расписанию создаёт новое. "
        "Неповторяемые завершают задание сразу: повтор без изменения настроек не поможет.\n\n"
        + table(["Вид", "Название", "Повтор", "Что сделать"], rows)
    )


# --- изменения ---


def _read_changelog(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as e:
        raise Git1cError(f"не удалось прочитать файл изменений {path}: {e.strerror}") from e


def changelog_section(changelog: str, version: str) -> tuple[str, str]:
    """Заголовок и текст раздела версии ``## X.Y.Z — дата`` из CHANGELOG.md."""
    lines = changelog.splitlines()
    start = next(
        (i for i, line in enumerate(lines) if re.match(rf"^## {re.escape(version)}(\s|$)", line)), None
    )
    if start is None:
        raise Git1cError(f"в файле изменений нет раздела версии {version}")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return lines[start][3:].strip(), "\n".join(lines[start + 1 : end]).strip()


def changes_page(changelog: str, version: str) -> str:
    heading, body = changelog_section(changelog, version)
    out, fenced = [], False
    for line in body.splitlines():
        if line.startswith("```"):
            fenced = not fenced
            out.append(line)
        elif fenced:
            out.append(line)
        elif line.startswith("### "):
            out.append("## " + line[4:])
        else:
            out.append(_line(line))
    return (
        _front(f"Изменения в {version}", 6, f"Что изменилось в git1c {version}")
        + f"Выпуск {text(heading)}.\n\n"
        + "\n".join(out)
        + "\n"
    )


def _line(line: str) -> str:
    """Строка Markdown: экранирование вне кода с сохранением отступа и разметки списка."""
    stripped = line.lstrip()
    if not stripped:
        return ""
    indent = line[: len(line) - len(stripped)]
    prefix = re.match(r"^([-*+] |\d+\. )?", stripped).group(0)
    return indent + prefix + text(stripped[len(prefix) :])
