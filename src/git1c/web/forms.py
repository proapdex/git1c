"""Формы веб-интерфейса: описание полей, разбор отправленных значений, тексты ошибок.

Значения формы проверяются теми же схемами, что и REST API (через :mod:`.service`).
Здесь только перевод между HTML-формой и словарём изменений:

- пустое необязательное поле — ``None`` (или значение ``empty`` поля);
- флажок, которого нет в форме, — ``False``;
- пустое поле секрета не меняет секрет; удаление — отдельным флажком ``<имя>__clear``;
- заблокированные поля (перенос уже начат) не отправляются и не меняются.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from .service import ValidationFailed

Options = Iterable[tuple[Any, str]]


@dataclasses.dataclass
class Field:
    name: str
    label: str
    kind: str = "text"  # text, number, select, radio, checkbox, password, textarea
    help: str = ""
    required: bool = False
    options: Options | Callable[[], Options] = ()
    empty: Any = None  # значение пустого поля
    show_if: tuple[str, tuple[str, ...]] | None = None  # показать при значении другого поля
    mono: bool = False
    datalist: str | None = None  # id списка подсказок
    autocomplete: str = "off"
    width: str = ""  # "short" — узкое поле
    mask: str = ""  # "version" — ввод версии платформы Число.Число.Число.Число
    # Обязательно, когда поле показано (show_if): подпись «необязательно» не выводится,
    # проверку делает схема (например, обязательные поля источника версий).
    shown_required: bool = False

    def choices(self) -> list[tuple[str, str]]:
        opts = self.options() if callable(self.options) else self.options
        return [("" if v is None else str(v), label) for v, label in opts]


@dataclasses.dataclass
class Section:
    title: str
    fields: list[Field]
    help: str = ""


@dataclasses.dataclass
class Form:
    """Состояние формы для шаблона."""

    sections: list[Section]
    values: dict[str, Any] = dataclasses.field(default_factory=dict)
    errors: dict[str, str] = dataclasses.field(default_factory=dict)
    summary: list[str] = dataclasses.field(default_factory=list)
    locked: dict[str, str] = dataclasses.field(default_factory=dict)  # поле → почему нельзя менять
    secrets_set: dict[str, bool] = dataclasses.field(default_factory=dict)

    def fields(self) -> list[Field]:
        return [f for s in self.sections for f in s.fields]

    def field(self, name: str) -> Field | None:
        return next((f for f in self.fields() if f.name == name), None)

    def value(self, name: str) -> str:
        v = self.values.get(name)
        if v is None:
            return ""
        if isinstance(v, bool):
            return "true" if v else ""
        return str(v)

    def checked(self, name: str) -> bool:
        return bool(self.values.get(name))

    def has_errors(self) -> bool:
        return bool(self.errors or self.summary)

    def error_links(self) -> list[tuple[str, str, str]]:
        """(id поля, подпись, текст) для сводки ошибок."""
        result = []
        for f in self.fields():
            if f.name in self.errors:
                result.append((f"f-{f.name}", f.label, self.errors[f.name]))
        return result

    def fail(self, exc: ValidationFailed) -> None:
        for err in exc.details:
            loc = [p for p in err.get("loc", ()) if isinstance(p, str)]
            name = loc[0] if loc else None
            text = message(err)
            if name and self.field(name) is not None and name not in self.errors:
                self.errors[name] = text
            elif not name or self.field(name) is None:
                self.summary.append(text)


def parse(form: Mapping[str, Any], spec: Form) -> dict[str, Any]:
    """Словарь изменений из отправленной формы."""
    result: dict[str, Any] = {}
    for f in spec.fields():
        if f.name in spec.locked:
            continue
        if f.kind == "checkbox":
            result[f.name] = f.name in form and form.get(f.name) not in ("", "false", "0")
            continue
        raw = form.get(f.name)
        text = raw.strip() if isinstance(raw, str) else ""
        if f.kind == "password":
            if form.get(f"{f.name}__clear"):
                result[f.name] = None
            elif raw:
                result[f.name] = raw  # пароль не обрезается
            continue
        result[f.name] = text if text else f.empty
    return result


def keep(form: Mapping[str, Any], spec: Form) -> dict[str, Any]:
    """Введённые значения для повторного показа формы с ошибками (без паролей)."""
    values = {}
    for f in spec.fields():
        if f.kind == "password":
            continue
        if f.kind == "checkbox":
            values[f.name] = f.name in form
        else:
            values[f.name] = form.get(f.name, "")
    return values


def require(spec: Form, values: Mapping[str, Any], names: Mapping[str, str]) -> None:
    """Обязательные поля, которые схема проверяет только вместе (например, по источнику)."""
    for name in names:
        if name in spec.locked:
            continue
        if values.get(name) in (None, "") and name not in spec.errors:
            spec.errors[name] = "Заполните поле"


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def message(err: Mapping[str, Any]) -> str:
    """Текст ошибки поля по-русски: что не так и как исправить."""
    kind = err.get("type", "")
    ctx = err.get("ctx") or {}
    if kind == "missing":
        return "Заполните поле"
    if kind == "string_too_short":
        n = ctx.get("min_length", 1)
        return "Заполните поле" if n <= 1 else f"Не короче {n} символов"
    if kind == "string_too_long":
        return f"Не длиннее {ctx.get('max_length')} символов"
    if kind in ("int_parsing", "int_type", "int_from_float"):
        return "Введите целое число"
    if kind == "greater_than_equal":
        return f"Введите число не меньше {ctx.get('ge')}"
    if kind == "less_than_equal":
        return f"Введите число не больше {ctx.get('le')}"
    if kind.startswith("url"):
        return "Введите адрес вида https://gitlab.example.com"
    if kind == "literal_error":
        return "Выберите значение из списка"
    if kind in ("bool_parsing", "bool_type"):
        return "Выберите да или нет"
    if kind in ("string_type", "none_required") or kind.endswith("_type"):
        return "Заполните поле"
    text = str(err.get("msg", "")).removeprefix("Value error, ")
    return _cap(text) or "Проверьте значение"
