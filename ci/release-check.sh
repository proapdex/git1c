#!/bin/sh
# Проверки тега выпуска до создания релиза:
# - формат vX.Y.Z (SemVer без суффиксов и ведущих нулей);
# - коммит тега входит в основную ветку;
# - версия в коде (src/git1c/__init__.py) совпадает с тегом;
# - в CHANGELOG.md есть раздел версии (он станет описанием релиза).
# Выполняется в CI: нужны CI_COMMIT_TAG, CI_COMMIT_SHA, CI_DEFAULT_BRANCH.
# Использование: sh ci/release-check.sh
set -eu
TAG=${CI_COMMIT_TAG:?нет CI_COMMIT_TAG: проверка выполняется для тега}
BRANCH=${CI_DEFAULT_BRANCH:-main}
fail() {
	echo "$*" >&2
	exit 1
}

echo "$TAG" | grep -Eq '^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$' \
	|| fail "Тег $TAG не в формате vX.Y.Z: удалите его и поставьте тег вида v1.2.3"
VERSION=${TAG#v}

CODE=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' src/git1c/__init__.py)
[ "$CODE" = "$VERSION" ] \
	|| fail "Тег $TAG, а в src/git1c/__init__.py версия ${CODE:-не найдена}: версия меняется в MR chore/release-$VERSION"

git fetch --quiet origin "+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH"
git merge-base --is-ancestor "${CI_COMMIT_SHA:-HEAD}" "origin/$BRANCH" \
	|| fail "Коммит тега $TAG не входит в ветку $BRANCH: тег ставится на коммит $BRANCH"

sh ci/notes.sh "$VERSION"
echo "тег $TAG: формат, ветка $BRANCH, версия в коде и CHANGELOG — в порядке"
