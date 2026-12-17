#!/bin/sh
# Описание релиза из CHANGELOG.md → release-notes.md.
# С одной версией — её раздел «## <версия>» без заголовка. С прошлым опубликованным выпуском —
# разделы всех версий после него до указанной, каждый со своим заголовком: так в описание
# публичного выпуска попадают изменения промежуточных выпусков, которые не публиковались.
# Без раздела — ошибка: релиз не выходит без описания изменений.
# Использование: sh ci/notes.sh 1.2.3 [1.2.0]
set -eu
VERSION=${1:?укажите версию}
PREVIOUS=${2:-}
awk -v v="$VERSION" -v p="$PREVIOUS" '
	/^## / {
		if ($2 == v) { on = 1; found = 1; if (p != "") { print } next }
		if (on && p == "") { on = 0 }
		if (on && $2 == p) { on = 0; stop = 1 }
		if (on) { print }
		next
	}
	on { print }
	END {
		if (!found) exit 2
		if (p != "" && !stop) exit 3
	}
' CHANGELOG.md > release-notes.tmp && rc=0 || rc=$?
sed -e '/./,$!d' release-notes.tmp > release-notes.md
rm -f release-notes.tmp
if [ "$rc" = 3 ]; then
	echo "В CHANGELOG.md нет раздела прошлого выпуска «## $PREVIOUS» после «## $VERSION»" >&2
	exit 1
fi
if [ "$rc" != 0 ] || ! grep -q '[^[:space:]]' release-notes.md; then
	echo "В CHANGELOG.md нет раздела «## $VERSION»: опишите изменения и поставьте тег заново" >&2
	exit 1
fi
