#!/usr/bin/env python3
"""
run.py — Analitik L2 Sistem IoT Multi-Node Tandon Air (A-01 s.d. A-13).

Tahap 1 (metode)   hanya membaca telemetry_1min.csv, events.csv, commands.csv, config.json.
Tahap 2 (evaluasi) baru membuka ground truth untuk menghitung metrik Tabel 5.10-5.12.

Keluaran di --out (default data/analysis), siap dibaca Grafana lewat sumber data Infinity:
  kpi.csv            angka ringkasan (satu baris)
  level_10min.csv    level kedua tangki setelah pembersihan
  daily.csv          pemakaian harian, perkiraan bocor, status hari           (A-01, A-02)
  profile_hour.csv   profil 24 jam hari kerja dan akhir pekan                 (A-03)
  night_flow.csv     aliran minimum malam dan ambang                          (A-04)
  leak_timeline.csv  interval aliran abnormal: terdeteksi vs label            (A-04, A-05)
  usage_share.csv    porsi volume per jenis pemakaian                         (A-06)
  pump_cycle.csv     laju isi dan arus per siklus pompa                       (A-07)
  pdam_hour.csv      laju pasokan PDAM per jam                                (A-08)
  autonomy.csv       sisa jam air, per jam                                    (A-09)
  hourly.csv         aliran keluar toren per jam dan prakiraan minggu uji      (A-01, A-10)
  forecast_daily.csv prakiraan vs hasil rekonstruksi per hari, minggu uji      (A-10)
  whatif.csv         perbandingan ambang L1                                   (A-11)
  quality.csv        kualitas data per node                                   (A-12)
  findings.csv       daftar temuan dengan waktu, bukti, dan label yang cocok  (A-02..A-13)
  metrics.csv        isi Tabel 5.10-5.12 (hasil metode, nilai sebenarnya, galat)

Contoh:
  python analytics/run.py --data data/sim --out data/analysis
"""
from __future__ import annotations

import argparse
import json
import os

import numpy as np
import pandas as pd

TZ = "Asia/Jakarta"

# --------------------------------------------------------------------------------------
# Parameter metode (ditetapkan sebelum ground truth dibuka)
# --------------------------------------------------------------------------------------
P = {
    "occupants": 4,
    "hampel_win": 7, "hampel_dev_pct": 0.8,      # A-12 spike
    "stuck_min": 15,                              # A-12 nilai identik berturut-turut
    "mnf_window_min": 60, "mnf_step_min": 15,     # A-04 jendela aliran malam 01.00-04.00
    "mnf_low_lph": 2.0, "mnf_high_lph": 10.0,     # rendah: 2 malam berturut-turut; tinggi: 1 malam
    "cont_pause_min": 30, "cont_pause_l": 0.8,    # A-05 "jeda" = 30 menit dengan aliran < 0,8 L
    "cont_hours": 6.0,                            # alarm bila tanpa jeda selama 6 jam
    "burst_lpm": 4.0, "burst_min": 30,            # alarm bila rata-rata >= 4 L/menit selama 30 menit
    "pump_drop": 0.10, "pump_base_cycles": 15,    # A-07
    "refill_start_pct": 90.0,                     # A-08
    "pdam_dead_lpm": 0.3, "pdam_dead_min": 120,
    "day_dev": 0.25,                              # A-02 hari tidak biasa bila > 25 % di atas median jenis hari
    "test_days": 7,                               # A-10
}


def iso(ts):
    """RFC 3339 dengan titik dua pada zona waktu (format yang dikenali Infinity)."""
    return pd.Series(pd.DatetimeIndex(ts)).map(lambda x: "" if pd.isna(x) else x.isoformat(timespec="seconds")).values


def hhmm(h):
    return f"{int(h):02d}.00"


def runs(mask):
    """interval [i0, i1) dari deret boolean"""
    m = np.asarray(mask, bool).astype(np.int8)
    d = np.diff(np.concatenate([[0], m, [0]]))
    return list(zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1)))


def read_ts(path):
    df = pd.read_csv(path)
    df["ts"] = pd.to_datetime(df["ts"], utc=True).dt.tz_convert(TZ)
    return df


