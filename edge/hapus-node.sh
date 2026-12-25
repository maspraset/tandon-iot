#!/bin/bash
# Hapus node percobaan dari sistem, contoh: bash hapus-node.sh node03. Hentikan dulu simulasinya di Wokwi.
# Kredensial, entri registri, dan status retained-nya dihapus. Data historisnya di InfluxDB tetap ada.
set -e
cd "$(dirname "$0")"
N=$1
[[ $N =~ ^node[0-9]{2}$ && $N != node01 && $N != node02 ]] || { echo "Pemakaian: bash hapus-node.sh node03"; exit 1; }

# 1. Kredensial di broker edge
docker run --rm -v "$PWD/mosquitto/config:/c" eclipse-mosquitto:2 mosquitto_passwd -D /c/passwd "$N" >/dev/null 2>&1 || true
sudo chown 1883:1883 mosquitto/config/passwd
sudo chmod 600 mosquitto/config/passwd
docker compose kill -s HUP mosquitto >/dev/null 2>&1
sed -i "/^$N /d" secrets/mqtt.txt
rm -f "../firmware/$N/secrets.h"

# 2. Status retained di kedua broker, lalu entri di basis data gateway
docker compose exec -T gateway python - "$N" <<'PY'
import sys
import time
from gateway import BASE, env, make_client, open_db
n, db = sys.argv[1], open_db()
c = make_client("gw01-hapus", env("EDGE_USER", "gw01-edge"), env("EDGE_PASS", ""), env("EDGE_CA", "/certs/ca.crt"))
c.connect(env("EDGE_HOST", "mosquitto"), int(env("EDGE_PORT", "8883")))
c.loop_start()
c.publish(f"{BASE}/{n}/status", b"", qos=1, retain=True).wait_for_publish(10)      # pesan kosong menghapus retained
db.execute("INSERT INTO outbox(topic, payload, retain) VALUES (?, '', 1)", (f"{BASE}/{n}/status",))
for t in ("registry", "cmdseq", "lastseq"):
    db.execute(f"DELETE FROM {t} WHERE node = ?", (n,))
db.commit()
for _ in range(30):
    if not db.execute("SELECT 1 FROM outbox WHERE topic = ? AND payload = ''", (f"{BASE}/{n}/status",)).fetchone():
        break
    time.sleep(1)
c.loop_stop()
PY

# 3. Gateway membaca ulang registri tanpa node itu
docker compose restart gateway >/dev/null 2>&1
sleep 6
echo "registri sekarang: $(docker compose exec -T gateway python -c "from gateway import open_db; print(', '.join(f'{r[0]} {r[1]}' for r in open_db().execute('SELECT node, status FROM registry ORDER BY node')))" </dev/null)"
grep -q "^$N " secrets/mqtt.txt && echo "GAGAL: kredensial $N masih ada" || echo "SELESAI: $N dihapus"
