# Sistem IoT Tandon Air Rumah Tangga

Tugas Besar Applied IoT. Dua node ESP32 (simulasi Wokwi) memantau tandon bawah dan toren, mengendalikan pompa dan katup, serta mencegah pompa bekerja kering dan toren meluber.

```
Wokwi ESP32 ×2 ──MQTTS──▶ Mosquitto + gateway Python ──MQTTS──▶ EMQX Cloud ──▶ Node-RED ──▶ InfluxDB ──▶ Grafana Cloud
                          (vm-edge)                                            (vm-cloud: dashboard kendali)
```

## Tautan

| Item | Tautan |
|---|---|
| Node 1, tandon bawah dan pompa | https://wokwi.com/projects/483334612528322561 |
| Node 2, toren, pelampung, katup | https://wokwi.com/projects/483334566926793729 |
| Dashboard kendali (perlu login) | https://prasetyo-tandon-app.duckdns.org/dashboard |
| Dashboard riwayat, satu jam terakhir | https://punygrotto2315.grafana.net/public-dashboards/5dcffacf0ab64370a2329e6bfa0668e5 |
| Dashboard riwayat, data uji 25 Desember 2026 | https://punygrotto2315.grafana.net/public-dashboards/5dcffacf0ab64370a2329e6bfa0668e5?from=1798149000000&to=1798166400000 |
| Dashboard analitik, data sintetis | https://punygrotto2315.grafana.net/public-dashboards/0f6ad6bd9c4d4128849a13d4f92ac123 |
| Notebook analitik, hasil sudah tersimpan | https://github.com/maspraset/tandon-iot/blob/main/notebooks/analytics.ipynb |

## Isi repositori

| Folder | Isi |
|---|---|
| `firmware/` | Kode ESP32 kedua node. `secrets.h` dibuat oleh `edge/siapkan.sh` |
| `edge/` | Konfigurasi Mosquitto dan gateway: aturan otomatis, interlock, antrean saat internet putus, tanda tangan perintah |
| `cloud/` | Caddy, Node-RED (`node-red/flows.json`), dan InfluxDB |
| `grafana/` | `dashboard.json` (riwayat live), `bukti-uji.json` (bukti pengujian), `dashboard-analitik.json` (data sintetis) |
| `sim/` | Pembangkit data sintetis 28 hari untuk rumah tangga 4 orang |
| `analytics/` | `run.py`: analisis A-01 sampai A-13. `qos.py`: latensi, PDR, dan ukuran pesan dari data ukur |
| `notebooks/` | Analisis yang sama dalam bentuk notebook, lengkap dengan hasilnya |
| `data/` | Data sintetis (`sim/`), hasil analisisnya (`analysis/`), data ukur uji kinerja (`measured/`), dan kamus data (`README.md`) |
| `tests/` | `security/`: uji keamanan broker (dijalankan GitHub Actions) dan serangan perintah. `check_dashboard.py`: pemeriksaan data dashboard analitik |

Data di `data/sim/` dan `data/analysis/` **sintetis**. Data di `data/measured/` hasil pengukuran sistem pada 25 Desember 2026. Data dari kedua node disimpan terpisah di InfluxDB.

## Menjalankan analisis

Hasilnya sudah tersimpan di [notebook](notebooks/analytics.ipynb), jadi dapat dibaca tanpa dijalankan. Untuk menjalankan ulang di browser, buka [notebook yang sama di Google Colab](https://colab.research.google.com/github/maspraset/tandon-iot/blob/main/notebooks/analytics.ipynb), lalu pilih *Runtime → Run all*. Colab kadang menolak memberi mesin untuk akun atau lokasi tertentu; pakai cara di bawah bila itu terjadi.

Di komputer sendiri:

```
pip install numpy pandas requests
python analytics/run.py --data data/sim --out data/analysis
python tests/check_dashboard.py --base https://maspraset.github.io/tandon-iot/data/analysis
```

## Menjalankan pengujian

- **Keamanan broker (S-01 sampai S-04, S-06):** tab *Actions* → *Uji keamanan broker* → *Run workflow*. Perlu dua secret: `NODE01_PW` dan `CA_CRT`.
- **Penyadapan dan serangan perintah (S-07 sampai S-11):** `bash edge/uji-keamanan.sh` di vm-edge.
- **Uplink putus (T-14):** `edge/uji-t14.sh` di vm-edge.
- **Kinerja (Bab 5.2):** `edge/uji-kinerja.sh` di vm-edge, `cloud/ekspor-qos.sh` di vm-cloud, lalu `python analytics/qos.py` di laptop.

## Menjalankan sistem

1. **vm-edge:** letakkan sertifikat broker di `edge/mosquitto/certs/` dan kredensial di `edge/secrets/`, jalankan `edge/siapkan.sh`, lalu `docker compose up -d --build`.
2. **vm-cloud:** isi `cloud/.env` dan `cloud/influx.env`, ganti hash password di `cloud/Caddyfile`, jalankan `cloud/siapkan.sh`, lalu impor `cloud/node-red/flows.json`.
3. **Wokwi:** salin `sketch.ino`, `libraries.txt`, dan `secrets.h` ke tiap proyek, lalu tekan Play. Kedua jendela simulasi harus tetap terlihat, karena browser menghentikan simulasi yang tersembunyi.
4. **Grafana:** tambahkan sumber data InfluxDB (Flux), lalu impor berkas di `grafana/`.

Password, token, dan kunci privat tidak disimpan di repositori ini (lihat `.gitignore`).
