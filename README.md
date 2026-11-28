# Fetchbox

REST API untuk download video & audio, dibangun di atas [yt-dlp](https://github.com/yt-dlp/yt-dlp) + [spotDL](https://github.com/spotDL/spotify-downloader) (FastAPI). Dokumentasi interaktif (Swagger) tersedia di `http://SERVER:9000/docs`.

## Jalankan

### 1. Docker image siap pakai (paling mudah)

Image dibangun otomatis oleh GitHub Actions untuk `linux/amd64` dan `linux/arm64`
(VPS biasa, Raspberry Pi, Oracle ARM, Apple Silicon) dan diperbarui tiap minggu
dengan yt-dlp & spotDL terbaru.

```bash
docker run -d --name fetchbox -p 9000:9000 \
  -e API_KEY=ganti-dengan-key-rahasia \
  -v "$(pwd)/downloads:/data" \
  --restart unless-stopped \
  ghcr.io/aegis-plus/fetchbox:latest
```

Atau dengan Docker Compose (unduh [`docker-compose.yml`](docker-compose.yml), edit `API_KEY`, lalu):
```bash
docker compose up -d
```

Update ke versi terbaru:
```bash
docker compose pull && docker compose up -d
```

Tag yang tersedia: `latest` (branch `main`), `1.2.3` / `1.2` (rilis dari tag git `v1.2.3`), dan `sha-xxxxxxx` (per commit).

### 2. Build sendiri dari source

```bash
git clone https://github.com/Aegis-plus/Fetchbox.git && cd Fetchbox
docker build -t fetchbox .
```

### 3. Tanpa Docker (butuh Python 3.11+, ffmpeg)

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
API_KEY=rahasia .venv/bin/uvicorn app:app --host 0.0.0.0 --port 9000
```

Port default **9000**. Untuk Docker, ubah lewat env `PORT` (dan sesuaikan mapping `-p`).

## Konfigurasi (env)

| Variabel | Default | Keterangan |
|---|---|---|
| `PORT` | `9000` | Port HTTP (khusus image Docker) |
| `API_KEY` | kosong (tanpa auth) | Kirim via header `X-API-Key` atau `?api_key=` |
| `DOWNLOAD_DIR` | `./downloads` | Folder hasil download |
| `MAX_WORKERS` | `2` | Jumlah download paralel |
| `FILE_TTL_HOURS` | `6` | File & job dihapus otomatis setelah ini |
| `COOKIES_FILE` | – | Path `cookies.txt` (untuk video login/age-restricted, atau saat YouTube minta "sign in to confirm you're not a bot") |
| `PROXY` | – | Proxy untuk yt-dlp |
| `ALLOW_GENERIC` | `false` | `true` = izinkan URL apa pun (rawan SSRF, hati-hati) |
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` | – | Opsional. Kredensial dari developer.spotify.com agar spotDL memakai API resmi (lebih stabil, tidak gampang kena rate limit) |
| `SPOTDL_TIMEOUT` | `3600` | Batas waktu satu job spotDL (detik) |

## Endpoint

| Method | Path | Fungsi | Setara CLI |
|---|---|---|---|
| GET | `/health` | Cek status & versi yt-dlp | `yt-dlp --version` |
| GET | `/info?url=` | Metadata (judul, durasi, format, entri playlist). `&full=true` untuk JSON lengkap | `yt-dlp -J` |
| GET | `/formats?url=` | Daftar format | `yt-dlp -F` |
| GET | `/direct?url=&format=b` | URL media langsung | `yt-dlp -g` |
| POST | `/downloads` | Mulai download (background) | `yt-dlp ...` |
| GET | `/downloads` | Daftar job | |
| GET | `/downloads/{id}` | Status & progres job | |
| GET | `/downloads/{id}/file` | Ambil file hasil (file pertama) | |
| GET | `/downloads/{id}/files/{nama}` | Ambil file tertentu | |
| GET | `/downloads/{id}/zip` | Semua file job dalam satu ZIP (playlist/album) | |
| DELETE | `/downloads/{id}` | Hapus job & file (menghentikan job yang sedang jalan) | |
| GET | `/spotify/info?url=` | Metadata track/album/playlist Spotify | `spotdl save` |
| POST | `/spotify/downloads` | Download via spotDL | `spotdl download` |

Body `POST /downloads`:
```json
{
  "url": "https://youtu.be/...",
  "format": "best[height<=720]",
  "audio_only": false,
  "audio_format": "mp3",
  "audio_quality": "192",
  "merge_format": "mp4",
  "playlist": false,
  "subtitles": ["id", "en"]
}
```
Semua field kecuali `url` opsional.

## spotDL (Spotify)

> **Cara kerjanya:** spotDL **tidak** mengunduh audio dari Spotify (audio Spotify dilindungi DRM).
> Ia membaca metadata dari Spotify (judul, artis, album, cover), mencari lagu yang cocok di
> YouTube Music/YouTube, lalu mengunduhnya lewat yt-dlp dan menempelkan metadata tersebut.
> Jadi kualitas audio mengikuti sumber YouTube, dan kadang lagu yang ditemukan bisa salah.
>
> Mengunduh musik berhak cipta tanpa izin bisa melanggar hukum dan ketentuan layanan
> Spotify/YouTube. Pemakaian sepenuhnya tanggung jawab pengguna.

Body `POST /spotify/downloads`:
```json
{
  "url": "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT",
  "format": "mp3",
  "bitrate": "auto",
  "lyrics": false
}
```
- `url`: link `open.spotify.com` jenis `track`, `album`, `playlist`, atau `artist`
- `format`: `mp3`, `flac`, `ogg`, `opus`, `m4a`, `wav`
- `bitrate`: `auto`, `128k`, `160k`, `192k`, `256k`, `320k`
- `lyrics`: `true` = buat file `.lrc` bila tersedia

Status job spotDL memuat `completed_tracks` (lagu yang sudah selesai) dan `log` (40 baris terakhir output spotDL).
Ambil hasilnya dengan endpoint yang sama: `/downloads/{id}/file` untuk satu lagu, `/downloads/{id}/zip` untuk album/playlist.

```bash
curl -H "X-API-Key: $KEY" -X POST $API/spotify/downloads \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy"}'
# tunggu status "finished", lalu:
curl -H "X-API-Key: $KEY" -OJ $API/downloads/<id>/zip
```

## Contoh

```bash
KEY=rahasia; API=http://localhost:9000

# info
curl -H "X-API-Key: $KEY" "$API/info?url=https://www.youtube.com/watch?v=jNQXAC9IVRw"

# download MP3
curl -H "X-API-Key: $KEY" -X POST $API/downloads \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://www.youtube.com/watch?v=jNQXAC9IVRw","audio_only":true}'
# -> {"id":"35c240a0aa6e","status":"queued",...}

# cek progres
curl -H "X-API-Key: $KEY" $API/downloads/35c240a0aa6e

# ambil file setelah status "finished"
curl -H "X-API-Key: $KEY" -OJ $API/downloads/35c240a0aa6e/file
```

## Catatan

- Update yt-dlp & spotDL secara berkala (situs sering berubah): `docker compose pull && docker compose up -d` (image di-rebuild otomatis tiap Senin), atau `pip install -U yt-dlp spotdl` kalau tanpa Docker.
- Container berjalan sebagai user non-root (`uid 1000`); folder `downloads/` di host otomatis disesuaikan izinnya.
- YouTube kini butuh JavaScript runtime (Deno); sudah ikut terpasang lewat `yt-dlp[default,deno]` di `requirements.txt`.
- Daftar job disimpan di memori, jadi hilang kalau server restart (file di disk tetap ada sampai dibersihkan manual).
- Untuk akses publik, pasang di belakang reverse proxy (Nginx/Caddy) dengan HTTPS.
