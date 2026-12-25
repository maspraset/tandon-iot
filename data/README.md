# Dataset sintetis, analitik, dan dashboard — Sistem IoT Multi-Node Tandon Air

Dataset ini berisi 28 hari data (Senin 23 Nov 2026 s.d. Minggu 20 Des 2026, WIB) untuk rumah tangga
4 orang dengan toren atas (Node 2) dan tandon bawah (Node 1). Data dibangkitkan oleh `sim/generate.py`
dari model aktivitas penghuni yang dialirkan ke model neraca volume dua tangki. Logika kendali L0/L1
sama dengan laporan. Semua baris bertanda `source=synthetic`.

Data ini **bukan hasil pengukuran**. Gunakan hanya untuk mengembangkan dan menguji analitik (deteksi
bocor, riwayat kebutuhan air, kesehatan pompa, dan lain-lain). Jangan dipakai sebagai bukti NFR.

## Cara membangkitkan ulang

```bash
pip install numpy pandas requests
python sim/generate.py --out data/sim --seed 2026 --lp        # hasil identik untuk seed yang sama
python sim/generate.py --out data/sim_b --seed 7 --lp         # realisasi acak lain, skenario sama
python sim/generate.py --out data/sim_nw --no-wudu            # tanpa kejadian wudu
python sim/generate.py --out data/sim --raw5s                 # tambah telemetri mentah 5 s (besar)
```

Parameter dapat ditimpa dengan `--config file.json` (kunci sama dengan `DEFAULT` di `generate.py`).

## Menjalankan analitik dan dashboard

```bash
pip install numpy pandas requests
python analytics/run.py --data data/sim --out data/analysis   # A-01 s.d. A-13, menulis 16 CSV
python tests/check_dashboard.py                                # semua panel harus OK
```

| Berkas | Isi |
|---|---|
| `analytics/run.py` | Metode A-01 s.d. A-13 (hanya membaca telemetri, event, perintah), lalu evaluasi terhadap ground truth |
| `data/analysis/*.csv` | Hasil analitik yang dibaca Grafana; `metrics.csv` = isi Tabel 5.10-5.12, `findings.csv` = daftar temuan |
| `grafana/dashboard-analitik.json` | Dashboard siap impor (sumber data Infinity) |
| `notebooks/analytics.ipynb` | Menjalankan ulang semuanya dari Colab |
| `tests/check_dashboard.py` | Memeriksa setiap kueri panel terhadap berkas lokal atau alamat GitHub Pages |

Grafana membaca `https://maspraset.github.io/tandon-iot/data/analysis` (GitHub Pages). Isi alamat itu, tanpa garis
miring di akhir, sebagai *Base URL* sumber data Infinity. Hasil analitik sengaja tidak disimpan di InfluxDB karena
retensi paket gratis 30 hari akan mengosongkan dashboard.

## Menulis telemetri mentah ke InfluxDB (opsional, bucket `tandon_sim`)

```bash
export INFLUX_HOST=https://<region>.aws.cloud2.influxdata.com
export INFLUX_TOKEN=<token tulis-saja tandon_sim>     # jangan di-commit
python sim/upload.py data/sim/tandon_sim.lp.gz --dry-run
python sim/upload.py data/sim/tandon_sim.lp.gz
```

`upload.py` menggeser stempel waktu per kelipatan 7 hari agar titik terakhir jatuh sebelum hari ini dan
pola hari kerja tetap di hari yang benar. Titik yang lebih tua dari retensi 30 hari dilewati.
Dashboard analitik tidak bergantung pada langkah ini.

## Asumsi utama

| Hal | Nilai |
|---|---|
| Penghuni | Ayah (kerja kantor 06.35–17.25), ibu (di rumah), anak SMA (06.10–15.20), anak SD (06.40–12.35) |
| Toren atas (Node 2) | Diameter 105 cm, tinggi efektif 80 cm = 692,7 L; 1 % = 6,93 L; sensor 15 cm di atas garis 100 % |
| Tandon bawah (Node 1) | 100 × 100 cm, tinggi efektif 100 cm = 1.000 L; diisi PDAM lewat pelampung mekanis (menutup di 97 %) |
| Pompa | 25 L/menit, arus nominal 3,0 A |
| PDAM | 14 L/menit maksimum; tekanan turun ke 55–60 % pada 05–08 dan 16–19; faktor harian 0,85–1,10 |
| Kendali | L1 ON ≤ 30 %, OFF ≥ 90 % (median 3 sampel); L0 kerja kering < 15 % (lepas ≥ 25 %), anti-luber ≥ 95 % (pulih ≤ 85 %), data basi > 15 s |
| Sensor level | Median 5 Hz per 5 s; noise 0,10–0,12 %; riak permukaan saat diisi; bias suhu kecepatan suara (siang lebih rendah); spike pantulan palsu p = 0,0002 per sampel |
| Musim | Hujan, peluang 45 % per hari (siram tanaman dan cuci kendaraan dilewati) |

## Berkas

