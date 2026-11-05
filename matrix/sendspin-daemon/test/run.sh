#!/bin/bash
# Kompletni test bench orchestrace (MA + Kodi + daemon v dockeru).
# Pouziti: bash test/run.sh
set -euo pipefail

HERE=$(cd "$(dirname "$0")/.." && pwd)
cd "$HERE"

echo "== 1. daemon binary (x86) =="
bash docker/build.sh x86

echo "== 2. snd-dummy =="
sudo -n modprobe snd-dummy 2>/dev/null || true
lsmod | grep -q snd_dummy || { echo "snd-dummy NENACTEN (sudo potreba)"; exit 1; }

echo "== 3. binary + addon do build kontextu =="
cp /tmp/sp-daemon/sendspin-daemon-x86_64 docker/daemon/
rsync -a --delete ../inputstream.sendspin/ docker/kodi/inputstream.sendspin/

echo "== 4. compose build+up =="
docker compose -f docker-compose.test.yml up -d --build

echo "== 5. cekam na MA API =="
for i in $(seq 1 60); do
  curl -s -o /dev/null http://localhost:18095 && break
  sleep 2
done
curl -s -o /dev/null http://localhost:18095 || { echo "MA nestartuje"; exit 1; }
echo "MA OK"

echo "== 6. bootstrap MA (provider, player, play) =="
python3 test/ma_bootstrap.py