# --------------------------------------------------------------------------------------
# Tahap 1 — metode
# --------------------------------------------------------------------------------------
class Analysis:
    def __init__(self, data_dir):
        self.dir = data_dir
        self.cfg = json.load(open(os.path.join(data_dir, "config.json")))
        self.Lt = self.cfg["toren_volume_l"] / 100      # liter per 1 % toren
        self.Lb = self.cfg["tandon_volume_l"] / 100     # liter per 1 % tandon bawah
        t = read_ts(os.path.join(data_dir, "telemetry_1min.csv")).set_index("ts")
        idx = pd.date_range(t.index[0].normalize(), t.index[-1].normalize() + pd.Timedelta(days=1), freq="min",
                            inclusive="left")
        self.t = t.reindex(idx)
        self.ev = read_ts(os.path.join(data_dir, "events.csv"))
        self.cmd = read_ts(os.path.join(data_dir, "commands.csv"))
        self.find: list[dict] = []
        self.res: dict = {}

    def add(self, aid, jenis, start, end, detail, known_at=None):
        self.find.append(dict(id=aid, jenis=jenis, mulai=start, selesai=end, detail=detail,
                              diketahui=known_at if known_at is not None else end))

    # A-12 ------------------------------------------------------------------------------
    def quality(self):
        rows = []
        self.clean = {}
        for node, col, nama in (("node01", "n1_level_pct", "Tandon bawah"), ("node02", "n2_level_pct", "Toren atas")):
            x = self.t[col]
            gaps = [(a, b) for a, b in runs(x.isna()) if b - a >= 2]
            med = x.rolling(P["hampel_win"], center=True, min_periods=3).median()
            spike = ((x - med).abs() > P["hampel_dev_pct"]) & x.notna()
            if node == "node02":                       # saat pengisian level memang naik cepat
                spike &= ~(self.t["n2_valve_open_s"].fillna(0).rolling(3, center=True, min_periods=1).max() > 0)
            else:                                      # tandon bawah: hanya nilai satu menit yang kembali lagi
                spike &= ((x - x.shift(1)) * (x - x.shift(-1)) > 0)
            same = x.diff().abs() < 1e-9
            stuck = [(max(a - 1, 0), b) for a, b in runs(same) if b - a >= P["stuck_min"]]
            bad = spike.copy()
            for a, b in stuck:
                bad.iloc[a + 1:b] = True
            y = x.mask(bad)
            self.clean[node] = y.interpolate("time", limit_direction="both")
            n_gap = int(sum(b - a for a, b in gaps))
            n_stuck = int(sum(b - a for a, b in stuck))
            rows.append(dict(node=node, tangki=nama, kelengkapan_pct=round(100 * x.notna().mean(), 2), celah_menit=n_gap,
                             spike=int(spike.sum()), macet_menit=n_stuck))
            for a, b in gaps:
                self.add("A-12", f"Celah telemetri {node}", x.index[a], x.index[b - 1] + pd.Timedelta(minutes=1),
                         f"{b - a} menit tanpa data")
            for a, b in stuck:
                self.add("A-12", f"Sensor macet {node}", x.index[a], x.index[b - 1] + pd.Timedelta(minutes=1),
                         f"nilai tetap {x.iloc[a]:.2f} % selama {b - a} menit",
                         known_at=x.index[a] + pd.Timedelta(minutes=P["stuck_min"]))
        self.res["quality"] = pd.DataFrame(rows)

    # A-07 (laju isi) dan A-01 ----------------------------------------------------------
    def cycles(self):
        on = self.t["n1_pump_on_s"].fillna(0) > 0
        lv = self.clean["node02"]
        rec = []
        self.inflow = pd.Series(0.0, index=self.t.index)
        for a, b in runs(on):
            full = [i for i in range(a, b) if self.t["n1_pump_on_s"].iloc[i] == 60]
            if len(full) < 6:
                continue
            i0, i1 = full[0], full[-1]
            seg = lv.iloc[i0:i1 + 1].values
            k = 4                                               # kemiringan 4 menit
            slope = (seg[k:] - seg[:-k]) / k * self.Lt
            q = float(np.percentile(slope, 75))                 # pemakaian hanya menurunkan kemiringan
            amp = float(self.t["n1_pump_a"].iloc[full].mean())
            rec.append(dict(ts=self.t.index[a], laju_lpm=q, arus_a=amp, a=a, b=b,
                            durasi_menit=float(self.t["n1_pump_on_s"].iloc[a:b].sum() / 60)))
        c = pd.DataFrame(rec)
        # debit pompa tidak turun lalu pulih dalam satu siklus: pakai median 3 siklus agar pemakaian besar
        # yang bersamaan dengan pengisian tidak terbaca sebagai debit pompa rendah
        med3 = c["laju_lpm"].rolling(3, center=True, min_periods=1).median()
        q_used = c["laju_lpm"].where(c["laju_lpm"] > 0.9 * med3, med3)
        for r, q in zip(c.itertuples(), q_used):
            self.inflow.iloc[r.a:r.b] = q * self.t["n1_pump_on_s"].iloc[r.a:r.b].fillna(0).values / 60
        c = c.drop(columns=["a", "b"])
        base = c["laju_lpm"].iloc[:P["pump_base_cycles"]].median()
        c["ambang_lpm"] = base * (1 - P["pump_drop"])
        c["laju_halus_lpm"] = c["laju_lpm"].rolling(3, min_periods=1).median()
        low = c["laju_halus_lpm"] < c["ambang_lpm"]
        first = None
        for a, b in runs(low):
            if b == len(c):                                     # turun dan tidak pulih
                first = c["ts"].iloc[a]
        self.pump = c
        self.pump_first = first
        self.pump_base = float(base)
        if first is not None:
            last = c["laju_lpm"].iloc[-3:].median()
            self.add("A-07", "Kinerja pompa turun", first, c["ts"].iloc[-1],
                     f"laju isi {base:.1f} menjadi {last:.1f} L/menit, arus {c['arus_a'].iloc[:10].mean():.2f} menjadi "
                     f"{c['arus_a'].iloc[-3:].mean():.2f} A", known_at=first)

    def outflow(self):
        """A-01: aliran keluar toren = -dV + volume masuk dari pompa (tidak dipotong nol agar tidak bias)."""
        dv = self.clean["node02"].diff().fillna(0) * self.Lt
        # rata-rata menit tertinggal setengah menit dari akhir menit; geser inflow agar selaras
        infl = (self.inflow + self.inflow.shift(1).fillna(0)) / 2
        self.out_min = -dv + infl
        self.out_hour = self.out_min.resample("h").sum().clip(lower=0)
        self.out_day = self.out_min.resample("D").sum()

    # A-04 ------------------------------------------------------------------------------
    def night_flow(self):
        lv = self.clean["node02"]
        raw = self.t["n2_level_pct"]
        w, st = P["mnf_window_min"], P["mnf_step_min"]
        rec = []
        for day in self.out_day.index:
            best = np.nan
            for s in range(60, 240 - w + 1, st):
                t0 = day + pd.Timedelta(minutes=s)
                seg = lv.loc[t0:t0 + pd.Timedelta(minutes=w - 1)]
                if (self.t["n2_valve_open_s"].loc[seg.index].fillna(0) > 0).any() or raw.loc[seg.index].isna().mean() > .2:
                    continue
                y = seg.values
                n = len(y)
                i, j = np.triu_indices(n, k=10)
                sl = np.median((y[j] - y[i]) / (j - i))          # Theil-Sen
                q = -sl * 60 * self.Lt
                best = q if np.isnan(best) else min(best, q)
            rec.append((day, best))
        m = pd.DataFrame(rec, columns=["ts", "mnf_lph"])
        m["di_atas"] = m["mnf_lph"] > P["mnf_low_lph"]
        flag = np.zeros(len(m), bool)
        self.leaks = []
        for a, b in runs(m["di_atas"]):
            peak = m["mnf_lph"].iloc[a:b].max()
            if b - a >= 2 or peak > P["mnf_high_lph"]:
                flag[a:b] = True
                hi = [i for i in range(a, b) if m["mnf_lph"].iloc[i] > P["mnf_high_lph"]]
                known = m["ts"].iloc[hi[0] if hi else a + 1] + pd.Timedelta(hours=4)
                rate = m["mnf_lph"].iloc[a:b].median()
                s, e = m["ts"].iloc[a] + pd.Timedelta(hours=1), m["ts"].iloc[b - 1] + pd.Timedelta(hours=4)
                self.leaks.append(dict(start=s, end=e, rate=rate, known=known))
                self.add("A-04", "Bocor malam", s, e, f"aliran malam {rate:.1f} L/jam pada {b - a} malam", known_at=known)
        m["bocor"] = flag
        m["ambang_lph"] = P["mnf_low_lph"]
        self.mnf = m

    # A-05 ------------------------------------------------------------------------------
    def continuous(self):
        f = self.out_min
        w = P["cont_pause_min"]
        roll = f.rolling(w).sum()
        # jeda: 30 menit dengan aliran di bawah ambang; di luar itu dianggap mengalir
        pause_end = roll < P["cont_pause_l"]
        paused = pd.Series(False, index=f.index)
        pe = np.flatnonzero(pause_end.values)
        mark = np.zeros(len(f) + 1, int)
        for i in pe:
            mark[max(i - w + 1, 0)] += 1
            mark[i + 1] -= 1
        paused[:] = np.cumsum(mark)[:-1] > 0
        self.cont = []
        need = int(P["cont_hours"] * 60)
        for a, b in runs(~paused):
            if b - a >= need:
                vol = f.iloc[a:b].sum()
                self.cont.append((f.index[a], f.index[b - 1]))
                self.add("A-05", "Aliran tanpa jeda", f.index[a], f.index[b - 1],
                         f"{(b - a) / 60:.1f} jam tanpa jeda 30 menit, {vol:.0f} L", known_at=f.index[a + need - 1])
        self.burst = []
        bw = P["burst_min"]
        rate = f.rolling(bw).mean()
        steady = f.rolling(5, center=True, min_periods=1).mean().rolling(bw - 4).min() > 1.0
        for a, b in runs((rate >= P["burst_lpm"]) & steady):
            s, e = f.index[max(a - bw + 1, 0)], f.index[b - 1]
            self.burst.append((s, e))
            self.add("A-05", "Aliran besar terus-menerus", s, e,
                     f"rata-rata {f.loc[s:e].mean():.1f} L/menit, {f.loc[s:e].sum():.0f} L", known_at=f.index[a])

    # A-02, A-03 ------------------------------------------------------------------------
    def daily(self):
        d = pd.DataFrame({"keluar_l": self.out_day})
        leak = pd.Series(0.0, index=d.index)
        for lk in self.leaks:
            # perkiraan rentang bocor: dari alarm A-05 yang tumpang tindih bila ada, bila tidak dari malam pertama/terakhir
            s, e = lk["start"], lk["end"]
            for a, b in self.cont:
                if a <= e and b >= s:
                    s, e = min(s, a), max(e, b)
            for day in d.index:
                h = (min(e, day + pd.Timedelta(days=1)) - max(s, day)).total_seconds() / 3600
                if h > 0:
                    leak[day] += h * lk["rate"]
        d["bocor_l"] = leak
        d["pakai_l"] = d["keluar_l"] - d["bocor_l"]
        d["akhir_pekan"] = d.index.dayofweek >= 5
        for wk in (False, True):
            m = d["akhir_pekan"] == wk
            d.loc[m, "median_jenis"] = d.loc[m, "pakai_l"].median()
        d["rasio"] = d["pakai_l"] / d["median_jenis"]
        burst_days = {s.normalize() for s, _ in self.burst}
        leak_days = set(d.index[leak > 0])
        unusual = d["rasio"] > 1 + P["day_dev"]
        d["status"] = np.where(d.index.isin(list(burst_days)), "aliran abnormal",
                               np.where(d.index.isin(list(leak_days)), "bocor",
                                        np.where(unusual, "pemakaian tinggi", "normal")))
        d["liter_per_orang"] = d["pakai_l"] / P["occupants"]
        self.day = d
        for a, b in runs((d["status"] == "pemakaian tinggi").values):
            self.add("A-02", "Pemakaian harian tinggi", d.index[a], d.index[b - 1] + pd.Timedelta(days=1),
                     f"{d['pakai_l'].iloc[a:b].mean():.0f} L/hari, {100 * (d['rasio'].iloc[a:b].mean() - 1):.0f} % di atas median")
        self.normal_days = d.index[(d["status"] == "normal")]
        ok = self.out_hour[self.out_hour.index.normalize().isin(self.normal_days)]
        g = ok.groupby([ok.index.dayofweek >= 5, ok.index.hour]).mean()
        self.prof = pd.DataFrame({"hari_kerja": g[False], "akhir_pekan": g[True]})
        self.prof_all = ok.groupby(ok.index.hour).mean()

    # A-06 ------------------------------------------------------------------------------
    def disaggregate(self):
        f = self.out_min.values
        thr = 0.9                                               # L per menit di atas noise
        ev = []
        for a, b in runs(f > thr):
            vol = float(np.clip(f[max(a - 1, 0):b + 1], 0, None).sum())
            ev.append([a, b, vol])
        rows = []
        for a, b, vol in ev:
            ts = self.out_min.index[a]
            h = ts.hour + ts.minute / 60
            dur = b - a
            rate = vol / max(dur, 1)
            if vol >= 60:
                kat = "Lainnya"                                 # gabungan beberapa pemakaian / kebun / kendaraan
            elif vol >= 34 and 7.5 <= h <= 13 and rate > 7.5:
                kat = "Mesin cuci"
            elif vol >= 15 and (4.8 <= h <= 10 or 15 <= h <= 19):
                kat = "Mandi"
            elif 2.2 <= vol < 7.5:
                kat = "Toilet dan wudu"
            else:
                kat = "Dapur, cuci, lainnya"
            rows.append((ts, self.out_min.index[b - 1], vol, kat))
        u = pd.DataFrame(rows, columns=["mulai", "selesai", "volume_l", "kategori"])
        u["kategori"] = u["kategori"].replace({"Lainnya": "Dapur, cuci, lainnya"})
        self.use = u

    # A-08 ------------------------------------------------------------------------------
    def pdam(self):
        lv = self.clean["node01"]
        off = self.t["n1_pump_on_s"].fillna(0).rolling(3, center=True, min_periods=1).max() == 0
        low = lv < P["refill_start_pct"]
        ok = off & low & self.t["n1_level_pct"].notna()
        rate = (lv.diff().rolling(5, center=True, min_periods=3).mean() * self.Lb).where(ok)
        self.dead = []
        r30 = rate.rolling(30, min_periods=20).mean()
        dead = (r30 < P["pdam_dead_lpm"]) & ok
        # satukan potongan yang hanya terputus oleh pompa menyala
        iv = [(a, b) for a, b in runs(dead)]
        merged = []
        for a, b in iv:
            if merged and (~ok.iloc[merged[-1][1]:a]).mean() > 0.3 and a - merged[-1][1] < 180:
                merged[-1][1] = b
            else:
                merged.append([a, b])
        for a, b in merged:
            a0 = max(a - 29, 0)
            if b - a0 >= P["pdam_dead_min"]:
                s, e = lv.index[a0], lv.index[b - 1]
                self.dead.append((s, e))
                self.add("A-08", "Pasokan PDAM berhenti", s, e, f"{(b - a0) / 60:.1f} jam tanpa isi ulang di bawah 90 %",
                         known_at=lv.index[min(a0 + P["pdam_dead_min"], len(lv) - 1)])
        good = rate.copy()
        for s, e in self.dead:
            good.loc[s:e] = np.nan
        g = good.groupby(good.index.hour)
        self.pdam_hour = pd.DataFrame({"laju_lpm": g.mean(), "menit_data": g.count()})

    # A-10 ------------------------------------------------------------------------------
    def forecast(self):
        h = self.out_hour
        cut = self.out_day.index[-P["test_days"]]
        train, test = h[h.index < cut], h[h.index >= cut]
        tr = train[train.index.normalize().isin(self.normal_days)]
        prof = tr.groupby([tr.index.dayofweek >= 5, tr.index.hour]).mean()
        fc = pd.Series([prof.get((ts.dayofweek >= 5, ts.hour), np.nan) for ts in test.index], index=test.index)
        naive = pd.Series(h.shift(24 * 7).loc[test.index].values, index=test.index)
        self.fc = pd.DataFrame({"hasil_l": test, "prakiraan_l": fc, "naive_l": naive})
        self.fc_prof = prof

    # A-09 ------------------------------------------------------------------------------
    def autonomy(self):
        vt = (self.clean["node02"].resample("h").first() * self.Lt)
        vb = ((self.clean["node01"].resample("h").first() - self.cfg["l0_dry_pct"]).clip(lower=0) * self.Lb)
        stock = vt + vb
        prof = self.fc_prof
        need = np.array([prof.get((ts.dayofweek >= 5, ts.hour), 0.0) for ts in
                         pd.date_range(stock.index[0], stock.index[-1] + pd.Timedelta(days=6), freq="h")])
        cs = np.concatenate([[0], np.cumsum(need)])
        hrs = []
        for i, s in enumerate(stock.values):
            j = np.searchsorted(cs, cs[i] + s)
            hrs.append(min(j, len(cs) - 1) - i)
        self.auto = pd.DataFrame({"stok_l": stock.values, "sisa_jam": hrs}, index=stock.index)

    # A-11 ------------------------------------------------------------------------------
    def minute_usage(self):
        """pecah total per jam ke menit memakai bobot menit yang jelas ada aliran"""
        f = self.out_min
        w = f.where(f > 0.7, 0.0)
        key = f.index.floor("h")
        tot = self.out_hour.reindex(key).values
        ws = w.groupby(key).transform("sum").values
        n = w.groupby(key).transform("size").values
        return np.where(ws > 0, w.values / np.where(ws > 0, ws, 1) * tot, tot / n)

    def simulate_l1(self, usage, on, off):
        lv, filling, starts, low = 72.0, False, 0, 100.0
        q = self.pump_base / self.Lt
        run = 0
        ys = usage / self.Lt
        for u in ys:
            if not filling and lv <= on:
                filling = True
                starts += 1
            if filling:
                lv += q
                run += 1
            lv -= u
            if filling and lv >= off:
                filling = False
            low = min(low, lv)
        days = len(usage) / 1440
        return starts / days, low, run / days

    def whatif(self):
        u = self.minute_usage()
        rows = []
        for on, off in ((30, 90), (40, 80), (20, 95)):
            s, lo, r = self.simulate_l1(u, on, off)
            rows.append(dict(ambang=f"{on}/{off}", start_per_hari=s, level_min_pct=lo, menit_pompa_per_hari=r))
        self.wi = pd.DataFrame(rows)

    # A-13 ------------------------------------------------------------------------------
    def protection(self):
        e, c = self.ev, self.cmd
        self.prot = {}
        trips = e[e["type"] == "dry_run_trip"]
        rel = e[e["type"] == "lockout_release"]
        for r in trips.itertuples():
            nx = rel[rel["ts"] > r.ts]["ts"]
            end = nx.iloc[0] if len(nx) else self.t.index[-1]
            m = r.ts.floor("min") + pd.Timedelta(minutes=1)
            ok = self.t["n1_pump_on_s"].get(m, 0) == 0
            self.add("A-13", "Trip kerja kering dan lockout", r.ts, end,
                     f"level {r.level_pct:.1f} %, lockout {(end - r.ts).total_seconds() / 3600:.1f} jam, "
                     f"pompa berhenti {'terkonfirmasi' if ok else 'TIDAK terkonfirmasi'} telemetri", known_at=r.ts)
        rl = e[e["type"] == "overflow_release"]
        for r in e[e["type"] == "overflow_close"].itertuples():
            nx = rl[rl["ts"] > r.ts]["ts"]
            end = nx.iloc[0] if len(nx) else self.t.index[-1]
            self.add("A-13", "Anti-luber L0", r.ts, end, f"level {r.level_pct:.1f} %, katup ditutup node", known_at=r.ts)
        to = c[c["result"] == "timeout"]
        for ts, g in to.groupby("ts"):
            self.add("A-13", "Perintah tanpa ack", ts, ts, ", ".join(f"{a} {b}" for a, b in zip(g["cmd"], g["state"])),
                     known_at=ts)
        self.prot = dict(trip=len(trips), luber=int((e["type"] == "overflow_close").sum()), timeout=len(to),
                         siklus=int((e["type"] == "autofill_start").sum()))

    def run(self):
        for step in (self.quality, self.cycles, self.outflow, self.night_flow, self.continuous, self.daily,
                     self.disaggregate, self.pdam, self.forecast, self.autonomy, self.whatif, self.protection):
            step()
        return self


