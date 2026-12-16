#!/bin/sh
# Выполняет команду проверки в контейнере ОБРАЗ.
# Нужен для shell-раннера с Docker, где ключ image в .gitlab-ci.yml не действует.
# Если docker недоступен (например, раннер с исполнителем docker), команда выполняется
# в текущем окружении, то есть в образе из ключа image.
# Использование: sh ci/docker.sh ОБРАЗ КОМАНДА [АРГУМЕНТЫ...]
# DOCKER_RUN_ARGS — дополнительные аргументы docker run (например, --network), разбиваются по пробелам.
# GIT1C_TEST_PG_URL, если задана, передаётся в контейнер (тесты на PostgreSQL).
# set -f: разбиение по пробелам без подстановки имён файлов.
set -euf
image=$1
shift
if ! command -v docker >/dev/null 2>&1; then
	exec "$@"
fi
# safe.directory: владелец рабочего каталога и пользователь в контейнере различаются.
# Файлы возвращаются пользователю, запустившему скрипт; при запуске через sudo — исходному.
# shellcheck disable=SC2086
exec docker run --rm --entrypoint "" ${DOCKER_RUN_ARGS:-} \
	-e HOST_UID="${SUDO_UID:-$(id -u)}" -e HOST_GID="${SUDO_GID:-$(id -g)}" \
	-e GIT1C_TEST_PG_URL="${GIT1C_TEST_PG_URL:-}" \
	-e GIT_CONFIG_COUNT=1 -e GIT_CONFIG_KEY_0=safe.directory -e GIT_CONFIG_VALUE_0='*' \
	-v "$(pwd):/src" -w /src \
	"$image" "$@"
