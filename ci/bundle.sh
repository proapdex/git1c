#!/bin/sh
# Архив развёртывания для машины сервиса: файлы Compose с готовыми образами из registry,
# пример настроек и документация. Исходный код и сборка на машине не нужны.
# В compose.yaml из архива убраны разделы build, образы по умолчанию — опубликованные
# этой версией (переопределяются GIT1C_IMAGE, GIT1C_WORKER_IMAGE, GIT1C_TAG в .env).
# Архив распаковывается в каталог git1c/; .env, secrets/ и compose.override.yaml в архив
# не входят, поэтому обновление — распаковка архива новой версии поверх прежней.
# Использование: sh ci/bundle.sh 1.2.3 registry.example.com/group/git1c
# Результат: dist/git1c-<версия>.tar.gz.
set -eu
VERSION=${1:?укажите версию}
PREFIX=${2:?укажите адрес образов, например registry.example.com/group/git1c}
OUT=dist/bundle/git1c

rm -rf dist/bundle
mkdir -p "$OUT/docs"

# Разделы build: строка «build:» и все следующие строки с большим отступом.
awk '
	skip && match($0, /^ */) && RLENGTH > indent && $0 !~ /^ *$/ { next }
	{ skip = 0 }
	/^ *build:$/ { skip = 1; match($0, /^ */); indent = RLENGTH; next }
	{ print }
' compose.yaml |
	sed -e "s|\${GIT1C_IMAGE:-git1c-api}|\${GIT1C_IMAGE:-$PREFIX/api}|" \
		-e "s|\${GIT1C_WORKER_IMAGE:-git1c-worker}|\${GIT1C_WORKER_IMAGE:-$PREFIX/worker}|" \
		-e "s|\${GIT1C_TAG:-local}|\${GIT1C_TAG:-$VERSION}|g" > "$OUT/compose.yaml"
if grep -q 'build:\|:-local}\|git1c-api}\|git1c-worker}' "$OUT/compose.yaml"; then
	echo "compose.yaml: не удалось подставить образы registry" >&2
	exit 1
fi

cp compose.external-db.yaml compose.external-db-require.yaml compose.override.example.yaml .env.example \
	README.md CHANGELOG.md LICENSE "$OUT/"
cp docs/operations.md "$OUT/docs/"
printf '%s\n' "$VERSION" > "$OUT/VERSION"

tar -czf "dist/git1c-$VERSION.tar.gz" -C dist/bundle git1c
rm -rf dist/bundle
echo "архив dist/git1c-$VERSION.tar.gz"
