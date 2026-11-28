"""
Fetchbox: REST API untuk yt-dlp + spotDL
Bungkus yt-dlp (sebagai library Python) menjadi HTTP API dengan FastAPI.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal, Optional

import yt_dlp
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Security
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.security import APIKeyHeader, APIKeyQuery
from pydantic import BaseModel, Field

# ---------------------------------------------------------------- konfigurasi
API_KEY = os.getenv("API_KEY", "")                       # kosong = tanpa auth
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "./downloads")).resolve()
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "2"))          # download paralel
FILE_TTL_HOURS = float(os.getenv("FILE_TTL_HOURS", "6"))  # file dihapus otomatis
COOKIES_FILE = os.getenv("COOKIES_FILE", "")             # opsional, cookies.txt
PROXY = os.getenv("PROXY", "")                           # opsional
# Extractor "generic" bisa mengambil URL apa saja (termasuk IP internal server).
# Default dimatikan supaya API tidak bisa dipakai untuk SSRF.
ALLOW_GENERIC = os.getenv("ALLOW_GENERIC", "false").lower() == "true"
# spotDL (opsional): kredensial Spotify API sendiri, kalau ingin pakai API resmi
SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID", "")
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET", "")
SPOTDL_TIMEOUT = int(os.getenv("SPOTDL_TIMEOUT", "3600"))  # detik per job

DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Fetchbox", version="1.1.0",
              description="REST API untuk yt-dlp + spotDL")
executor = ThreadPoolExecutor(max_workers=MAX_WORKERS)
jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()
procs: dict[str, subprocess.Popen] = {}  # proses spotDL yang sedang jalan

# ---------------------------------------------------------------- auth
_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
_key_query = APIKeyQuery(name="api_key", auto_error=False)


def require_key(h: Optional[str] = Security(_key_header),
                q: Optional[str] = Security(_key_query)):
    if API_KEY and (h or q) != API_KEY:
        raise HTTPException(401, "API key salah atau tidak ada")


# ---------------------------------------------------------------- helper
def base_opts() -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
    }
    if not ALLOW_GENERIC:
        opts["allowed_extractors"] = ["default", "-generic"]
    if COOKIES_FILE:
        opts["cookiefile"] = COOKIES_FILE
    if PROXY:
        opts["proxy"] = PROXY
    return opts


def ytdlp_error(e: Exception) -> HTTPException:
    msg = str(e).replace("\x1b[0;31m", "").replace("\x1b[0m", "")
    return HTTPException(400, msg)


def extract(url: str, extra: Optional[dict] = None) -> dict:
    opts = base_opts() | (extra or {})
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        return ydl.sanitize_info(info)


def summarize_format(f: dict) -> dict:
    keys = ("format_id", "ext", "resolution", "width", "height", "fps",
            "vcodec", "acodec", "abr", "vbr", "tbr", "filesize",
            "filesize_approx", "format_note", "protocol")
    return {k: f.get(k) for k in keys}


def summarize(info: dict) -> dict:
    out = {k: info.get(k) for k in (
        "id", "title", "description", "uploader", "uploader_id", "channel",
        "channel_url", "duration", "duration_string", "view_count",
        "like_count", "upload_date", "thumbnail", "webpage_url",
        "extractor", "is_live", "_type")}
    if info.get("_type") == "playlist":
        out["entries"] = [
            {k: e.get(k) for k in ("id", "title", "url", "duration")}
            for e in (info.get("entries") or []) if e
        ]
    else:
        out["formats"] = [summarize_format(f) for f in info.get("formats") or []]
    return out


# ---------------------------------------------------------------- schema
class DownloadRequest(BaseModel):
    url: str
    format: Optional[str] = Field(
        None, description="Format yt-dlp, mis. 'bv*+ba/b', '18', 'best[height<=720]'")
    audio_only: bool = Field(False, description="Ekstrak audio saja")
    audio_format: str = Field("mp3", description="mp3, m4a, opus, wav, flac, ...")
    audio_quality: str = Field("192", description="Bitrate kbps untuk audio_only")
    merge_format: str = Field("mp4", description="Container hasil merge video+audio")
    playlist: bool = Field(False, description="Download seluruh playlist")
    subtitles: Optional[list[str]] = Field(None, description="Bahasa subtitle, mis. ['id','en']")


# ---------------------------------------------------------------- download job
def run_job(job_id: str, req: DownloadRequest):
    job = jobs[job_id]
    out_dir = DOWNLOAD_DIR / job_id
    out_dir.mkdir(parents=True, exist_ok=True)

    def progress_hook(d):
        with jobs_lock:
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                done = d.get("downloaded_bytes") or 0
                job.update(
                    status="downloading",
                    downloaded_bytes=done,
                    total_bytes=total,
                    progress=round(done / total * 100, 1) if total else None,
                    speed=d.get("speed"),
                    eta=d.get("eta"),
                )
            elif d["status"] == "finished":
                job["status"] = "processing"

    opts = base_opts() | {
        "outtmpl": str(out_dir / "%(title).150B [%(id)s].%(ext)s"),
        "progress_hooks": [progress_hook],
        "noplaylist": not req.playlist,
        "restrictfilenames": False,
        "windowsfilenames": True,
    }
    if req.audio_only:
        opts["format"] = req.format or "bestaudio/best"
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": req.audio_format,
            "preferredquality": req.audio_quality,
        }]
    else:
        opts["format"] = req.format or "bv*+ba/b"
        opts["merge_output_format"] = req.merge_format
    if req.subtitles:
        opts |= {"writesubtitles": True, "subtitleslangs": req.subtitles}

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(req.url, download=True)
        files = sorted(p.name for p in out_dir.iterdir() if p.is_file())
        with jobs_lock:
            job.update(status="finished", progress=100.0, title=info.get("title"),
                       files=files, finished_at=time.time())
    except Exception as e:  # noqa: BLE001
        with jobs_lock:
            job.update(status="error", error=ytdlp_error(e).detail,
                       finished_at=time.time())


def public_job(job: dict) -> dict:
    j = dict(job)
    j["file_urls"] = [f"/downloads/{job['id']}/files/{name}" for name in job.get("files", [])]
    return j


def cleanup_loop():
    while True:
        cutoff = time.time() - FILE_TTL_HOURS * 3600
        with jobs_lock:
            expired = [jid for jid, j in jobs.items()
                       if j.get("finished_at") and j["finished_at"] < cutoff]
            for jid in expired:
                jobs.pop(jid, None)
        for jid in expired:
            shutil.rmtree(DOWNLOAD_DIR / jid, ignore_errors=True)
        time.sleep(600)


threading.Thread(target=cleanup_loop, daemon=True).start()

# ---------------------------------------------------------------- endpoints
@app.get("/health")
def health():
    return {"status": "ok", "yt_dlp_version": yt_dlp.version.__version__}


@app.get("/info", dependencies=[Depends(require_key)])
async def info(url: str, full: bool = Query(False, description="Kembalikan JSON mentah lengkap")):
    """Metadata video/playlist tanpa download (setara `yt-dlp -J`)."""
    try:
        data = await run_in_threadpool(
            extract, url, {"extract_flat": "in_playlist", "noplaylist": False})
    except Exception as e:  # noqa: BLE001
        raise ytdlp_error(e)
    return data if full else summarize(data)


@app.get("/formats", dependencies=[Depends(require_key)])
async def formats(url: str):
    """Daftar format yang tersedia (setara `yt-dlp -F`)."""
    try:
        data = await run_in_threadpool(extract, url)
    except Exception as e:  # noqa: BLE001
        raise ytdlp_error(e)
    return {"id": data.get("id"), "title": data.get("title"),
            "formats": [summarize_format(f) for f in data.get("formats") or []]}


@app.get("/direct", dependencies=[Depends(require_key)])
async def direct(url: str, format: str = Query("b", description="Selector format")):
    """URL media langsung (setara `yt-dlp -g`). Catatan: URL bisa kadaluarsa
    dan sering terikat ke IP server."""
    try:
        data = await run_in_threadpool(extract, url, {"format": format})
    except Exception as e:  # noqa: BLE001
        raise ytdlp_error(e)
    reqs = data.get("requested_formats") or [data]
    return {"id": data.get("id"), "title": data.get("title"),
            "urls": [{"format_id": f.get("format_id"), "ext": f.get("ext"),
                      "url": f.get("url"), "http_headers": f.get("http_headers")}
                     for f in reqs]}


@app.post("/downloads", status_code=202, dependencies=[Depends(require_key)])
def create_download(req: DownloadRequest):
    """Mulai download di background. Cek progres di GET /downloads/{id}."""
    job_id = uuid.uuid4().hex[:12]
    with jobs_lock:
        jobs[job_id] = {"id": job_id, "url": req.url, "status": "queued",
                        "progress": 0.0, "created_at": time.time(), "files": []}
    executor.submit(run_job, job_id, req)
    return public_job(jobs[job_id])


@app.get("/downloads", dependencies=[Depends(require_key)])
def list_downloads():
    with jobs_lock:
        return [public_job(j) for j in jobs.values()]


@app.get("/downloads/{job_id}", dependencies=[Depends(require_key)])
def get_download(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job tidak ditemukan")
    return public_job(job)


@app.get("/downloads/{job_id}/files/{filename}", dependencies=[Depends(require_key)])
def get_file(job_id: str, filename: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job tidak ditemukan")
    job_dir = (DOWNLOAD_DIR / job_id).resolve()
    path = (job_dir / filename).resolve()
    if path.parent != job_dir or not path.is_file():
        raise HTTPException(404, "File tidak ditemukan")
    return FileResponse(path, filename=path.name)


@app.get("/downloads/{job_id}/file", dependencies=[Depends(require_key)])
def get_first_file(job_id: str):
    """Shortcut: ambil file pertama hasil download."""
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job tidak ditemukan")
    if job["status"] != "finished" or not job.get("files"):
        raise HTTPException(409, f"Belum selesai (status: {job['status']})")
    return get_file(job_id, job["files"][0])


@app.get("/downloads/{job_id}/zip", dependencies=[Depends(require_key)])
def get_zip(job_id: str, background: BackgroundTasks):
    """Semua file hasil job dalam satu ZIP (berguna untuk playlist/album)."""
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job tidak ditemukan")
    if job["status"] != "finished" or not job.get("files"):
        raise HTTPException(409, f"Belum selesai (status: {job['status']})")
    job_dir = DOWNLOAD_DIR / job_id
    fd, tmp = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as zf:
        for name in job["files"]:
            zf.write(job_dir / name, arcname=name)
    background.add_task(os.remove, tmp)
    return FileResponse(tmp, filename=f"{job.get('title') or job_id}.zip")


@app.delete("/downloads/{job_id}", dependencies=[Depends(require_key)])
def delete_download(job_id: str):
    with jobs_lock:
        job = jobs.pop(job_id, None)
        proc = procs.pop(job_id, None)
    if not job:
        raise HTTPException(404, "Job tidak ditemukan")
    if proc and proc.poll() is None:
        proc.kill()
    shutil.rmtree(DOWNLOAD_DIR / job_id, ignore_errors=True)
    return {"deleted": job_id}


# ================================================================ spotDL
# spotDL TIDAK mengambil audio dari Spotify (audio Spotify ber-DRM).
# Ia membaca metadata lagu dari Spotify, mencari lagu yang cocok di
# YouTube Music/YouTube, lalu mengunduhnya lewat yt-dlp dan menempelkan
# metadata (judul, artis, album, cover) ke file hasilnya.
# Pengguna bertanggung jawab memastikan pemakaian sesuai hukum hak cipta
# dan ketentuan layanan yang berlaku.

SPOTIFY_URL_RE = re.compile(
    r"^https://open\.spotify\.com/(?:intl-[a-z]{2}(?:-[a-zA-Z]{2})?/)?"
    r"(track|album|playlist|artist)/[A-Za-z0-9]{10,40}(?:\?\S*)?$")
SPOTDL_DONE_RE = re.compile(r'Downloaded "(.+?)"')


BOX_CHARS = set("│╭╮╰╯─━┃┏┓┗┛")


def clean_lines(text: str) -> list[str]:
    """Buang bingkai traceback dari library `rich` agar log mudah dibaca."""
    return [ln.rstrip() for ln in text.splitlines()
            if ln.strip() and not (set(ln.strip()) & BOX_CHARS)]


def spotdl_env() -> dict:
    return os.environ | {"PYTHONUNBUFFERED": "1", "NO_COLOR": "1",
                         "TERM": "dumb", "COLUMNS": "300"}


def spotdl_cmd() -> list[str]:
    exe = shutil.which("spotdl") or str(Path(sys.executable).with_name("spotdl"))
    return [exe] if Path(exe).exists() else [sys.executable, "-m", "spotdl"]


def spotdl_common_args() -> list[str]:
    args = ["--headless", "--simple-tui", "--log-level", "INFO"]
    if SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET:
        args += ["--use-official-api", "--client-id", SPOTIFY_CLIENT_ID,
                 "--client-secret", SPOTIFY_CLIENT_SECRET]
    if COOKIES_FILE:
        args += ["--cookie-file", COOKIES_FILE]
    if PROXY:
        args += ["--proxy", PROXY]
    return args


def check_spotify_url(url: str) -> str:
    url = url.strip()
    if not SPOTIFY_URL_RE.match(url):
        raise HTTPException(
            422, "URL harus link open.spotify.com/(track|album|playlist|artist)/...")
    return url


class SpotifyDownloadRequest(BaseModel):
    url: str = Field(..., description="Link Spotify track/album/playlist/artist")
    format: Literal["mp3", "flac", "ogg", "opus", "m4a", "wav"] = "mp3"
    bitrate: Literal["auto", "128k", "160k", "192k", "256k", "320k"] = "auto"
    lyrics: bool = Field(False, description="Buat file .lrc (lirik sinkron) bila ada")


def run_spotdl_job(job_id: str, req: SpotifyDownloadRequest):
    job = jobs[job_id]
    out_dir = DOWNLOAD_DIR / job_id
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = spotdl_cmd() + ["download", req.url,
                          "--output", str(out_dir / "{artists} - {title}.{output-ext}"),
                          "--format", req.format, "--bitrate", req.bitrate,
                          "--print-errors"] + spotdl_common_args()
    if req.lyrics:
        cmd += ["--generate-lrc"]
    log: deque[str] = deque(maxlen=40)
    start = time.time()
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1, cwd=out_dir,
                                env=spotdl_env())
        with jobs_lock:
            procs[job_id] = proc
            job["status"] = "downloading"
        for line in proc.stdout:
            line = line.rstrip()
            if not line or (set(line.strip()) & BOX_CHARS):
                continue
            log.append(line)
            m = SPOTDL_DONE_RE.search(line)
            with jobs_lock:
                if m:
                    job.setdefault("completed_tracks", []).append(m.group(1))
                job["log"] = list(log)
            if time.time() - start > SPOTDL_TIMEOUT:
                proc.kill()
                raise TimeoutError(f"spotDL melebihi {SPOTDL_TIMEOUT} detik")
        rc = proc.wait()
        files = sorted(p.name for p in out_dir.iterdir()
                       if p.is_file() and not p.name.startswith("."))
        with jobs_lock:
            if rc == 0 and files:
                job.update(status="finished", progress=100.0, files=files,
                           title=Path(files[0]).stem if len(files) == 1 else job_id)
            else:
                job.update(status="error", files=files,
                           error=f"spotDL keluar dengan kode {rc}"
                                 + ("" if files else " dan tidak ada file") + "; lihat 'log'")
            job["finished_at"] = time.time()
    except Exception as e:  # noqa: BLE001
        with jobs_lock:
            job.update(status="error", error=str(e), finished_at=time.time())
    finally:
        with jobs_lock:
            procs.pop(job_id, None)


@app.get("/spotify/info", dependencies=[Depends(require_key)])
async def spotify_info(url: str):
    """Metadata lagu dari link Spotify (judul, artis, album, durasi, ISRC, cover)."""
    url = check_spotify_url(url)

    def _run():
        with tempfile.TemporaryDirectory() as tmp:
            save = Path(tmp) / "out.spotdl"
            r = subprocess.run(
                spotdl_cmd() + ["save", url, "--save-file", str(save)] + spotdl_common_args(),
                capture_output=True, text=True, timeout=300, cwd=tmp,
                env=spotdl_env())
            if r.returncode != 0 or not save.exists():
                tail = clean_lines(r.stdout + r.stderr)[-3:]
                raise RuntimeError("\n".join(tail) or f"spotDL gagal (kode {r.returncode})")
            return json.loads(save.read_text())

    try:
        songs = await run_in_threadpool(_run)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, str(e))
    keys = ("name", "artists", "album_name", "album_artist", "duration", "year",
            "date", "track_number", "isrc", "explicit", "cover_url", "url", "song_id")
    return {"count": len(songs), "songs": [{k: s.get(k) for k in keys} for s in songs]}


@app.post("/spotify/downloads", status_code=202, dependencies=[Depends(require_key)])
def spotify_download(req: SpotifyDownloadRequest):
    """Download via spotDL. Hasil diambil dengan endpoint /downloads/{id}/... yang sama."""
    req.url = check_spotify_url(req.url)
    job_id = uuid.uuid4().hex[:12]
    with jobs_lock:
        jobs[job_id] = {"id": job_id, "source": "spotdl", "url": req.url,
                        "status": "queued", "progress": None,
                        "created_at": time.time(), "files": []}
    executor.submit(run_spotdl_job, job_id, req)
    return public_job(jobs[job_id])
