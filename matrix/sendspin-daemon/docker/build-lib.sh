#!/bin/bash
# Cross-compiluje sendspin-cpp knihovnu pro arm64 (kiosk Pi5) v x86 Dockeru.
# Zadna emulace - nativni x86 rychlost, toolchain aarch64-linux-gnu.
# Vystup: /tmp/sp-arm64/ (build tree + report). Kiosk zustava bez dev zavislosti.
#
# Pouziti: bash docker/build-lib.sh
set -euo pipefail

SRC=${SRC:-/home/pvranik/priv/git/sendspin-cpp}
OUT=${OUT:-/tmp/sp-arm64}

mkdir -p "$OUT"

docker run --rm \
  -v "$SRC":/src:ro \
  -v "$OUT":/out \
  debian:trixie \
  bash -c '
set -euo pipefail
apt-get update -qq
apt-get install -y -qq git cmake g++-aarch64-linux-gnu file >/dev/null

cat > /tmp/aarch64-toolchain.cmake <<EOF
set(CMAKE_SYSTEM_NAME Linux)
set(CMAKE_SYSTEM_PROCESSOR aarch64)
set(CMAKE_C_COMPILER   /usr/bin/aarch64-linux-gnu-gcc)
set(CMAKE_CXX_COMPILER /usr/bin/aarch64-linux-gnu-g++)
set(CMAKE_FIND_ROOT_PATH /usr/aarch64-linux-gnu)
set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)
set(CMAKE_FIND_ROOT_PATH_MODE_LIBRARY ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_INCLUDE ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE ONLY)
set(QEMU_EXECVE_ROOT_PATH "")
EOF

cmake -B /tmp/b -S /src \
  -DCMAKE_TOOLCHAIN_FILE=/tmp/aarch64-toolchain.cmake \
  -DBUILD_EXAMPLES=ON \
  -DSENDSPIN_BUILD_TESTS=OFF \
  -DSENDSPIN_ENABLE_SOURCE=OFF \
  -DSENDSPIN_ENABLE_COLOR=OFF \
  -DCMAKE_BUILD_TYPE=Release

make -C /tmp/b -j"$(nproc)"

{
  echo "=== CROSS BUILD REPORT ==="
  date -u
  file /tmp/b/examples/basic_client/basic_client || true
  find /tmp/b -name "*.a" -size +10k | head -20
  echo "=== OK ==="
} | tee /out/BUILD_REPORT.txt

cp -a /tmp/b /out/build-tree
'
