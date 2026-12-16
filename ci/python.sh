#!/bin/sh
# Готовит окружение Python в контейнере и выполняет команду:
# git (нужен тестам), виртуальное окружение с зависимостями разработки.
# CI использует полный образ python:X.Y: git в нём уже есть, и задания не зависят от
# зеркал Debian. apt-get — только для образов без git (например, python:X.Y-slim).
# Созданные файлы возвращаются владельцу рабочего каталога (HOST_UID из ci/docker.sh).
# Использование: sh ci/python.sh КОМАНДА [АРГУМЕНТЫ...]
set -eu
restore_owner() {
	if [ -n "${HOST_UID:-}" ]; then
		chown -R "$HOST_UID:${HOST_GID:-$HOST_UID}" . || true
	fi
}
trap restore_owner EXIT
if ! command -v git >/dev/null 2>&1; then
	apt-get update -qq
	apt-get install -y -qq --no-install-recommends git >/dev/null
fi
python -m venv /tmp/venv
/tmp/venv/bin/pip install -q -e '.[dev]'
PATH="/tmp/venv/bin:$PATH" "$@"
