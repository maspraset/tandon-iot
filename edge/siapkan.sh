#!/bin/bash
# Buat edge/.env, secrets.h kedua node, dan dashboard.env untuk vm-cloud dari berkas rahasia di vm-edge. Aman dijalankan ulang.
set -e
cd "$(dirname "$0")"
EDGE=prasetyo-tandon-edge.duckdns.org
EMQX=m1616f7f.aka.ap-southeast-1.emqxsl.com
pw() { awk -v u="$1" '$1==u{print $2}' "$2"; }

for f in secrets/mqtt.txt secrets/emqx.txt secrets/emqx-ca.crt mosquitto/certs/ca.crt; do
  sudo test -s "$f" || { echo "BELUM ADA: $f"; exit 1; }
done

umask 077
# kunci privat ini tidak pernah keluar dari vm-edge; node hanya memegang kunci publiknya
[ -s secrets/cmd_session.key ] || openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out secrets/cmd_session.key 2>/dev/null

cat > .env <<ENV
EDGE_PASS=$(pw gw01-edge secrets/mqtt.txt)
CLOUD_HOST=$EMQX
CLOUD_PASS=$(pw gw01-uplink secrets/emqx.txt)
APPROVED_NODES=node01,node02
ENV

# hanya akun "dashboard" yang dibawa ke vm-cloud, bukan seluruh emqx.txt
mkdir -p secrets/untuk-cloud
cat > secrets/untuk-cloud/dashboard.env <<ENV
CLOUD_HOST=$EMQX
DASH_USER=dashboard
DASH_PASS=$(pw dashboard secrets/emqx.txt)
ENV
sudo cat secrets/emqx-ca.crt > secrets/untuk-cloud/emqx-ca.crt

CA=$(sudo cat mosquitto/certs/ca.crt)
PUB=$(openssl pkey -in secrets/cmd_session.key -pubout)
for n in node01 node02; do
  mkdir -p "../firmware/$n"
  cat > "../firmware/$n/secrets.h" <<H
// Dibuat oleh edge/siapkan.sh. Kredensial demo node, hanya berlaku untuk topik $n sendiri.
#pragma once
#define NODE_ID   "$n"
#define MQTT_HOST "$EDGE"
#define MQTT_PASS "$(pw $n secrets/mqtt.txt)"
const char CA_CERT[] = R"PEM($CA
)PEM";
const char GW_PUBKEY_PEM[] = R"PEM($PUB
)PEM";
H
  echo "firmware/$n/secrets.h: $(grep -c 'BEGIN' "../firmware/$n/secrets.h") blok kunci, password $(pw $n secrets/mqtt.txt | tr -d "\n" | wc -c) karakter"
done
echo ".env: $(grep -c '=.' .env) dari 4 nilai terisi"
echo "secrets/untuk-cloud/: $(grep -c '=.' secrets/untuk-cloud/dashboard.env) dari 3 nilai terisi, $(grep -c BEGIN secrets/untuk-cloud/emqx-ca.crt) sertifikat CA"
