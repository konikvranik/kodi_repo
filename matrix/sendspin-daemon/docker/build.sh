#!/bin/bash
# Builds sendspin-daemon: x86_64 (test bench, nativne) i arm64 (kiosk, cross).
# Kiosk zustava bez dev zavislosti - buildi se vzdy tady, v Dockeru.
#
# Pouziti: bash docker/build.sh        # obe architektury
set -euo pipefail

HERE=$(cd "$(dirname "$0")/.." && pwd)
LIB=${LIB:-/home/pvranik/priv/git/sendspin-cpp}
OUT=${OUT:-/tmp/sp-daemon}
mkdir -p "$OUT"

build_x86() {
  docker run --rm \
    -v "$LIB":/src-lib:ro -v "$HERE":/src:ro -v "$OUT":/out \
    debian:trixie bash -c '
set -euo pipefail
apt-get update -qq
apt-get install -y -qq git cmake g++ libasound2-dev >/dev/null
cmake -B /tmp/b -S /src -DSENDSPIN_CPP_DIR=/src-lib -DCMAKE_BUILD_TYPE=Release
make -C /tmp/b -j"$(nproc)"
cp --remove-destination /tmp/b/sendspin-daemon /out/sendspin-daemon-x86_64
echo X86_BUILD_OK'
}

build_arm64() {
  docker run --rm \
    -v "$LIB":/src-lib:ro -v "$HERE":/src:ro -v "$OUT":/out \
    -v "$HERE/docker/aarch64-toolchain.cmake":/toolchain.cmake:ro \
    debian:trixie bash -c '
set -euo pipefail
apt-get update -qq
apt-get install -y -qq git cmake g++-aarch64-linux-gnu file >/dev/null
dpkg --add-architecture arm64
apt-get update -qq
apt-get install -y -qq libasound2-dev:arm64 >/dev/null
cmake -B /tmp/b -S /src -DSENDSPIN_CPP_DIR=/src-lib \
  -DCMAKE_TOOLCHAIN_FILE=/toolchain.cmake \
  -DALSA_INCLUDE_DIR=/usr/include \
  -DALSA_LIBRARY=/usr/lib/aarch64-linux-gnu/libasound.so \
  -DCMAKE_BUILD_TYPE=Release
make -C /tmp/b -j"$(nproc)"
file /tmp/b/sendspin-daemon
cp --remove-destination /tmp/b/sendspin-daemon /out/sendspin-daemon-arm64
echo ARM64_BUILD_OK'
  if [ -d "$HERE/../service.sendspin.v3/resources/bin/aarch64" ]; then
    cp --remove-destination "$OUT/sendspin-daemon-arm64" "$HERE/../service.sendspin.v3/resources/bin/aarch64/sendspin-daemon"
  fi
}

build_addon_arm64() {
  # inputstream.sendspin.so pro kiosk (arm64, proti kodi-addons-dev:arm64)
  docker run --rm \
    -v "$(cd "$HERE/../inputstream.sendspin" && pwd)":/src:ro \
    -v "$OUT":/out \
    debian:trixie bash -c '
set -euo pipefail
apt-get update -qq
dpkg --add-architecture arm64
apt-get update -qq
apt-get install -y -qq cmake make g++-aarch64-linux-gnu file kodi-addons-dev:arm64 >/dev/null
cmake -B /tmp/ad -S /src \
  -DCMAKE_C_COMPILER=/usr/bin/aarch64-linux-gnu-gcc \
  -DCMAKE_CXX_COMPILER=/usr/bin/aarch64-linux-gnu-g++ \
  -DCMAKE_BUILD_TYPE=Release
make -C /tmp/ad -j"$(nproc)"
cp --remove-destination /tmp/ad/inputstream.sendspin.so /out/
(file /tmp/ad/inputstream.sendspin.so || true)
echo ADDON_ARM64_OK'
  cp --remove-destination "$OUT/inputstream.sendspin.so" "$HERE/../inputstream.sendspin/inputstream.sendspin.so"
}

case "${1:-all}" in
  x86) build_x86 ;;
  arm64) build_arm64 ;;
  addon) build_addon_arm64 ;;
  *) build_x86; build_arm64; build_addon_arm64 ;;
esac
