#!/bin/bash
# Ekspor data uji kinerja dari InfluxDB ke kinerja/*.csv. Pakai: bash ekspor-qos.sh MULAI_MS AKHIR_MS (dicetak oleh edge/uji-kinerja.sh)
cd "$(dirname "$0")"
URL=${INFLUX:-https://influx.prasetyo-tandon-app.duckdns.org}
T=$(awk '$1=="grafana-baca"{print $2}' influx-token.txt)                 # token baca saja, tidak pernah dicetak
[ -n "$T" ] && [ -n "$2" ] || { echo "Pakai: bash ekspor-qos.sh MULAI_MS AKHIR_MS"; exit 1; }
OUT=kinerja; mkdir -p $OUT
ambil() {   # berkas measurement kolom
  curl -sS --fail-with-body "$URL/api/v2/query?org=tandon" -H @<(printf 'Authorization: Token %s' "$T") \
    -H "Content-Type: application/vnd.flux" -H "Accept: application/csv" --data-binary "
from(bucket: \"tandon_live\")
  |> range(start: time(v: ${MULAI}000000), stop: time(v: ${AKHIR}000000))
  |> filter(fn: (r) => r._measurement == \"$2\")
  |> pivot(rowKey: [\"_time\"], columnKey: [\"_field\"], valueColumn: \"_value\")
  |> group()
  |> keep(columns: [$(printf '"%s",' $3 | sed 's/,$//')])
  |> sort(columns: [\"_time\"])" > $OUT/$1 || { echo "GAGAL $1:"; head -c 400 $OUT/$1; echo; exit 1; }
  echo "$1: $(grep -cE '^,[^,]*,[0-9]+,' $OUT/$1) baris"
}
MULAI=$1 AKHIR=$2
ambil telemetry.csv telemetry "_time node seq boot ts_ms t_nr up_ms held"
ambil command.csv command "_time node origin cmd state result reason latency_ms"
ambil nodered.csv nodered "_time write_ms write_n"
{ echo "== vm-cloud, sesudah pengukuran, $(TZ=Asia/Jakarta date '+%F %T')"; chronyc tracking; } > $OUT/jam-cloud.txt
echo "SELESAI: ~/tandon-iot/cloud/$OUT"