| Berkas | Isi | Kolom penting |
|---|---|---|
| `telemetry_1min.csv` | Data yang "dilihat sistem", rata-rata per menit dari sampel 5 s. Celah telemetri tampil sebagai sel kosong. | `n1_level_pct` level tandon bawah; `n1_pump` status akhir menit; `n1_pump_on_s` detik pompa menyala; `n1_pump_a` arus rata-rata saat menyala; `n1_lockout`; `n2_level_pct` level toren; `n2_valve`; `n2_valve_open_s`; `n2_float` |
| `events.csv` | Kejadian L0 node dan L1 gateway | `type`: `autofill_start`, `autofill_stop`, `dry_run_trip`, `lockout_release`, `overflow_close`, `overflow_release` |
| `commands.csv` | Perintah gateway ke node | `cmd`, `state`, `result` (`ok`/`timeout`), `reason` |
| `usage_events.csv` | **Ground truth** setiap kejadian pemakaian | `person`, `activity`, `fixture`, `volume_l`, `flow_lpm`, `start`, `end` |
| `ground_truth_1min.csv` | **Ground truth** aliran per menit | `demand_l` pemakaian terlayani, `unserved_l`, `leak_l`, `pump_in_l`, `pdam_in_l`, `spill_l`, `toren_l`, `tandon_l`, `toren_pct`, `tandon_pct`, `occupants` |
| `daily_truth.csv` | **Ground truth** ringkasan harian | `demand_l`, `per_capita_l` (dibagi `occupants_eff`), `leak_l`, `pump_starts`, `hujan`, `pergi_keluarga`, `skenario` |
| `scenario_labels.csv` | **Ground truth** anomali yang disuntikkan | `id`, `type`, `node`, `start`, `end`, `magnitude`, `unit`, `expected_signal` |
| `config.json` | Parameter yang dipakai | — |
| `tandon_sim.lp.gz` | Line protocol untuk bucket `tandon_sim` (measurement `telemetry`, `event`, `command`) | — |

Berkas bertanda **ground truth** hanya untuk evaluasi. Metode deteksi harus memakai `telemetry_1min.csv`,
`events.csv`, dan `commands.csv` saja.

## Skenario berlabel

| ID | Jenis | Waktu (WIB) | Besaran |
|---|---|---|---|
| SC-01 | Celah telemetri Node 1 | 26 Nov 10.12–10.52 | 40 menit |
| SC-02 | Sensor toren macet | 27 Nov 13.10–15.40 | nilai tetap 2,5 jam |
| SC-03 | Bocor kecil (flapper kloset) | 30 Nov 21.00 – 3 Des 17.00 | 5 L/jam, isi ulang ~1,5 L tiap 18 menit |
| SC-04 | Tamu menginap | 4 Des 18.00 – 6 Des 16.00 | 6 orang |
| SC-05 | PDAM mati | 8 Des 05.00 – 9 Des 23.00 | 42 jam |
| SC-06 | Bocor sedang (pipa retak) | 11 Des 14.00 – 12 Des 16.00 | 25 L/jam |
| SC-07 | Selang lupa ditutup | 13 Des 09.20–10.35 | 7 L/menit |
| SC-08 | Degradasi pompa | 14–20 Des | debit turun 28 %, arus turun 8 % |
| SC-09 | Perintah OFF L1 gagal | 16 Des 16.11–17.24 | level mencapai 95 %, L0 menutup katup |
| SC-10 | Celah telemetri Node 2 | 14 Des 02.05–02.25 | 20 menit |
| SC-11 | Spike pantulan palsu | seluruh periode | p = 0,0002 per sampel |
| SC-12 | Bias suhu sensor | seluruh periode | ± 0,7 % level |

Catatan: setelah PDAM pulih (SC-05), lockout lepas pada 25 % lalu pompa langsung menguras tandon lagi
sehingga terjadi trip kerja kering kedua. Perilaku ini muncul dari logika kendali, bukan disuntikkan.

## Data ukur: `data/measured/`

Hasil uji kinerja 25 Desember 2026 (Bab 5.2 laporan), **bukan data sintetis**. Diolah dengan `python analytics/qos.py`.

| Berkas | Isi |
|---|---|
| `skenario.csv` | Awal dan akhir setiap skenario (epoch ms) |
| `pesan-edge.csv` | Setiap pesan yang tiba di broker edge: waktu, node, jenis, ukuran payload, `boot`, `seq`, `ts_ms`; kolom `info` berisi RTT (telemetri) atau jenis event dan hasil ack |
| `telemetry.csv` | Telemetri yang tersimpan di InfluxDB; `t_nr` = waktu tiba di Node-RED |
| `command.csv` | Perintah dan latensi aktuasinya |
| `nodered.csv` | Lama permintaan tulis Node-RED ke InfluxDB |
| `hmac.txt`, `netem.txt`, `jam.txt`, `jam-cloud.txt` | Waktu HMAC, gangguan jaringan yang aktif, dan `chronyc tracking` |
| `hasil-*.csv` | Keluaran `qos.py` (Tabel 5.1 sampai 5.4) |

`overhead.pcap` tidak diterbitkan, sehingga Tabel 5.4 tidak dihitung ulang bila skrip dijalankan dari repositori ini.
