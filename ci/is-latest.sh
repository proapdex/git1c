#!/bin/sh
# Печатает yes, если версия — самая старшая среди тегов vX.Y.Z репозитория origin (вместе с ней
# самой), иначе no. По ней ставятся тег образов latest и отметка Latest у релиза: выпуск,
# собранный позже более новой версии (перезапуск, пропущенный тег), их не перехватывает.
# Использование: sh ci/is-latest.sh 1.2.3
set -eu
VERSION=${1:?укажите версию}
top=$(
	{
		git ls-remote --tags --refs origin 'refs/tags/v*' |
			sed -n 's|.*refs/tags/v\([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)$|\1|p'
		echo "$VERSION"
	} | sort -t. -k1,1n -k2,2n -k3,3n | tail -n 1
)
if [ "$top" = "$VERSION" ]; then echo yes; else echo no; fi
