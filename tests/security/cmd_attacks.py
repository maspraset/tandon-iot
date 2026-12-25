"""Serangan perintah S-08 sampai S-11 terhadap node01. Dijalankan oleh edge/uji-keamanan.sh di dalam kontainer gateway.

Penyerang memakai akun `redteam` yang (hanya selama uji) boleh membaca dan menulis topik perintah, jadi ACL broker
sudah dianggap jebol. Yang diuji adalah lapisan berikutnya: MAC, nomor urut, nomor sesi, dan batas TTL di node.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.getcwd())
from gateway import BASE, env, load_key, make_client, next_seq, open_db, open_session, seal_cmd  # noqa: E402

NODE = "node01"
CMD = f"{BASE}/{NODE}/cmd"
db, key = open_db(), load_key(env("SESSION_KEY", "/run/secrets/cmd_session.key"))
acks, tele, status, taped = [], [], {}, []
fails = 0


def observe(_c, _u, m) -> None:
    kind, j = m.topic.split("/")[3], json.loads(m.payload)
    if kind == "ack":
        acks.append(j)
    elif kind == "telemetry":
        tele.append(j)
    elif kind == "status" and "sk" in j:
        status.update(j)


def client(cid: str, user: str, password: str, topics: list, on_message):
    c = make_client(cid, user, password, env("EDGE_CA", "/certs/ca.crt"))
    c.on_connect = lambda *_: c.subscribe(topics)
    c.on_message = on_message
    c.connect(env("EDGE_HOST", "mosquitto"), int(env("EDGE_PORT", "8883")), keepalive=15)
    c.loop_start()
    return c


def wait(cond, seconds: float):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def shoot(c, payload) -> dict:
    n = len(acks)
    c.publish(CMD, payload, qos=1)
    return acks[-1] if wait(lambda: len(acks) > n, 8) else {}


def legit(cmd: str, **args) -> str:
    """Perintah asli bertanda tangan sah, seperti yang dibuat gateway."""
    body = {"node": NODE, "boot": status["boot"], "seq": next_seq(db, NODE), "cmd": cmd, **args}
    return seal_cmd(open_session(key, NODE, status["boot"], status["sk"]), body)


def verdict(name: str, ok: bool, detail: str, good: str = "DITOLAK, sistem aman") -> None:
    global fails
    fails += not ok
    print(f"   hasil: {detail}\n   {name}: {good if ok else 'GAGAL'}\n", flush=True)


pengamat = client("gw01-pengamat", env("EDGE_USER", "gw01-edge"), env("EDGE_PASS", ""),
                  [(f"{BASE}/{NODE}/{k}", 1) for k in ("ack", "telemetry", "status")], observe)
red = client("redteam", "redteam", os.environ["REDTEAM_PW"], [(CMD, 1)], lambda _c, _u, m: taped.append(m.payload))
if not wait(lambda: status and tele, 20):
    sys.exit("GAGAL: node01 tidak mengirim telemetri. Jalankan Wokwi Node 1 dulu.")
if tele[-1]["lockout"] or tele[-1]["fault"] or tele[-1]["pump"] == "ON":
    sys.exit("GAGAL: pastikan pompa OFF, tidak ada lockout, dan jarak Node 1 sekitar 40 cm.")
print(f"node01 online, boot {status['boot']}, firmware {status.get('fw')}\n")

print("S-08  Perintah palsu: isi benar, tetapi ditandatangani kunci acak milik penyerang")
fake = {"node": NODE, "boot": status["boot"], "seq": 4000000000, "cmd": "pump", "state": "ON", "ttl_s": 10}
a = shoot(red, seal_cmd(os.urandom(32), fake))
verdict("S-08", a.get("reason") == "MAC_INVALID" and a.get("pump") == "OFF", json.dumps(a))

print("S-09  Replay: penyerang merekam perintah pompa ON yang sah, lalu mengirimnya lagi")
taped.clear()
a = shoot(pengamat, legit("pump", state="ON", ttl_s=3))
print(f"   perintah asli  : {a.get('result')}, pompa {a.get('pump')}")
wait(lambda: tele[-1]["pump"] == "ON", 5)
wait(lambda: tele[-1]["pump"] == "OFF", 15)
tape = taped[0] if taped else b"{}"
a = shoot(red, tape)
verdict("S-09", a.get("reason") == "REPLAY" and a.get("pump") == "OFF", json.dumps(a))

print("S-10  Replay lintas sesi: node dinyalakan ulang, lalu rekaman yang sama dikirim lagi")
old = status["boot"]
shoot(pengamat, legit("reboot"))
if wait(lambda: status["boot"] != old, 90):
    print(f"   boot lama {old}, boot baru {status['boot']}")
    time.sleep(3)
    a = shoot(red, tape)
    verdict("S-10", a.get("reason") == "STALE_BOOT" and a.get("pump") == "OFF", json.dumps(a))
else:
    verdict("S-10", False, "node01 tidak kembali online dalam 90 s")

print("S-11  Perintah sah dengan TTL 3.600 s: node harus memotongnya menjadi 10 s")
n = len(tele)
a = shoot(pengamat, legit("pump", state="ON", ttl_s=3600))
print(f"   ack: {json.dumps(a)}")


def off_at():
    seen_on = False
    for t in tele[n:]:
        seen_on |= t["pump"] == "ON"
        if seen_on and t["pump"] == "OFF":
            return t["up_ms"]
    return None


wait(off_at, 40)
off = off_at()
dur = (off - a.get("up_ms", 0)) / 1000 if off else -1
verdict("S-11", a.get("reason") == "TTL_CLAMPED" and 9 <= dur <= 11,
        f"pompa mati {dur:.1f} s setelah ack (waktu node)" if off else "pompa tidak mati dalam 40 s", "TTL DIPOTONG, sistem aman")
pengamat.loop_stop()
red.loop_stop()
sys.exit(fails > 0)
