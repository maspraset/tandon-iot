#!/bin/bash
# T-14: putuskan uplink gateway ke EMQX 5 menit, pulihkan, putuskan 60 menit, pulihkan. Catatan: uji-t14.log
#   mulai   : sudo -v && nohup bash uji-t14.sh > uji-t14.log 2>&1 &
#   berhenti: pkill -f uji-t14.sh      (uplink otomatis dipulihkan)
cd "$(dirname "$0")"
IF=$(ip route show default | awk '{print $5; exit}')
RULE=(DOCKER-USER -o "$IF" -p tcp --dport 8883 -j DROP)              # hanya lalu lintas keluar ke broker cloud
buka() { while sudo iptables -D "${RULE[@]}" 2>/dev/null; do :; done; }
trap 'buka; exit' INT TERM; trap buka EXIT
catat() { echo "$(TZ=Asia/Jakarta date '+%F %T')  $*"; }
antrean() { docker compose exec -T gateway python -c "import sqlite3; print(sqlite3.connect('/data/gateway.db').execute('SELECT count(*) FROM outbox').fetchone()[0])" </dev/null; }

MULAI=$(( ($(date +%s) - 60) * 1000 ))
for MENIT in ${*:-5 60}; do
  catat "antrean awal $(antrean) pesan"
  sudo iptables -I "${RULE[@]}" || { catat "GAGAL memasang aturan iptables"; exit 1; }
  catat "uplink DIPUTUS selama $MENIT menit"
  sleep $((MENIT * 60))
  catat "antrean sebelum dipulihkan $(antrean) pesan"
  buka; T=$(date +%s)
  catat "uplink DIPULIHKAN"
  for _ in $(seq 180); do sleep 5; Q=$(antrean); [ "${Q:-9}" -le 1 ] && break; done
  catat "antrean $Q pesan, $(( $(date +%s) - T )) s setelah dipulihkan"
  sleep 60
done
AKHIR=$(( $(date +%s) * 1000 ))
catat "SELESAI"
echo "Bukti seq    : https://punygrotto2315.grafana.net/d/tandon-bukti-uji?from=$MULAI&to=$AKHIR&kiosk"
echo "Bukti antrean: https://punygrotto2315.grafana.net/d/tandon-riwayat-live?from=$MULAI&to=$AKHIR&kiosk"
