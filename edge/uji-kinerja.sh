#!/bin/bash
# Tahap D: uji kinerja. Bagian 1 perlu Anda (sekitar 7 menit), sisanya berjalan sendiri (sekitar 65 menit).
#   mulai   : nohup bash uji-kinerja.sh > uji-kinerja.log 2>&1 & tail -f uji-kinerja.log
#   berhenti: pkill -f uji-kinerja.sh      (gangguan jaringan dan interval otomatis dikembalikan)
# Hasil di kinerja/: skenario.csv, pesan-edge.csv, overhead.pcap, jam.txt, netem.txt, hmac.txt
cd "$(dirname "$0")"
OUT=kinerja; mkdir -p $OUT
IF=${IF:-$(ip route show default | awk '{print $5; exit}')}
N_MIN=${N_MIN:-320}                                                  # pesan per node; 10 pertama dibuang saat analisis
catat() { echo "$(TZ=Asia/Jakarta date '+%F %T')  $*"; }
ms() { date +%s%3N; }
alat() { docker compose exec -T gateway python tools/uji_kinerja.py "$@" </dev/null; }
jam() { { echo "== vm-edge, $1 pengukuran, $(TZ=Asia/Jakarta date '+%F %T')"; chronyc tracking; } >> $OUT/jam.txt; }
baris() { awk -F, -v t="$1" -v n="$2" -v j="$3" 'NR>1 && $1>=t && $2==n && $3==j' $OUT/pesan-edge.csv | wc -l; }
info() { awk -F, -v t="$1" -v i="$2" 'NR>1 && $1>=t && $11==i' $OUT/pesan-edge.csv | wc -l; }
pesan() { awk -F, -v t="$1" -v n="$2" 'NR>1 && $1>=t && $2==n && $3=="telemetry" && !s[$6","$7]++{c++} END{print c+0}' $OUT/pesan-edge.csv; }
netem_off() { sudo tc qdisc del dev "$IF" root netem 2>/dev/null; }
beres() {
  trap - EXIT INT TERM
  netem_off; sudo pkill -f "[t]cpdump.*overhead.pcap" 2>/dev/null
  alat interval 5000; alat skenario normal; alat selesai
}
trap 'catat "DIHENTIKAN"; beres; exit 1' INT TERM; trap beres EXIT

# ---------- Pemeriksaan awal ----------
command -v tcpdump >/dev/null || sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq tcpdump >/dev/null
sudo modprobe sch_netem 2>/dev/null || { catat "memasang modul netem..."; sudo apt-get update -qq; sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "linux-modules-extra-$(uname -r)" >/dev/null; sudo modprobe sch_netem; } ||
  { catat "GAGAL: modul sch_netem tidak tersedia"; exit 1; }
sudo iptables -S DOCKER-USER | grep -q -- "--dport 8883 -j DROP" && { catat "GAGAL: uplink masih diputus oleh uji T-14"; exit 1; }
alat cek || { catat "GAGAL: perbaiki dulu, lalu jalankan lagi"; exit 1; }
rm -f "${OUT:?}"/*; jam sebelum; alat hmac | tee $OUT/hmac.txt
echo "nama,interval_ms,mulai_ms,akhir_ms" > $OUT/skenario.csv
alat rekam > $OUT/pesan-edge.csv & sleep 3

# ---------- Bagian 1: ukuran pesan dan latensi aktuasi ----------
sudo tcpdump -Z root -i "$IF" -U -w $OUT/overhead.pcap port 8883 2>/dev/null & sleep 2
T0=$(ms); catat "BAGIAN 1. Broker dinyalakan ulang agar jabat tangan TLS ikut terekam"
docker compose restart mosquitto >/dev/null 2>&1
for _ in $(seq 60); do sleep 2; [ "$(baris "$T0" node01 telemetry)" -gt 0 ] && [ "$(baris "$T0" node02 telemetry)" -gt 0 ] && break; done
alat interval 5000 || { catat "GAGAL: node tidak menjawab"; exit 1; }
catat "kedua node tersambung lagi"
echo
echo "   TUGAS 1: di Wokwi Node 1, geser jarak HC-SR04 dari 40 ke 90 cm, tunggu 3 detik, lalu kembalikan ke 40 cm."
echo
for _ in $(seq 300); do sleep 1; [ "$(info "$T0" recovered)" -gt 0 ] && break; done
[ "$(info "$T0" recovered)" -gt 0 ] && catat "event kerja kering dan pulih diterima" || catat "PERINGATAN: event belum diterima, dilanjutkan"
A0=$(ms)
echo
echo "   TUGAS 2: buka dashboard kendali > Kendali > Uji kinerja, lalu klik Mulai uji (100 perintah, sekitar 5 menit)."
echo
for _ in $(seq 600); do sleep 1; [ "$(baris "$A0" node01 ack)" -gt 0 ] && break; done
[ "$(baris "$A0" node01 ack)" -gt 0 ] || { catat "GAGAL: tidak ada perintah dalam 10 menit"; exit 1; }
catat "uji aktuasi berjalan"
L=-1; while N=$(baris "$A0" node01 ack); [ "$N" -ne "$L" ]; do L=$N; sleep 15; done   # selesai bila 15 s tanpa ack baru
echo "aktuasi,5000,$A0,$(ms)" >> $OUT/skenario.csv
catat "uji aktuasi selesai: $N ack diterima dari node01 (termasuk perpanjangan lease)"
sudo pkill -f "[t]cpdump.*overhead.pcap"
echo
echo "   Tugas Anda selesai. Biarkan kedua jendela Wokwi terbuka; jendela SSH ini boleh ditutup."
echo

# ---------- Bagian 2: empat skenario telemetri ----------
skenario() {   # nama interval_ms menit
  alat interval "$2" || { sleep 20; alat interval "$2"; } || catat "PERINGATAN: interval $2 ms belum diterima kedua node"
  alat skenario "$1"; sleep 5
  local t a b; t=$(ms); catat "skenario $1, interval $2 ms, mulai"
  for i in $(seq $(( $3 * 12 ))); do                                 # paling lama $3 menit; simulasi lambat butuh lebih lama
    sleep 5; a=$(pesan "$t" node01); b=$(pesan "$t" node02)
    [ "$a" -ge "$N_MIN" ] && [ "$b" -ge "$N_MIN" ] && break
    [ $((i % 60)) -eq 0 ] && catat "  ... node01 $a, node02 $b dari $N_MIN pesan"
  done
  echo "$1,$2,$t,$(ms)" >> $OUT/skenario.csv
  catat "skenario $1 selesai: node01 $a pesan, node02 $b pesan"
}
skenario normal 5000 ${M1:-55}
skenario resolusi_tinggi 1000 ${M2:-15}
skenario stres 200 ${M3:-6}
alat interval 5000 >/dev/null; sleep ${JEDA:-30}
sudo systemd-run --quiet --on-active=70m --unit=hapus-netem-$$ tc qdisc del dev "$IF" root netem     # pengaman bila skrip terhenti
sudo tc qdisc add dev "$IF" root netem delay 100ms loss 5% || { catat "GAGAL memasang netem"; exit 1; }
skenario terganggu 5000 ${M4:-55}
{ echo "\$ tc -s qdisc show dev $IF"; tc -s qdisc show dev "$IF"; } | tee $OUT/netem.txt
netem_off; catat "netem dilepas"
sleep 10; jam sesudah
beres
catat "SELESAI"
echo "Jalankan di vm-cloud:"
echo "bash ~/tandon-iot/cloud/ekspor-qos.sh $T0 $(ms)"
