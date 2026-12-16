# syntax=docker/dockerfile:1
# Образы git1c: цель api (веб-интерфейс, REST API, метрики, миграции) и worker (перенос).
#   docker build --target api -t git1c-api .
#   docker build --target worker -t git1c-worker .

FROM python:3.13-slim-trixie AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip wheel --no-cache-dir --wheel-dir /wheels .

FROM python:3.13-slim-trixie AS api
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    GIT1C_DATA_DIR=/data \
    GIT1C_API_HOST=0.0.0.0 \
    GIT1C_API_PORT=8080
RUN useradd --system --uid 10001 --create-home --home-dir /home/git1c git1c \
 && mkdir -p /data /drop && chown git1c:git1c /data /drop
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
USER git1c
WORKDIR /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(urllib.request.urlopen('http://127.0.0.1:8080/health/live', timeout=4).status != 200)"]
CMD ["git1c", "api"]

# tool1cd собирается на той же базе, что и worker: библиотеки ICU и Boost совпадают.
FROM python:3.13-slim-trixie AS tool1cd
ARG TOOL1CD_REPO=https://github.com/e8tools/tool1cd.git
ARG TOOL1CD_REF=f4f4206ac423dd260f083c2c9725ae3cb188dc93
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates git cmake make g++ zlib1g-dev libicu-dev \
      libboost-filesystem-dev libboost-regex-dev libboost-iostreams-dev \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN git clone "$TOOL1CD_REPO" . && git checkout --detach "$TOOL1CD_REF"
# Boost 1.69+ не поставляет отдельную библиотеку boost_system, статический runtime не нужен.
RUN grep -rl "regex system)" --include=CMakeLists.txt . | xargs sed -i "s/regex system)/regex)/" \
 && sed -i "s/Boost_USE_STATIC_RUNTIME ON/Boost_USE_STATIC_RUNTIME OFF/" CMakeLists.txt \
 && cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DNOGUI=ON \
 && cmake --build build -j"$(nproc)" --target ctool1cd \
 && install -D build/bin/ctool1cd /out/ctool1cd

FROM api AS worker
USER root
# Git и Git LFS; библиотеки tool1cd; зависимости платформы 1С (ibcmd, конфигуратор без дисплея
# через xvfb), русская локаль. Сама платформа в образ не входит: каталог /opt/1cv8 подключается
# томом только для чтения.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      git git-lfs ca-certificates \
      libicu76 zlib1g libboost-filesystem1.83.0 libboost-regex1.83.0 libboost-iostreams1.83.0 \
      libgtk-3-0t64 libwebkit2gtk-4.1-0 libglu1-mesa xvfb xauth fontconfig fonts-dejavu-core locales \
 && sed -i 's/# ru_RU.UTF-8/ru_RU.UTF-8/' /etc/locale.gen && locale-gen \
 && rm -rf /var/lib/apt/lists/*
COPY --from=tool1cd /out/ctool1cd /usr/local/bin/ctool1cd
ENV LANG=ru_RU.UTF-8 \
    GIT1C_TOOL1CD=/usr/local/bin/ctool1cd \
    GIT1C_PLATFORMS_DIR=/opt/1cv8 \
    GIT1C_DISPLAY_WRAPPER="xvfb-run -a" \
    GIT1C_PLATFORM_ENV='{"LD_PRELOAD": "/lib/x86_64-linux-gnu/libgcc_s.so.1"}'
USER git1c
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s CMD ["git1c", "worker", "--check"]
CMD ["git1c", "worker"]
