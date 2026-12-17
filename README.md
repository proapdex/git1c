# git1c

[![CI](https://github.com/proapdex/git1c/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/proapdex/git1c/actions/workflows/ci.yml)

git1c переносит историю хранилищ конфигураций 1С:Предприятия 8 в Git: одна версия хранилища — один коммит с автором, датой и комментарием исходной версии. Репозитории публикуются в GitLab, и с историей конфигурации можно работать обычными средствами Git: смотреть изменения, сравнивать версии, искать автора строки, собирать конфигурацию из нужной версии.

**Документация:** [proapdex.github.io/git1c](https://proapdex.github.io/git1c/)

## Что получается

Для каждой информационной базы в GitLab создаётся группа — проект 1С. В ней:

- репозиторий основной конфигурации и по репозиторию на каждое расширение — выгрузка в файлы XML, коммит на каждую версию хранилища;
- теги на метки хранилища и заметки об изменённых комментариях;
- ветки конфигураций поставщиков: доработки видны отдельно от типовой конфигурации;
- снимки — согласованные наборы версий конфигурации и расширений;
- проект `build`, который собирает cf и cfe из выбранного снимка.

## Как устроен перенос

```mermaid
flowchart LR
  storage["Хранилище 1С"] --> src["Источник версий: конфигуратор, tool1cd или файлы cf и cfe"]
  src -- "файл cf" --> ibcmd["ibcmd: выгрузка в XML (служебная файловая база)"]
  ibcmd -- "файлы XML" --> commit["Коммит"]
  commit -- "push" --> gitlab["GitLab"]
```

Сервис состоит из веб-интерфейса с REST API (`api`) и исполнителя заданий (`worker`). Хранилища, проекты 1С и подключения GitLab настраиваются в веб-интерфейсе, опрос хранилищ идёт по расписанию. Подробнее — [Как это работает](https://proapdex.github.io/git1c/concepts/).

## Возможности

- Три источника версий: конфигуратор (по сети или из каталога хранилища), tool1cd (копия каталога хранилища, без лицензии 1С) и файлы cf и cfe (проекты без хранилища).
- Основная конфигурация и расширения одной базы — в одной группе GitLab.
- Инкрементальная выгрузка: следующие версии выгружаются быстрее первой.
- Продолжение после сбоя без пропусков и дублей версий.
- Конфигурации поставщиков в отдельных ветках.
- Метрики OpenMetrics, проверки здоровья, `git1c doctor`.
- Установка в Docker Compose или обычной службой на Linux и Windows.

## Чего git1c не делает

- **Перенос только в одну сторону.** В хранилище 1С ничего не записывается, изменения из Git обратно в хранилище не переносятся.
- **История в GitLab не перезаписывается.** Ветки публикуются обычным `git push`, без принудительной перезаписи. Если ветку изменили не переносом, перенос останавливается и ждёт решения администратора.
- **Не заменяет хранилище** для захвата объектов и совместной разработки в конфигураторе.

## Установка

Архив развёртывания `git1c-X.Y.Z.tar.gz` и список образов — на [странице выпусков](https://github.com/proapdex/git1c/releases), образы `api` и `worker` — в `ghcr.io/proapdex/git1c`.

- [Быстрый старт](https://proapdex.github.io/git1c/get-started/): Docker Compose на одной машине и перенос первой версии из файла cf.
- [Установка](https://proapdex.github.io/git1c/install/): Docker Compose, внешний PostgreSQL, служба Linux, служба Windows, платформа 1С и tool1cd.
- [Требования](https://proapdex.github.io/git1c/requirements/): платформа 1С 8.3.18 или новее с утилитой `ibcmd`, GitLab, ресурсы, лицензии 1С, [проверенные версии](https://proapdex.github.io/git1c/requirements/compatibility/) и [ограничения](https://proapdex.github.io/git1c/requirements/limitations/).
- [Выпуски и совместимость](https://proapdex.github.io/git1c/releases/): нумерация версий и обновление. Изменения — в [CHANGELOG.md](CHANGELOG.md).

## Вопросы и участие

- Вопросы по установке и настройке — [Discussions](https://github.com/proapdex/git1c/discussions).
- Ошибки и предложения — [Issues](https://github.com/proapdex/git1c/issues), по шаблону.
- Уязвимости — только [закрытым сообщением](https://github.com/proapdex/git1c/security/advisories/new), см. [SECURITY.md](SECURITY.md).
- Изменения в коде — pull request по правилам [CONTRIBUTING.md](CONTRIBUTING.md). Участники следуют [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

## Разработка

```sh
uv venv && uv pip install -e '.[dev]'    # или: python -m venv .venv && pip install -e '.[dev]'
ruff format --check . && ruff check .
pytest                                   # модульные тесты; база сервиса — SQLite
GIT1C_TEST_PG_URL=postgresql+psycopg://postgres:postgres@localhost:5432/postgres pytest   # и PostgreSQL
```

Испытание на реальном хранилище (tool1cd + ibcmd):

```sh
GIT1C_IT_TOOL1CD=/path/ctool1cd GIT1C_IT_DEPOT=/path/1cv8ddb.1CD GIT1C_IT_IBCMD=/path/ibcmd \
  pytest -m integration
```

Проверки конвейера можно повторить локально в контейнерах (нужен Docker): тесты на SQLite и PostgreSQL 18.

```sh
PYTHON=3.13 sh ci/test.sh
```

Изменения — в [CHANGELOG.md](CHANGELOG.md).

Справку для сайта (переменные окружения, команды, REST API, виды сбоев) формирует код: `git1c docs-export <каталог>`.

## Лицензия

[Apache License 2.0](LICENSE) с условием [Commons Clause](https://commonsclause.com/) v1.0. Правообладатель — ООО "Проапдекс".

Разрешено использовать, изменять и распространять git1c, в том числе внутри коммерческих организаций. Запрещено продавать git1c, а также за плату предоставлять продукт или услугу, ценность которых полностью или в основном определяется функциональностью git1c, включая размещение, консультации и поддержку. Проект не является открытым программным обеспечением в смысле определения OSI. Юридическую силу имеет текст в файле [LICENSE](LICENSE).
