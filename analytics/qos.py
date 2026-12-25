"""Olah data uji kinerja (Bab 5.2). Masukan: data/measured/, hasil edge/uji-kinerja.sh dan cloud/ekspor-qos.sh.

    python analytics/qos.py [folder]

Mencetak Tabel 5.1-5.5, menulis hasil-*.csv, overhead-berlabel.pcapng, dan (bila matplotlib ada) dua gambar.
Hanya pustaka standar Python yang wajib.
"""
import csv
import datetime as dt
import math
import os
import random
import struct
import sys

D = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "measured")
WARMUP, BOOT_N, NODES = 10, 1000, ("node01", "node02")
LABEL = {"normal": "Normal, 5 s", "resolusi_tinggi": "Resolusi tinggi, 1 s", "stres": "Stres, 200 ms", "terganggu": "Jaringan terganggu, 5 s"}
path = lambda f: os.path.join(D, f)                                                # noqa: E731


def pct(x: list, p: float) -> float:
    """Persentil nearest-rank."""
    x = sorted(x)
    return x[max(0, math.ceil(p / 100 * len(x)) - 1)] if x else float("nan")


def ci95_p95(x: list) -> tuple:
    rnd = random.Random(2026)
    est = [pct(rnd.choices(x, k=len(x)), 95) for _ in range(BOOT_N)]
    return pct(est, 2.5), pct(est, 97.5)


