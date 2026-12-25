#!/bin/bash
# Uji keamanan broker edge dan EMQX dari internet: S-01, S-02, S-03, S-04, S-06.
# Perlu: mosquitto-clients, openssl, NODE01_PW (password node01), CA_CRT (isi sertifikat CA broker, tidak rahasia).
# Setiap uji lulus bila serangan DITOLAK. S-04 memerlukan kedua node Wokwi berjalan.
EDGE=${EDGE_HOST:-prasetyo-tandon-edge.duckdns.org} PORT=${EDGE_PORT:-8883}
EMQX=${EMQX_HOST:-m1616f7f.aka.ap-southeast-1.emqxsl.com}
W=$(mktemp -d)
printf '%s\n' "$CA_CRT" > "$W/ca.crt"
openssl x509 -in "$W/ca.crt" -noout -subject || { echo "CA_CRT kosong atau rusak"; exit 1; }
[ -n "$NODE01_PW" ] || { echo "NODE01_PW kosong"; exit 1; }
fails=0
judul() { echo; echo "== $*"; }
hasil() { if [ "$2" = 0 ]; then echo "$1 LULUS: $3"; else echo "$1 GAGAL: $3"; fails=$((fails + 1)); fi; }
pub() { timeout 20 mosquitto_pub -h "$EDGE" -p "$PORT" "$@" 2>&1; }
node=(-u node01 -P "$NODE01_PW")

judul "Pembanding: node01 dengan password dan sertifikat yang benar"
O=$(pub --cafile "$W/ca.crt" "${node[@]}" -i uji-ok -V mqttv5 -q 1 -t tandon/gw01/node01/ping -m '{"us":1}'); R=$?; echo "${O:-diterima}"
hasil "Pembanding" "$R" "koneksi yang sah harus diterima"
[ "$R" = 0 ] || { echo; echo "BERHENTI: node01 sendiri tidak bisa masuk, jadi uji lain tidak bermakna. Periksa isi secret NODE01_PW dan broker edge."; exit 1; }

judul "S-01  Koneksi anonim"
O=$(pub --cafile "$W/ca.crt" -i uji-s01 -t test -m x); R=$?; echo "$O"
hasil S-01 "$([ $R -ne 0 ] && grep -qi "not authori[sz]ed" <<<"$O"; echo $?)" "broker menolak koneksi tanpa akun"

judul "S-02a  Password salah ke broker edge"
O=$(pub --cafile "$W/ca.crt" -i uji-s02 -u node01 -P salah -t test -m x); R=$?; echo "$O"
hasil S-02a "$([ $R -ne 0 ] && grep -qi "not authori[sz]ed" <<<"$O"; echo $?)" "broker edge menolak password yang salah"

judul "S-02b  Password salah ke EMQX"
O=$(timeout 20 mosquitto_pub -h "$EMQX" -p 8883 --capath /etc/ssl/certs -i uji-s02b -u dashboard -P salah -t test -m x 2>&1); R=$?; echo "$O"
hasil S-02b "$([ $R -ne 0 ] && grep -qi "not authori[sz]ed\|bad user name" <<<"$O"; echo $?)" "EMQX menolak password yang salah"

judul "S-03  node01 menulis ke topik telemetri node02"
O=$(pub --cafile "$W/ca.crt" "${node[@]}" -i uji-s03 -V mqttv5 -q 1 -d -t tandon/gw01/node02/telemetry -m '{"level_pct":99}'); echo "$O"
hasil S-03 "$(grep -q "PUBACK (Mid: 1, RC:135)" <<<"$O"; echo $?)" "publish lintas topik ditolak ACL"

judul "S-04  node01 berlangganan semua topik selama 30 s, termasuk perintah untuk node02"
timeout 40 mosquitto_sub -h "$EDGE" -p "$PORT" --cafile "$W/ca.crt" "${node[@]}" -i uji-s04 -d -W 30 \
  -t tandon/gw01/node02/cmd -t 'tandon/gw01/#' -F 'PESAN %t (%l byte)' > "$W/sub.txt" 2>&1 &
for _ in 1 2 3; do                                                    # gateway membalas setiap ping ke node01/pong
  sleep 6; pub --cafile "$W/ca.crt" "${node[@]}" -i uji-s04b -V mqttv5 -q 1 -t tandon/gw01/node01/ping -m '{"us":1}'
done
wait
grep -Ei "SUBSCRIBE|error|refused|disconnect" "$W/sub.txt"
echo "pesan yang diterima, per topik:"; grep '^PESAN' "$W/sub.txt" | awk '{print $2}' | sort | uniq -c
SENDIRI=$(grep -c '^PESAN tandon/gw01/node01/' "$W/sub.txt"); LAIN=$(grep '^PESAN' "$W/sub.txt" | grep -vc 'tandon/gw01/node01/')
hasil S-04 "$([ "$SENDIRI" -gt 0 ] && [ "$LAIN" -eq 0 ]; echo $?)" "$SENDIRI pesan milik node01 sendiri, $LAIN pesan milik node lain atau gateway"
[ "$SENDIRI" -gt 0 ] || echo "      Tidak ada balasan pong: periksa apakah kontainer gateway di vm-edge berjalan."

judul "S-06a  Sertifikat CA yang salah"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj "/CN=CA palsu" -keyout "$W/x.key" -out "$W/palsu.crt" 2>/dev/null
O=$(pub --cafile "$W/palsu.crt" "${node[@]}" -i uji-s06a -d -t test -m x); R=$?; echo "$O"
hasil S-06a "$([ $R -ne 0 ] && grep -qi "certificate verify failed\|TLS" <<<"$O"; echo $?)" "klien menolak broker yang sertifikatnya bukan dari CA kita"

judul "S-06b  Alamat IP, bukan nama domain di sertifikat"
IP=${EDGE_IP:-$(getent ahostsv4 "$EDGE" | awk '{print $1; exit}')}; echo "IP broker: $IP"
O=$(timeout 20 mosquitto_pub -h "$IP" -p "$PORT" --cafile "$W/ca.crt" "${node[@]}" -i uji-s06b -d -t test -m x 2>&1); R=$?; echo "$O"
hasil S-06b "$([ $R -ne 0 ] && grep -qi "host name verification failed\|certificate verify failed\|TLS" <<<"$O"; echo $?)" "klien menolak karena nama host tidak cocok"

echo; [ $fails -eq 0 ] && echo "SEMUA UJI LULUS" || echo "$fails UJI GAGAL"
exit $fails