# --------------------------------------------------------------------------------------
# Tahap 2 — evaluasi terhadap ground truth
# --------------------------------------------------------------------------------------
def evaluate(a: Analysis):
    g = read_ts(os.path.join(a.dir, "ground_truth_1min.csv")).set_index("ts")
    use = pd.read_csv(os.path.join(a.dir, "usage_events.csv"))
    for c in ("start", "end"):
        use[c] = pd.to_datetime(use[c], utc=True).dt.tz_convert(TZ)
    sc = pd.read_csv(os.path.join(a.dir, "scenario_labels.csv"))
    for c in ("start", "end"):
        sc[c] = pd.to_datetime(sc[c], utc=True).dt.tz_convert(TZ)
    S = sc.set_index("id")
    truth_out = g["demand_l"] + g["leak_l"]
    M = []

    def row(tabel, aid, metrik, hasil, benar, galat):
        M.append(dict(tabel=tabel, id=aid, metrik=metrik, hasil=hasil, sebenarnya=benar, galat=galat))

    f1 = lambda x: f"{x:.1f}".replace(".", ",")
    f2 = lambda x: f"{x:.2f}".replace(".", ",")

    # A-04
    leak_iv = [(S.loc[i, "start"], S.loc[i, "end"]) for i in ("SC-03", "SC-06")]
    night_true = np.array([any(s < d + pd.Timedelta(hours=4) and e > d + pd.Timedelta(hours=1) for s, e in leak_iv)
                           for d in a.mnf["ts"]])
    pred = a.mnf["bocor"].values
    tp, fp, fn = int((pred & night_true).sum()), int((pred & ~night_true).sum()), int((~pred & night_true).sum())
    pr, rc = tp / max(tp + fp, 1), tp / max(tp + fn, 1)
    fs = 2 * pr * rc / max(pr + rc, 1e-9)
    det = []
    for s, e in leak_iv:
        k = [x["diketahui"] for x in a.find if x["id"] in ("A-04", "A-05") and x["mulai"] < e and x["selesai"] > s
             and x["jenis"] != "Aliran besar terus-menerus"]
        k = [x for x in k if x >= s]
        if k:
            det.append((min(k) - s).total_seconds() / 60)
    row("5.10", "A-04", "Presisi (malam)", f2(pr), f"{int(night_true.sum())} malam bocor", f"{fp} alarm palsu")
    row("5.10", "A-04", "Recall (malam)", f2(rc), f"{int(night_true.sum())} malam bocor", f"{fn} terlewat")
    row("5.10", "A-04", "F1", f2(fs), "1,00", "")
    row("5.10", "A-04", "Rata-rata waktu deteksi (menit)", f"{np.mean(det):.0f}" if det else "-",
        "; ".join(f"{i}: {x / 60:.1f} jam".replace(".", ",") for i, x in zip(("SC-03", "SC-06"), det)), "")

    # A-11
    true_u = truth_out.values
    for r in a.wi.itertuples():
        s, lo, _ = a.simulate_l1(true_u, *[int(v) for v in r.ambang.split("/")])
        row("5.11", "A-11", f"{r.ambang}: start pompa per hari", f2(r.start_per_hari), f2(s), f2(r.start_per_hari - s))
        row("5.11", "A-11", f"{r.ambang}: level toren minimum (%)", f1(r.level_min_pct), f1(lo), f1(r.level_min_pct - lo))
    a.wi["start_sebenarnya"] = [a.simulate_l1(true_u, *[int(v) for v in x.split("/")])[0] for x in a.wi["ambang"]]

    # A-01
    td = truth_out.resample("D").sum()
    mape = float((abs(a.out_day - td) / td).mean() * 100)
    row("5.12", "A-01", "Rata-rata aliran keluar toren (L/hari)", f"{a.out_day.mean():.0f}", f"{td.mean():.0f}",
        f"MAPE harian {f1(mape)} %")
    # A-02
    occ_days = a.normal_days
    dem = g["demand_l"].resample("D").sum()
    for wk, nm in ((False, "hari kerja"), (True, "akhir pekan")):
        k = occ_days[(occ_days.dayofweek >= 5) == wk]
        x, y = a.day.loc[k, "liter_per_orang"].mean(), dem.loc[k].mean() / 4
        row("5.12", "A-02", f"L/orang/hari, {nm} normal", f1(x), f1(y), f"{f1(100 * (x - y) / y)} %")
    # A-03
    th = g["demand_l"].resample("h").sum()
    th = th[th.index.normalize().isin(occ_days)]
    tp_ = th.groupby(th.index.hour).mean()
    x, y = a.prof_all.max() / a.prof_all.mean(), tp_.max() / tp_.mean()
    row("5.12", "A-03", "Jam puncak dan faktor jam puncak", f"{hhmm(a.prof_all.idxmax())}; {f2(x)}",
        f"{hhmm(tp_.idxmax())}; {f2(y)}", f2(x - y))
    # A-05
    for i, jenis in (("SC-06", ("Aliran tanpa jeda",)), ("SC-07", ("Aliran besar terus-menerus",))):
        s, e = S.loc[i, "start"], S.loc[i, "end"]
        k = [x["diketahui"] for x in a.find if x["id"] == "A-05" and x["jenis"] in jenis and x["mulai"] < e and x["selesai"] > s]
        if k:
            row("5.12", "A-05", f"Waktu alarm {i}", min(k).strftime("%d/%m %H.%M"), s.strftime("%d/%m %H.%M"),
                f"{(min(k) - s).total_seconds() / 60:.0f} menit setelah mulai")
        else:
            row("5.12", "A-05", f"Waktu alarm {i}", "tidak terdeteksi", s.strftime("%d/%m %H.%M"), "-")
    n_fp = sum(1 for x in a.find if x["id"] == "A-05" and not any(x["mulai"] < S.loc[i, "end"] and x["selesai"] > S.loc[i, "start"]
                                                                  for i in ("SC-03", "SC-06", "SC-07")))
    row("5.12", "A-05", "Alarm tanpa kejadian berlabel", f"{n_fp}", "0", "pagi hari saat ada tamu (SC-04)" if n_fp else "")
    # A-06
    big = use[(use["volume_l"] >= 2.0) & (use["activity"] != "selang_lupa_ditutup")].reset_index(drop=True)
    tol = pd.Timedelta(minutes=1)
    hit = np.zeros(len(big), bool)
    mt = np.zeros(len(a.use), bool)
    for i, r in enumerate(big.itertuples()):
        m = (a.use["mulai"] <= r.end + tol) & (a.use["selesai"] >= r.start - tol)
        free = np.flatnonzero(m.values & ~mt)
        if len(free):
            hit[i] = True
            mt[free[0]] = True
    pred_n = int((a.use["volume_l"] >= 1.5).sum())
    tp6 = int(hit.sum())
    p6, r6 = tp6 / max(pred_n, 1), tp6 / len(big)
    row("5.12", "A-06", "F1 deteksi kejadian pemakaian ≥ 2 L", f2(2 * p6 * r6 / (p6 + r6)), f"{len(big)} kejadian",
        f"presisi {f2(p6)}, recall {f2(r6)}")
    mp = {"mandi": "Mandi", "toilet": "Toilet dan wudu", "toilet_malam": "Toilet dan wudu", "wudu": "Toilet dan wudu",
          "mesin_cuci": "Mesin cuci"}
    norm = use[use["start"].dt.normalize().isin(occ_days)]
    tr = norm.assign(k=norm["activity"].map(mp).fillna("Dapur, cuci, lainnya")).groupby("k")["volume_l"].sum()
    me = a.use[a.use["mulai"].dt.normalize().isin(occ_days)].groupby("kategori")["volume_l"].sum()
    order = ["Mandi", "Toilet dan wudu", "Mesin cuci", "Dapur, cuci, lainnya"]
    share = pd.DataFrame({"kategori": order, "metode_pct": [100 * me.get(k, 0) / me.sum() for k in order],
                          "sebenarnya_pct": [100 * tr.get(k, 0) / tr.sum() for k in order]})
    row("5.12", "A-06", "Porsi mandi (%)", f1(share["metode_pct"][0]), f1(share["sebenarnya_pct"][0]),
        f1(share["metode_pct"][0] - share["sebenarnya_pct"][0]))
    # A-07
    s8 = S.loc["SC-08", "start"]
    if a.pump_first is not None:
        row("5.12", "A-07", "Hari degradasi pompa terdeteksi", a.pump_first.strftime("%d/%m"), s8.strftime("%d/%m"),
            f"{(a.pump_first - s8).total_seconds() / 86400:.1f} hari setelah mulai".replace(".", ","))
    # A-08
    s, e = S.loc["SC-05", "start"], S.loc["SC-05", "end"]
    k = [(x, y) for x, y in a.dead if x < e and y > s]
    dur = (max(y for _, y in k) - min(x for x, _ in k)).total_seconds() / 3600 if k else 0
    fpd = len(a.dead) - len(k)
    row("5.12", "A-08", "Durasi gangguan PDAM (jam)", f1(dur), f1((e - s).total_seconds() / 3600), f"{fpd} alarm palsu")
    # A-09: prediksi stok habis dibanding pemakaian sebenarnya, dihitung pada awal gangguan yang terdeteksi
    if k:
        t0 = min(x for x, _ in k).ceil("h")
        need = truth_out.loc[t0:].resample("h").sum().cumsum()
        real = float((need < a.auto.loc[t0, "stok_l"]).sum())
        row("5.12", "A-09", f"Sisa jam air pada {t0.strftime('%d/%m %H.%M')}", f"{a.auto.loc[t0, 'sisa_jam']:.0f}",
            f"{real:.0f}", f"{a.auto.loc[t0, 'sisa_jam'] - real:.0f} jam")
        a.kpi_auto = (t0, a.auto.loc[t0, "sisa_jam"])
    # A-10
    act = truth_out.resample("h").sum().loc[a.fc.index]
    dd = act.resample("D").sum()
    mp1 = float((abs(a.fc["prakiraan_l"].resample("D").sum() - dd) / dd).mean() * 100)
    mp2 = float((abs(a.fc["naive_l"].resample("D").sum() - dd) / dd).mean() * 100)
    mae = float(abs(a.fc["prakiraan_l"] - act).mean())
    row("5.12", "A-10", "MAPE harian minggu ke-4 (%)", f1(mp1), f"{dd.mean():.0f} L/hari",
        f"MAE per jam {f1(mae)} L; seasonal naive {f1(mp2)} %")
    # A-12
    q = a.res["quality"].set_index("node")
    row("5.12", "A-12", "Kelengkapan node01; node02 (%)", f"{f2(q.loc['node01', 'kelengkapan_pct'])}; {f2(q.loc['node02', 'kelengkapan_pct'])}",
        f"{f2(100 * (1 - 40 / 40320))}; {f2(100 * (1 - 20 / 40320))}", "")
    row("5.12", "A-12", "Sensor toren macet (menit)", f"{q.loc['node02', 'macet_menit']}",
        f"{(S.loc['SC-02', 'end'] - S.loc['SC-02', 'start']).total_seconds() / 60:.0f}", "")
    # A-13
    row("5.12", "A-13", "Trip kerja kering; anti-luber; perintah timeout",
        f"{a.prot['trip']}; {a.prot['luber']}; {a.prot['timeout']}", "2; 1; 2", "")

    # timeline deteksi vs label
    def state(iv, idx):
        s = pd.Series("", index=idx)
        for x, y, nm in iv:
            s.loc[(idx >= x) & (idx < y)] = nm
        return s
    idx = pd.date_range(a.t.index[0], a.t.index[-1], freq="30min")
    det_iv = [(x["mulai"], x["selesai"], "Terdeteksi") for x in a.find if x["id"] in ("A-04", "A-05")]
    lab_iv = [(S.loc[i, "start"], S.loc[i, "end"], n) for i, n in (("SC-03", "Bocor 5 L/jam"), ("SC-06", "Bocor 25 L/jam"),
                                                                  ("SC-07", "Selang terbuka"))]
    det_iv = [(x.floor("30min"), y.ceil("30min"), n) for x, y, n in det_iv]
    lab_iv = [(x.floor("30min"), y.ceil("30min"), n) for x, y, n in lab_iv]
    tl = pd.DataFrame({"Deteksi": state(det_iv, idx), "Label": state(lab_iv, idx)}).replace("", "Normal")
    chg = (tl != tl.shift()).any(axis=1)
    chg.iloc[-1] = True                                         # titik penutup agar state terakhir sampai ujung grafik
    a.timeline = tl[chg]

    # label yang cocok untuk setiap temuan
    amb = {"SC-11", "SC-12"}
    pas = {"A-12": ("telemetry_gap", "sensor_stuck"), "A-04": ("leak_small", "leak_medium"),
           "A-05": ("leak_small", "leak_medium", "tap_left_open"), "A-02": ("guests",), "A-07": ("pump_degradation",),
           "A-08": ("pdam_outage",), "A-13": ("pdam_outage", "l1_off_missed")}
    for x in a.find:
        m = [i for i, r in S.iterrows() if i not in amb and r["type"] in pas[x["id"]]
             and r["start"] <= x["selesai"] + pd.Timedelta(hours=1) and r["end"] >= x["mulai"] - pd.Timedelta(hours=1)]
        x["label"] = ", ".join(m) if m else "tidak ada label"
    found = {i.strip() for x in a.find for i in x["label"].split(",") if i.startswith("SC") or i.strip().startswith("SC")}
    a.found = found
    return pd.DataFrame(M), share