def table(title: str, head: list, rows: list, out: str) -> None:
    rows = [[str(c) for c in r] for r in rows]
    w = [max(len(r[i]) for r in [head] + rows) for i in range(len(head))]
    print("\n" + title)
    for r in [head, ["-" * k for k in w]] + rows:
        print("  " + "  ".join(c.ljust(k) if i == 0 else c.rjust(k) for i, (c, k) in enumerate(zip(r, w))))
    with open(path(out), "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([head] + rows)


def iso_ms(s: str) -> int:
    s = s.rstrip("Z")
    sec, _, frac = s.partition(".")
    t = dt.datetime.strptime(sec, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
    return int(t.timestamp()) * 1000 + int((frac + "000")[:3])


def rows(name: str) -> list:
    with open(path(name), encoding="utf-8") as f:
        return [r for r in csv.DictReader(l for l in f if l.strip()) if any(r.values())]


num = lambda s: None if s in ("", None) else int(float(s))                         # noqa: E731
f0 = lambda x: "-" if x != x else f"{x:.0f}"                                       # noqa: E731


# ---------- Muat data ----------
windows = {r["nama"]: (int(r["mulai_ms"]), int(r["akhir_ms"])) for r in rows("skenario.csv")}
edge_all = rows("pesan-edge.csv")
edge = {}                                              # (node, boot, seq) -> pesan pertama yang tiba di broker edge
for r in edge_all:
    if r["jenis"] == "telemetry" and r["seq"]:
        edge.setdefault((r["node"], int(r["boot"]), int(r["seq"])), {
            "t": int(r["t_ms"]), "ts": int(r["ts_ms"]), "up": int(r["up_ms"]), "held": r["held"] == "True", "rtt": r["info"]})
cloud = {(r["node"], int(float(r["boot"])), int(float(r["seq"]))): {
    "t_gw": iso_ms(r["_time"]), "ts": num(r["ts_ms"]), "t_nr": num(r["t_nr"]), "held": (r.get("held") or "").lower() == "true"}
    for r in rows("telemetry.csv") if r["seq"] and r["boot"]}

# ---------- Tabel 5.1: latensi dan PDR; keluaran celah seq ----------
t51, seqcheck, lat_by, used = [], [], {}, {}
for name in LABEL:
    if name not in windows:
        continue
    a, b = windows[name]
    lat, n_edge, n_cloud, n_exp, n_held, speeds = [], 0, 0, 0, 0, []
    for node in NODES:
        keys = sorted((k for k, m in edge.items() if k[0] == node and a <= m["t"] <= b), key=lambda k: edge[k]["t"])[WARMUP:]
        for boot in sorted({k[1] for k in keys}):
            s = sorted(k[2] for k in keys if k[1] == boot)
            exp = [(node, boot, q) for q in range(s[0], s[-1] + 1)]
            at_edge, at_cloud = [k for k in exp if k in edge], [k for k in exp if k in cloud]
            held = [k for k in at_cloud if cloud[k]["held"]]
            first, last = edge[(node, boot, s[0])], edge[(node, boot, s[-1])]
            speed = (last["up"] - first["up"]) / max(1, last["t"] - first["t"]) * 100
            speeds.append(speed)
            used.setdefault(name, []).extend(at_cloud)
            lat += [cloud[k]["t_nr"] - cloud[k]["ts"] for k in at_cloud if cloud[k]["t_nr"]]
            n_edge, n_cloud, n_exp, n_held = n_edge + len(at_edge), n_cloud + len(at_cloud), n_exp + len(exp), n_held + len(held)
            seqcheck.append([name, node, boot, s[0], s[-1], len(exp), len(at_edge), len(exp) - len(at_edge), len(at_cloud),
                             len(exp) - len(at_cloud), len(held), f"{speed:.0f}%"])
    if not lat:
        continue
    lat_by[name] = lat
    lo, hi = ci95_p95(lat)
    t51.append([LABEL[name], f"{sum(a <= m['t'] <= b for m in edge.values()) / ((b - a) / 1000):.2f}", len(lat), f0(pct(lat, 50)), f0(pct(lat, 95)), f0(pct(lat, 99)),
                f0(max(lat)), f"{lo:.0f}-{hi:.0f}", f"{n_edge / n_exp:.2%}", f"{n_cloud / n_exp:.2%}", n_held])
table("Tabel 5.1  Latensi telemetri end-to-end (ms) dan PDR", ["Skenario", "Pesan/s", "N", "p50", "p95", "p99", "Maks", "CI 95% p95",
      "PDR gateway", "PDR InfluxDB", "Tertahan >2 s"], t51, "hasil-tabel-5.1.csv")
table("Pemeriksaan celah seq per node dan skenario (10 pesan pertama dibuang)", ["Skenario", "Node", "boot", "seq awal", "seq akhir", "Dikirim",
      "Tiba di edge", "Hilang", "Di InfluxDB", "Hilang", "Tertahan", "Laju simulasi"], seqcheck, "hasil-celah-seq.csv")

# ---------- Tabel 5.2: segmen, skenario normal ----------
# Pesan yang tertahan di node diberi t_gw = waktu pengambilan data, jadi tidak dapat dibagi per segmen.
norm = [k for k in used.get("normal", []) if not cloud[k]["held"]]
seg = [["Node -> gateway (t_gw - ts_ms)", [cloud[k]["t_gw"] - cloud[k]["ts"] for k in norm]],
       ["  pembanding: RTT ping/pong / 2", [float(edge[k]["rtt"]) / 2 for k in norm if k in edge and edge[k]["rtt"]]],
       ["Gateway -> Node-RED (t_nr - t_gw)", [cloud[k]["t_nr"] - cloud[k]["t_gw"] for k in norm]]]
if os.path.exists(path("nodered.csv")) and "normal" in windows:
    a, b = windows["normal"]
    seg.append(["Node-RED -> InfluxDB (permintaan HTTP)", [float(r["write_ms"]) for r in rows("nodered.csv") if a <= iso_ms(r["_time"]) <= b]])
table("Tabel 5.2  Dekomposisi latensi per segmen, skenario normal (ms)", ["Segmen", "N", "p50", "p95"],
      [[n, len(x), f0(pct(x, 50)), f0(pct(x, 95))] for n, x in seg], "hasil-tabel-5.2.csv")

# ---------- Tabel 5.3: latensi aktuasi ----------
act = []
if "aktuasi" in windows:
    a, b = windows["aktuasi"]
    cmd = [r for r in rows("command.csv") if r["cmd"] == "pump" and r["latency_ms"] and a <= iso_ms(r["_time"]) <= b]
    act = [float(r["latency_ms"]) for r in cmd if r["result"] == "ok"]
    if act:
        lo, hi = ci95_p95(act)
        table("Tabel 5.3  Latensi aktuasi manual (ms)", ["N", "p50", "p95", "p99", "Maks", "CI 95% p95", "Ditolak"],
              [[len(act)] + [f0(pct(act, p)) for p in (50, 95, 99)] + [f0(max(act)), f"{lo:.0f}-{hi:.0f}", len(cmd) - len(act)]], "hasil-tabel-5.3.csv")


# ---------- Tabel 5.4: ukuran pesan dari tangkapan paket ----------
def read_pcap(name: str) -> list:
    with open(path(name), "rb") as f:
        b = f.read()
    e = "<" if b[:4] in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
    nano, i, out = b[:4] in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d"), 24, []
    while i + 16 <= len(b):
        s, u, cap, n = struct.unpack(e + "IIII", b[i:i + 16])
        out.append({"t": s * 1000 + u / (1e6 if nano else 1e3), "len": n, "raw": b[i + 16:i + 16 + cap], "note": ""})
        i += 16 + cap
    return out


def parse(p: dict) -> None:
    r = p["raw"]
    if len(r) < 54 or r[12:14] != b"\x08\x00" or r[23] != 6:
        return
    ip = 14 + (r[14] & 15) * 4
    end, off = 14 + struct.unpack(">H", r[16:18])[0], (r[ip + 12] >> 4) * 4
    p.update(src=(r[26:30], struct.unpack(">H", r[ip:ip + 2])[0]), dst=(r[30:34], struct.unpack(">H", r[ip + 2:ip + 4])[0]),
             seq=struct.unpack(">I", r[ip + 4:ip + 8])[0], flags=r[ip + 13], data=r[ip + off:end])


def records(pk: list) -> list:
    """Record TLS satu arah satu koneksi: (jenis, panjang, indeks paket yang memuatnya)."""
    out, buf, own, nxt = [], b"", [], None
    for i, p in pk:
        d = p["data"]
        if not d:
            continue
        if nxt is not None:
            skip = (nxt - p["seq"]) & 0xFFFFFFFF
            if skip and skip < 0x80000000:             # kiriman ulang: buang bagian yang sudah ada
                d = d[skip:]
        nxt = (p["seq"] + len(p["data"])) & 0xFFFFFFFF if d else nxt
        buf += d
        own += [i] * len(d)
        while len(buf) >= 5:
            n = struct.unpack(">H", buf[3:5])[0]
            if buf[0] not in (20, 21, 22, 23) or n > 17000:
                buf, own = b"", []
                break
            if len(buf) < 5 + n:
                break
            out.append((buf[0], n, sorted(set(own[:5 + n]))))
            buf, own = buf[5 + n:], own[5 + n:]
    return out


t54, hs_rows = [], []
if os.path.exists(path("overhead.pcap")):
    pk = read_pcap("overhead.pcap")
    for p in pk:
        parse(p)
    flows = {}
    for i, p in enumerate(pk):
        if "src" in p:
            flows.setdefault((p["src"], p["dst"]), []).append((i, p))
    t_first = pk[0]["t"]
    ips = [x for p in pk if "src" in p for x in (p["src"][0], p["dst"][0])]
    vm = max(set(ips), key=ips.count)                  # semua paket melewati VM ini
    recs = {f: records(v) for f, v in flows.items()}

    def direction(f: tuple) -> str:
        if f[1][1] == 8883:
            return "uplink" if f[0][0] == vm else "node"   # koneksi keluar ke broker cloud / node ke broker edge
        return "cmd" if f[0][0] == vm else ""              # broker edge ke node
    data = {}
    for f, r in recs.items():
        data.setdefault(direction(f), []).append([(n, idx, pk[idx[-1]]["t"]) for typ, n, idx in r if typ == 23])

    def find(d: str, items: list) -> list:
        """Cocokkan pesan (waktu, kepala MQTT yang mungkin, payload) dengan record TLS berdasarkan panjang dan waktu.
        Tambahan byte per record tergantung cipher: 24 (TLS 1.2 AES-GCM), 17 (TLS 1.3), 16 (TLS 1.2 ChaCha20)."""
        best = []
        for ovh in (24, 17, 16):
            hit = []
            for t, heads, body in items:
                opt = []
                for rec in data.get(d, []):
                    for j, (n, idx, tt) in enumerate(rec):
                        if abs(tt - t) > 1500:
                            continue
                        if n - ovh - body in heads:        # kepala dan isi dalam satu record
                            opt.append((abs(tt - t), body, sorted(set(idx))))
                        elif n - ovh == body and j and rec[j - 1][0] - ovh in heads:   # dua record berurutan
                            opt.append((abs(tt - t), body, sorted(set(idx) | set(rec[j - 1][1]))))
                if opt:
                    hit.append(min(opt)[1:])
            best = max(best, hit, key=len)
        return best

    msgs = [r for r in edge_all if t_first - 1000 <= int(r["t_ms"]) <= pk[-1]["t"] + 1000]
    NAMES = [("node", "node01", "telemetry", "Telemetri node01"), ("node", "node02", "telemetry", "Telemetri node02"),
             ("node", "node01", "event", "Event"), ("node", "node01", "status", "Status (memuat kunci sesi)"),
             ("cmd", "node01", "cmd", "Perintah terautentikasi"), ("node", "node01", "ack", "ack"),
             ("uplink", "node01", "telemetry", "Telemetri uplink node01")]
    for d, node, kind, label in NAMES:
        col, topic = "uplink_b" if d == "uplink" else "payload_b", len(f"tandon/gw01/{node}/{kind}")
        items = []
        for r in msgs:
            if r["node"] == node and r["jenis"] == kind and int(r[col] or 0) > 40:
                n = int(r[col])
                qos1 = 2 + topic + 2 + n
                qos0 = 2 + topic + n
                big = lambda x: 1 + (1 if x < 128 else 2 if x < 16384 else 3) + x - n     # noqa: E731
                heads = {big(qos1 + 1)} if d == "uplink" else {big(qos0)} if kind == "telemetry" else {big(qos1)}
                items.append((int(r["t_ms"]), heads, n))
        size, hit = [x[2] for x in items], find(d, items)
        frame = [sum(pk[k]["len"] for k in fr) for _, fr in hit]
        t54.append([label, len(size), f"{pct(size, 50):.0f} ({min(size)}-{max(size)})" if size else "-", len(hit),
                    f"{pct(frame, 50):.0f} ({min(frame)}-{max(frame)})" if hit else "-"])
        for _, fr in hit:
            for k in fr:
                pk[k]["note"] = pk[k]["note"] or f"{kind} {node}" + (" (uplink)" if d == "uplink" else "")
    table("Tabel 5.4  Ukuran pesan (B): median (min-maks)", ["Jenis pesan", "N payload", "Payload", "N cocok", "Frame Ethernet"], t54, "hasil-tabel-5.4.csv")

    # Byte jabat tangan TLS: dari SYN sampai sebelum record data aplikasi pertama
    for f, v in flows.items():
        syn = [i for i, p in v if p["flags"] & 0x12 == 0x02]
        if f[1][1] != 8883 or not syn or (f[1], f[0]) not in flows:
            continue
        both = sorted(flows[f] + flows[(f[1], f[0])])
        hello = next((p["data"] for _i, p in flows[(f[1], f[0])] if p["data"][:1] == b"\x16"), b"")
        ver = "1.3" if b"\x00\x2b\x00\x02\x03\x04" in hello else "1.2"
        app = [idx[0] for typ, _n, idx in recs[f] if typ == 23]      # di TLS 1.3 record 23 pertama dari klien masih Finished
        app = app[1:] if ver == "1.3" else app + [idx[0] for typ, _n, idx in recs[(f[1], f[0])] if typ == 23]
        part = [p for i, p in both if app and syn[0] <= i < min(app)]
        if part:
            hs_rows.append(["gateway -> EMQX" if direction(f) == "uplink" else "node -> broker edge", ver, len(part), sum(len(p["data"]) for p in part), sum(p["len"] for p in part),
                            f"{part[-1]['t'] - part[0]['t']:.0f}"])
    if hs_rows:
        table("Jabat tangan TCP + TLS per koneksi", ["Koneksi", "TLS", "Paket", "Byte TLS", "Byte di jaringan", "Lama (ms)"], hs_rows, "hasil-jabat-tangan.csv")

    # pcapng dengan komentar jenis pesan di setiap frame, untuk kolom frame.comment di Wireshark
    def block(typ: int, body: bytes) -> bytes:
        body += b"\0" * (-len(body) % 4)
        return struct.pack("<II", typ, len(body) + 12) + body + struct.pack("<I", len(body) + 12)
    with open(path("overhead-berlabel.pcapng"), "wb") as f:
        f.write(block(0x0A0D0D0A, struct.pack("<IHHq", 0x1A2B3C4D, 1, 0, -1)) + block(1, struct.pack("<HHI", 1, 0, 262144)))
        for p in pk:
            us, raw, opt = int(p["t"] * 1000), p["raw"], b""
            if p["note"]:
                c = p["note"].encode()
                opt = struct.pack("<HH", 1, len(c)) + c + b"\0" * (-len(c) % 4) + struct.pack("<HH", 0, 0)
            f.write(block(6, struct.pack("<IIIII", 0, us >> 32, us & 0xFFFFFFFF, len(raw), p["len"]) + raw + b"\0" * (-len(raw) % 4) + opt))

for f in ("hmac.txt", "netem.txt", "jam.txt", "jam-cloud.txt"):
    if os.path.exists(path(f)):
        print(f"\n[{f}]")
        with open(path(f), encoding="utf-8") as h:
            print(h.read().rstrip())

# ---------- Gambar 5.1 dan 5.4 ----------
try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
except ImportError:
    print("\nmatplotlib tidak ada: gambar dilewati (pip install matplotlib)")
    sys.exit()
INK, INK2, GRID, AXIS = "#191919", "#666666", "#e7e7e7", "#c2c2c2"
SERIES = dict(zip(LABEL, ("#257de0", "#f47230", "#00b894", "#f2a600")))
plt.rcParams.update({"font.family": "sans-serif", "font.size": 10.5, "axes.edgecolor": AXIS, "axes.labelcolor": INK2, "xtick.color": INK2,
                     "ytick.color": INK2, "text.color": INK, "axes.spines.top": False, "axes.spines.right": False, "axes.grid": True,
                     "grid.color": GRID, "grid.linewidth": 0.8, "axes.axisbelow": True})
id_num = lambda v, _=None: f"{v:,.0f}".replace(",", ".")                           # noqa: E731


def cdf(ax, x, color, label):
    x = sorted(x)
    ax.step([x[0]] + x, [0] + [(i + 1) / len(x) * 100 for i in range(len(x))], where="post", color=color, lw=2, label=label)


def target(ax, ms, xmax):
    ax.axvline(ms, color=INK2, lw=1.2, ls=(0, (4, 3)))
    ax.annotate(f"target {id_num(ms)} ms", (ms, 4), xytext=(-6, 0) if ms > xmax * 0.6 else (6, 0), textcoords="offset points",
                ha="right" if ms > xmax * 0.6 else "left", color=INK2)


if lat_by:
    fig, ax = plt.subplots(figsize=(8, 4.6), dpi=200)
    xmax = max(2200, max(map(max, lat_by.values())) * 1.05)
    for k, x in lat_by.items():
        cdf(ax, x, SERIES[k], f"{LABEL[k]} (N={len(x)}, p95 {id_num(pct(x, 95))} ms)")
    target(ax, 2000, xmax)
    ax.axhline(95, color=GRID, lw=1.6, zorder=0.5)
    ax.set(xlim=(0, xmax), ylim=(0, 101), xlabel="Latensi telemetri end-to-end (ms)", ylabel="Persen pesan")
    ax.xaxis.set_major_formatter(id_num)
    ax.legend(loc="lower center", bbox_to_anchor=(0.5, 1.01), ncol=2, frameon=False)
    fig.savefig(path("gambar-5.1-cdf-latensi.png"), bbox_inches="tight")
if act:
    fig, ax = plt.subplots(figsize=(8, 3.8), dpi=200)
    xmax = max(1700, max(act) * 1.1)
    cdf(ax, act, SERIES["normal"], "")
    target(ax, 1500, xmax)
    for p in (50, 95):
        v = pct(act, p)
        ax.plot([v], [p], "o", ms=8, color=SERIES["normal"], mec="#ffffff", mew=2)
        ax.annotate(f"p{p} = {id_num(v)} ms", (v, p), xytext=(10, -14), textcoords="offset points")
    ax.set(xlim=(0, xmax), ylim=(0, 101), xlabel=f"Latensi aktuasi, klik sampai ack (ms), N={len(act)}", ylabel="Persen perintah")
    ax.xaxis.set_major_formatter(id_num)
    fig.savefig(path("gambar-5.4-aktuasi.png"), bbox_inches="tight")
print(f"\nSELESAI: {os.path.abspath(D)}")
