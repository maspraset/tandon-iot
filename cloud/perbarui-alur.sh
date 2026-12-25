#!/bin/bash
# Salin isi node function dari node-red/flows.json ke alur yang sedang berjalan di Node-RED, tanpa impor ulang di editor.
set -e
cd "$(dirname "$0")"
docker compose exec -T nodered node -e '
const fs = require("fs"), berkas = "/data/flows.json", alur = JSON.parse(fs.readFileSync(berkas));
const baru = JSON.parse(fs.readFileSync(0)).filter(x => x.type === "function");
fs.copyFileSync(berkas, berkas + ".lama");
for (const b of baru) {
  const a = alur.filter(x => x.type === "function" && x.name === b.name);
  if (a.length !== 1) { console.log(`GAGAL: node "${b.name}" ditemukan ${a.length} kali, tidak ada yang diubah`); process.exit(1); }
  if (a[0].func.trim() !== b.func.trim()) { a[0].func = b.func; console.log("diperbarui:", b.name); }
}
fs.writeFileSync(berkas, JSON.stringify(alur, null, 4));' < node-red/flows.json
docker compose restart nodered
echo "menunggu data masuk..."; sleep 40
T=$(awk '$1=="grafana-baca"{print $2}' influx-token.txt)
N=$(curl -sS "${INFLUX:-https://influx.prasetyo-tandon-app.duckdns.org}/api/v2/query?org=tandon" -H @<(printf 'Authorization: Token %s' "$T") \
  -H "Content-Type: application/vnd.flux" -H "Accept: application/csv" --data-binary '
from(bucket: "tandon_live") |> range(start: -1m) |> filter(fn: (r) => r._field == "t_nr" or r._field == "write_ms") |> group(columns: ["_field"]) |> count()' | grep -cE '^,[^,]*,[0-9]+,')
[ "$N" -ge 2 ] && echo "SELESAI: alur baru sudah menulis ke InfluxDB" || echo "BELUM: data baru belum terlihat ($N dari 2). Pastikan Wokwi berjalan, lalu jalankan lagi."
