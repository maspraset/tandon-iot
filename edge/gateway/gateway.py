"""Edge gateway agent gw01.

Dua koneksi MQTT: ke broker edge (Mosquitto) sebagai gw01-edge dan ke broker cloud (EMQX) sebagai gw01-uplink.
Seluruh logika berjalan di satu thread utama; thread kedua hanya mengirim outbox ke cloud.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import queue
import signal
import sqlite3
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field

import paho.mqtt.client as mqtt
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

env = os.environ.get
BASE = "tandon/gw01"
PUMP, TANK = env("PUMP_NODE", "node01"), env("TANK_NODE", "node02")
DATA_DIR = env("DATA_DIR", "/data")
FILL_ON, FILL_OFF, TANK_MAX = 30.0, 90.0, 95.0      # persen level toren
STALE_S, LEASE_S, RENEW_S = 15.0, 10, 3.0
HELD_MAX_MS = 15 * 60_000                            # antrean node: 120 pesan, 10 menit pada interval 5 s
REQ_MAX_AGE_S = 10.0                                # permintaan dashboard yang terlambat tiba ditolak
NODE_KINDS = ("telemetry", "event", "status", "ack", "ping")
ALLOWED = {"pump": ("ON", "OFF"), "valve": ("OPEN", "CLOSE"), "reset_lockout": None, "set_interval": None, "reboot": None}

log = logging.getLogger("gw01")


# ---------- Penyimpanan: outbox, registri, nomor urut perintah ----------
def open_db() -> sqlite3.Connection:
    os.makedirs(DATA_DIR, exist_ok=True)
    db = sqlite3.connect(os.path.join(DATA_DIR, "gateway.db"), timeout=10)
    db.executescript("""
        PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;
        CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT, payload TEXT, retain INTEGER);
        CREATE TABLE IF NOT EXISTS registry(node TEXT PRIMARY KEY, status TEXT, boot INTEGER, fw TEXT);
        CREATE TABLE IF NOT EXISTS cmdseq(node TEXT PRIMARY KEY, seq INTEGER);
        CREATE TABLE IF NOT EXISTS lastseq(node TEXT PRIMARY KEY, boot INTEGER, seq INTEGER);
        CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
    """)
    return db


def next_seq(db: sqlite3.Connection, node: str) -> int:
    """Selalu naik, juga bila basis data hilang, karena nilai awalnya diambil dari jam."""
    row = db.execute("INSERT INTO cmdseq VALUES (?, ?) ON CONFLICT(node) DO UPDATE SET seq = MAX(seq + 1, excluded.seq) "
                     "RETURNING seq", (node, int(time.time()))).fetchone()
    db.commit()
    return row[0]


# ---------- Kunci sesi node dan perintah terautentikasi ----------
def load_key(path: str) -> rsa.RSAPrivateKey:
    with open(path, "rb") as f:
        return serialization.load_pem_private_key(f.read(), password=None)


def open_session(key: rsa.RSAPrivateKey, node: str, boot: int, sealed: str) -> bytes:
    """Buka kunci sesi buatan node. Label OAEP memastikan kunci itu memang untuk node dan boot ini."""
    sha = hashes.SHA256()
    k = key.decrypt(base64.b64decode(sealed), padding.OAEP(padding.MGF1(sha), sha, f"{node}|{boot}".encode()))
    if len(k) != 32:
        raise ValueError("panjang kunci sesi salah")
    return k


def seal_cmd(session: bytes, body: dict) -> str:
    """Bungkus perintah dengan HMAC-SHA256 atas string p apa adanya."""
    p = json.dumps(body, separators=(",", ":"))
    mac = hmac.new(session, p.encode(), hashlib.sha256).digest()
    return json.dumps({"p": p, "mac": base64.b64encode(mac).decode()}, separators=(",", ":"))


def make_client(client_id: str, user: str, password: str, ca: str, v5: bool = False, clean: bool = True) -> mqtt.Client:
    kw = {"protocol": mqtt.MQTTv5} if v5 else {"protocol": mqtt.MQTTv311, "clean_session": clean}
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id, **kw)
    c.username_pw_set(user, password)
    c.tls_set(ca_certs=ca)                          # sertifikat dan hostname broker selalu diverifikasi
    c.reconnect_delay_set(1, 15)
    return c


@dataclass
class Node:
    name: str
    status: str = "pending"                         # approved | pending | revoked
    boot: int = 0
    fw: str = ""
    key: bytes = b""                                # kunci sesi, hanya di memori
    online: bool = False
    seen: float = 0.0                               # time.monotonic() telemetri terakhir
    seq: int = 0
    level: float | None = None
    lockout: bool = False
    fault: bool = False
    valve: str = ""
    full: bool = False
    stat: dict = field(default_factory=lambda: {"n": 0, "bytes": 0, "gap": 0, "dup": 0, "held": 0})

    def fresh(self) -> bool:
        return self.online and time.monotonic() - self.seen <= STALE_S


class Gateway:
    def __init__(self) -> None:
        self.db = open_db()
        self.key = load_key(env("SESSION_KEY", "/run/secrets/cmd_session.key"))
        self.inbox: queue.Queue = queue.Queue()
        self.wake, self.stop_evt = threading.Event(), threading.Event()
        self.nodes: dict[str, Node] = {}
        self.pending: dict[tuple[str, int], dict] = {}
        self.recent = defaultdict(lambda: deque(maxlen=200))   # cap waktu yang baru dipakai, per topik
        self.pump_want, self.origin, self.lease_at = False, "", 0.0
        self.blocked = ""                           # alasan auto-fill diblokir yang terakhir dicatat
        self.auto_hold = False
        row = self.db.execute("SELECT v FROM kv WHERE k = 'mode'").fetchone()
        self.mode = row[0] if row else "MANUAL"

        for name in filter(None, env("APPROVED_NODES", "node01,node02").split(",")):
            self.db.execute("INSERT OR IGNORE INTO registry VALUES (?, 'approved', 0, '')", (name.strip(),))
        self.db.commit()
        for name, status, boot, fw in self.db.execute("SELECT * FROM registry"):
            self.nodes[name] = Node(name, status, boot, fw)
        for name, boot, seq in self.db.execute("SELECT * FROM lastseq"):   # duplikat tetap dikenali setelah gateway restart
            if name in self.nodes and self.nodes[name].boot == boot:
                self.nodes[name].seq = seq

        self.edge = make_client("gw01-edge", env("EDGE_USER", "gw01-edge"), env("EDGE_PASS", ""),
                                env("EDGE_CA", "/certs/ca.crt"), clean=False)
        self.edge.on_connect, self.edge.on_disconnect = self.edge_connected, self.edge_lost
        self.edge.on_message = self.edge_message
        self.cloud = make_client("gw01-uplink", env("CLOUD_USER", "gw01-uplink"), env("CLOUD_PASS", ""),
                                 env("CLOUD_CA", "/certs/emqx-ca.crt"), v5=True)
        self.cloud.will_set(f"{BASE}/gateway/status", '{"state":"offline"}', qos=1, retain=True)
        self.cloud.on_connect, self.cloud.on_disconnect = self.cloud_connected, self.cloud_lost
        self.cloud.on_message = lambda c, u, m: self.inbox.put(("cloud", m.topic, m.payload))
        self.cloud.on_publish = self.cloud_puback

    # ---------- Callback jaringan: hanya memindahkan pesan ke antrean ----------
    def edge_connected(self, c, u, flags, rc, props) -> None:
        if rc.is_failure:
            log.error("broker edge menolak koneksi: %s", rc)
            return
        c.subscribe([(f"{BASE}/+/{k}", 0 if k in ("telemetry", "ping") else 1) for k in NODE_KINDS])
        log.info("terhubung ke broker edge %s sebagai gw01-edge (TLS terverifikasi)", env("EDGE_HOST", "mosquitto"))

    def edge_lost(self, c, u, flags, rc, props) -> None:
        log.warning("koneksi broker edge putus: %s", rc)

    def edge_message(self, c, u, m) -> None:
        if m.topic.endswith("/ping"):               # dijawab langsung, disertai jam gateway untuk menyelaraskan jam node
            if m.payload.endswith(b"}"):
                c.publish(m.topic[:-4] + "pong", m.payload[:-1] + b',"t":%d}' % (time.time_ns() // 1_000_000), qos=0)
        else:
            self.inbox.put(("edge", m.topic, m.payload))

    def cloud_connected(self, c, u, flags, rc, props) -> None:
        if rc.is_failure:
            log.error("broker cloud menolak koneksi: %s", rc)
            return
        c.subscribe([(f"{BASE}/+/cmd_req", 1), (f"{BASE}/gateway/mode", 1), (f"{BASE}/gateway/registry_req", 1)])
        log.info("terhubung ke broker cloud %s sebagai gw01-uplink (TLS terverifikasi)", env("CLOUD_HOST"))
        self.inbox.put(("uplink", "up", b""))
        self.wake.set()

    def cloud_lost(self, c, u, flags, rc, props) -> None:
        log.warning("uplink ke broker cloud putus: %s; pesan ditampung di outbox", rc)

    def cloud_puback(self, c, u, mid, rc, props) -> None:
        if rc.is_failure:
            log.error("broker cloud menolak publish mid=%s: %s", mid, rc)

    # ---------- Outbox store-and-forward ----------
    def enqueue(self, topic: str, msg: dict, retain: bool = False) -> None:
        now, sampled = time.time_ns() // 1_000_000, msg.get("ts_ms", 0) if msg.get("held") else 0
        # telemetri susulan dicatat pada saat pengambilannya, agar riwayat tidak menumpuk di saat koneksi pulih
        t, recent = int(sampled) if now - HELD_MAX_MS < sampled < now else now, self.recent[topic]
        while t in recent:                          # dua titik InfluxDB dengan cap waktu yang sama akan saling menimpa
            t += 1
        recent.append(t)
        msg["gw"], msg["t_gw"] = "gw01", t
        self.db.execute("INSERT INTO outbox(topic, payload, retain) VALUES (?, ?, ?)",
                        (topic, json.dumps(msg, separators=(",", ":")), int(retain)))
        self.db.commit()
        self.wake.set()

    def flush_loop(self) -> None:
        """Kirim berurutan; baris dihapus hanya setelah PUBACK dari broker cloud."""
        db = open_db()
        while not self.stop_evt.is_set():
            row = db.execute("SELECT id, topic, payload, retain FROM outbox ORDER BY id LIMIT 1").fetchone()
            if row is None or not self.cloud.is_connected():
                self.wake.wait(1.0)
                self.wake.clear()
                continue
            info = self.cloud.publish(row[1], row[2], qos=1, retain=bool(row[3]))
            while not info.is_published() and not self.stop_evt.is_set():
                try:                                # uplink putus: paho mengirim ulang pesan yang sama saat pulih
                    info.wait_for_publish(timeout=1)
                except (RuntimeError, ValueError):
                    time.sleep(0.2)
            if info.is_published():
                db.execute("DELETE FROM outbox WHERE id = ?", (row[0],))
                db.commit()

    def queue_depth(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]

    # ---------- Pesan dari node ----------
    def from_node(self, name: str, kind: str, raw: bytes) -> None:
        try:
            msg = json.loads(raw)
            assert isinstance(msg, dict)
        except (ValueError, AssertionError):
            log.warning("%s/%s bukan JSON, dibuang", name, kind)
            return
        n = self.nodes.get(name)
        if n is None:
            n = self.nodes[name] = Node(name)
            self.save_node(n)
            log.warning("node baru %s dicatat pending; datanya diabaikan sampai disetujui operator", name)
            self.publish_registry()
        if kind == "status":
            self.node_status(n, msg)
        if n.status != "approved":
            return
        if kind == "telemetry":
            if not self.accept(n, msg, len(raw)):
                return
        elif kind == "event":
            log.log(logging.INFO if msg.get("type") == "recovered" else logging.WARNING, "event %s: %s (%s)", name,
                    msg.get("type"), msg.get("detail", ""))
            if msg.get("type") in ("sensor_fault", "sensor_disagree"):
                n.fault = True
            elif msg.get("type") == "overflow":
                n.full = True
            elif msg.get("type") in ("dry_run", "over_current"):
                n.lockout = True
        elif kind == "ack" and not self.node_ack(n, msg):
            return
        self.enqueue(f"{BASE}/{name}/{kind}", msg, retain=kind == "status")
        self.control()

    def node_status(self, n: Node, msg: dict) -> None:
        was, n.online = n.online, msg.get("state") == "online"
        if n.online:
            if msg.get("boot") and msg["boot"] != n.boot:
                n.boot, n.seq, n.key = msg["boot"], 0, b""
            self.node_session(n, msg.pop("sk", None))
            n.fw = str(msg.get("fw", n.fw))
        self.save_node(n)
        if was != n.online:
            log.info("%s %s boot=%s fw=%s (%s)", n.name, "ONLINE" if n.online else "OFFLINE", n.boot, n.fw, n.status)
        self.publish_registry()

    def node_session(self, n: Node, sealed: str | None) -> None:
        if not sealed or n.key:
            return
        try:
            n.key = open_session(self.key, n.name, n.boot, sealed)
            log.info("kunci sesi %s diterima untuk boot=%s", n.name, n.boot)
        except Exception as e:                      # bukan dari firmware yang sah, atau kunci publiknya salah
            log.error("kunci sesi %s ditolak: %s", n.name, type(e).__name__)

    def accept(self, n: Node, msg: dict, size: int) -> bool:
        """Validasi sesi: duplikat dibuang, celah seq dicatat untuk PDR."""
        boot, seq = msg.get("boot", 0), msg.get("seq", 0)
        if boot != n.boot:
            n.boot, n.seq, n.key = boot, 0, b""
            self.save_node(n)
        if seq <= n.seq:
            n.stat["dup"] += 1
            return False
        if n.seq and seq > n.seq + 1:
            n.stat["gap"] += seq - n.seq - 1
            log.warning("%s celah seq %s..%s", n.name, n.seq + 1, seq - 1)
        if n.stat["n"] == 0 and n.level is None:
            log.info("telemetri pertama dari %s diteruskan: seq=%s level=%s%%", n.name, seq, msg.get("level_pct"))
        n.seq, n.online = seq, True
        self.db.execute("INSERT OR REPLACE INTO lastseq VALUES (?, ?, ?)", (n.name, boot, seq))
        n.stat["n"] += 1
        n.stat["bytes"] += size
        if msg.get("held"):                         # susulan setelah koneksi node putus: disimpan, tidak dipakai mengambil keputusan
            n.stat["held"] += 1
            return True
        n.seen = time.monotonic()
        n.level = msg.get("level_pct")
        n.lockout, n.fault = bool(msg.get("lockout")), bool(msg.get("fault"))
        n.valve, n.full = msg.get("valve", ""), bool(msg.get("float"))
        return True

    def node_ack(self, n: Node, msg: dict) -> bool:
        """Lengkapi ack dengan perintah asalnya. Ack perpanjangan lease yang berhasil tidak diteruskan."""
        p = self.pending.pop((n.name, msg.get("cmd_seq", 0)), None) or {}
        msg.update({k: p[k] for k in ("req", "cmd", "state", "origin") if p.get(k) is not None})
        if msg.get("result") == "rejected":
            log.warning("%s menolak seq=%s: %s", n.name, msg.get("cmd_seq"), msg.get("reason"))
            if p.get("cmd") == "pump" and p.get("state") == "ON" and self.pump_want:
                self.pump_want = False
                log.warning("pompa berhenti diminta: node menolak (%s)", msg.get("reason"))
            return True
        return not p.get("renew")

    # ---------- Perintah ke node ----------
    def send_cmd(self, node: str, cmd: str, origin: str, req: str | None = None, renew: bool = False, **args) -> None:
        if not self.edge.is_connected():            # jangan simpan perintah lama untuk dikirim belakangan
            log.warning("cmd %s %s dibatalkan: broker edge tidak terhubung", node, cmd)
            self.pump_want = False
            return
        n = self.nodes[node]
        if not n.key:
            log.warning("cmd %s %s dibatalkan: kunci sesi belum ada", node, cmd)
            return
        seq = next_seq(self.db, node)
        body = {"node": node, "boot": n.boot, "seq": seq, "cmd": cmd, **args}
        self.edge.publish(f"{BASE}/{node}/cmd", seal_cmd(n.key, body), qos=1)
        self.pending[(node, seq)] = {"req": req, "cmd": cmd, "state": args.get("state"), "origin": origin,
                                     "renew": renew, "t": time.monotonic()}
        if not renew:
            log.info("cmd %s seq=%s %s %s (%s)", node, seq, cmd, args.get("state", args.get("ms", "")), origin)

    def pump_block(self) -> str | None:
        """Interlock pompa, berlaku di mode AUTO dan MANUAL."""
        p, t = self.nodes.get(PUMP), self.nodes.get(TANK)
        for n in (p, t):
            if n is None or n.status != "approved":
                return "NODE_NOT_APPROVED"
            if not n.online:
                return f"{n.name.upper()}_OFFLINE"
            if not n.key:
                return f"{n.name.upper()}_NO_SESSION"
            if not n.fresh():
                return f"{n.name.upper()}_STALE"
            if n.fault:
                return f"{n.name.upper()}_FAULT"
        if p.lockout:
            return f"{p.name.upper()}_LOCKOUT"
        if t.full or (t.level or 0) >= TANK_MAX:
            return "TANK_FULL"
        return None if t.valve == "OPEN" else "VALVE_CLOSED"

    def pump_on(self, origin: str, req: str | None = None) -> None:
        renew = self.pump_want
        self.pump_want, self.origin, self.lease_at = True, origin, time.monotonic()
        self.send_cmd(PUMP, "pump", origin, req, renew=renew and req is None, state="ON", ttl_s=LEASE_S)

    def pump_off(self, origin: str, why: str, req: str | None = None) -> None:
        self.pump_want = False
        log.info("pompa dihentikan: %s", why)
        self.send_cmd(PUMP, "pump", origin, req, state="OFF")

    def control(self) -> None:
        """Aturan L1. Dipanggil setiap detik dan setiap ada pesan dari node."""
        block, tank = self.pump_block(), self.nodes.get(TANK)
        if self.pump_want:
            if block:
                self.pump_off("interlock", f"interlock {block}")
            elif self.origin == "auto" and tank.level >= FILL_OFF:
                self.pump_off("auto", f"auto-fill selesai, toren {tank.level}%")
            elif time.monotonic() - self.lease_at >= RENEW_S:
                self.pump_on(self.origin)
            return
        need = self.mode == "AUTO" and not self.auto_hold and tank and tank.level is not None and tank.level <= FILL_ON
        if need and not block:
            log.info("auto-fill mulai, toren %s%%", tank.level)
            self.pump_on("auto")
        reason = block if need and block else ""
        if reason and reason != self.blocked:
            log.warning("auto-fill diblokir: %s", reason)
        self.blocked = reason

    # ---------- Permintaan dari dashboard ----------
    def from_cloud(self, topic: str, raw: bytes) -> None:
        name, kind = topic.split("/")[2:4]
        try:
            msg = json.loads(raw)
            assert isinstance(msg, dict)
        except (ValueError, AssertionError):
            log.warning("%s bukan JSON, dibuang", topic)
            return
        if kind == "mode":
            self.set_mode(msg.get("mode"))
        elif kind == "registry_req":
            self.registry_req(msg)
        elif kind == "cmd_req":
            self.cmd_req(name, msg)

    def set_mode(self, mode: str | None) -> None:
        if mode not in ("AUTO", "MANUAL"):
            return
        self.auto_hold = False
        if mode != self.mode:
            self.mode = mode
            self.db.execute("INSERT OR REPLACE INTO kv VALUES ('mode', ?)", (mode,))
            self.db.commit()
            log.info("mode %s", mode)
            if self.pump_want:
                self.pump_off("mode", f"mode berubah ke {mode}")
        self.publish_status()
        self.control()

    def registry_req(self, msg: dict) -> None:
        n, action = self.nodes.get(str(msg.get("node"))), msg.get("action")
        if n is None or action not in ("approve", "revoke"):
            return
        n.status = "approved" if action == "approve" else "revoked"
        self.save_node(n)
        log.info("registri: %s %s oleh operator", n.name, n.status)
        self.publish_registry()
        self.control()

    def cmd_req(self, name: str, msg: dict) -> None:
        cmd, state, req = msg.get("cmd"), msg.get("state"), str(msg.get("id", ""))[:40] or None
        n = self.nodes.get(name)
        reason = None
        if cmd not in ALLOWED or (ALLOWED[cmd] and state not in ALLOWED[cmd]):
            reason = "BAD_REQUEST"
        elif isinstance(msg.get("t"), (int, float)) and abs(time.time() - msg["t"] / 1000) > REQ_MAX_AGE_S:
            reason = "EXPIRED"
        elif n is None or n.status != "approved":
            reason = "NODE_NOT_APPROVED"
        elif cmd == "pump" and name != PUMP:
            reason = "BAD_REQUEST"
        elif cmd == "pump" and state == "ON":
            reason = "MODE_AUTO" if self.mode == "AUTO" else self.pump_block()
        elif not n.online:
            reason = f"{name.upper()}_OFFLINE"
        elif not n.key:
            reason = f"{name.upper()}_NO_SESSION"
        if reason:
            log.warning("cmd_req ditolak: %s %s %s -> %s", name, cmd, state or "", reason)
            self.enqueue(f"{BASE}/{name}/ack", {"req": req, "cmd": cmd, "state": state, "result": "rejected",
                                               "reason": reason, "origin": "gateway"})
        elif cmd == "pump" and state == "ON":
            self.pump_on("manual", req)
        elif cmd == "pump":
            self.auto_hold = self.mode == "AUTO"    # OFF manual menahan auto-fill sampai mode dipilih ulang
            self.pump_off("manual", "permintaan operator", req)
        elif cmd == "set_interval":
            try:
                ms = max(200, min(60000, int(msg.get("ms", 5000))))
            except (TypeError, ValueError):
                ms = 5000
            self.send_cmd(name, cmd, "manual", req, ms=ms)
        else:
            self.send_cmd(name, cmd, "manual", req, **({"state": state} if state else {}))

    # ---------- Registri dan status gateway ----------
    def save_node(self, n: Node) -> None:
        self.db.execute("INSERT OR REPLACE INTO registry VALUES (?, ?, ?, ?)", (n.name, n.status, n.boot, n.fw))
        self.db.commit()

    def publish_registry(self) -> None:
        if self.cloud.is_connected():
            rows = [{"node": n.name, "status": n.status, "online": n.online, "boot": n.boot, "fw": n.fw}
                    for n in sorted(self.nodes.values(), key=lambda n: n.name)]
            self.cloud.publish(f"{BASE}/gateway/registry", json.dumps({"nodes": rows}), qos=1, retain=True)

    def publish_status(self) -> None:
        if self.cloud.is_connected():
            self.cloud.publish(f"{BASE}/gateway/status", json.dumps(
                {"state": "online", "mode": self.mode, "pump_want": self.pump_want, "blocked": self.blocked,
                 "queue": self.queue_depth(), "t_gw": time.time_ns() // 1_000_000}), qos=1, retain=True)

    def report(self) -> None:
        for n in self.nodes.values():
            s = n.stat
            if s["n"]:
                log.info("ringkasan 60 s %s: %d telemetri, rata-rata %d B, celah %d, duplikat %d, susulan %d",
                         n.name, s["n"], s["bytes"] / s["n"], s["gap"], s["dup"], s["held"])
            n.stat = {"n": 0, "bytes": 0, "gap": 0, "dup": 0, "held": 0}
        log.info("ringkasan 60 s: antrean %d, uplink %s, mode %s, pompa %s", self.queue_depth(),
                 "ok" if self.cloud.is_connected() else "PUTUS", self.mode, "diminta ON" if self.pump_want else "OFF")

    # ---------- Putaran utama ----------
    def run(self) -> None:
        log.info("gateway gw01 mulai, mode %s, antrean %d, registri: %s", self.mode, self.queue_depth(),
                 ", ".join(f"{n.name}={n.status}" for n in self.nodes.values()))
        self.edge.connect_async(env("EDGE_HOST", "mosquitto"), int(env("EDGE_PORT", "8883")), keepalive=15)
        self.cloud.connect_async(env("CLOUD_HOST", ""), int(env("CLOUD_PORT", "8883")), keepalive=15)
        self.edge.loop_start()
        self.cloud.loop_start()
        threading.Thread(target=self.flush_loop, daemon=True).start()
        tick = beat = summary = time.monotonic()
        while not self.stop_evt.is_set():
            try:
                src, topic, raw = self.inbox.get(timeout=0.25)
                if src == "edge":
                    self.from_node(*topic.split("/")[2:4], raw)
                elif src == "cloud":
                    self.from_cloud(topic, raw)
                else:
                    self.publish_registry()
                    self.publish_status()
            except queue.Empty:
                pass
            except Exception:                       # satu pesan rusak tidak boleh menghentikan gateway
                log.exception("galat saat memproses pesan")
            now = time.monotonic()
            if now - tick >= 1:
                tick = now
                self.control()
                self.pending = {k: v for k, v in self.pending.items() if now - v["t"] < 30}
            if now - beat >= 10:
                beat = now
                self.publish_status()
                self.enqueue(f"{BASE}/gateway/telemetry",
                             {"queue_depth": self.queue_depth(), "uplink_ok": self.cloud.is_connected()})
            if now - summary >= 60:
                summary = now
                self.report()

    def stop(self, *_) -> None:
        log.info("gateway berhenti")
        self.stop_evt.set()
        if self.cloud.is_connected():
            self.cloud.publish(f"{BASE}/gateway/status", '{"state":"offline"}', qos=1, retain=True)
            time.sleep(0.3)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    gw = Gateway()
    signal.signal(signal.SIGTERM, gw.stop)
    signal.signal(signal.SIGINT, gw.stop)
    gw.run()
