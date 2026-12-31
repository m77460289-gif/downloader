#!/usr/bin/env python3
"""Matin's personal Telegram video-downloader bot.

Runs on its own as a systemd service (no Muse in the loop):
send it a link, pick a quality, it downloads with yt-dlp, uploads the
video back to Telegram, and always deletes the temporary file from disk
(TemporaryDirectory, removed on success AND on error).

The bot token never lives in this file or on disk: it is held in Muse's
Secure Vault and applied as a surrogate on requests to api.telegram.org.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import dynamic_credential_entry  # noqa: E402

BASE = Path(__file__).resolve().parent
STATE_FILE = BASE / "state.json"
COOKIES_FILE = BASE / "cookies.txt"
LOCAL_DIR = BASE / "local-api"
SECRETS_FILE = LOCAL_DIR / "secrets.json"
LOCAL_API_BASE = "http://127.0.0.1:8081"


def load_secrets() -> dict:
    """Local Bot API server credentials, sent by the owner to the bot
    itself during /setup2gb and stored with 0600 permissions. The local
    server needs the real values, so unlike cloud mode they cannot stay
    only in the Secure Vault. Never log these."""
    try:
        data = json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
        if data.get("bot_token") and data.get("api_id") and data.get("api_hash"):
            return data
    except Exception:
        pass
    return {}


SECRETS = load_secrets()
# Local mode turns on only after the switch (logOut from cloud + local
# server running), marked by the enabled flag file.
LOCAL_MODE = bool(SECRETS) and (LOCAL_DIR / "enabled").exists()
YTDLP = BASE / ".venv" / "bin" / "yt-dlp"
CREDENTIAL = "custom.telegram-bot"
API_HOST = "api.telegram.org"

# Telegram's cloud Bot API accepts uploads up to 50 MB; the local Bot API
# server raises that to 2 GB. Stay safely under whichever applies.
def upload_limit() -> int:
    return 1950 * 1024 * 1024 if LOCAL_MODE else 49 * 1024 * 1024


def part_target() -> int:
    return 1900 * 1024 * 1024 if LOCAL_MODE else 46 * 1024 * 1024
MAX_DURATION_SEC = 6 * 3600
MAX_PARTS = 12
URL_RE = re.compile(r"https?://[^\s<>\"]+")

state_lock = threading.Lock()
pending: dict[str, dict] = {}
executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="download")
active_jobs: dict = {}  # job_id -> {"proc": Popen|None, "cancelled": bool}


class CancelledError(Exception):
    pass



def log(*args) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *args, flush=True)


# ---------------------------------------------------------------- state
def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(STATE_FILE)


state = load_state()


def update_state(**kw) -> None:
    with state_lock:
        state.update(kw)
        save_state(state)


# ---------------------------------------------------------------- telegram api
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused")


_opener = urllib.request.build_opener(_NoRedirect())


def api_url(method: str) -> str:
    if LOCAL_MODE:
        return f"{LOCAL_API_BASE}/bot{SECRETS['bot_token']}/{method}"
    # Insert the surrogate unquoted: the helper's percent-encoded form
    # (hsurr%3A...) is not swapped by the credential proxy in Telegram's
    # /bot<token>/<method> path and Telegram answers 404 (verified
    # 2026-12-26). The surrogate itself only contains safe characters.
    entry = dynamic_credential_entry(CREDENTIAL)
    surrogate = str(entry["surrogate"]).strip()
    if not surrogate.startswith("hsurr:"):
        raise RuntimeError("credential surrogate missing")
    return f"https://{API_HOST}/bot{surrogate}/{method}"


def api_call(method: str, params: dict | None = None, timeout: float = 60) -> dict:
    body = json.dumps(params or {}).encode("utf-8")
    req = urllib.request.Request(
        api_url(method),
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with _opener.open(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {data.get('description')}")
    return data.get("result")


class _MultipartBody:
    """Streaming multipart body so a 49 MB upload is not loaded into RAM."""

    def __init__(self, prefix: bytes, file_path: Path, suffix: bytes):
        self._chunks = [prefix, None, suffix]  # None = the file
        self._file_path = file_path
        self._file = None
        self._idx = 0
        self._pos = 0
        self._len = len(prefix) + file_path.stat().st_size + len(suffix)

    def __len__(self) -> int:
        return self._len

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = 1024 * 1024
        while self._idx < len(self._chunks):
            chunk = self._chunks[self._idx]
            if chunk is None:
                if self._file is None:
                    self._file = open(self._file_path, "rb")
                data = self._file.read(size)
                if data:
                    return data
                self._file.close()
                self._file = None
                self._idx += 1
                continue
            if self._pos < len(chunk):
                data = chunk[self._pos : self._pos + size]
                self._pos += len(data)
                return data
            self._idx += 1
            self._pos = 0
        return b""


def api_upload(method: str, fields: dict, file_field: str, file_path: Path) -> dict:
    if LOCAL_MODE:
        # The local server reads the file straight from disk (up to 2 GB);
        # it returns only after the upload to Telegram is complete, so the
        # caller can safely delete the temp file afterwards.
        params = {k: v for k, v in fields.items() if v is not None}
        params[file_field] = "file://" + str(file_path)
        return api_call(method, params, timeout=3600)
    boundary = "----matinbot" + uuid.uuid4().hex
    prefix = b""
    for name, value in fields.items():
        if value is None:
            continue
        prefix += (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n"
        ).encode("utf-8")
    mime = "video/mp4" if file_path.suffix.lower() in {".mp4", ".m4v"} else (
        "audio/mpeg" if file_path.suffix.lower() == ".mp3" else "application/octet-stream"
    )
    prefix += (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; '
        f'filename="{file_path.name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8")
    suffix = f"\r\n--{boundary}--\r\n".encode("utf-8")
    body = _MultipartBody(prefix, file_path, suffix)
    req = urllib.request.Request(
        api_url(method),
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        },
        method="POST",
    )
    with _opener.open(req, timeout=900) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {data.get('description')}")
    return data.get("result")


def send_message(chat_id: int, text: str, reply_markup: dict | None = None) -> dict:
    params = {"chat_id": chat_id, "text": text}
    if reply_markup:
        params["reply_markup"] = reply_markup
    return api_call("sendMessage", params)


def edit_message(chat_id: int, message_id: int, text: str,
                 reply_markup: dict | None = None) -> None:
    params = {"chat_id": chat_id, "message_id": message_id, "text": text}
    if reply_markup:
        params["reply_markup"] = reply_markup
    try:
        api_call("editMessageText", params)
    except Exception:
        pass  # status edits are best-effort


# ---------------------------------------------------------------- download
class DownloadError(Exception):
    pass


def run(cmd: list[str], timeout: float,
        env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True,
                          timeout=timeout, env=env)


def cookie_args() -> list[str]:
    """Use the owner's cookies.txt when he has sent one to the bot.

    Only needed for sites that require a login (private or age-restricted
    videos, some Instagram/YouTube checks). The file holds session
    cookies, so it is stored with 0600 permissions and never logged.
    """
    if COOKIES_FILE.is_file() and COOKIES_FILE.stat().st_size > 0:
        return ["--cookies", str(COOKIES_FILE)]
    return []


def needs_cookies(exc: Exception) -> bool:
    """True when a failure looks like the site wants a logged-in session."""
    lowered = str(exc).lower()
    login_words = (
        "sign in", "login", "log in", "cookies", "private video",
        "age-restricted", "confirm your age", "not a bot",
        "authentication", "members-only", "join this channel",
        "login required", "rate-limit reached",
    )
    return any(word in lowered for word in login_words)


def error_text(exc: Exception) -> str:
    text = str(exc)
    low = text.lower()
    hints = [
        ("429", "سایت موقتاً محدودیت گذاشته (429)؛ چند دقیقه دیگه دوباره "
                "امتحان کن."),
        ("private video", "این ویدیو خصوصیه و بدون لاگین نمی‌شه."),
        ("video unavailable", "این ویدیو در دسترس نیست؛ شاید حذف شده یا "
                              "برای منطقه‌ات بسته‌ست."),
        ("age", "این ویدیو محدودیت سنی داره و کوکی لاگین می‌خواد."),
        ("copyright", "این ویدیو به خاطر کپی‌رایت بسته شده."),
        ("timed out", "اتصال به سایت قطع شد؛ دوباره امتحان کن."),
        ("unsupported url", "این لینک رو نمی‌شناسم؛ لینک مستقیم ویدیو رو "
                            "بفرست."),
    ]
    for needle, hint in hints:
        if needle in low:
            return hint
    return text[:300]


COOKIE_WAIT_TEXT = (
    "🍪 این سایت کوکی می‌خواد و بدون لاگین دانلود نمی‌شه.\n"
    "فایل cookies.txt رو همین‌جا برام بفرست؛ لینکت رو نگه داشتم و به محض "
    "اینکه کوکی برسه خودم ادامه می‌دم، لازم نیست لینک رو دوباره بفرستی.\n"
    "اگه منصرف شدی: /cancel"
)


def enqueue_cookie_job(chat_id: int, url: str, quality: str | None,
                       trim: str | None = None) -> None:
    """Remember a job that is waiting for cookies, across restarts."""
    queue = [j for j in state.get("cookie_queue", [])
             if time.time() - j.get("ts", 0) < 24 * 3600]
    if not any(j["url"] == url and j.get("quality") == quality
               for j in queue):
        queue.append({"chat_id": chat_id, "url": url,
                      "quality": quality, "trim": trim, "ts": time.time()})
    update_state(cookie_queue=queue[-5:])
    log("job waiting for cookies:", url[:80])


def ytdlp_args() -> list:
    # YouTube's n-challenge needs a JS runtime + the yt-dlp-ejs solver
    # package, otherwise formats vanish ("The page needs to be reloaded").
    # Node is on this machine; deno is yt-dlp's only auto-detected runtime.
    # Note: do not install certifi into the venv — yt-dlp would then ignore
    # the system CA bundle (SSL_CERT_FILE) and every HTTPS fetch fails.
    return ["--js-runtimes", "node"]


def probe(url: str) -> dict:
    # YouTube sometimes answers "No player URL available" while it rolls
    # out a new player. Retry, then fall back to other player clients
    # (mweb/web_embedded usually still answer; tv is last, max 360p).
    clients = [None, None, "mweb", "web_embedded", "tv"]
    last_error = "لینک قابل دانلود نیست"
    for attempt, client in enumerate(clients):
        extra = (["--extractor-args", f"youtube:player_client={client}"]
                 if client and ("youtube" in url or "youtu.be" in url)
                 else [])
        if client and not extra:
            break
        proc = run(
            [str(YTDLP), "-J", "--no-playlist", "--no-warnings",
             "--socket-timeout", "30", *ytdlp_args(), *cookie_args(),
             *extra, url],
            timeout=180,
        )
        if proc.returncode == 0:
            return json.loads(proc.stdout)
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        last_error = tail[-1][:300] if tail else last_error
        retryable = ("No player URL", "needs to be reloaded",
                     "INNERTUBE_CONTEXT", "extractor error",
                     "Requested format is not available",
                     "Failed to extract any player response")
        if not any(word in last_error for word in retryable):
            break
        time.sleep(3 * (attempt + 1))
    if needs_cookies(DownloadError(last_error)):
        raise DownloadError(last_error)
    log("probe fallback info:", last_error[:160])
    return {"title": "لینک دانلود", "duration": 0, "formats": []}


def format_for(quality: str) -> str:
    if quality.startswith("audio"):
        return "ba/b"
    if quality in ("gif", "sticker"):
        quality = "480"
    elif quality in ("compress", "subs"):
        quality = "720"
    elif quality.startswith("fasub"):
        quality = quality[5:] or "720"
    if quality == "best":
        return "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b[ext=mp4]/b"
    height = int(quality)
    return (
        f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/"
        f"bv*[height<={height}]+ba/"
        f"b[height<={height}][ext=mp4]/b[height<={height}]/bv*+ba/b"
    )



ALT_BIN = BASE / ".venv-alt" / "bin"


def _largest_file(workdir: Path) -> Path | None:
    files = [f for f in workdir.rglob("*") if f.is_file()
             and not f.name.endswith((".part", ".aria2"))]
    if not files:
        return None
    return max(files, key=lambda f: f.stat().st_size)


def _engine_gallery_dl(url: str, workdir: Path) -> Path:
    """gallery-dl: images, albums and many sites yt-dlp cannot read."""
    exe = ALT_BIN / "gallery-dl"
    if not exe.is_file():
        raise DownloadError("gallery-dl نصب نیست")
    cmd = [str(exe), "--no-mtime", "-D", str(workdir)]
    if COOKIES_FILE.is_file():
        cmd += ["--cookies", str(COOKIES_FILE)]
    cmd.append(url)
    env = dict(os.environ)
    if env.get("SSL_CERT_FILE"):
        env.setdefault("REQUESTS_CA_BUNDLE", env["SSL_CERT_FILE"])
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          timeout=900, env=env)
    media = _largest_file(workdir)
    if proc.returncode != 0 or not media:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise DownloadError(tail[-1][:300] if tail else "gallery-dl نشد")
    return media


def _engine_streamlink(url: str, quality: str, workdir: Path) -> Path:
    """streamlink: live streams and HLS pages."""
    exe = ALT_BIN / "streamlink"
    if not exe.is_file():
        raise DownloadError("streamlink نصب نیست")
    out = workdir / "media.mp4"
    stream = f"{quality}p" if quality.isdigit() else "best"
    proc = run([str(exe), "--quiet", "-o", str(out), url, stream],
               timeout=1800)
    if proc.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        # quality name may not exist on that stream; try best
        proc = run([str(exe), "--quiet", "-o", str(out), url, "best"],
                   timeout=1800)
    if not out.is_file() or out.stat().st_size == 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise DownloadError(tail[-1][:300] if tail else "streamlink نشد")
    return out


def _engine_ffmpeg(url: str, workdir: Path) -> Path:
    """ffmpeg direct: HLS/DASH playlists and direct media streams."""
    out = workdir / "media.mp4"
    proc = run(["ffmpeg", "-y", "-v", "error", "-i", url,
                "-c", "copy", "-bsf:a", "aac_adtstoasc", str(out)],
               timeout=1800)
    if proc.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        raise DownloadError("ffmpeg مستقیم نشد")
    return out


def _engine_curl(url: str, workdir: Path) -> Path:
    """curl: direct file links (mp4/mp3/jpg/…)."""
    ext = Path(urllib.parse.urlparse(url).path).suffix.lower()
    if ext not in {".mp4", ".mkv", ".webm", ".mov", ".mp3", ".m4a",
                   ".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        raise DownloadError("لینک مستقیم فایل نیست")
    out = workdir / f"media{ext}"
    proc = run(["curl", "-sL", "--max-time", "1700", "-o", str(out), url],
               timeout=1800)
    if proc.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
        raise DownloadError("دانلود مستقیم نشد")
    return out


def _fallback_engines(url: str, quality: str, workdir: Path,
                      first_error: Exception) -> Path:
    """Try every other engine before giving up on a link."""
    lowered = url.lower()
    if ".m3u8" in lowered or ".mpd" in lowered:
        engines = [_engine_ffmpeg, _engine_streamlink]
    elif quality.startswith("audio"):
        engines = [_engine_curl, _engine_gallery_dl]
    else:
        engines = [_engine_gallery_dl, _engine_streamlink,
                   _engine_ffmpeg, _engine_curl]
    last = first_error
    for engine in engines:
        for f in workdir.rglob("*"):
            if f.is_file():
                f.unlink(missing_ok=True)
        try:
            if engine is _engine_streamlink:
                media = engine(url, quality, workdir)
            else:
                media = engine(url, workdir)
            log("fallback engine ok:", engine.__name__)
            return media
        except Exception as exc:
            last = exc
            log("fallback engine failed:", engine.__name__, str(exc)[:160])
    raise DownloadError(str(first_error))


def download(url: str, quality: str, workdir: Path, progress_cb=None,
             job_id: str | None = None, trim: str | None = None) -> Path:
    if "spotify.com" in url:
        # Spotify audio itself is DRM; spotdl finds the same track on
        # YouTube Music and downloads it as MP3 with cover/metadata.
        proc = run([str(ALT_BIN / "spotdl"), "download", url,
                    "--output", str(workdir / "{title}.{output-ext}"),
                    "--format", "mp3", "--bitrate", "320k"],
                   timeout=900)
        files = [f for f in workdir.iterdir() if f.is_file()]
        if proc.returncode != 0 or not files:
            tail = (proc.stdout or proc.stderr or "").strip().splitlines()
            raise DownloadError(tail[-1][:300] if tail
                                else "دانلود اسپاتیفای انجام نشد")
        return max(files, key=lambda f: f.stat().st_size)
    # Same YouTube player rollout can break the download stage too:
    # retry through other player clients before giving up.
    clients = [None, "mweb", "web_embedded"]
    last = None
    for client in clients:
        try:
            return _download_once(url, quality, workdir, progress_cb,
                                  job_id, trim, client)
        except CancelledError:
            raise
        except DownloadError as exc:
            last = exc
            words = ("No player URL", "needs to be reloaded",
                     "INNERTUBE_CONTEXT", "extractor error",
                     "Requested format is not available",
                     "Failed to extract any player response")
            if not any(w in str(exc) for w in words):
                return _fallback_engines(url, quality, workdir, exc)
            for f in workdir.iterdir():
                if f.is_file():
                    f.unlink(missing_ok=True)
            time.sleep(3)
    return _fallback_engines(url, quality, workdir, last)


def _download_once(url: str, quality: str, workdir: Path, progress_cb=None,
                   job_id: str | None = None, trim: str | None = None,
                   client: str | None = None) -> Path:
    cmd = [
        str(YTDLP), "--no-playlist", "--no-warnings", "--newline",
        "--progress-template",
        "PROG %(progress._percent_str)s|%(progress._speed_str)s|"
        "%(progress._total_bytes_str)s",
        "--socket-timeout", "30", "--retries", "3", "--fragment-retries", "3",
        "--concurrent-fragments", "4", "--max-filesize", "3G",
        "-f", format_for(quality),
        "-o", str(workdir / "media.%(ext)s"),
        *ytdlp_args(), *cookie_args(),
        *(["--extractor-args", f"youtube:player_client={client}"]
          if client else []),
    ]
    if quality.startswith("audio"):
        kbps = quality[5:] if quality[5:].isdigit() else "192"
        cmd += ["-x", "--audio-format", "mp3", "--audio-quality", f"{kbps}K",
                "--embed-thumbnail", "--add-metadata"]
    elif quality == "subs":
        # Subtitles are fetched separately, best-effort: a subtitle
        # failure (e.g. YouTube 429) must not kill the video download.
        cmd += ["--merge-output-format", "mp4"]
    else:
        cmd += ["--merge-output-format", "mp4"]
    if trim:
        cmd += ["--download-sections", f"*{trim}",
                "--force-keyframes-at-cuts"]
    cmd.append(url)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    if job_id and job_id in active_jobs:
        active_jobs[job_id]["proc"] = proc
    tail = []
    last_cb = 0.0
    try:
        for line in proc.stdout:
            line = line.strip()
            if line.startswith("PROG ") and progress_cb:
                now = time.time()
                if now - last_cb >= 5:
                    last_cb = now
                    parts = [x.strip() for x in line[5:].split("|")]
                    if len(parts) == 3:
                        progress_cb(parts[0], parts[1], parts[2])
            elif line:
                tail.append(line)
                tail = tail[-5:]
            if job_id and active_jobs.get(job_id, {}).get("cancelled"):
                proc.kill()
                raise CancelledError()
        proc.wait(timeout=1800)
    except CancelledError:
        raise
    except Exception:
        proc.kill()
        raise
    files = [f for f in workdir.iterdir()
             if f.is_file() and not f.name.endswith((".part", ".srt", ".vtt"))
             and ".f" not in f.name]
    if proc.returncode != 0 or not files:
        raise DownloadError(tail[-1][:300] if tail else "دانلود انجام نشد")
    return max(files, key=lambda f: f.stat().st_size)


def ffprobe(path: Path) -> tuple[float, int | None, int | None]:
    proc = run(
        ["ffprobe", "-v", "quiet", "-print_format", "json",
         "-show_format", "-show_streams", str(path)],
        timeout=60,
    )
    try:
        data = json.loads(proc.stdout)
        duration = float(data["format"]["duration"])
        video = next((s for s in data["streams"] if s.get("codec_type") == "video"), {})
        return duration, video.get("width"), video.get("height")
    except Exception:
        return 0.0, None, None


def ensure_mp4(path: Path, workdir: Path) -> Path:
    if path.suffix.lower() in {".mp4", ".m4v", ".mov"}:
        return path
    out = workdir / "media.mp4"
    proc = run(["ffmpeg", "-y", "-v", "error", "-i", str(path),
                "-c", "copy", "-movflags", "+faststart", str(out)], timeout=600)
    if proc.returncode != 0 or not out.exists():
        proc = run(["ffmpeg", "-y", "-v", "error", "-i", str(path),
                    "-vf", "scale='min(1280,iw)':-2", "-c:v", "libx264",
                    "-preset", "veryfast", "-crf", "23", "-c:a", "aac",
                    "-b:a", "128k", "-movflags", "+faststart", str(out)],
                   timeout=1800)
    if proc.returncode != 0 or not out.exists():
        raise DownloadError("تبدیل ویدیو به MP4 انجام نشد")
    path.unlink(missing_ok=True)
    return out


def encode_part(src: Path, out: Path, start: float, length: float,
                video_kbps: int) -> Path:
    proc = run(
        ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}", "-i", str(src),
         "-t", f"{length:.2f}", "-vf", "scale='min(1280,iw)':-2",
         "-c:v", "libx264", "-preset", "veryfast",
         "-b:v", f"{video_kbps}k", "-maxrate", f"{video_kbps}k",
         "-bufsize", f"{video_kbps * 2}k",
         "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(out)],
        timeout=1800,
    )
    if proc.returncode != 0 or not out.exists():
        raise DownloadError("آماده‌سازی ویدیو برای ارسال انجام نشد")
    return out


def try_copy_split(media: Path, workdir: Path, duration: float):
    """Split by stream copy when the original bitrate already fits.

    Much faster than re-encoding and keeps the original quality. Returns
    the part paths, or None when a part would exceed Telegram's limit
    (the caller then falls back to re-encoding).
    """
    size = media.stat().st_size
    n_parts = -(-size // part_target())
    if duration <= 0 or n_parts < 2 or n_parts > MAX_PARTS:
        return None
    segment_time = duration / n_parts
    proc = run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(media), "-map", "0",
         "-c", "copy", "-f", "segment", "-segment_time", f"{segment_time:.2f}",
         "-reset_timestamps", "1", str(workdir / "copy%d.mp4")],
        timeout=600,
    )
    parts = sorted(workdir.glob("copy*.mp4"),
                   key=lambda p: int(p.stem[4:]) if p.stem[4:].isdigit() else 0)
    if (proc.returncode != 0 or len(parts) < 2 or len(parts) > MAX_PARTS
            or any(p.stat().st_size > upload_limit() for p in parts)):
        for part in parts:
            part.unlink(missing_ok=True)
        return None
    return parts


def send_video_file(chat_id: int, path: Path, caption: str,
                    duration: float = 0, width=None, height=None) -> None:
    fields = {
        "chat_id": chat_id,
        "caption": caption[:1024],
        "supports_streaming": "true",
        "duration": int(duration) if duration else None,
        "width": width,
        "height": height,
    }
    api_upload("sendVideo", fields, "video", path)



def human_size(n) -> str:
    if not n:
        return ""
    n = float(n)
    for unit in ("بایت", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit != "MB" else f"{n:.0f} MB"
        n /= 1024
    return f"{n:.1f} TB"


def cancel_markup(job_id: str) -> dict:
    return {"inline_keyboard": [[
        {"text": "❌ لغو دانلود", "callback_data": f"cancel:{job_id}"}]]}


def record_history(title: str, url: str, quality: str) -> None:
    hist = [h for h in state.get("history", []) if h.get("url") != url]
    hist.append({"title": title[:120], "url": url, "quality": quality,
                 "ts": time.time()})
    stats = dict(state.get("stats") or {})
    stats["total"] = int(stats.get("total") or 0) + 1
    by_q = dict(stats.get("by_quality") or {})
    by_q[quality] = int(by_q.get(quality) or 0) + 1
    stats["by_quality"] = by_q
    update_state(history=hist[-20:], stats=stats)


def fetch_site_subs(url: str, workdir: Path) -> list[Path]:
    """Best-effort site subtitles; failure returns [] instead of raising."""
    cmd = [str(YTDLP), "--no-playlist", "--no-warnings", "--skip-download",
           "--write-subs", "--write-auto-subs", "--sub-langs", "fa.*,en.*",
           "--convert-subs", "srt", "--sleep-subtitles", "2",
           "--socket-timeout", "30",
           "-o", str(workdir / "media.%(ext)s"),
           *ytdlp_args(), *cookie_args(), url]
    try:
        run(cmd, timeout=300)
    except Exception:
        pass
    return sorted(workdir.glob("*.srt"))


def summarize_srt(path: Path) -> str:
    """Extractive summary: evenly spaced sentences from the subtitle."""
    try:
        lines = [ln.strip() for ln in
                 path.read_text(encoding="utf-8").splitlines()
                 if ln.strip() and not ln.strip().isdigit()
                 and "-->" not in ln]
    except Exception:
        return ""
    text = " ".join(lines)
    sentences = [s.strip() for s in re.split(r"(?<=[.!؟])\s+", text)
                 if len(s.strip()) > 15]
    if len(sentences) <= 5:
        return text[:600]
    step = len(sentences) / 5
    picked = [sentences[int(i * step)] for i in range(5)]
    return "\n".join("• " + s for s in picked)[:900]


def process_job(chat_id: int, status_id: int, url: str, quality: str,
                trim: str | None = None) -> None:
    job_id = uuid.uuid4().hex[:10]
    active_jobs[job_id] = {"proc": None, "cancelled": False}
    # Everything lives in a temp dir that is deleted when this block exits,
    # whether the job succeeds, fails, or raises.
    with tempfile.TemporaryDirectory(prefix="matin-dl-", dir="/tmp") as td:
        workdir = Path(td)
        try:
            edit_message(chat_id, status_id, "🔎 دارم لینک رو بررسی می‌کنم…")
            info = probe(url)
            if info.get("_type") == "playlist" and info.get("entries"):
                info = info["entries"][0]
            title = (info.get("title") or "ویدیو").strip()
            duration = float(info.get("duration") or 0)
            if duration > MAX_DURATION_SEC:
                raise DownloadError("این ویدیو بیشتر از ۶ ساعته و نمی‌تونم بفرستمش")

            def progress(pct, speed, total):
                edit_message(
                    chat_id, status_id,
                    f"⬇️ دارم دانلود می‌کنم: {pct}\n{title[:150]}\n"
                    f"سرعت: {speed} • حجم: {total}",
                    cancel_markup(job_id))
            edit_message(chat_id, status_id,
                         f"⬇️ دارم دانلود می‌کنم:\n{title[:200]}",
                         cancel_markup(job_id))
            media = download(url, quality, workdir, progress_cb=progress,
                             job_id=job_id, trim=trim)

            if quality.startswith("audio"):
                if media.stat().st_size > upload_limit():
                    edit_message(chat_id, status_id,
                                 "🎵 فایل صوتی بزرگه، دارم حجمش رو کم می‌کنم…")
                    dur, _, _ = ffprobe(media)
                    kbps = max(32, int(part_target() * 8 / max(dur, 1) / 1000))
                    small = workdir / "audio-small.mp3"
                    proc = run(["ffmpeg", "-y", "-v", "error", "-i", str(media),
                                "-b:a", f"{kbps}k", str(small)], timeout=900)
                    if proc.returncode != 0:
                        raise DownloadError("کم‌کردن حجم فایل صوتی انجام نشد")
                    media.unlink(missing_ok=True)
                    media = small
                edit_message(chat_id, status_id, "⬆️ دارم برات آپلود می‌کنم…")
                api_upload("sendAudio",
                           {"chat_id": chat_id, "caption": title[:1024],
                            "title": title[:64]},
                           "audio", media)
            elif media.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                edit_message(chat_id, status_id, "⬆️ دارم برات آپلود می‌کنم…")
                api_upload("sendPhoto",
                           {"chat_id": chat_id, "caption": title[:1024]},
                           "photo", media)
            elif quality in ("gif", "sticker"):
                edit_message(chat_id, status_id, "🎞 دارم تبدیلش می‌کنم…")
                dur, _, _ = ffprobe(media)
                if quality == "gif":
                    out = workdir / "out.gif"
                    proc = run(["ffmpeg", "-y", "-v", "error", "-i", str(media),
                                "-vf", "fps=12,scale=480:-1:flags=lanczos",
                                "-t", str(min(dur or 10, 30)), str(out)],
                               timeout=300)
                    if proc.returncode != 0:
                        raise DownloadError("ساخت GIF انجام نشد")
                    api_upload("sendAnimation",
                               {"chat_id": chat_id, "caption": title[:1024]},
                               "animation", out)
                else:
                    out = workdir / "out.webm"
                    proc = run(["ffmpeg", "-y", "-v", "error", "-i", str(media),
                                "-vf", "scale=512:512:force_original_aspect_ratio"
                                       "=decrease,fps=30",
                                "-t", "3", "-c:v", "libvpx-vp9", "-b:v", "256k",
                                "-an", str(out)], timeout=300)
                    if proc.returncode != 0:
                        raise DownloadError("ساخت استیکر انجام نشد")
                    api_upload("sendSticker", {"chat_id": chat_id},
                               "sticker", out)
            else:
                media = ensure_mp4(media, workdir)
                if quality.startswith("fasub"):
                    edit_message(chat_id, status_id,
                                 "🎙 دارم صدا رو به متن تبدیل و زیرنویس "
                                 "فارسی رو روی ویدیو می‌چسبونم؛ یه کم طول "
                                 "می‌کشه…")
                    burned = workdir / "fasub.mp4"
                    srt = workdir / "fa.srt"
                    sub_env = dict(os.environ)
                    sub_env["SUB_FONT_SIZE"] = str(
                        state.get("sub_font_size") or 19)
                    sub_env["SUB_FONT_COLOR"] = str(
                        state.get("sub_font_color") or "white")
                    proc = run([str(ALT_BIN / "python"),
                                str(BASE / "subtitle.py"),
                                str(media), str(burned), str(srt)],
                               timeout=3600, env=sub_env)
                    if proc.returncode != 0 or not burned.is_file():
                        tail = (proc.stderr or "").strip().splitlines()
                        raise DownloadError(
                            "زیرنویس فارسی نشد: " +
                            (tail[-1][:200] if tail else
                             f"پردازش زیرنویس متوقف شد (کد {proc.returncode})"))
                    media.unlink(missing_ok=True)
                    media = burned
                if quality == "compress" and media.stat().st_size > upload_limit():
                    edit_message(chat_id, status_id,
                                 "🗜 دارم فشرده‌ش می‌کنم تا یه‌تکه بیاد…")
                    dur, _, _ = ffprobe(media)
                    total_kbps = int(part_target() * 8 / max(dur, 1) / 1000)
                    video_kbps = max(120, total_kbps - 96)
                    small = encode_part(media, workdir / "compressed.mp4",
                                        0, dur, video_kbps)
                    media.unlink(missing_ok=True)
                    media = small
                duration, width, height = ffprobe(media)
                if media.stat().st_size <= upload_limit():
                    edit_message(chat_id, status_id, "⬆️ دارم برات آپلود می‌کنم…")
                    send_video_file(chat_id, media, title, duration, width, height)
                elif (parts := try_copy_split(media, workdir, duration)):
                    # Fast path: split without re-encoding, original quality.
                    for i, part in enumerate(parts):
                        edit_message(
                            chat_id, status_id,
                            f"⬆️ ویدیو بزرگه؛ دارم بخش {i + 1} از "
                            f"{len(parts)} رو ارسال می‌کنم…")
                        part_dur, w, h = ffprobe(part)
                        send_video_file(
                            chat_id, part,
                            f"{title}\nبخش {i + 1} از {len(parts)}",
                            part_dur, w, h)
                        part.unlink(missing_ok=True)
                else:
                    # Too big for one Telegram upload: re-encode into parts
                    # that each fit, send them in order, delete each part
                    # right after its upload.
                    if duration <= 0:
                        raise DownloadError("مدت ویدیو مشخص نیست")
                    desired_kbps = 1500
                    part_len = part_target() * 8 / (desired_kbps * 1000)
                    n_parts = max(1, int(-(-duration // part_len)))
                    if n_parts > MAX_PARTS:
                        n_parts = MAX_PARTS
                    part_len = duration / n_parts
                    total_kbps = int(part_target() * 8 / part_len / 1000)
                    video_kbps = max(120, total_kbps - 96)
                    for i in range(n_parts):
                        edit_message(
                            chat_id, status_id,
                            f"⬆️ ویدیو بزرگه؛ دارم بخش {i + 1} از {n_parts} رو "
                            f"آماده و ارسال می‌کنم…")
                        part = encode_part(media, workdir / f"part{i + 1}.mp4",
                                           i * part_len, part_len, video_kbps)
                        _, w, h = ffprobe(part)
                        send_video_file(
                            chat_id, part,
                            f"{title}\nبخش {i + 1} از {n_parts}",
                            part_len, w, h)
                        part.unlink(missing_ok=True)
            if quality.startswith("fasub") and (workdir / "fa.srt").is_file():
                api_upload("sendDocument",
                           {"chat_id": chat_id,
                            "caption": "زیرنویس فارسی (فایل جدا)"},
                           "document", workdir / "fa.srt")
            if quality == "subs":
                edit_message(chat_id, status_id,
                             "💬 ویدیو اومد؛ دارم زیرنویس سایت رو می‌گیرم…")
                subs = fetch_site_subs(url, workdir)
                for sub in subs:
                    api_upload("sendDocument",
                               {"chat_id": chat_id,
                                "caption": f"زیرنویس: {sub.name}"[:1024]},
                               "document", sub)
                if not subs:
                    send_message(
                        chat_id,
                        "⚠️ زیرنویس آماده سایت الان در دسترس نبود "
                        "(سایت محدودیت گذاشته)؛ ویدیو رو فرستادم. "
                        "اگه زیرنویس فارسی می‌خوای، دکمه «زیرنویس فارسی "
                        "چسبیده» رو بزن تا خودم بسازمش.")
            if quality.startswith("fasub") and (workdir / "fa.srt").is_file():
                summary = summarize_srt(workdir / "fa.srt")
                if summary:
                    send_message(chat_id, "📝 خلاصه ویدیو:\n" + summary)
            record_history(title, url, quality)
            token = uuid.uuid4().hex[:12]
            pending[token] = {
                "url": url, "chat_id": chat_id, "ts": time.time(),
                "trim": trim, "title": title,
                "choices": [(360, ""), (480, ""), (720, ""), (1080, "")],
                "best": True}
            edit_message(
                chat_id, status_id,
                "✅ تموم شد! فایل موقت هم از روی کامپیوتر پاک شد.",
                {"inline_keyboard": [[
                    {"text": "🔁 دانلود با کیفیت یا حالت دیگه",
                     "callback_data": f"cat:{token}:main"}]]})
            log("job done:", title[:80])
        except CancelledError:
            edit_message(chat_id, status_id, "❌ دانلود لغو شد و فایل موقت پاک شد.")
            log("job cancelled")
        except DownloadError as exc:
            if needs_cookies(exc):
                enqueue_cookie_job(chat_id, url, quality, trim)
                edit_message(chat_id, status_id, COOKIE_WAIT_TEXT)
            else:
                edit_message(chat_id, status_id,
                             f"❌ نشد متین:\n{error_text(exc)}")
            log("job failed:", exc)
        except Exception as exc:  # keep the bot alive no matter what
            edit_message(chat_id, status_id,
                         "❌ یه خطای غیرمنتظره پیش اومد. دوباره امتحان کن.")
            log("job error:", repr(exc)[:300])
        finally:
            active_jobs.pop(job_id, None)


# ---------------------------------------------------------------- updates
HELP = (
    "سلام متین 👋\n"
    "لینک ویدیو رو از هرجا بفرست (یوتیوب، اینستاگرام، تیک‌تاک، ایکس و…)\n"
    "کیفیت‌های موجود رو با دکمه‌های شیشه‌ای نشونت می‌دم؛ خودت انتخاب کن، "
    "دانلودش می‌کنم و همین‌جا برات می‌فرستم.\n"
    "بعد از ارسال، فایل از روی کامپیوتر پاک می‌شه و جایی رو نمی‌گیره. 🧹\n\n"
    "🍪 اگه سایتی لاگین خواست (ویدیوی خصوصی، محدودیت سنی و…): فایل "
    "cookies.txt رو همین‌جا برام بفرست تا ذخیره‌ش کنم و با حساب خودت "
    "دانلود کنم.\n"
    "🎬 فایل ویدیو هم می‌تونی بفرستی تا زیرنویس فارسی روش بزنم "
    "(تا ۲۰ مگابایت).\n"
    "/cookies — وضعیت کوکی‌ها\n"
    "/deletecookies — حذف کوکی‌ها\n"
    "/settings — کیفیت پیش‌فرض\n"
    "/history — تاریخچه دانلودها\n\n"
    "✂️ برش: لینک رو با بازه زمانی بفرست، مثلاً لینک + 2:00-5:00\n"
    "📃 چند لینک یا پلی‌لیست هم می‌تونی بفرستی؛ صف می‌بندم."
)


def menu_rows(token: str, cat: str) -> list:
    """Categorized glass-button menu: main categories, then submenus."""
    job = pending.get(token) or {}
    back = [{"text": "⬅️ برگشت", "callback_data": f"cat:{token}:main"}]
    if cat == "video":
        rows, row = [], []
        for h, size in job.get("choices", []):
            label = f"🎬 {h}p" + (" ⭐" if h == 720 else "") + size
            row.append({"text": label, "callback_data": f"q:{token}:{h}"})
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        if job.get("best"):
            rows.append([{"text": "🎬 بهترین کیفیت",
                          "callback_data": f"q:{token}:best"}])
        rows.append([{"text": "🗜 فشرده یه‌تکه (زیر ۵۰ مگ)",
                      "callback_data": f"q:{token}:compress"}])
        rows.append(back)
        return rows
    if cat == "audio":
        return [[{"text": "🎵 صدا 192K",
                  "callback_data": f"q:{token}:audio192"},
                 {"text": "🎵 صدا 320K",
                  "callback_data": f"q:{token}:audio320"}], back]
    if cat == "subs":
        return [[{"text": "🇮🇷 زیرنویس فارسی چسبیده روی ویدیو",
                  "callback_data": f"cat:{token}:fasubq"}],
                [{"text": "💬 زیرنویس آماده سایت (فایل جدا)",
                  "callback_data": f"q:{token}:subs"}], back]
    if cat == "fasubq":
        rows, row = [], []
        for h, size in job.get("choices", []):
            label = f"🇮🇷 {h}p" + (" ⭐" if h == 720 else "") + size
            row.append({"text": label,
                        "callback_data": f"q:{token}:fasub{h}"})
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        if job.get("best"):
            rows.append([{"text": "🇮🇷 بهترین کیفیت",
                          "callback_data": f"q:{token}:fasubbest"}])
        rows.append([{"text": "⬅️ برگشت",
                      "callback_data": f"cat:{token}:subs"}])
        return rows
    if cat == "tools":
        return [[{"text": "🎞 GIF", "callback_data": f"q:{token}:gif"},
                 {"text": "🏷 استیکر ویدیویی",
                  "callback_data": f"q:{token}:sticker"}], back]
    return [
        [{"text": "🎬 کیفیت ویدیو", "callback_data": f"cat:{token}:video"},
         {"text": "🎵 فقط صدا", "callback_data": f"cat:{token}:audio"}],
        [{"text": "💬 زیرنویس", "callback_data": f"cat:{token}:subs"},
         {"text": "🛠 ابزارها", "callback_data": f"cat:{token}:tools"}],
    ]


def prepare_choices(chat_id: int, status_id: int, url: str,
                    trim: str | None = None) -> None:
    if "spotify.com" in url or "soundcloud.com" in url:
        edit_message(chat_id, status_id, "🎵 موزیک رو دارم دانلود می‌کنم…")
        process_job(chat_id, status_id, url, "audio320", trim)
        return
    """Probe the link and show glass buttons for the qualities that exist."""
    try:
        info = probe(url)
    except Exception as exc:
        if needs_cookies(exc):
            enqueue_cookie_job(chat_id, url, None, trim)
            edit_message(chat_id, status_id, COOKIE_WAIT_TEXT)
        else:
            log("probe failed:", str(exc)[:300])
            edit_message(chat_id, status_id,
                         f"❌ نشد متین:\n{error_text(exc)}")
        return
    # Playlist: queue every entry (cap 10) with default/720 quality.
    if info.get("_type") == "playlist" and info.get("entries"):
        entries = [e for e in info["entries"] if e and e.get("url")][:10]
        quality = state.get("default_quality") or "720"
        edit_message(chat_id, status_id,
                     f"📃 پلی‌لیست رو گرفتم؛ {len(entries)} ویدیو توی صف "
                     f"دانلود با کیفیت {quality} گذاشتم.")
        for entry in entries:
            st = send_message(chat_id, f"⏳ توی صف: {(entry.get('title') or '')[:100]}")
            executor.submit(process_job, chat_id, st["message_id"],
                            entry["url"], quality)
        return
    title = (info.get("title") or "ویدیو").strip()
    duration = float(info.get("duration") or 0)
    # Default quality: skip the buttons entirely.
    default_q = state.get("default_quality")
    if default_q:
        executor.submit(process_job, chat_id, status_id, url, default_q, trim)
        return
    formats = info.get("formats") or []
    heights = sorted({
        int(f["height"]) for f in formats
        if f.get("height") and f.get("vcodec") not in (None, "none")
    })
    audio_size = max(
        (f.get("filesize") or f.get("filesize_approx") or 0)
        for f in formats if f.get("acodec") not in (None, "none")
    ) if formats else 0

    def size_for(h: int) -> str:
        best = 0
        for f in formats:
            fh = f.get("height") or 0
            if h * 0.9 <= fh <= h * 1.1 and f.get("vcodec") not in (None, "none"):
                size = f.get("filesize") or f.get("filesize_approx") or 0
                if f.get("acodec") in (None, "none"):
                    size += audio_size
                best = max(best, size)
        return f" • {human_size(best)}" if best else ""

    if heights:
        choices = [h for h in (144, 240, 360, 480, 720, 1080)
                   if any(h * 0.9 <= fh <= h * 1.1 for fh in heights)]
        if not choices:
            choices = [min(max(heights), 1080)]
    else:
        choices = [360, 720]
    token = uuid.uuid4().hex[:12]
    pending[token] = {"url": url, "chat_id": chat_id, "ts": time.time(),
                      "trim": trim, "title": title,
                      "choices": [(h, size_for(h)) for h in choices],
                      "best": (not heights or max(heights) > 1080)}
    rows = menu_rows(token, "main")
    dur_text = ""
    if duration:
        dur_text = f"\n⏱ مدت: {int(duration) // 60}:{int(duration) % 60:02d}"
    trim_text = f"\n✂️ برش: {trim}" if trim else ""
    edit_message(
        chat_id, status_id,
        f"🎞 {title[:200]}{dur_text}{trim_text}\n\nکیفیت رو با دکمه‌ها انتخاب کن:",
        {"inline_keyboard": rows},
    )


def cookie_domains() -> list[str]:
    domains = set()
    try:
        for line in COOKIES_FILE.read_text(
                encoding="utf-8", errors="ignore").splitlines():
            parts = line.split("\t")
            if len(parts) >= 7 and not line.startswith("#"):
                domains.add(parts[0].lstrip("."))
    except Exception:
        pass
    return sorted(domains)


def resume_cookie_queue() -> None:
    """After cookies arrive, continue every job that was waiting for them."""
    queue = [j for j in state.get("cookie_queue", [])
             if time.time() - j.get("ts", 0) < 24 * 3600]
    if not queue:
        return
    update_state(cookie_queue=[])
    for job in queue:
        try:
            status = send_message(
                job["chat_id"],
                "🍪 کوکی رسید؛ دارم همون لینکی که منتظر مونده بود رو "
                "ادامه می‌دم…")
        except Exception as exc:
            log("resume notify error:", repr(exc)[:200])
            continue
        if job.get("quality"):
            executor.submit(process_job, job["chat_id"],
                            status["message_id"], job["url"], job["quality"],
                            job.get("trim"))
        else:
            executor.submit(prepare_choices, job["chat_id"],
                            status["message_id"], job["url"], job.get("trim"))
    log("resumed cookie queue:", len(queue))



def handle_uploaded_video(chat_id: int, file: dict, name: str) -> None:
    """Owner sends a video file; burn Persian subtitles and send it back.

    Cloud Bot API only lets the bot download files up to 20 MB.
    """
    size = file.get("file_size") or 0
    if not LOCAL_MODE and size > 20 * 1024 * 1024:
        send_message(
            chat_id,
            "⚠️ این فایل بزرگ‌تر از ۲۰ مگابایته و تلگرام اجازه نمی‌ده "
            "ربات دانلودش کنه. نسخه کوچیک‌ترش رو بفرست یا لینکش رو بده.")
        return
    status = send_message(chat_id, "🎙 ویدیو رو گرفتم؛ دارم زیرنویس "
                                   "فارسی روش می‌زنم…")
    status_id = status["message_id"]
    workdir = Path(tempfile.mkdtemp(prefix="matin-dl-"))
    try:
        file_info = api_call("getFile", {"file_id": file["file_id"]})
        file_path = file_info["file_path"]
        suffix = Path(name or file_path).suffix or ".mp4"
        media = workdir / f"media{suffix}"
        if LOCAL_MODE and file_path.startswith("/"):
            shutil.copyfile(file_path, media)
            Path(file_path).unlink(missing_ok=True)
        else:
            entry = dynamic_credential_entry(CREDENTIAL)
            surrogate = str(entry["surrogate"]).strip()
            url = f"https://{API_HOST}/file/bot{surrogate}/{file_path}"
            req = urllib.request.Request(url, method="GET")
            with _opener.open(req, timeout=300) as resp, \
                    open(media, "wb") as out:
                shutil.copyfileobj(resp, out)
        media = ensure_mp4(media, workdir)
        burned = workdir / "fasub.mp4"
        srt = workdir / "fa.srt"
        sub_env = dict(os.environ)
        sub_env["SUB_FONT_SIZE"] = str(state.get("sub_font_size") or 19)
        sub_env["SUB_FONT_COLOR"] = str(state.get("sub_font_color")
                                        or "white")
        proc = run([str(ALT_BIN / "python"), str(BASE / "subtitle.py"),
                    str(media), str(burned), str(srt)],
                   timeout=3600, env=sub_env)
        if proc.returncode != 0 or not burned.is_file():
            tail = (proc.stderr or "").strip().splitlines()
            raise DownloadError(
                "زیرنویس فارسی نشد: " +
                (tail[-1][:200] if tail else
                 f"پردازش زیرنویس متوقف شد (کد {proc.returncode})"))
        duration, width, height = ffprobe(burned)
        send_video_file(chat_id, burned, "🇮🇷 با زیرنویس فارسی",
                        duration, width, height)
        if srt.is_file():
            api_upload("sendDocument",
                       {"chat_id": chat_id,
                        "caption": "زیرنویس فارسی (فایل جدا)"},
                       "document", srt)
            summary = summarize_srt(srt)
            if summary:
                send_message(chat_id, "📝 خلاصه ویدیو:\n" + summary)
        edit_message(chat_id, status_id,
                     "✅ تموم شد! فایل موقت هم پاک شد.")
        log("uploaded video subtitled")
    except Exception as exc:
        edit_message(chat_id, status_id,
                     f"❌ نشد متین:\n{error_text(exc)}")
        log("uploaded video failed:", repr(exc)[:200])
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def handle_cookie_document(chat_id: int, doc: dict) -> None:
    name = (doc.get("file_name") or "").lower()
    if not name.endswith(".txt"):
        send_message(chat_id, "فقط فایل cookies.txt رو قبول می‌کنم 🍪")
        return
    if (doc.get("file_size") or 0) > 5 * 1024 * 1024:
        send_message(chat_id, "این فایل برای کوکی خیلی بزرگه.")
        return
    try:
        file_info = api_call("getFile", {"file_id": doc["file_id"]})
        file_path = file_info["file_path"]
        if LOCAL_MODE and file_path.startswith("/"):
            # Local server already downloaded it to disk; read and remove
            # that copy so the cookies do not linger there.
            downloaded = Path(file_path)
            data = downloaded.read_bytes()[: 5 * 1024 * 1024 + 1]
            downloaded.unlink(missing_ok=True)
        else:
            entry = dynamic_credential_entry(CREDENTIAL)
            surrogate = str(entry["surrogate"]).strip()
            url = (f"https://{API_HOST}/file/bot{surrogate}/{file_path}")
            req = urllib.request.Request(url, method="GET")
            with _opener.open(req, timeout=120) as resp:
                data = resp.read(5 * 1024 * 1024 + 1)
    except Exception as exc:
        log("cookie download error:", repr(exc)[:200])
        send_message(chat_id, "❌ فایل کوکی رو نتونستم بگیرم؛ دوباره بفرست.")
        return
    text = data.decode("utf-8", errors="ignore")
    valid_lines = [ln for ln in text.splitlines()
                   if len(ln.split("\t")) >= 7 and not ln.startswith("#")]
    if not valid_lines:
        send_message(
            chat_id,
            "❌ این فایل فرمت cookies.txt (نت‌اسکیپ) نداره. با افزونه‌ای "
            "مثل «Get cookies.txt LOCALLY» از مرورگرت خروجی بگیر و بفرست.")
        return
    tmp = COOKIES_FILE.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, 0o600)
    tmp.replace(COOKIES_FILE)
    domains = cookie_domains()
    shown = "، ".join(domains[:10])
    send_message(
        chat_id,
        f"✅ کوکی‌ها ذخیره شدن ({len(domains)} دامنه: {shown})\n"
        "از حالا برای سایت‌هایی که لاگین می‌خوان ازشون استفاده می‌کنم. "
        "برای حذف: /deletecookies")
    log("cookies saved, domains:", len(domains))
    resume_cookie_queue()


def is_owner(user_id: int) -> bool:
    return state.get("owner_id") == user_id


def handle_setup_message(chat_id: int, msg: dict) -> None:
    """Receive bot token + api_id + api_hash for the local 2 GB server.

    The message is deleted either way; the values are stored with 0600
    permissions and never logged.
    """
    text = (msg.get("text") or "").strip()
    # Normalize Persian/Arabic digits and invisible copy-paste characters.
    text = text.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
                                        "01234567890123456789"))
    text = text.replace("\u200c", "").replace("\u200f", "").replace("\u200e", "")
    try:
        api_call("deleteMessage",
                 {"chat_id": chat_id, "message_id": msg["message_id"]})
    except Exception:
        pass
    # Step-by-step: token, then api_id, then api_hash, one per message.
    # A single message containing all three (with or without labels) is
    # also accepted. Partial values live in state.json (0600) until done.
    token_m = re.search(r"\d{6,}\s*:\s*[A-Za-z0-9_-]{30,}", text)
    token_value = token_m.group(0).replace(" ", "") if token_m else None
    log("setup message received: len", len(text),
        "has_colon", ":" in text,
        "digits", sum(c.isdigit() for c in text),
        "token_found", bool(token_m))
    hash_m = re.search(r"\b[0-9a-fA-F]{32}\b", text)
    rest = text
    if token_m:
        rest = rest.replace(token_m.group(0), " ")
    if hash_m:
        rest = rest.replace(hash_m.group(0), " ")
    id_m = re.search(r"\b\d{5,10}\b", rest)
    got = dict(state.get("setup_parts") or {})
    if token_m:
        got["bot_token"] = token_value
    if id_m:
        got["api_id"] = id_m.group(0)
    if hash_m:
        got["api_hash"] = hash_m.group(0)
    if not all(got.get(k) for k in ("bot_token", "api_id", "api_hash")):
        update_state(setup_parts=got)
        if not got.get("bot_token"):
            ask = ("۱ از ۳: توکن ربات رو بفرست (از BotFather). "
                   f"پیامی که فرستادی {len(text)} کاراکتر بود؛ "
                   "توکن کامل ۴۶ کاراکتره، کامل کپی‌ش کن")
        elif not got.get("api_id"):
            ask = "✅ توکن رسید. ۲ از ۳: حالا api_id رو بفرست (فقط عدد)"
        else:
            ask = "✅ api_id رسید. ۳ از ۳: حالا api_hash رو بفرست"
        send_message(chat_id, ask + "\nپیامت پاک شد. برای لغو: /cancel")
        return
    parts = [got["bot_token"], got["api_id"], got["api_hash"]]
    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    secrets_data = {"bot_token": parts[0], "api_id": parts[1],
                    "api_hash": parts[2]}
    tmp = SECRETS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(secrets_data), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(SECRETS_FILE)
    env_file = LOCAL_DIR / "server.env"
    env_tmp = env_file.with_suffix(".tmp")
    env_tmp.write_text(
        f"TELEGRAM_API_ID={parts[1]}\nTELEGRAM_API_HASH={parts[2]}\n",
        encoding="utf-8")
    os.chmod(env_tmp, 0o600)
    env_tmp.replace(env_file)
    update_state(setup_pending=False, setup_parts={})
    send_message(
        chat_id,
        "✅ هر سه تا ذخیره شد و پیام‌هات پاک شدن. حالا به Muse بگو "
        "«فرستادم» تا سوییچ به سرور محلی ۲ گیگ رو انجام بده.")
    log("local api secrets saved")


def handle_message(msg: dict) -> None:
    chat_id = msg["chat"]["id"]
    user_id = (msg.get("from") or {}).get("id")
    text = (msg.get("text") or "").strip()

    if text.startswith(("/start", "/help")):
        parts = text.split(maxsplit=1)
        code = parts[1].strip() if len(parts) > 1 else ""
        if not state.get("owner_id") and code:
            digest = hashlib.sha256(code.encode()).hexdigest()
            if secrets.compare_digest(digest, state.get("pairing_hash", "")):
                update_state(owner_id=user_id, pairing_hash="")
                send_message(chat_id, "✅ فعال شدی متین! از حالا فقط تو می‌تونی "
                                      "از این ربات استفاده کنی.\n\n" + HELP)
                log("owner paired")
                return
        if is_owner(user_id):
            send_message(chat_id, HELP)
        else:
            send_message(chat_id, "این ربات شخصیه 🔒")
        return

    if not is_owner(user_id):
        send_message(chat_id, "این ربات شخصیه 🔒")
        return

    if state.get("setup_pending") and not text.startswith("/"):
        handle_setup_message(chat_id, msg)
        return

    if text.startswith("/setup2gb"):
        if LOCAL_MODE:
            send_message(chat_id, "✅ حالت ۲ گیگ از قبل فعاله.")
            return
        update_state(setup_pending=True, setup_parts={})
        send_message(
            chat_id,
            "برای فعال‌کردن ارسال تا ۲ گیگابایت، سه تا چیز رو جدا جدا "
            "ازت می‌گیرم و هر پیامت رو بعد از گرفتن پاک می‌کنم.\n\n"
            "۱ از ۳: اول توکن ربات رو بفرست (از BotFather)\n"
            "برای لغو: /cancel")
        return

    if text.startswith("/cookies"):
        waiting = len(state.get("cookie_queue", []))
        if waiting:
            send_message(
                chat_id,
                f"🍪 {waiting} لینک منتظر کوکیه. فایل cookies.txt رو "
                "بفرست تا خودم ادامه‌شون بدم. برای لغو: /cancel")
        elif COOKIES_FILE.is_file():
            domains = cookie_domains()
            send_message(
                chat_id,
                f"🍪 کوکی داری ({len(domains)} دامنه: "
                f"{'، '.join(domains[:10])})\nبرای حذف: /deletecookies")
        else:
            send_message(
                chat_id,
                "🍪 هنوز فایل کوکی نفرستادی. برای ویدیوهای معمولی لازم "
                "نیست؛ فقط وقتی سایت لاگین خواست فایل cookies.txt رو "
                "همین‌جا بفرست.")
        return

    if text.startswith("/deletecookies"):
        COOKIES_FILE.unlink(missing_ok=True)
        send_message(chat_id, "🧹 کوکی‌ها حذف شدن.")
        return

    if text.startswith("/cancel"):
        waiting = len(state.get("cookie_queue", []))
        update_state(cookie_queue=[], setup_pending=False, setup_parts={})
        send_message(chat_id, "لغو شد؛ دیگه منتظر کوکی برای اون لینک نیستم."
                     if waiting else "چیزی در انتظار کوکی نیست.")

    if msg.get("video") or msg.get("video_note"):
        vid = msg.get("video") or msg.get("video_note")
        executor.submit(handle_uploaded_video, chat_id, vid,
                        vid.get("file_name") or "video.mp4")
        return

    if msg.get("document"):
        doc = msg["document"]
        mime = doc.get("mime_type") or ""
        if mime.startswith("video/"):
            executor.submit(handle_uploaded_video, chat_id, doc,
                            doc.get("file_name") or "video.mp4")
        else:
            handle_cookie_document(chat_id, doc)
        return

    if text.startswith("/settings"):
        current = state.get("default_quality") or "بپرس"
        rows = [
            [{"text": "❓ هر بار بپرس", "callback_data": "set:ask"},
             {"text": "🎬 360p", "callback_data": "set:360"},
             {"text": "🎬 480p", "callback_data": "set:480"}],
            [{"text": "🎬 720p ⭐", "callback_data": "set:720"},
             {"text": "🎬 1080p", "callback_data": "set:1080"},
             {"text": "🎬 بهترین", "callback_data": "set:best"}],
            [{"text": "🎵 صدا 192K", "callback_data": "set:audio192"},
             {"text": "🗜 فشرده یه‌تکه", "callback_data": "set:compress"}],
            [{"text": "🔤 فونت زیرنویس: کوچیک",
              "callback_data": "setfont:13"},
             {"text": "🔤 متوسط", "callback_data": "setfont:17"},
             {"text": "🔤 بزرگ", "callback_data": "setfont:20"}],
            [{"text": "🎨 رنگ زیرنویس: سفید",
              "callback_data": "setcolor:white"},
             {"text": "🎨 زرد", "callback_data": "setcolor:yellow"}],
        ]
        send_message(chat_id,
                     f"⚙️ کیفیت پیش‌فرض الان: {current}\n"
                     "اگه انتخاب کنی، دیگه دکمه کیفیت نمی‌پرسم:",
                     {"inline_keyboard": rows})
        return

    if text.startswith("/history"):
        hist = list(reversed(state.get("history", [])))[:10]
        if not hist:
            send_message(chat_id, "📭 هنوز دانلودی توی تاریخچه نیست.")
            return
        rows = []
        for i, h in enumerate(hist):
            token = uuid.uuid4().hex[:12]
            pending[token] = {"url": h["url"], "chat_id": chat_id,
                              "ts": time.time(), "trim": None}
            rows.append([{"text": f"⬇️ {h['title'][:45]}",
                          "callback_data": f"q:{token}:{h['quality']}"}])
        rows.append([{"text": "🗑 پاک کردن تاریخچه",
                      "callback_data": "histclear"}])
        send_message(chat_id, "🕘 دانلودهای قبلی؛ بزن تا دوباره دانلود کنم:",
                     {"inline_keyboard": rows})
        return

    if text.startswith("/stats"):
        stats = state.get("stats") or {}
        total = int(stats.get("total") or 0)
        by_q = stats.get("by_quality") or {}
        lines = [f"📊 مجموع دانلودها: {total}"]
        for q, n in sorted(by_q.items(), key=lambda kv: -kv[1])[:8]:
            lines.append(f"• {q}: {n}")
        send_message(chat_id, "\n".join(lines))
        return

    urls = [u.rstrip(").,،") for u in URL_RE.findall(text)]
    if not urls:
        send_message(chat_id, HELP)
        return
    trim_m = re.search(r"(\d{1,2}:\d{2}(?::\d{2})?)\s*-\s*"
                       r"(\d{1,2}:\d{2}(?::\d{2})?)", text)
    trim = f"{trim_m.group(1)}-{trim_m.group(2)}" if trim_m else None
    for url in urls[:10]:
        status = send_message(
            chat_id, "🔎 دارم لینک رو بررسی می‌کنم تا کیفیت‌های موجود رو "
                     "نشونت بدم…")
        executor.submit(prepare_choices, chat_id, status["message_id"],
                        url, trim)


def handle_callback(cb: dict) -> None:
    user_id = (cb.get("from") or {}).get("id")
    try:
        api_call("answerCallbackQuery", {"callback_query_id": cb["id"]})
    except Exception:
        pass
    if not is_owner(user_id):
        return
    data = cb.get("data") or ""
    msg0 = cb.get("message") or {}
    chat0 = (msg0.get("chat") or {}).get("id")
    mid0 = msg0.get("message_id")
    if data.startswith("cancel:"):
        job = active_jobs.get(data.split(":", 1)[1])
        if job:
            job["cancelled"] = True
            if job.get("proc"):
                job["proc"].kill()
        return
    if data == "histclear":
        update_state(history=[])
        if chat0 and mid0:
            edit_message(chat0, mid0, "🗑 تاریخچه پاک شد.")
        return
    if data.startswith("setfont:"):
        update_state(sub_font_size=int(data.split(":", 1)[1]))
        if chat0 and mid0:
            edit_message(chat0, mid0, "🔤 اندازه فونت زیرنویس ذخیره شد.")
        return
    if data.startswith("setcolor:"):
        update_state(sub_font_color=data.split(":", 1)[1])
        if chat0 and mid0:
            edit_message(chat0, mid0, "🎨 رنگ فونت زیرنویس ذخیره شد.")
        return
    if data.startswith("set:"):
        value = data.split(":", 1)[1]
        update_state(default_quality=None if value == "ask" else value)
        if chat0 and mid0:
            edit_message(chat0, mid0,
                         "⚙️ ذخیره شد: " +
                         ("هر بار کیفیت رو می‌پرسم." if value == "ask"
                          else f"از حالا خودکار با کیفیت {value} دانلود می‌کنم."))
        return
    if data.startswith("cat:"):
        try:
            _, token, cat = data.split(":", 2)
        except Exception:
            return
        if token not in pending:
            if chat0 and mid0:
                edit_message(chat0, mid0,
                             "این انتخاب منقضی شده؛ لینک رو دوباره بفرست.")
            return
        title = pending[token].get("title") or "ویدیو"
        edit_message(chat0, mid0,
                     f"🎞 {title[:200]}\n\nیه دسته رو انتخاب کن:",
                     {"inline_keyboard": menu_rows(token, cat)})
        return
    try:
        _, token, quality = data.split(":", 2)
    except Exception:
        return
    job = pending.pop(token, None)
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    message_id = msg.get("message_id")
    if not job or chat_id is None:
        if chat_id and message_id:
            edit_message(chat_id, message_id,
                         "این انتخاب منقضی شده؛ لینک رو دوباره بفرست.")
        return
    edit_message(chat_id, message_id, "⏳ توی صف دانلوده…")
    executor.submit(process_job, chat_id, message_id, job["url"], quality,
                    job.get("trim"))


def cleanup_orphans() -> None:
    for path in Path("/tmp").glob("matin-dl-*"):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)


def main() -> None:
    cleanup_orphans()
    # Wait until the token has been saved in the Secure Vault.
    while True:
        try:
            me = api_call("getMe", timeout=30)
            break
        except Exception as exc:
            log("waiting for bot token / telegram:", repr(exc)[:200])
            time.sleep(30)
    log("bot started as @" + str(me.get("username")))
    if COOKIES_FILE.is_file() and state.get("cookie_queue"):
        # Cookies arrived but the bot restarted before resuming.
        resume_cookie_queue()
    if LOCAL_MODE and state.get("owner_id") and not state.get("local_announced"):
        try:
            send_message(state["owner_id"],
                         "✅ حالت ۲ گیگ فعال شد! از حالا ویدیوها یه‌تکه "
                         "میان و چندبخشی نمی‌شن.")
            update_state(local_announced=True)
        except Exception:
            pass
    try:
        api_call("setMyCommands", {"commands": [
            {"command": "start", "description": "شروع و راهنما"},
            {"command": "help", "description": "راهنما"},
            {"command": "cookies", "description": "وضعیت فایل کوکی"},
            {"command": "deletecookies", "description": "حذف فایل کوکی"},
            {"command": "cancel", "description": "لغو دانلود منتظر کوکی"},
            {"command": "setup2gb", "description": "فعال‌سازی ارسال تا ۲ گیگابایت"},
            {"command": "settings", "description": "کیفیت پیش‌فرض دانلود"},
            {"command": "history", "description": "تاریخچه دانلودها"},
            {"command": "stats", "description": "آمار دانلودها"},
        ]})
    except Exception:
        pass

    offset = int(state.get("offset") or 0)
    backoff = 5
    while True:
        try:
            updates = api_call(
                "getUpdates",
                {"offset": offset, "timeout": 50,
                 "allowed_updates": ["message", "callback_query"]},
                timeout=70,
            )
            backoff = 5
            for update in updates:
                offset = update["update_id"] + 1
                update_state(offset=offset)
                try:
                    if "message" in update:
                        handle_message(update["message"])
                    elif "callback_query" in update:
                        handle_callback(update["callback_query"])
                except Exception as exc:
                    log("update error:", repr(exc)[:300])
            # drop stale pending choices
            now = time.time()
            for token in [t for t, j in pending.items() if now - j["ts"] > 3600]:
                pending.pop(token, None)
        except Exception as exc:
            log("polling error:", repr(exc)[:300])
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)


if __name__ == "__main__":
    main()
