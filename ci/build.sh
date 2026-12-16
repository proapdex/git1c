#!/bin/sh
# Сборка выпуска: образы api и worker в Container Registry проекта и архив развёртывания в dist/.
# Теги образов — версия (1.2.3) и latest; latest — только у самой старшей версии (ci/is-latest.sh,
# LATEST=yes|no переопределяет). Дайджесты — в dist/images.txt и в журнале задания.
# Выполняется в CI на раннере с Docker: нужны CI_REGISTRY, CI_REGISTRY_IMAGE, CI_REGISTRY_USER,
# CI_REGISTRY_PASSWORD, CI_COMMIT_SHA. IMAGE_SOURCE — адрес исходного кода для метки образа
# (по нему GitHub связывает пакет с репозиторием), необязательна.
# Использование: sh ci/build.sh 1.2.3
set -eu
VERSION=${1:?укажите версию}

LATEST=${LATEST:-$(sh ci/is-latest.sh "$VERSION")}
echo "latest: $LATEST"

rm -rf dist
mkdir -p dist

# Учётные данные registry не остаются на раннере и при ошибке сборки.
trap 'docker logout "$CI_REGISTRY" > /dev/null 2>&1 || true' EXIT
echo "$CI_REGISTRY_PASSWORD" | docker login -u "$CI_REGISTRY_USER" --password-stdin "$CI_REGISTRY"
for target in api worker; do
	image="$CI_REGISTRY_IMAGE/$target"
	docker build --pull --target "$target" \
		--label "org.opencontainers.image.version=$VERSION" \
		--label "org.opencontainers.image.revision=$CI_COMMIT_SHA" \
		${IMAGE_SOURCE:+--label "org.opencontainers.image.source=$IMAGE_SOURCE"} \
		-t "$image:$VERSION" .
	docker push "$image:$VERSION"
	if [ "$LATEST" = yes ]; then
		docker tag "$image:$VERSION" "$image:latest"
		docker push "$image:latest"
	fi
	digest=$(docker inspect --format '{{index .RepoDigests 0}}' "$image:$VERSION")
	case "$digest" in *@sha256:*) ;; *) echo "не удалось получить дайджест $image" >&2; exit 1 ;; esac
	echo "$digest" | tee -a dist/images.txt
	# Локальная копия раннеру не нужна; слои базовых образов остаются в кэше.
	docker image rm "$image:$VERSION" > /dev/null
	[ "$LATEST" != yes ] || docker image rm "$image:latest" > /dev/null
done

sh ci/bundle.sh "$VERSION" "$CI_REGISTRY_IMAGE"
(cd dist && sha256sum -- * > SHA256SUMS && cat SHA256SUMS)
