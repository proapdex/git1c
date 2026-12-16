# Сборка консольной утилиты ctool1cd (https://github.com/e8tools/tool1cd) для Linux x86_64.
#
#   docker build --output type=local,dest=./bin tools/tool1cd
#
# Результат: ./bin/ctool1cd. Для запуска нужны библиотеки zlib, ICU и libstdc++
# той же или более новой версии, что в образе сборки.
FROM ubuntu:26.04 AS build

ARG TOOL1CD_REPO=https://github.com/e8tools/tool1cd.git
ARG TOOL1CD_REF=f4f4206ac423dd260f083c2c9725ae3cb188dc93

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      ca-certificates git cmake make g++ zlib1g-dev libicu-dev \
      libboost-filesystem-dev libboost-regex-dev libboost-iostreams-dev \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN git clone "$TOOL1CD_REPO" . && git checkout --detach "$TOOL1CD_REF"

# Boost 1.69+ не поставляет отдельную библиотеку boost_system (она только заголовочная),
# а статический runtime в сборке Linux не нужен.
RUN grep -rl "regex system)" --include=CMakeLists.txt . | xargs sed -i "s/regex system)/regex)/" \
 && sed -i "s/Boost_USE_STATIC_RUNTIME ON/Boost_USE_STATIC_RUNTIME OFF/" CMakeLists.txt \
 && cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DNOGUI=ON \
 && cmake --build build -j"$(nproc)" --target ctool1cd \
 && install -D build/bin/ctool1cd /out/ctool1cd

FROM scratch
COPY --from=build /out/ctool1cd /ctool1cd
