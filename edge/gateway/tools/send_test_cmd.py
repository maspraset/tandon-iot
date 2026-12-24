"""Kirim satu perintah dengan MAC sah langsung ke node, tanpa interlock gateway. Dipakai untuk uji S-11.

Contoh: python tools/send_test_cmd.py node01 pump ON --ttl 3600
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gateway import BASE, env, load_key, make_client, next_seq, open_db, open_session, seal_cmd  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("node")
ap.add_argument("cmd")
ap.add_argument("state", nargs="?")
ap.add_argument("--ttl", type=int, default=10)
a = ap.parse_args()

db, status = open_db(), {}


def on_message(_c, _u, m) -> None:
    if m.topic.endswith("/status"):                 # status retained memuat kunci sesi terenkripsi
        status.update(json.loads(m.payload))
    else:
        print("ack:", m.payload.decode())


c = make_client("gw01-test", env("EDGE_USER", "gw01-edge"), env("EDGE_PASS", ""), env("EDGE_CA", "/certs/ca.crt"))
c.on_message = on_message
c.connect(env("EDGE_HOST", "mosquitto"), int(env("EDGE_PORT", "8883")))
c.loop_start()
c.subscribe([(f"{BASE}/{a.node}/ack", 1), (f"{BASE}/{a.node}/status", 1)])
time.sleep(1)
if "sk" not in status:
    sys.exit(f"{a.node} offline atau belum mengirim kunci sesi")

body = {"node": a.node, "boot": status["boot"], "seq": next_seq(db, a.node), "cmd": a.cmd}
if a.state:
    body["state"] = a.state
if a.cmd == "pump":
    body["ttl_s"] = a.ttl
session = open_session(load_key(env("SESSION_KEY", "/run/secrets/cmd_session.key")), a.node, status["boot"], status["sk"])
c.publish(f"{BASE}/{a.node}/cmd", seal_cmd(session, body), qos=1).wait_for_publish(5)
print("terkirim:", body)
time.sleep(3)
c.loop_stop()
