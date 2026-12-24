#!/usr/bin/env python3
"""
check_dashboard.py — Memastikan setiap panel dashboard-analitik.json punya data sebelum/sesudah diimpor ke Grafana.

Setiap kueri di dashboard diambil dari --base, lalu diperiksa: berkas terjangkau, kolom ada, kolom angka dan
waktu dapat dibaca dengan aturan yang sama seperti plugin Infinity.

  python tests/check_dashboard.py                                             # berkas lokal data/analysis
  python tests/check_dashboard.py --base https://maspraset.github.io/tandon-iot/data/analysis
"""
import argparse
import csv
import io
import json
import sys
import urllib.request
from datetime import datetime


def load(base, url):
    if base.startswith("http"):
        with urllib.request.urlopen(base.rstrip("/") + url, timeout=30) as r:
            return r.read().decode("utf-8")
    with open(base.rstrip("/") + url, encoding="utf-8") as f:
        return f.read()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dashboard", default="grafana/dashboard-analitik.json")
    ap.add_argument("--base", default="data/analysis")
    a = ap.parse_args()
    bad = n = 0
    for p in json.load(open(a.dashboard, encoding="utf-8"))["panels"]:
        for t in p.get("targets", []):
            n += 1
            try:
                rows = list(csv.DictReader(io.StringIO(load(a.base, t["url"]))))
                err = [] if rows else ["tidak ada baris"]
                for c in t["columns"]:
                    k = c["selector"]
                    if rows and k not in rows[0]:
                        err.append(f"kolom {k} tidak ada")
                        continue
                    v = [r[k] for r in rows if r[k] != ""]
                    if c["type"] == "number":
                        [float(x) for x in v]
                    if c["type"] == "timestamp" and not all(x[-3] == ":" and datetime.fromisoformat(x) for x in v):
                        err.append(f"kolom {k} bukan RFC 3339")
                    if not v:
                        err.append(f"kolom {k} kosong")
            except Exception as e:  # noqa: BLE001
                err = [f"{type(e).__name__}: {e}"]
            bad += bool(err)
            print(f"{'GAGAL' if err else 'OK   '} {p['title'][:55]:55} {t['url']:22} {'; '.join(err) or str(len(rows)) + ' baris'}")
    print(f"\n{n - bad} dari {n} panel siap")
    sys.exit(bool(bad))


if __name__ == "__main__":
    main()