# --------------------------------------------------------------------------------------
def export(a: Analysis, metrics, share, out):
    os.makedirs(out, exist_ok=True)

    def w(name, df):
        df.to_csv(os.path.join(out, name), index=False)

    lv = pd.DataFrame({"toren_pct": a.clean["node02"], "tandon_pct": a.clean["node01"]}).resample("10min").mean().round(2)
    w("level_10min.csv", lv.assign(ts=iso(lv.index))[["ts", "toren_pct", "tandon_pct"]])

    d = a.day
    hari = np.array(["Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min"])
    dd = pd.DataFrame({"ts": iso(d.index), "tanggal": [f"{hari[x.dayofweek]} {x.strftime('%d/%m')}" for x in d.index]})
    for st, nm in (("normal", "normal_l"), ("pemakaian tinggi", "tinggi_l"), ("bocor", "hari_bocor_l"), ("aliran abnormal", "abnormal_l")):
        dd[nm] = np.where(d["status"] == st, d["pakai_l"], np.nan).round(1)
    dd["bocor_l"] = np.where(d["bocor_l"] > 0, d["bocor_l"], np.nan).round(1)
    dd["liter_per_orang"] = d["liter_per_orang"].round(1).values
    dd["status"] = d["status"].values
    w("daily.csv", dd)

    p = a.prof.round(1)
    w("profile_hour.csv", pd.DataFrame({"jam": [hhmm(h) for h in p.index], "hari_kerja": p["hari_kerja"].values,
                                        "akhir_pekan": p["akhir_pekan"].values}))
    m = a.mnf
    w("night_flow.csv", pd.DataFrame({"tanggal": m["ts"].dt.strftime("%d/%m"),
                                      "normal_lph": np.where(~m["bocor"], m["mnf_lph"].clip(lower=0) + 0.0, np.nan).round(2),
                                      "bocor_lph": np.where(m["bocor"], m["mnf_lph"], np.nan).round(2),
                                      "ambang_lph": m["ambang_lph"]}))
    tl = a.timeline
    w("leak_timeline.csv", pd.DataFrame({"ts": iso(tl.index), "Deteksi": tl["Deteksi"].values, "Label": tl["Label"].values}))
    w("usage_share.csv", share.round(1))
    c = a.pump
    w("pump_cycle.csv", pd.DataFrame({"ts": iso(c["ts"]), "laju_lpm": c["laju_lpm"].round(2), "ambang_lpm": c["ambang_lpm"].round(2),
                                      "arus_a": c["arus_a"].round(3), "durasi_menit": c["durasi_menit"].round(1)}))
    ph = a.pdam_hour
    w("pdam_hour.csv", pd.DataFrame({"jam": [hhmm(h) for h in ph.index], "laju_lpm": ph["laju_lpm"].round(2).values,
                                     "menit_data": ph["menit_data"].values}))
    w("autonomy.csv", pd.DataFrame({"ts": iso(a.auto.index), "sisa_jam": a.auto["sisa_jam"].values,
                                    "stok_l": a.auto["stok_l"].round(0).values}))
    f = a.fc["prakiraan_l"].reindex(a.out_hour.index)
    w("hourly.csv", pd.DataFrame({"ts": iso(f.index), "aliran_l": a.out_hour.round(1).values, "prakiraan_l": f.round(1).values}))
    fd = a.fc[["hasil_l", "prakiraan_l"]].resample("D").sum().round(0)
    w("forecast_daily.csv", pd.DataFrame({"tanggal": fd.index.strftime("%d/%m"), "hasil_l": fd["hasil_l"].values,
                                          "prakiraan_l": fd["prakiraan_l"].values}))
    w("whatif.csv", a.wi.round(2))
    w("quality.csv", a.res["quality"])
    fd = pd.DataFrame(a.find).sort_values("mulai")
    w("findings.csv", pd.DataFrame({"mulai": iso(fd["mulai"]), "selesai": iso(fd["selesai"]), "analisis": fd["id"].values,
                                    "temuan": fd["jenis"].values, "detail": fd["detail"].values, "label": fd["label"].values}))
    w("metrics.csv", metrics)
    nd = a.day.loc[a.normal_days]
    kpi = dict(liter_per_orang=nd["liter_per_orang"].mean(), hari_kerja_l=nd.loc[~nd["akhir_pekan"], "pakai_l"].mean(),
               akhir_pekan_l=nd.loc[nd["akhir_pekan"], "pakai_l"].mean(), faktor_puncak=a.prof_all.max() / a.prof_all.mean(),
               bocor_kejadian=len(a.leaks), bocor_total_l=a.day["bocor_l"].sum(),
               laju_pompa_akhir_lpm=a.pump["laju_lpm"].iloc[-3:].median(), start_per_hari=len(a.pump) / len(a.day),
               kelengkapan_pct=a.res["quality"]["kelengkapan_pct"].min(), trip_l0=a.prot["trip"] + a.prot["luber"],
               skenario_ditemukan=len(a.found), skenario_total=10)
    w("kpi.csv", pd.DataFrame([{k: round(float(v), 2) for k, v in kpi.items()}]))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default="data/sim")
    ap.add_argument("--out", default="data/analysis")
    x = ap.parse_args()
    a = Analysis(x.data).run()
    metrics, share = evaluate(a)
    export(a, metrics, share, x.out)
    pd.set_option("display.width", 220, "display.max_colwidth", 80)
    for t, nm in (("5.10", "Kinerja deteksi bocor"), ("5.11", "What-if ambang auto-fill"), ("5.12", "Hasil item analisis lain")):
        print(f"\nTabel {t} - {nm}")
        print(metrics[metrics["tabel"] == t].drop(columns="tabel").to_string(index=False))
    print(f"\nTemuan: {len(a.find)}; skenario berlabel yang ditemukan: {len(a.found)} dari 10 ({', '.join(sorted(a.found))})")
    print(f"{len(os.listdir(x.out))} berkas ditulis ke {x.out}")


if __name__ == "__main__":
    main()
