#!/usr/bin/env python3
"""
upload.py — Menulis tandon_sim.lp.gz ke bucket InfluxDB Cloud Serverless (tandon_sim).

Stempel waktu digeser per kelipatan 7 hari supaya titik terakhir jatuh sebelum
"sekarang" dan pola hari kerja/akhir pekan tetap pada hari yang benar. Titik yang
lebih tua dari retensi bucket (default 30 hari) dilewati, karena server menolaknya.
Batas tulis paket gratis 5 MB per 5 menit, jadi data dikirim per potongan
<= 4 MB dan dijeda bila server menjawab 429.

Variabel lingkungan:
  INFLUX_HOST    mis. https://us-east-1-1.aws.cloud2.influxdata.com
  INFLUX_TOKEN   token TULIS-SAJA bucket tandon_sim (jangan di-commit)
  INFLUX_BUCKET  default tandon_sim

Contoh:
  export INFLUX_HOST=... INFLUX_TOKEN=...
  python sim/upload.py data/sim/tandon_sim.lp.gz --dry-run
  python sim/upload.py data/sim/tandon_sim.lp.gz
"""
import argparse
import gzip
import os
import sys
import time

import requests

WEEK = 7 * 86400


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("lp", help="file .lp atau .lp.gz dari generate.py")
    ap.add_argument("--shift-weeks", default="auto", help="'auto' atau bilangan bulat minggu")
    ap.add_argument("--retention-days", type=float, default=30)
    ap.add_argument("--chunk-mb", type=float, default=4.0)
    ap.add_argument("--dry-run", action="store_true", help="hanya hitung, tidak mengirim")
    a = ap.parse_args()

    op = gzip.open if a.lp.endswith(".gz") else open
    with op(a.lp, "rt") as fh:
        lines = [ln.rstrip("\n") for ln in fh if ln.strip()]
    stamps = [int(ln.rsplit(" ", 1)[1]) for ln in lines]
    now = int(time.time())
    if a.shift_weeks == "auto":
        k = max(0, (now - max(stamps)) // WEEK)
    else:
        k = int(a.shift_weeks)
    shift = k * WEEK
    oldest_ok = now - int(a.retention_days * 86400) + 3600
    out, skipped = [], 0
    for ln, ts in zip(lines, stamps):
        ts2 = ts + shift
        if ts2 < oldest_ok:
            skipped += 1
            continue
        out.append(f"{ln.rsplit(' ', 1)[0]} {ts2}")
    print(f"{len(lines)} baris, geser {k} minggu, {skipped} baris di luar retensi dilewati, {len(out)} akan dikirim")
    if a.dry_run or not out:
        return

    host = os.environ["INFLUX_HOST"].rstrip("/")
    token = os.environ["INFLUX_TOKEN"]
    bucket = os.environ.get("INFLUX_BUCKET", "tandon_sim")
    url = f"{host}/api/v2/write"
    params = {"bucket": bucket, "precision": "s", "org": os.environ.get("INFLUX_ORG", "ignored")}
    headers = {"Authorization": f"Token {token}", "Content-Type": "text/plain; charset=utf-8"}

    limit = int(a.chunk_mb * 1024 * 1024)
    chunk, size, sent = [], 0, 0
    for ln in out + [None]:
        if ln is not None and size + len(ln) + 1 <= limit:
            chunk.append(ln)
            size += len(ln) + 1
            continue
        body = "\n".join(chunk).encode()
        while True:
            r = requests.post(url, params=params, headers=headers, data=body, timeout=60)
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", "300"))
                print(f"429 batas laju, menunggu {wait} s")
                time.sleep(wait)
                continue
            if r.status_code >= 300:
                print(f"gagal {r.status_code}: {r.text[:300]}")
                sys.exit(1)
            break
        sent += len(chunk)
        print(f"terkirim {sent}/{len(out)} baris")
        chunk, size = ([ln], len(ln) + 1) if ln is not None else ([], 0)


if __name__ == "__main__":
    main()
