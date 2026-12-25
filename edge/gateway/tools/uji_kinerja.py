"""Alat bantu edge/uji-kinerja.sh. Dijalankan di dalam kontainer gateway, memakai broker dan basis data gateway.

  cek             apakah sistem siap diuji (mode MANUAL, kedua node online)
  rekam           catat setiap pesan node di broker edge ke stdout (CSV), sampai kunci 'ukur' dihapus
  selesai         hentikan perekam
  interval MS     kirim set_interval ke kedua node dan tunggu ack
  skenario NAMA   beri tahu Node-RED nama skenario lewat outbox gateway
  hmac            waktu pembuatan HMAC perintah di gateway
"""
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.getcwd())
from gateway import BASE, env, load_key, make_client, next_seq, open_db, open_session, seal_cmd  # noqa: E402

NODES = ("node01", "node02")
now_ms = lambda: time.time_ns() // 1_000_000                                       # noqa: E731


def connect(client_id: str, on_message, topics) -> "object":
    c = make_client(client_id, env("EDGE_USER", "gw01-edge"), env("EDGE_PASS", ""), env("EDGE_CA", "/certs/ca.crt"))
    c.on_connect = lambda *_: c.subscribe(topics)      # langganan dipasang ulang setelah broker dinyalakan ulang
    c.on_message = on_message
    c.reconnect_delay_set(1, 2)
    c.connect(env("EDGE_HOST", "mosquitto"), int(env("EDGE_PORT", "8883")), keepalive=15)
    c.loop_start()
    return c


def cek(db) -> None:
    online, row = {}, db.execute("SELECT v FROM kv WHERE k = 'mode'").fetchone()
    c = connect("gw01-cek", lambda _c, _u, m: online.update({m.topic.split("/")[2]: json.loads(m.payload)}),
                [(f"{BASE}/+/status", 1)])
    time.sleep(2)
    c.loop_stop()
    salah = [] if (row or ["MANUAL"])[0] == "MANUAL" else ["mode harus MANUAL"]
    salah += [f"{n} tidak online" for n in NODES if online.get(n, {}).get("state") != "online"]
    print("; ".join(salah) or "siap: " + ", ".join(f"{n} fw {online[n].get('fw')}" for n in NODES))
    sys.exit(bool(salah))


def rekam(db) -> None:
    token = str(now_ms())
    db.execute("INSERT OR REPLACE INTO kv VALUES ('ukur', ?)", (token,))
    db.commit()

    def on_message(_c, _u, m) -> None:
        t, (node, kind), j = now_ms(), m.topic.split("/")[2:4], {}
        if m.retain and kind != "status":
            return
        if kind == "telemetry":
            j = json.loads(m.payload)
            up = json.dumps({**j, "gw": "gw01", "t_gw": t}, separators=(",", ":"))   # bentuk yang diteruskan ke broker cloud
            j.update(info=j.get("rtt_ms", ""), uplink_b=len(up))
        elif kind in ("event", "ack"):
            j = {"info": str(json.loads(m.payload).get("type" if kind == "event" else "result"))}
        print(t, node, kind, m.qos, len(m.payload), *(j.get(k, "") for k in ("boot", "seq", "ts_ms", "up_ms", "held", "info", "uplink_b")),
              sep=",", flush=True)

    print("t_ms,node,jenis,qos,payload_b,boot,seq,ts_ms,up_ms,held,info,uplink_b", flush=True)
    c = connect("gw01-ukur", on_message, [(f"{BASE}/#", 1)])
    while (db.execute("SELECT v FROM kv WHERE k = 'ukur'").fetchone() or [""])[0] == token:
        time.sleep(1)
    c.loop_stop()


def interval(db, ms: int) -> None:
    status, acks = {}, {}

    def on_message(_c, _u, m) -> None:
        node, kind = m.topic.split("/")[2:4]
        j = json.loads(m.payload)
        if kind == "status" and "sk" in j:
            status[node] = j
        elif kind == "ack" and j.get("result") == "ok":
            acks[j.get("cmd_seq")] = node

    c = connect("gw01-atur", on_message, [(f"{BASE}/+/ack", 1), (f"{BASE}/+/status", 1)])
    key, done = load_key(env("SESSION_KEY", "/run/secrets/cmd_session.key")), set()
    time.sleep(1.5)
    for _ in range(4):
        for n in NODES:
            if n not in done and n in status:
                s = status[n]
                body = {"node": n, "boot": s["boot"], "seq": next_seq(db, n), "cmd": "set_interval", "ms": ms}
                c.publish(f"{BASE}/{n}/cmd", seal_cmd(open_session(key, n, s["boot"], s["sk"]), body), qos=1)
        end = time.time() + 8
        while time.time() < end and len(done) < len(NODES):
            time.sleep(0.1)
            done = set(acks.values())
        if len(done) == len(NODES):
            break
    c.loop_stop()
    print(f"interval {ms} ms diterima oleh: {', '.join(sorted(done)) or 'tidak ada'}")
    sys.exit(len(done) < len(NODES))


def skenario(db, name: str) -> None:
    msg = {"type": "scenario", "name": name, "gw": "gw01", "t_gw": now_ms()}
    db.execute("INSERT INTO outbox(topic, payload, retain) VALUES (?, ?, 0)", (f"{BASE}/gateway/event", json.dumps(msg)))
    db.commit()


def ukur_hmac() -> None:
    body, waktu = {"node": "node01", "boot": 4294967295, "seq": 1798000000, "cmd": "pump", "state": "ON", "ttl_s": 10}, []
    for _ in range(5000):
        t = time.perf_counter_ns()
        s = seal_cmd(b"k" * 32, body)
        waktu.append((time.perf_counter_ns() - t) / 1e6)
    waktu.sort()
    print(f"HMAC gateway: median {statistics.median(waktu):.3f} ms, p95 {waktu[4749]:.3f} ms (5.000 kali), perintah {len(s)} B")


if __name__ == "__main__":
    mode, db = sys.argv[1], open_db()
    if mode == "cek":
        cek(db)
    elif mode == "rekam":
        rekam(db)
    elif mode == "selesai":
        db.execute("DELETE FROM kv WHERE k = 'ukur'")
        db.commit()
    elif mode == "interval":
        interval(db, int(sys.argv[2]))
    elif mode == "skenario":
        skenario(db, sys.argv[2])
    elif mode == "hmac":
        ukur_hmac()
