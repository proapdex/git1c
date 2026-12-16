#!/bin/sh
# Тесты на SQLite и PostgreSQL 18. PostgreSQL запускается в отдельном контейнере в общей
# сети Docker с контейнером тестов и удаляется по завершении.
# Без docker (раннер с исполнителем docker) тесты выполняются только на SQLite;
# для PostgreSQL задайте GIT1C_TEST_PG_URL (например, через services в .gitlab-ci.yml).
# Использование: PYTHON=3.13 sh ci/test.sh
set -eu
image="python:${PYTHON:-3.13}"
if ! command -v docker >/dev/null 2>&1; then
	exec sh ci/python.sh pytest -q
fi
name="git1c-ci-${CI_JOB_ID:-$$}"
cleanup() {
	docker rm -f "$name-pg" >/dev/null 2>&1 || true
	docker network rm "$name" >/dev/null 2>&1 || true
}
trap cleanup EXIT
docker network create "$name" >/dev/null
docker run -d --name "$name-pg" --network "$name" -e POSTGRES_PASSWORD=postgres "${PG_IMAGE:-postgres:18}" >/dev/null
i=0
until docker exec "$name-pg" pg_isready -q -U postgres -h 127.0.0.1; do
	i=$((i + 1))
	if [ "$i" -ge 60 ]; then
		echo "PostgreSQL не запустился за 60 с" >&2
		exit 1
	fi
	sleep 1
done
GIT1C_TEST_PG_URL="postgresql+psycopg://postgres:postgres@$name-pg:5432/postgres" \
	DOCKER_RUN_ARGS="--network $name" \
	sh ci/docker.sh "$image" sh ci/python.sh pytest -q
