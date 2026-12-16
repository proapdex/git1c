import datetime as dt
from pathlib import Path

from defusedxml import ElementTree

from git1c.proc import read_text_auto
from git1c.sources.report import parse_report
from git1c.sources.tool1cd import TABLES, parse_tables, platform_version

FIXTURES = Path(__file__).parent / "fixtures"


def test_report_versions_and_fields():
    versions = parse_report(read_text_auto(FIXTURES / "report_ru.txt"))
    assert [v.number for v in versions] == [1, 2, 3, 4]
    v1, v2, v3, v4 = versions
    assert v1.user == "Иванов"
    assert v1.date == dt.datetime(2023, 7, 4, 9, 57, 17)
    assert v1.comment == "Создание хранилища конфигурации"
    assert v2.comment == "Исправление расчёта\n\n// задача 42\nВторая строка"
    assert v3.comment == ""
    assert v3.date == dt.datetime(2024, 3, 18, 23, 31, 35)
    assert v4.comment == "Без изменений объектов"
    assert v1.labels == ()
    assert [(lb.name, lb.comment) for lb in v2.labels] == [("1.0.1", "Выпуск 1.0.1\nдля заказчика")]
    assert [(lb.name, lb.comment) for lb in v3.labels] == [
        ("Релиз (тест)", "Первая"),
        ("без комментария", ""),
    ]


def test_report_crlf_and_bom_are_handled():
    text = read_text_auto(FIXTURES / "report_ru.txt")
    assert not text.startswith("﻿")
    assert parse_report(text.replace("\r\n", "\n")) == parse_report(text)


def _tables():
    return {t: ElementTree.parse(FIXTURES / "tool1cd" / f"{t}.xml").getroot() for t in TABLES}


def test_tool1cd_tables():
    versions = parse_tables(_tables())
    assert [v.number for v in versions] == [1, 2, 3]
    assert versions[0].user == "Иванов"
    assert versions[1].user == "Петров"
    assert [(lb.name, lb.comment, lb.user) for lb in versions[1].labels] == [
        ("Ранняя", "", "Иванов"),
        ("1.0.1", "Выпуск 1.0.1\nдля заказчика", "Петров"),
    ]
    assert versions[1].labels[1].date == dt.datetime(2023, 11, 12, 13, 0, 0)
    assert versions[1].comment == "Исправление расчёта\n\n// задача 42\nВторая строка"
    assert versions[0].platform == "8.3.22.1750"
    assert versions[2].platform == "8.3.27.1936"


def test_tool1cd_begin_filter():
    assert [v.number for v in parse_tables(_tables(), begin=2)] == [2, 3]


def test_report_and_tool1cd_agree_on_common_fields():
    rep = {v.number: v for v in parse_report(read_text_auto(FIXTURES / "report_ru.txt"))}
    for v in parse_tables(_tables()):
        r = rep[v.number]
        assert (r.user, r.date, r.comment) == (v.user, v.date, v.comment)


def test_platform_version():
    assert platform_version("00080003001b0790") == "8.3.27.1936"
    assert platform_version("") == ""
    assert platform_version("zz") == ""
