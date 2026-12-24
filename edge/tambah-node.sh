#!/bin/bash
# Buat kredensial node baru, contoh: bash tambah-node.sh node03. Konfigurasi dan node lain tidak berubah.
# Node baru tetap berstatus pending sampai disetujui di halaman Registri. Aman dijalankan ulang.
set -e
cd "$(dirname "$0")"
N=$1
[[ $N =~ ^node[0-9]{2}$ ]] || { echo "Pemakaian: bash tambah-node.sh node03"; exit 1; }
umask 077
P=$(awk -v u="$N" '$1==u{print $2}' secrets/mqtt.txt)
if [ -z "$P" ]; then P=$(openssl rand -hex 12); echo "$N $P" >> secrets/mqtt.txt; fi

docker run --rm -v "$PWD/mosquitto/config:/c" eclipse-mosquitto:2 mosquitto_passwd -b /c/passwd "$N" "$P"
sudo chown 1883:1883 mosquitto/config/passwd
sudo chmod 600 mosquitto/config/passwd
docker compose kill -s HUP mosquitto                                 # baca ulang passwd tanpa memutus node lain

mkdir -p "../firmware/$N"
sed -e "s/^\(#define NODE_ID  *\)\"node02\"/\1\"$N\"/" -e "s/^\(#define MQTT_PASS  *\)\".*\"/\1\"$P\"/" \
    -e "s/topik node02 sendiri/topik $N sendiri/" ../firmware/node02/secrets.h > "../firmware/$N/secrets.h"
grep -q "NODE_ID .*\"$N\"" "../firmware/$N/secrets.h" && grep -q "$P" "../firmware/$N/secrets.h" || { echo "GAGAL membuat secrets.h"; exit 1; }
echo "SELESAI: kredensial $N dibuat, berkasnya firmware/$N/secrets.h"
