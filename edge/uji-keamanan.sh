#!/bin/bash
# Uji keamanan S-07 sampai S-11 di vm-edge, sekitar 2 menit. Kedua node harus berjalan, mode MANUAL, pompa OFF.
# Pakai: bash uji-keamanan.sh
cd "$(dirname "$0")"
mkdir -p sadap
IF=${IF:-$(ip route show default | awk '{print $5; exit}')}
CFG=mosquitto/config
hup() { docker compose kill -s HUP mosquitto >/dev/null 2>&1; sleep 1; }
beres() {
  trap - EXIT INT TERM
  docker rm -f sadap1883 >/dev/null 2>&1; sudo pkill -f "[t]cpdump.*sniff_" 2>/dev/null
  if sudo test -f $CFG/acl.conf.asli; then
    sudo mv $CFG/acl.conf.asli $CFG/acl.conf; sudo mv $CFG/passwd.asli $CFG/passwd; hup
    sudo grep -q redteam $CFG/acl.conf $CFG/passwd && echo "PERINGATAN: akun redteam belum terhapus" || echo "akun redteam sudah dihapus"
  fi
}
trap 'beres; exit 1' INT TERM; trap beres EXIT
command -v tcpdump >/dev/null || sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq tcpdump >/dev/null

echo "== S-07  Penyadapan: lalu lintas node di port 8883 dibanding MQTT tanpa TLS (hanya di dalam VM)"
# Broker pembanding terpisah, hanya mendengar 127.0.0.1; broker asli dan port 1883 publik tidak disentuh
docker run --rm -d --name sadap1883 --network host eclipse-mosquitto:2 sh -c \
  'printf "listener 1883 127.0.0.1\nallow_anonymous true\n" > /tmp/m.conf; exec mosquitto -c /tmp/m.conf' >/dev/null
sleep 2
sudo tcpdump -Z root -i "$IF" -U -w sadap/sniff_8883.pcap port 8883 2>/dev/null &
sudo tcpdump -Z root -i lo -U -w sadap/sniff_1883.pcap port 1883 2>/dev/null &
sleep 2
for i in 1 2 3; do
  docker exec sadap1883 mosquitto_pub -h 127.0.0.1 -t tandon/gw01/node01/telemetry \
    -m "{\"seq\":$i,\"boot\":1,\"level_pct\":60.0,\"pump_a\":3.00,\"pump\":\"OFF\"}"
done
sleep 15
sudo pkill -f "[t]cpdump.*sniff_"; docker rm -f sadap1883 >/dev/null 2>&1; sleep 1
for p in 1883 8883; do
  echo "   port $p: $(sudo tcpdump -r sadap/sniff_$p.pcap 2>/dev/null | wc -l) paket, tulisan \"level_pct\" terbaca $(sudo grep -a -o level_pct sadap/sniff_$p.pcap | wc -l) kali"
done
echo

echo "== S-08 sampai S-11  Serangan perintah dengan akun redteam"
sudo cp -p $CFG/acl.conf $CFG/acl.conf.asli; sudo cp -p $CFG/passwd $CFG/passwd.asli
PW=$(openssl rand -hex 12)
docker run --rm -v "$PWD/$CFG:/c" eclipse-mosquitto:2 mosquitto_passwd -b /c/passwd redteam "$PW" 2>/dev/null
printf '\nuser redteam\ntopic readwrite tandon/gw01/+/cmd\n' | sudo tee -a $CFG/acl.conf >/dev/null
sudo chown --reference=$CFG/passwd.asli $CFG/passwd; sudo chmod --reference=$CFG/passwd.asli $CFG/passwd; hup
docker compose exec -T -e REDTEAM_PW="$PW" gateway python - < ../tests/security/cmd_attacks.py && H="SEMUA SERANGAN DITOLAK" || H="ADA YANG GAGAL, kirim gambar ini"
beres
echo "$H"
