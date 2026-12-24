#!/bin/bash
# Siapkan Node-RED di vm-cloud: kredensial broker, sertifikat CA EMQX, dan paket dashboard. Aman dijalankan ulang.
set -e
cd "$(dirname "$0")"
DASHBOARD=@flowfuse/node-red-dashboard@1.41.0

for f in .env docker-compose.yml emqx-ca.crt; do
  test -s "$f" || { echo "BELUM ADA: cloud/$f"; exit 1; }
done
if [ -s dashboard.env ]; then
  umask 077
  { grep -vE '^(CLOUD_HOST|DASH_USER|DASH_PASS)=|^$' .env; cat dashboard.env; } > .env.baru
  mv .env.baru .env
  rm dashboard.env
fi
for k in CLOUD_HOST DASH_USER DASH_PASS INFLUX_URL INFLUX_ORG INFLUX_BUCKET INFLUX_TOKEN; do
  grep -q "^$k=." .env || { echo "BELUM ADA nilai $k di cloud/.env"; exit 1; }
done
echo ".env: 7 nilai terisi"

chmod 644 emqx-ca.crt
if ! grep -q 'emqx-ca.crt' docker-compose.yml; then
  cp docker-compose.yml docker-compose.yml.lama
  sed -i 's#^\( *\)- nr-data:/data *$#&\n\1- ./emqx-ca.crt:/certs/emqx-ca.crt:ro#' docker-compose.yml
fi
grep -q 'emqx-ca.crt:/certs' docker-compose.yml || { echo "GAGAL menambah volume emqx-ca.crt ke docker-compose.yml"; exit 1; }
docker compose config -q
docker compose up -d nodered

echo "memasang $DASHBOARD (1-3 menit)..."
docker compose exec -T -w /data nodered npm install --no-audit --no-fund --loglevel=error "$DASHBOARD"
docker compose restart nodered

echo "menguji sambungan TLS ke EMQX dari kontainer..."
docker compose exec -T nodered node -e '
const s = require("tls").connect({host: process.env.CLOUD_HOST, port: 8883, servername: process.env.CLOUD_HOST,
  ca: require("fs").readFileSync("/certs/emqx-ca.crt"), timeout: 10000}, () => {
  console.log("sertifikat EMQX terverifikasi:", s.authorized, s.getProtocol()); s.end(); });
s.on("timeout", () => { console.log("GAGAL: waktu habis"); process.exit(1); });
s.on("error", e => { console.log("GAGAL:", e.message); process.exit(1); });'
echo "SELESAI. Buka editor Node-RED, impor flows.json, lalu Deploy."
