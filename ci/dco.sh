#!/bin/sh
# Проверка DCO (Developer Certificate of Origin) для merge request: в каждом коммите, кроме
# слияний, есть строка Signed-off-by с почтой автора коммита (git commit -s).
# Выполняется в CI merge request: нужен CI_MERGE_REQUEST_DIFF_BASE_SHA и полная история.
# Использование: sh ci/dco.sh [БАЗА]
set -eu
BASE=${1:-${CI_MERGE_REQUEST_DIFF_BASE_SHA:?нет CI_MERGE_REQUEST_DIFF_BASE_SHA: проверка выполняется для merge request}}

bad=0
for commit in $(git rev-list --no-merges "$BASE..HEAD"); do
	email=$(git log -1 --format='%ae' "$commit" | tr '[:upper:]' '[:lower:]')
	if ! git log -1 --format='%(trailers:key=Signed-off-by,valueonly)' "$commit" \
		| tr '[:upper:]' '[:lower:]' | grep -qF "<$email>"; then
		echo "коммит $(git log -1 --format='%h %s' "$commit"): нет Signed-off-by с почтой автора <$email>" >&2
		bad=1
	fi
done
if [ "$bad" -ne 0 ]; then
	echo "Подпишите коммиты: git commit -s, для существующих — git rebase --signoff $BASE" >&2
	exit 1
fi
echo "DCO: все коммиты подписаны"
