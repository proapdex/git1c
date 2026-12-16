#!/bin/sh
# Описание релиза: раздел «## <версия>» из CHANGELOG.md → release-notes.md.
# Без раздела — ошибка: релиз не выходит без описания изменений.
# Использование: sh ci/notes.sh 1.2.3
set -eu
VERSION=${1:?укажите версию}
awk -v v="$VERSION" '
	/^## / { on = ($2 == v); next }
	on { print }
' CHANGELOG.md | sed -e '/./,$!d' > release-notes.md
if ! grep -q '[^[:space:]]' release-notes.md; then
	echo "В CHANGELOG.md нет раздела «## $VERSION»: опишите изменения и поставьте тег заново" >&2
	exit 1
fi
