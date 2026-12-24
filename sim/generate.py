#!/usr/bin/env python3
"""
generate.py — Generator dataset sintetis Sistem IoT Multi-Node Tandon Air.

Membangkitkan data 28 hari untuk rumah tangga 4 orang dari model berbasis
aktivitas penghuni (mandi, toilet, wudu, dapur, cuci, kebun) yang dialirkan
ke model neraca volume dua tangki:

    PDAM --(pelampung mekanis)--> tandon bawah (Node 1) --pompa--> toren atas (Node 2) --> rumah

Logika kendali mengikuti laporan: L1 auto-fill di gateway (ON <= 30 %, OFF >= 90 %),
L0 di node (kerja kering < 15 % lepas >= 25 %, anti-luber >= 95 % atau pelampung,
pulih <= 85 %), lease data basi > 15 s.

Keluaran (folder --out):
  telemetry_1min.csv      data "terukur" (noise, bias suhu, spike, macet, celah), 1 menit
  events.csv              kejadian L0/L1 dari node dan gateway
  commands.csv            perintah gateway -> node
  ground_truth_1min.csv   aliran dan volume sebenarnya per menit (JANGAN dipakai sebagai input deteksi)
  usage_events.csv        setiap kejadian pemakaian air (siapa, aktivitas, volume, debit)
  daily_truth.csv         ringkasan harian sebenarnya
  scenario_labels.csv     skenario anomali yang disuntikkan (ground truth deteksi)
  config.json             parameter yang dipakai
  tandon_sim.lp.gz        (opsional, --lp) line protocol untuk bucket tandon_sim
  telemetry_5s.csv.gz     (opsional, --raw5s) telemetri mentah 5 s

Contoh:
  python sim/generate.py --out data/sim --seed 2026 --lp
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import os
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

WIB = timezone(timedelta(hours=7))
DT = 5  # detik per langkah simulasi = periode telemetri
STEPS_PER_MIN = 60 // DT

# --------------------------------------------------------------------------------------
# Parameter (semua bisa ditimpa lewat --config file.json)
# --------------------------------------------------------------------------------------
DEFAULT = {
    "start_date": "2026-11-23",          # Senin
    "days": 28,
    "seed": 2026,
    "ablution": True,                    # wudu 5 waktu; matikan dengan --no-wudu
    # Tangki
    "toren_diameter_cm": 105.0,          # toren atas (Node 2), luas 0,866 m2
    "toren_height_cm": 80.0,             # tinggi efektif 0-100 %
    "toren_sensor_offset_cm": 15.0,      # d0: jarak sensor ke garis 100 %
    "tandon_area_m2": 1.0,               # tandon bawah (Node 1) 100 x 100 cm
    "tandon_height_cm": 100.0,
    "tandon_sensor_offset_cm": 15.0,
    "init_toren_pct": 72.0,
    "init_tandon_pct": 92.0,
    # Pompa (Node 1)
    "pump_flow_lpm": 25.0,
    "pump_current_a": 3.0,
    # PDAM ke tandon bawah lewat pelampung mekanis
    "pdam_flow_lpm": 14.0,
    "pdam_float_full_pct": 97.0,         # pelampung menutup penuh
    "pdam_float_band_pct": 6.0,          # terbuka penuh di bawah 91 %
    # Kendali
    "l1_on_pct": 30.0,
    "l1_off_pct": 90.0,
    "l0_overflow_pct": 95.0,
    "l0_overflow_release_pct": 85.0,
    "l0_dry_pct": 15.0,
    "l0_dry_release_pct": 25.0,
    "float_trip_pct": 97.0,
    "stale_s": 15,
    # Sensor
    "noise_toren_pct": 0.12,
    "noise_tandon_pct": 0.10,
    "ripple_fill_pct": 0.35,
    "ripple_pdam_pct": 0.25,
    "spike_prob": 0.0002,
    "temp_mean_c": 29.0,
    "temp_amp_toren_c": 6.0,
    "temp_amp_tandon_c": 1.5,
    "rain_prob": 0.45,                   # musim hujan Nov-Des
    "occupants": 4,
}

PRAYER = {"subuh": 4 + 5 / 60, "zuhur": 11 + 45 / 60, "asar": 15 + 5 / 60,
          "maghrib": 17 + 55 / 60, "isya": 19 + 5 / 60}

PERSONS = ["ayah", "ibu", "anak_sma", "anak_sd"]


# --------------------------------------------------------------------------------------
# Pembangkit kejadian pemakaian
# --------------------------------------------------------------------------------------
class EventBook:
    def __init__(self, rng: np.random.Generator):
        self.rng = rng
        self.rows: list[dict] = []

    def add(self, t_s: float, volume_l: float, flow_lpm: float, person: str, activity: str, fixture: str):
        if volume_l <= 0:
            return
        dur = max(DT / 2, volume_l / flow_lpm * 60.0)
        self.rows.append({"start_s": float(t_s), "dur_s": dur, "volume_l": float(volume_l),
                          "flow_lpm": float(flow_lpm), "person": person,
                          "activity": activity, "fixture": fixture})


def lognorm(rng, mean, cv):
    sigma = math.sqrt(math.log(1 + cv * cv))
    mu = math.log(mean) - sigma * sigma / 2
    return float(rng.lognormal(mu, sigma))


def hm(h: float) -> float:
    """jam desimal -> detik dari tengah malam"""
    return h * 3600.0


def present(intervals_away, t):
    return not any(a <= t < b for a, b in intervals_away)


def build_days(cfg, rng):
    start = datetime.fromisoformat(cfg["start_date"]).replace(tzinfo=WIB)
    days = []
    for d in range(cfg["days"]):
        date = start + timedelta(days=d)
        dow = date.weekday()  # 0 = Senin
        kind = "kerja" if dow < 5 else ("sabtu" if dow == 5 else "minggu")
        days.append({"idx": d, "date": date, "dow": dow, "kind": kind,
                     "rain": bool(rng.random() < cfg["rain_prob"]),
                     "outing": bool(kind == "sabtu" and rng.random() < 0.35) or
                               bool(kind == "minggu" and rng.random() < 0.25)})
    return days


def away_intervals(day, rng):
    """interval tidak di rumah (detik dari 00:00) per orang"""
    a = {p: [] for p in PERSONS}
    if day["kind"] == "kerja":
        a["ayah"].append((hm(6.58) + rng.normal(0, 300), hm(17.42) + rng.normal(0, 1200)))
        a["anak_sma"].append((hm(6.17) + rng.normal(0, 180), hm(15.33) + rng.normal(0, 1500)))
        a["anak_sd"].append((hm(6.67) + rng.normal(0, 180), hm(12.58) + rng.normal(0, 900)))
        if rng.random() < 0.5:  # ibu ke pasar / antar
            t0 = hm(7.0) + rng.uniform(0, 3600)
            a["ibu"].append((t0, t0 + rng.uniform(1800, 3600)))
    if day["outing"]:
        t0 = hm(9.75) + rng.uniform(0, 1800)
        t1 = t0 + rng.uniform(3.5, 5.0) * 3600
        for p in PERSONS:
            a[p].append((t0, t1))
    return a


def gen_day_events(cfg, day, guests: int, book: EventBook, rng):
    base = (day["date"] - datetime.fromisoformat(cfg["start_date"]).replace(tzinfo=WIB)).total_seconds()
    away = away_intervals(day, rng)
    wk = day["kind"] == "kerja"
    people = list(PERSONS) + [f"tamu{i + 1}" for i in range(guests)]
    for g in people[4:]:
        away[g] = []
    adult = {"ayah": True, "ibu": True, "anak_sma": True, "anak_sd": False}
    adult.update({g: True for g in people[4:]})

    def at_home(p, t):
        return present(away[p], t)

    def add(p, t, vol, flow, act, fix):
        if 0 <= t < 86400 and at_home(p, t):
            book.add(base + t, vol, flow, p, act, fix)

    # --- Mandi pagi dan sore (kebiasaan 2x sehari) ---
    if wk:
        pagi = {"anak_sma": (5.33, 8), "ayah": (5.75, 8), "anak_sd": (6.08, 6), "ibu": (8.75, 30)}
        sore = {"anak_sd": (15.75, 25), "anak_sma": (16.33, 20), "ibu": (16.67, 20), "ayah": (17.6, 8)}
    else:
        order = rng.permutation(PERSONS)
        pagi = {p: (6.0 + 0.45 * i + rng.uniform(0, 0.4), 15) for i, p in enumerate(order)}
        sore = {p: (15.75 + 0.35 * i + rng.uniform(0, 0.3), 15) for i, p in enumerate(order)}
    for i, g in enumerate(people[4:]):
        pagi[g] = (6.5 + 0.5 * i, 20)
        sore[g] = (16.0 + 0.4 * i, 20)
    for p in people:
        for sched, skip in ((pagi, 0.04 if wk else 0.10), (sore, 0.05)):
            if p in sched and rng.random() > skip:
                c, sd = sched[p]
                t = hm(c) + rng.normal(0, sd * 60)
                vol = lognorm(rng, 33.0 if adult[p] else 24.0, 0.30)
                add(p, t, vol, rng.uniform(8.0, 10.5), "mandi", "kamar_mandi")

    # --- Toilet (kloset duduk dual flush 3/6 L, isi ulang tangki ~7 L/menit) ---
    w = np.array([0, 0, 0, 0, 1.5, 3.0, 3.0, 2.0, 1.5, 1.2, 1.0, 1.0, 1.3, 1.2, 1.0, 1.0,
                  1.2, 1.3, 1.5, 1.4, 1.3, 1.2, 1.0, 0.3], dtype=float)
    for p in people:
        n = rng.poisson(5.5)
        hours = rng.choice(24, size=n, p=w / w.sum())
        for h in hours:
            t = hm(h) + rng.uniform(0, 3600)
            vol = 6.0 if rng.random() < 0.4 else 3.0
            add(p, t, vol, 7.0, "toilet", "kloset")
        if rng.random() < 0.15:  # ke toilet tengah malam
            add(p, hm(rng.uniform(0.3, 3.8)), 3.0, 7.0, "toilet_malam", "kloset")

    # --- Wudu 5 waktu (keran, rata-rata 3,9-4,4 L, debit ~0,07 L/s) ---
    if cfg["ablution"]:
        for p in people:
            for name, h in PRAYER.items():
                if rng.random() < 0.88:
                    lag = rng.uniform(2, 25) if name != "isya" else rng.uniform(0, 75)
                    t = hm(h) + lag * 60
                    vol = float(np.clip(rng.normal(4.0, 0.8), 2.2, 5.5))
                    add(p, t, vol, 4.2, "wudu", "keran_wudu")

    # --- Kebersihan diri kecil (gosok gigi, cuci muka, cuci tangan) ---
    wh = np.array([0, 0, 0, 0, 1, 3, 3, 1.5, 1, 1, 1, 1, 1.5, 1, 1, 1, 1.5, 1.5, 1.5, 2, 2, 2, 1.5, 0.3])
    for p in people:
        for h in rng.choice(24, size=rng.poisson(6), p=wh / wh.sum()):
            add(p, hm(h) + rng.uniform(0, 3600), rng.uniform(0.5, 2.0), 4.0, "cuci_tangan_gigi", "wastafel")

    # --- Dapur (ibu) ---
    k = 1.4 if guests else 1.0

    def bursts(center_h, spread_min, total_l, n, flow, act, fix, who="ibu"):
        t0 = hm(center_h) + rng.normal(0, spread_min * 60 / 3)
        for j in range(n):
            add(who, t0 + j * rng.uniform(4, 12) * 60, total_l / n * rng.uniform(0.7, 1.3), flow, act, fix)

    bursts(4.9 if wk else 6.5, 30, k * rng.uniform(6, 10), 3, 5.0, "masak", "keran_dapur")
    bursts(10.9, 30, k * rng.uniform(4, 8), 2, 5.0, "masak", "keran_dapur")
    bursts(16.9 if wk else 16.6, 35, k * rng.uniform(6, 12), 3, 5.0, "masak", "keran_dapur")
    bursts(7.4 if wk else 8.3, 25, k * rng.uniform(15, 25), 3, 6.0, "cuci_piring", "keran_dapur")
    bursts(13.1, 30, k * rng.uniform(8, 15), 2, 6.0, "cuci_piring", "keran_dapur")
    bursts(20.0, 35, k * rng.uniform(18, 30), 3, 6.0, "cuci_piring", "keran_dapur")

    # --- Mesin cuci top-load: 3 kali isi (cuci, bilas 1, bilas 2) ~40 L, 12 L/menit ---
    loads = 0
    if day["dow"] in (0, 2, 4) and rng.random() < 0.85:
        loads = 1
    if day["dow"] == 5:
        loads = (1 if rng.random() < 0.95 else 0) + (1 if rng.random() < 0.3 else 0)
    if guests and day["kind"] == "minggu":
        loads += 1
    t_wash = hm(7.75 if wk else 8.0) + rng.uniform(0, 5400)
    for _ in range(loads):
        t = t_wash
        for fill in range(3):
            add("ibu", t, rng.uniform(37, 43), 12.0, "mesin_cuci", "mesin_cuci")
            t += (3.5 + (18 if fill == 0 else 10) + 2) * 60
        t_wash = t + rng.uniform(5, 20) * 60

    # --- Pel lantai, sikat kamar mandi ---
    if rng.random() < (0.85 if wk else 0.7):
        t = hm(8.5) + rng.uniform(0, 5400)
        add("ibu", t, rng.uniform(10, 14), 10.0, "pel_lantai", "keran_cuci")
        if rng.random() < 0.4:
            add("ibu", t + rng.uniform(15, 25) * 60, rng.uniform(8, 12), 10.0, "pel_lantai", "keran_cuci")
    if day["dow"] in (2, 5) and rng.random() < 0.8:
        add("ibu", hm(9.5) + rng.uniform(0, 7200), rng.uniform(20, 30), 9.0, "sikat_kamar_mandi", "kamar_mandi")

    # --- Siram tanaman (dilewati saat hujan) ---
    if not day["rain"] and rng.random() < 0.9:
        if rng.random() < 0.5:
            t = hm(6.75) + rng.uniform(0, 1800)
        else:
            t = hm(16.75) + rng.uniform(0, 2700)
        add("ibu", t, rng.uniform(15, 30), 9.0, "siram_tanaman", "keran_taman")

    # --- Cuci kendaraan hari Minggu ---
    if day["kind"] == "minggu" and not day["rain"]:
        if rng.random() < 0.65:
            add("ayah", hm(7.5) + rng.uniform(0, 7200), rng.uniform(30, 50), 9.0, "cuci_motor", "keran_taman")
        if rng.random() < 0.35:
            add("ayah", hm(8.0) + rng.uniform(0, 5400), rng.uniform(60, 100), 9.0, "cuci_mobil", "keran_taman")
    return len(people)


# --------------------------------------------------------------------------------------
# Skenario anomali berlabel (hari ke-n, 1 = hari pertama)
# --------------------------------------------------------------------------------------
def scenarios(cfg):
    s0 = datetime.fromisoformat(cfg["start_date"]).replace(tzinfo=WIB)

    def T(day, h, m=0):
        return (s0 + timedelta(days=day - 1, hours=h, minutes=m) - s0).total_seconds()

    return [
        dict(id="SC-01", type="telemetry_gap", node="node01", start=T(4, 10, 12), end=T(4, 10, 52),
             magnitude=40, unit="menit", desc="Node 1 putus WiFi, tidak ada telemetri",
             expect="Celah stempel waktu; lease basi menghentikan pengisian bila sedang berjalan"),
        dict(id="SC-02", type="sensor_stuck", node="node02", start=T(5, 13, 10), end=T(5, 15, 40),
             magnitude=150, unit="menit", desc="HC-SR04 toren macet, nilai tetap",
             expect="Varian nol pada level toren selama 2,5 jam"),
        dict(id="SC-03", type="leak_small", node="node02", start=T(8, 21, 0), end=T(11, 17, 0),
             magnitude=5.0, unit="L/jam", desc="Flapper kloset bocor, tangki kloset isi ulang ~1,5 L tiap 18 menit",
             expect="Laju turun level malam (MNF) > 0 pada 3 malam berturut-turut"),
        dict(id="SC-04", type="guests", node="-", start=T(12, 18, 0), end=T(14, 16, 0),
             magnitude=6, unit="orang", desc="Dua tamu menginap, penghuni 6 orang",
             expect="Konsumsi harian naik; bukan kerusakan (anomali kontekstual)"),
        dict(id="SC-05", type="pdam_outage", node="node01", start=T(16, 5, 0), end=T(17, 23, 0),
             magnitude=42, unit="jam", desc="Pasokan PDAM terhenti",
             expect="Tandon bawah turun tanpa isi ulang; trip kerja kering dan lockout"),
        dict(id="SC-06", type="leak_medium", node="node02", start=T(19, 14, 0), end=T(20, 16, 0),
             magnitude=25.0, unit="L/jam", desc="Pipa distribusi retak setelah toren",
             expect="MNF tinggi; aliran kontinu > 12 jam"),
        dict(id="SC-07", type="tap_left_open", node="node02", start=T(21, 9, 20), end=T(21, 10, 35),
             magnitude=7.0, unit="L/menit", desc="Selang taman lupa ditutup setelah cuci kendaraan",
             expect="Aliran kontinu besar 75 menit; auto-fill terpicu di tengah kejadian"),
        dict(id="SC-08", type="pump_degradation", node="node01", start=T(22, 0, 0), end=T(28, 23, 59),
             magnitude=28, unit="% turun debit", desc="Saringan/foot valve tersumbat bertahap",
             expect="Laju isi toren per siklus turun dari ~25 ke ~18 L/menit; arus turun ~8 %"),
        dict(id="SC-09", type="l1_off_missed", node="node02", start=T(24, 0, 0), end=T(24, 23, 59),
             magnitude=95, unit="%", desc="Perintah OFF L1 gagal (ack timeout) pada siklus isi pertama hari itu",
             expect="Level mencapai 95 %, L0 Node 2 menutup katup + buzzer, gateway mematikan pompa"),
        dict(id="SC-10", type="telemetry_gap", node="node02", start=T(22, 2, 5), end=T(22, 2, 25),
             magnitude=20, unit="menit", desc="Node 2 reboot/putus WiFi",
             expect="Celah stempel waktu, boot baru"),
        dict(id="SC-11", type="sensor_spike", node="both", start=0, end=cfg["days"] * 86400,
             magnitude=cfg["spike_prob"], unit="peluang/sampel", desc="Pantulan palsu HC-SR04 acak",
             expect="Pencilan tunggal; tidak memicu L0/L1 karena median 3 sampel"),
        dict(id="SC-12", type="temp_bias", node="both", start=0, end=cfg["days"] * 86400,
             magnitude=0.7, unit="% level", desc="Kecepatan suara berubah dengan suhu ruang udara tangki",
             expect="Bias harian sinusoidal pada level toren, siang lebih rendah"),
    ]


# --------------------------------------------------------------------------------------
# Simulasi neraca volume + kendali
# --------------------------------------------------------------------------------------
def simulate(cfg, seed):
    rng = np.random.default_rng(seed)
    days = build_days(cfg, rng)
    sc = scenarios(cfg)
    scmap = {s["id"]: s for s in sc}
    N = cfg["days"] * 86400 // DT
    t = np.arange(N) * DT

    # --- kejadian pemakaian ---
    book = EventBook(rng)
    occ = np.full(cfg["days"], cfg["occupants"])
    occ_eff = np.full(cfg["days"], float(cfg["occupants"]))
    g = scmap["SC-04"]
    for d in days:
        d0 = d["idx"] * 86400
        guests = 2 if (d0 + 86400 > g["start"] and d0 < g["end"]) else 0
        if guests:
            d["outing"] = False
            ov = min(d0 + 86400, g["end"]) - max(d0, g["start"])
            occ_eff[d["idx"]] = cfg["occupants"] + 2 * ov / 86400
            # tamu hanya selama interval skenario
            n = gen_day_events(cfg, d, guests, book, rng)
            occ[d["idx"]] = n
        else:
            gen_day_events(cfg, d, 0, book, rng)
    ev = pd.DataFrame(book.rows)
    # buang kejadian tamu di luar interval
    is_guest = ev["person"].str.startswith("tamu")
    ev = ev[~is_guest | ((ev["start_s"] >= g["start"]) & (ev["start_s"] < g["end"]))].reset_index(drop=True)

    # tap left open (SC-07) sebagai kejadian pemakaian juga
    s7 = scmap["SC-07"]
    ev = pd.concat([ev, pd.DataFrame([{
        "start_s": s7["start"], "dur_s": s7["end"] - s7["start"],
        "volume_l": s7["magnitude"] * (s7["end"] - s7["start"]) / 60, "flow_lpm": s7["magnitude"],
        "person": "ayah", "activity": "selang_lupa_ditutup", "fixture": "keran_taman"}])], ignore_index=True)
    ev = ev.sort_values("start_s").reset_index(drop=True)

    demand = np.zeros(N)
    for r in ev.itertuples():
        a, b = r.start_s, r.start_s + r.dur_s
        rate = r.volume_l / r.dur_s  # L/s
        i0, i1 = int(a // DT), int(b // DT)
        for i in range(max(i0, 0), min(i1 + 1, N)):
            lo, hi = max(a, i * DT), min(b, (i + 1) * DT)
            if hi > lo:
                demand[i] += rate * (hi - lo)

    # --- kebocoran ---
    leak = np.zeros(N)
    s3 = scmap["SC-03"]  # flapper: isi ulang periodik 1,5 L
    period = 1.5 / s3["magnitude"] * 3600
    tt = s3["start"] + rng.uniform(0, period)
    while tt < s3["end"]:
        i = int(tt // DT)
        for j in range(4):  # 1,5 L dalam ~13 s
            if i + j < N:
                leak[i + j] += 1.5 / 4
        tt += period * rng.uniform(0.9, 1.1)
    s6 = scmap["SC-06"]
    m = (t >= s6["start"]) & (t < s6["end"])
    leak[m] += s6["magnitude"] / 3600 * DT

    # --- PDAM ---
    hour = (t % 86400) / 3600
    mult = np.select([hour < 4, hour < 5, hour < 8, hour < 11, hour < 16, hour < 19, hour < 22],
                     [1.15, 1.0, 0.55, 0.8, 0.9, 0.6, 0.8], 1.05)
    dayf = np.repeat(rng.uniform(0.85, 1.10, cfg["days"]), 86400 // DT)
    pdam_max = cfg["pdam_flow_lpm"] / 60 * DT * mult * dayf
    s5 = scmap["SC-05"]
    pdam_max[(t >= s5["start"]) & (t < s5["end"])] = 0.0

    # --- pompa: degradasi SC-08 ---
    s8 = scmap["SC-08"]
    deg = np.clip((t - s8["start"]) / (s8["end"] - s8["start"]), 0, 1)
    pump_q = cfg["pump_flow_lpm"] / 60 * DT * (1 - 0.28 * deg)
    pump_i = cfg["pump_current_a"] * (1 - 0.08 * deg)

    # --- suhu ruang udara tangki (bias sensor) ---
    rain = np.repeat([d["rain"] for d in days], 86400 // DT)
    amp_t = np.where(rain, 0.5, 1.0) * cfg["temp_amp_toren_c"]
    temp_t = cfg["temp_mean_c"] + amp_t * np.sin(2 * np.pi * (hour - 9) / 24)
    temp_b = cfg["temp_mean_c"] - 1 + cfg["temp_amp_tandon_c"] * np.sin(2 * np.pi * (hour - 10) / 24)

    # --- tangki ---
    At = math.pi * (cfg["toren_diameter_cm"] / 200) ** 2 * 1000 / 100   # L per cm
    Ab = cfg["tandon_area_m2"] * 1000 / 100
    Ht, Hb = cfg["toren_height_cm"], cfg["tandon_height_cm"]
    Vt_max, Vb_max = At * Ht, Ab * Hb
    Vt = Vt_max * cfg["init_toren_pct"] / 100
    Vb = Vb_max * cfg["init_tandon_pct"] / 100

    def meas_level(true_pct, H, d0, temp_c, calib_c=29.0):
        d_true = d0 + (1 - true_pct / 100) * H
        f = math.sqrt((273.15 + temp_c) / (273.15 + calib_c))
        return (H - (d_true * f - d0)) / H * 100

    gap1 = (scmap["SC-01"]["start"], scmap["SC-01"]["end"])
    gap2 = (scmap["SC-10"]["start"], scmap["SC-10"]["end"])
    stuck = (scmap["SC-02"]["start"], scmap["SC-02"]["end"])
    miss = scmap["SC-09"]

    # keluaran 5 s
    n1_lvl = np.full(N, np.nan); n2_lvl = np.full(N, np.nan)
    n1_pump = np.zeros(N, np.int8); n1_amp = np.zeros(N); n1_lock = np.zeros(N, np.int8)
    n2_valve = np.zeros(N, np.int8); n2_float = np.zeros(N, np.int8)
    n1_ok = np.ones(N, bool); n2_ok = np.ones(N, bool)
    gt_served = np.zeros(N); gt_unserved = np.zeros(N); gt_leak = np.zeros(N)
    gt_pump = np.zeros(N); gt_pdam = np.zeros(N); gt_spill = np.zeros(N)
    gt_Vt = np.zeros(N); gt_Vb = np.zeros(N)

    events, commands = [], []
    pump_on = False; valve_open = False; lockout = False
    l0_close = False; filling = False; dry_cnt = 0; ovf_cnt = 0; rel1 = rel2 = 0
    last1 = last2 = None; t_last1 = t_last2 = -1e9
    hist2 = []; stuck_val = None
    pending_pump_on = False; pending_valve_close = False
    miss_armed = True; miss_logged = False; miss_t0 = miss_t1 = miss_rel = None
    boot1, boot2 = 4101, 7302
    noise = rng.normal(0, 1, (N, 2))
    spikes = rng.random((N, 2)) < cfg["spike_prob"]

    def cmd(ts, node, c, state, origin="auto", result="ok", reason=""):
        commands.append(dict(t=ts, node=node, origin=origin, cmd=c, state=state, result=result, reason=reason))

    def evt(ts, node, typ, lvl, amp, detail):
        events.append(dict(t=ts, node=node, type=typ, level_pct=round(lvl, 1), pump_a=round(amp, 2), detail=detail))

    for k in range(N):
        ts = k * DT
        # 1) aliran fisik
        req = demand[k] + leak[k]
        served = min(req, Vt)
        # porsikan bocor vs pemakaian bila toren kosong
        frac = served / req if req > 0 else 1.0
        gt_served[k] = demand[k] * frac
        gt_leak[k] = leak[k] * frac
        gt_unserved[k] = req - served
        Vt -= served
        q = 0.0
        if pump_on and valve_open:
            q = min(pump_q[k], Vb)
            Vb -= q
            Vt += q
            if Vt > Vt_max:
                gt_spill[k] = Vt - Vt_max
                Vt = Vt_max
        gt_pump[k] = q
        lvl_b_true = Vb / Vb_max * 100
        open_frac = min(1.0, max(0.0, (cfg["pdam_float_full_pct"] - lvl_b_true) / cfg["pdam_float_band_pct"]))
        qin = min(pdam_max[k] * open_frac, Vb_max - Vb)
        Vb += qin
        gt_pdam[k] = qin
        gt_Vt[k], gt_Vb[k] = Vt, Vb
        lt, lb = Vt / Vt_max * 100, Vb / Vb_max * 100

        # 2) pengukuran node
        m2 = meas_level(lt, Ht, cfg["toren_sensor_offset_cm"], temp_t[k])
        m2 += noise[k, 0] * (cfg["noise_toren_pct"] + (cfg["ripple_fill_pct"] if q > 0 else 0))
        if spikes[k, 0]:
            m2 = rng.uniform(80, 99)
        m1 = meas_level(lb, Hb, cfg["tandon_sensor_offset_cm"], temp_b[k])
        m1 += noise[k, 1] * (cfg["noise_tandon_pct"] + (cfg["ripple_pdam_pct"] if qin > 0 else 0))
        if spikes[k, 1]:
            m1 = rng.uniform(0, 100)
        if stuck[0] <= ts < stuck[1]:
            if stuck_val is None:
                stuck_val = n2_lvl[k - 1] if k else m2
            m2 = stuck_val
        else:
            stuck_val = None
        m1, m2 = round(min(100.0, max(0.0, m1)), 1), round(min(100.0, max(0.0, m2)), 1)
        flt = 1 if lt >= cfg["float_trip_pct"] else 0
        amp = 0.0
        if pump_on:
            amp = (pump_i[k] * (0.97 + 0.03 * lb / 100) if Vb > 1 else 1.0) + rng.normal(0, 0.03)

        # 3) L0 Node 1 (kerja kering, dengan arus dan level)
        if pump_on:
            dry_cnt = dry_cnt + 1 if (m1 < cfg["l0_dry_pct"] or amp < 1.2) else 0
            if dry_cnt >= 3:
                pump_on = False; lockout = True; dry_cnt = 0
                evt(ts, "node01", "dry_run_trip", m1, amp, "level<15% atau arus<1,2 A selama 3 sampel")
                amp = 0.0
        rel1 = rel1 + 1 if (lockout and m1 >= cfg["l0_dry_release_pct"]) else 0
        if lockout and rel1 >= 3:
            lockout = False; rel1 = 0
            evt(ts, "node01", "lockout_release", m1, 0.0, "level tandon >= 25% selama 3 sampel")
        # L0 Node 2 (anti-luber)
        ovf_cnt = ovf_cnt + 1 if m2 >= cfg["l0_overflow_pct"] else 0
        if (ovf_cnt >= 2 or flt) and not l0_close:
            l0_close = True
            if valve_open:
                valve_open = False
            evt(ts, "node02", "overflow_close", m2, 0.0, "level>=95% atau pelampung; katup ditutup, buzzer ON")
        rel2 = rel2 + 1 if (l0_close and m2 <= cfg["l0_overflow_release_pct"] and not flt) else 0
        if l0_close and rel2 >= 3:
            l0_close = False; rel2 = 0
            if miss_t0 is not None and miss_rel is None:
                miss_rel = ts
            evt(ts, "node02", "overflow_release", m2, 0.0, "level<=85% dan pelampung normal")

        # 4) telemetri sampai ke gateway?
        ok1 = not (gap1[0] <= ts < gap1[1])
        ok2 = not (gap2[0] <= ts < gap2[1])
        n1_ok[k], n2_ok[k] = ok1, ok2
        if ok1:
            last1, t_last1 = m1, ts
        if ok2:
            last2, t_last2 = m2, ts
            hist2 = (hist2 + [m2])[-3:]
        if k and ok1 and not n1_ok[k - 1]:
            boot1 += 1
        if k and ok2 and not n2_ok[k - 1]:
            boot2 += 1

        # 5) L1 gateway (median 3 sampel toren, lease basi > 15 s)
        if pending_pump_on:
            pending_pump_on = False
            if valve_open and not lockout and filling:
                pump_on = True
                cmd(ts, "node01", "pump", "on")
        if pending_valve_close:
            pending_valve_close = False
            if valve_open:
                valve_open = False
                cmd(ts, "node02", "valve", "close")
        fresh = (ts - t_last1 <= cfg["stale_s"]) and (ts - t_last2 <= cfg["stale_s"])
        med2 = sorted(hist2)[len(hist2) // 2] if hist2 else 50.0
        if filling:
            stop, why = False, ""
            if not fresh:
                stop, why = True, "data basi > 15 s"
            elif lockout:
                stop, why = True, "lockout Node 1"
            elif not valve_open and l0_close:
                stop, why = True, "katup ditutup L0 Node 2 (interlock)"
            elif med2 >= cfg["l1_off_pct"]:
                if miss["start"] <= ts < miss["end"] and miss_armed:
                    if not miss_logged:
                        cmd(ts, "node01", "pump", "off", result="timeout", reason="ack tidak diterima")
                        cmd(ts, "node02", "valve", "close", result="timeout", reason="ack tidak diterima")
                        miss_logged = True
                        miss_t0 = ts
                else:
                    stop, why = True, "level >= 90%"
            if stop:
                filling = False
                if why.startswith("katup") and miss_logged and miss_armed:
                    miss_armed = False
                    miss_t1 = ts
                if pump_on:
                    pump_on = False
                    cmd(ts, "node01", "pump", "off", reason=why)
                pending_valve_close = True
                evt(ts, "gw01", "autofill_stop", med2, 0.0, why)
        else:
            if fresh and med2 <= cfg["l1_on_pct"] and not lockout and not l0_close:
                filling = True
                valve_open = True
                cmd(ts, "node02", "valve", "open")
                pending_pump_on = True
                evt(ts, "gw01", "autofill_start", med2, 0.0, "level toren <= 30%")
        if lockout and pump_on:
            pump_on = False

        # 6) simpan sampel telemetri
        n1_lvl[k] = m1 if ok1 else np.nan
        n2_lvl[k] = m2 if ok2 else np.nan
        n1_pump[k] = int(pump_on); n1_amp[k] = max(amp, 0) if pump_on else 0.0
        n1_lock[k] = int(lockout); n2_valve[k] = int(valve_open); n2_float[k] = flt

    if miss_t0 is not None:
        miss["start"], miss["end"] = miss_t0, miss_rel or miss_t1 or miss_t0
    raw = pd.DataFrame({"t": t, "n1_level_pct": n1_lvl, "n1_pump": n1_pump, "n1_pump_a": np.round(n1_amp, 2),
                        "n1_lockout": n1_lock, "n1_ok": n1_ok, "n2_level_pct": n2_lvl, "n2_valve": n2_valve,
                        "n2_float": n2_float, "n2_ok": n2_ok})
    gt = pd.DataFrame({"t": t, "demand_l": gt_served, "unserved_l": gt_unserved, "leak_l": gt_leak,
                       "pump_in_l": gt_pump, "pdam_in_l": gt_pdam, "spill_l": gt_spill,
                       "toren_l": gt_Vt, "tandon_l": gt_Vb})
    meta = dict(Vt_max=Vt_max, Vb_max=Vb_max, At=At, Ab=Ab, days=days, occ=occ, occ_eff=occ_eff, scen=sc)
    return raw, gt, ev, pd.DataFrame(events), pd.DataFrame(commands), meta


# --------------------------------------------------------------------------------------
# Agregasi dan ekspor
# --------------------------------------------------------------------------------------
def to_ts(cfg, secs):
    s0 = pd.Timestamp(cfg["start_date"], tz="Asia/Jakarta")
    return s0 + pd.to_timedelta(np.asarray(secs), unit="s")


def aggregate(cfg, raw, gt, meta):
    raw = raw.copy()
    raw["minute"] = raw["t"] // 60
    g = raw.groupby("minute")
    out = pd.DataFrame(index=g.size().index)
    on1 = raw[raw["n1_ok"]]
    on2 = raw[raw["n2_ok"]]
    g1, g2 = on1.groupby("minute"), on2.groupby("minute")
    out["n1_level_pct"] = g1["n1_level_pct"].mean().round(2)
    out["n1_pump"] = g1["n1_pump"].last()
    out["n1_pump_on_s"] = g1["n1_pump"].sum() * DT
    pa = on1[on1["n1_pump"] == 1].groupby("minute")["n1_pump_a"].mean().round(3)
    out["n1_pump_a"] = pa
    out.loc[out["n1_level_pct"].notna() & out["n1_pump_a"].isna(), "n1_pump_a"] = 0.0
    out["n1_lockout"] = g1["n1_lockout"].last()
    out["n2_level_pct"] = g2["n2_level_pct"].mean().round(2)
    out["n2_valve"] = g2["n2_valve"].last()
    out["n2_valve_open_s"] = g2["n2_valve"].sum() * DT
    out["n2_float"] = g2["n2_float"].max()
    out = out.reset_index()
    out.insert(0, "ts", to_ts(cfg, out["minute"] * 60))
    out = out.drop(columns="minute")
    out = out.dropna(subset=["n1_level_pct", "n2_level_pct"], how="all")
    for c in ["n1_pump", "n1_pump_on_s", "n1_lockout", "n2_valve", "n2_valve_open_s", "n2_float"]:
        out[c] = out[c].astype("Int64")

    gt = gt.copy()
    gt["minute"] = gt["t"] // 60
    gg = gt.groupby("minute")
    gtm = gg[["demand_l", "unserved_l", "leak_l", "pump_in_l", "pdam_in_l", "spill_l"]].sum().round(3)
    gtm["toren_l"] = gg["toren_l"].last().round(2)
    gtm["tandon_l"] = gg["tandon_l"].last().round(2)
    gtm["toren_pct"] = (gtm["toren_l"] / meta["Vt_max"] * 100).round(2)
    gtm["tandon_pct"] = (gtm["tandon_l"] / meta["Vb_max"] * 100).round(2)
    gtm = gtm.reset_index()
    gtm.insert(0, "ts", to_ts(cfg, gtm["minute"] * 60))
    day_idx = (gtm["minute"] // 1440).astype(int)
    gtm["occupants"] = np.asarray(meta["occ"])[day_idx]
    gtm = gtm.drop(columns="minute")
    return out, gtm


def daily_summary(cfg, gtm, cmds, evts, ev, meta):
    d = gtm.copy()
    d["date"] = d["ts"].dt.date
    agg = d.groupby("date").agg(demand_l=("demand_l", "sum"), leak_l=("leak_l", "sum"),
                                unserved_l=("unserved_l", "sum"), pdam_in_l=("pdam_in_l", "sum"),
                                pump_in_l=("pump_in_l", "sum"), spill_l=("spill_l", "sum"),
                                occupants=("occupants", "max"))
    agg["occupants_eff"] = [round(float(meta["occ_eff"][(pd.Timestamp(x) - pd.Timestamp(cfg["start_date"])).days]), 2)
                            for x in agg.index]
    starts = cmds[(cmds["cmd"] == "pump") & (cmds["state"] == "on")].copy() if len(cmds) else pd.DataFrame()
    if len(starts):
        starts["date"] = to_ts(cfg, starts["t"]).date
        agg["pump_starts"] = starts.groupby("date").size().reindex(agg.index, fill_value=0)
    else:
        agg["pump_starts"] = 0
    agg["per_capita_l"] = (agg["demand_l"] / agg["occupants_eff"]).round(1)
    days = {dd["date"].date(): dd for dd in meta["days"]}
    hari = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"]
    agg["hari"] = [hari[days[x]["dow"]] for x in agg.index]
    agg["jenis_hari"] = [days[x]["kind"] for x in agg.index]
    agg["hujan"] = [int(days[x]["rain"]) for x in agg.index]
    agg["pergi_keluarga"] = [int(days[x]["outing"]) for x in agg.index]
    sc_on = []
    for x in agg.index:
        t0 = (pd.Timestamp(x, tz="Asia/Jakarta") - pd.Timestamp(cfg["start_date"], tz="Asia/Jakarta")).total_seconds()
        ids = [s["id"] for s in meta["scen"] if s["type"] not in ("sensor_spike", "temp_bias")
               and s["start"] < t0 + 86400 and s["end"] > t0]
        sc_on.append(";".join(ids))
    agg["skenario"] = sc_on
    agg = agg.round(1).reset_index()
    cols = ["date", "hari", "jenis_hari", "occupants", "occupants_eff", "demand_l", "per_capita_l", "leak_l", "unserved_l",
            "pdam_in_l", "pump_in_l", "pump_starts", "spill_l", "hujan", "pergi_keluarga", "skenario"]
    return agg[cols]


def write_lp(cfg, tel, evts, cmds, path, shift_s=0):
    def ns(ts):
        return int((ts.timestamp() + shift_s))

    with gzip.open(path, "wt") as f:
        for r in tel.itertuples(index=False):
            s = ns(r.ts)
            if not pd.isna(r.n1_level_pct):
                f.write(f"telemetry,node=node01,source=synthetic level_pct={r.n1_level_pct},pump={int(r.n1_pump)}i,"
                        f"pump_on_s={int(r.n1_pump_on_s)}i,pump_a={r.n1_pump_a},lockout={int(r.n1_lockout)}i {s}\n")
            if not pd.isna(r.n2_level_pct):
                f.write(f"telemetry,node=node02,source=synthetic level_pct={r.n2_level_pct},valve={int(r.n2_valve)}i,"
                        f"valve_open_s={int(r.n2_valve_open_s)}i,float={int(r.n2_float)}i {s}\n")
        for r in evts.itertuples(index=False):
            det = str(r.detail).replace('"', "'")
            f.write(f"event,node={r.node},type={r.type},source=synthetic level_pct={r.level_pct},"
                    f"pump_a={r.pump_a},detail=\"{det}\" {ns(r.ts)}\n")
        for r in cmds.itertuples(index=False):
            rs = str(r.reason).replace('"', "'")
            f.write(f"command,node={r.node},origin={r.origin},source=synthetic cmd=\"{r.cmd}\",state=\"{r.state}\","
                    f"result=\"{r.result}\",reason=\"{rs}\" {ns(r.ts)}\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="data/sim")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--config", help="file JSON untuk menimpa parameter")
    ap.add_argument("--no-wudu", action="store_true", help="matikan kejadian wudu")
    ap.add_argument("--lp", action="store_true", help="tulis tandon_sim.lp.gz")
    ap.add_argument("--raw5s", action="store_true", help="tulis telemetry_5s.csv.gz")
    a = ap.parse_args()

    cfg = dict(DEFAULT)
    if a.config:
        with open(a.config) as fh:
            cfg.update(json.load(fh))
    if a.seed is not None:
        cfg["seed"] = a.seed
    if a.no_wudu:
        cfg["ablution"] = False
    os.makedirs(a.out, exist_ok=True)

    raw, gt, ev, evts, cmds, meta = simulate(cfg, cfg["seed"])
    tel, gtm = aggregate(cfg, raw, gt, meta)

    ev_out = ev.copy()
    ev_out.insert(0, "event_id", [f"U{i:05d}" for i in range(1, len(ev_out) + 1)])
    ev_out["start"] = to_ts(cfg, ev_out["start_s"]).strftime("%Y-%m-%dT%H:%M:%S%z")
    ev_out["end"] = to_ts(cfg, ev_out["start_s"] + ev_out["dur_s"]).strftime("%Y-%m-%dT%H:%M:%S%z")
    ev_out["dur_s"] = ev_out["dur_s"].round(0).astype(int)
    ev_out["volume_l"] = ev_out["volume_l"].round(2)
    ev_out["flow_lpm"] = ev_out["flow_lpm"].round(2)
    ev_out = ev_out[["event_id", "start", "end", "dur_s", "person", "activity", "fixture", "volume_l", "flow_lpm"]]

    for df in (evts, cmds):
        if len(df):
            df.insert(0, "ts", to_ts(cfg, df["t"]))
            df.drop(columns="t", inplace=True)

    daily = daily_summary(cfg, gtm, cmds.assign(t=(cmds["ts"] - pd.Timestamp(cfg["start_date"], tz="Asia/Jakarta"))
                                                .dt.total_seconds()), evts, ev, meta)

    sc = pd.DataFrame(meta["scen"])
    sc["start"] = to_ts(cfg, sc["start"]).strftime("%Y-%m-%dT%H:%M:%S%z")
    sc["end"] = to_ts(cfg, sc["end"]).strftime("%Y-%m-%dT%H:%M:%S%z")
    sc = sc.rename(columns={"desc": "description", "expect": "expected_signal"})

    fmt = "%Y-%m-%dT%H:%M:%S%z"
    tel.assign(ts=tel["ts"].dt.strftime(fmt)).to_csv(os.path.join(a.out, "telemetry_1min.csv"), index=False)
    gtm.assign(ts=gtm["ts"].dt.strftime(fmt)).to_csv(os.path.join(a.out, "ground_truth_1min.csv"), index=False)
    ev_out.to_csv(os.path.join(a.out, "usage_events.csv"), index=False)
    evts.assign(ts=evts["ts"].dt.strftime(fmt)).to_csv(os.path.join(a.out, "events.csv"), index=False)
    cmds.assign(ts=cmds["ts"].dt.strftime(fmt)).to_csv(os.path.join(a.out, "commands.csv"), index=False)
    daily.to_csv(os.path.join(a.out, "daily_truth.csv"), index=False)
    sc.to_csv(os.path.join(a.out, "scenario_labels.csv"), index=False)

    info = dict(cfg)
    info.update(toren_volume_l=round(meta["Vt_max"], 1), tandon_volume_l=round(meta["Vb_max"], 1),
                toren_l_per_cm=round(meta["At"], 3), tandon_l_per_cm=round(meta["Ab"], 3),
                step_s=DT, generated_at=datetime.now(WIB).isoformat(timespec="seconds"))
    with open(os.path.join(a.out, "config.json"), "w") as fh:
        json.dump(info, fh, indent=2, ensure_ascii=False)

    if a.raw5s:
        r = raw.copy()
        r.insert(0, "ts", to_ts(cfg, r["t"]).strftime(fmt))
        r.loc[~r["n1_ok"], ["n1_pump", "n1_pump_a", "n1_lockout"]] = np.nan
        r.loc[~r["n2_ok"], ["n2_valve", "n2_float"]] = np.nan
        r.drop(columns=["t", "n1_ok", "n2_ok"]).to_csv(os.path.join(a.out, "telemetry_5s.csv.gz"), index=False)

    if a.lp:
        write_lp(cfg, tel, evts, cmds, os.path.join(a.out, "tandon_sim.lp.gz"))
        print("line protocol ditulis: tandon_sim.lp.gz (geser waktu dilakukan oleh upload.py)")

    print(f"selesai: {len(tel)} baris telemetri, {len(ev_out)} kejadian pemakaian, "
          f"{len(evts)} event, {len(cmds)} perintah -> {a.out}")
    print(daily[["date", "hari", "occupants", "demand_l", "per_capita_l", "leak_l", "unserved_l",
                 "pump_starts", "skenario"]].to_string(index=False))


if __name__ == "__main__":
    main()
