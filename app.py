"""
Khmer Video Translator - local web app.

Run:  python app.py          (then open http://127.0.0.1:8765)

Upload a Chinese/English video or audio file - or paste a link (YouTube,
TikTok, Facebook, ...) - and get back a Khmer dubbed video, a Khmer .srt
subtitle file and the source transcript.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import threading
import time
import traceback
import urllib.parse
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pipeline

ROOT = os.path.dirname(os.path.abspath(__file__))
JOBS_DIR = os.path.join(ROOT, "jobs")
STATIC = os.path.join(ROOT, "static")
os.makedirs(JOBS_DIR, exist_ok=True)

MODELS = {
    "tiny": ("ggml-tiny.bin", "fastest, least accurate"),
    "base": ("ggml-base.bin", "balanced (recommended)"),
    "small": ("ggml-small.bin", "slower, most accurate"),
}
DEFAULT_MODEL = "base"

PLAN_UPLOAD = ["audio", "transcribe", "translate", "tts", "mix", "mux"]
PLAN_LINK = ["download"] + PLAN_UPLOAD
STAGE_WEIGHT = {"download": 14, "audio": 3, "transcribe": 42,
                "translate": 12, "tts": 21, "mix": 8, "mux": 3}

JOBS: dict[str, dict] = {}
JOB_LOCK = threading.Lock()


# --------------------------------------------------------------------------- #
# job plumbing
# --------------------------------------------------------------------------- #
def write_job_file(job_id: str) -> None:
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        payload = {k: v for k, v in job.items() if k != "thread"}
    path = os.path.join(JOBS_DIR, job_id, "job.json")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=1)
    except OSError:
        pass


def job_update(job_id: str, stage: str, pct: int, message: str) -> None:
    with JOB_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        plan = job.get("plan") or PLAN_UPLOAD
        job["stage"] = stage
        job["stage_pct"] = int(pct)
        job["message"] = message
        total = float(sum(STAGE_WEIGHT[s] for s in plan)) or 1.0
        done = 0.0
        if stage in plan:
            idx = plan.index(stage)
            done = sum(STAGE_WEIGHT[s] for s in plan[:idx])
            done += STAGE_WEIGHT[stage] * (pct / 100.0)
        job["progress"] = min(99, int(done / total * 100))
    write_job_file(job_id)


def run_job(job_id: str, src: str | None, opts: dict) -> None:
    workdir = os.path.join(JOBS_DIR, job_id)
    cb = lambda stage, pct, msg: job_update(job_id, stage, pct, msg)
    try:
        if opts.get("url"):
            src = pipeline.download_media(opts["url"], workdir, cb, opts.get("cookies") or None)
            if opts.get("download_only"):
                info = pipeline.media_info(src)
                name = os.path.basename(src)
                mins = info["duration"] / 60.0
                with JOB_LOCK:
                    JOBS[job_id].update({
                        "status": "done", "progress": 100, "stage": "done",
                        "message": "Downloaded - no translation (%0.1f min, %0.1f MB)"
                                   % (mins, os.path.getsize(src) / 1048576.0),
                        "outputs": [{"file": name, "kind": "media",
                                     "label": "Original video - no translation"}],
                        "preview": [], "duration": round(info["duration"], 1),
                    })
                write_job_file(job_id)
                return

        info = pipeline.media_info(src)
        if info["duration"] < 0.5:
            raise RuntimeError("The file has no usable audio or is too short.")

        wav = os.path.join(workdir, "audio.wav")
        pipeline.extract_audio(src, wav, cb)

        model_file = os.path.join(pipeline.MODEL_DIR, MODELS[opts.get("model", DEFAULT_MODEL)][0])
        lang, segs = pipeline.transcribe(wav, model_file, opts.get("lang", "auto"), workdir, cb)
        segs = pipeline.merge_segments(segs)
        if not segs:
            raise RuntimeError("No speech was found in this file.")

        pipeline.translate_segments(segs, lang, cb)

        vid = opts.get("voice") or "male"
        if vid not in pipeline.VOICES:
            vid = "male"
        voice, pitch, vchain = pipeline.voice_style(vid)
        rate = opts.get("rate") or "+0%"
        if rate == "+0%":  # "Normal" means the preset's own pace
            rate = pipeline.VOICE_RATE.get(vid, "+0%")
        files = pipeline.synthesize(segs, voice, rate, workdir, cb, pitch)

        voice_m4a = os.path.join(workdir, "khmer_voice.m4a")
        pipeline.build_voice_track(segs, files, info["duration"], voice_m4a,
                                   bool(opts.get("keep_original")), src, cb, vchain)

        srt_km = os.path.join(workdir, "khmer.srt")
        srt_src = os.path.join(workdir, "original.srt")
        pipeline.make_srt(segs, srt_km, "km")
        pipeline.make_srt(segs, srt_src, "text")

        stem = re.sub(r"[^A-Za-z0-9_-]+", "-", os.path.splitext(os.path.basename(src))[0])[:40] or "video"
        if info["has_video"]:
            out_name = stem + "-khmer.mp4"
            pipeline.mux(src, voice_m4a, os.path.join(workdir, out_name), info, srt_km, cb)
        else:
            out_name = stem + "-khmer.m4a"
            shutil.copyfile(voice_m4a, os.path.join(workdir, out_name))
            cb("mux", 100, "Audio ready")

        outputs = [{"file": out_name,
                    "label": "Khmer dubbed " + ("video" if info["has_video"] else "audio"),
                    "kind": "media"}]
        if info["has_video"] and opts.get("burn_subs"):
            cb("mux", 60, "Rendering Khmer subtitles into the picture")
            burned = stem + "-khmer-subtitled.mp4"
            if pipeline.burn_subs(os.path.join(workdir, out_name), srt_km,
                                  os.path.join(workdir, burned)):
                outputs.insert(0, {"file": burned,
                                   "label": "Khmer video + burned subtitles", "kind": "media"})
        outputs.append({"file": "khmer.srt", "label": "Khmer subtitles (.srt)", "kind": "srt"})
        outputs.append({"file": "original.srt", "label": "Original transcript (.srt)", "kind": "srt"})

        preview = [{"t": "%0.1f" % s["start"], "src": s["text"], "km": s.get("km", "")}
                   for s in segs[:200]]

        with JOB_LOCK:
            job = JOBS[job_id]
            job.update({"status": "done", "progress": 100, "stage": "done",
                        "message": "Finished - %d lines translated" % len(segs),
                        "outputs": outputs, "preview": preview, "language": lang,
                        "duration": round(info["duration"], 1)})
        write_job_file(job_id)
        for leftover in ("audio.wav",):
            try:
                os.remove(os.path.join(workdir, leftover))
            except OSError:
                pass
    except Exception as exc:  # noqa: BLE001
        err = str(exc)
        with open(os.path.join(workdir, "error.log"), "w", encoding="utf-8") as fh:
            fh.write(traceback.format_exc())
        with JOB_LOCK:
            job = JOBS.get(job_id)
            if job:
                job.update({"status": "error", "message": err[:600], "stage": "error"})
        write_job_file(job_id)


# --------------------------------------------------------------------------- #
# streaming multipart reader (no size limit, nothing held in memory)
# --------------------------------------------------------------------------- #
class MultipartReader:
    """Incremental multipart/form-data parser that writes bodies straight to disk."""

    def __init__(self, rfile, boundary: str, content_length: int):
        self.rfile = rfile
        self.boundary = boundary.encode()
        self.delim = b"\r\n--" + self.boundary
        self.left = content_length
        self.buf = b""
        self.name = ""
        self.filename = ""
        self._body_open = False

    # -- low level -------------------------------------------------------- #
    def _fill(self, size: int = 262144) -> bool:
        if self.left <= 0:
            return False
        chunk = self.rfile.read(min(size, self.left))
        if not chunk:
            self.left = 0
            return False
        self.left -= len(chunk)
        self.buf += chunk
        return True

    def _ensure(self, n: int) -> bool:
        while len(self.buf) < n:
            if not self._fill():
                return False
        return True

    def _read_block_until(self, token: bytes, limit: int = 65536) -> bytes | None:
        while token not in self.buf:
            if len(self.buf) > limit:
                raise ValueError("multipart header too long")
            if not self._fill():
                return None
        block, _, rest = self.buf.partition(token)
        self.buf = rest
        return block

    def _stream_body(self, sink) -> None:
        keep = len(self.delim) - 1
        while True:
            idx = self.buf.find(self.delim)
            if idx >= 0:
                sink.write(self.buf[:idx])
                self.buf = self.buf[idx + len(self.delim):]
                return
            if len(self.buf) > keep:
                sink.write(self.buf[:-keep])
                self.buf = self.buf[-keep:]
            if not self._fill():
                sink.write(self.buf)
                self.buf = b""
                return

    def _drain_body(self) -> None:
        class _Null:
            def write(self, _data):  # noqa: D401
                return len(_data)
        self._stream_body(_Null())

    def _after_boundary(self) -> bool:
        if not self._ensure(2):
            return False
        if self.buf.startswith(b"--"):
            return False
        if self.buf.startswith(b"\r\n"):
            self.buf = self.buf[2:]
            return True
        return False

    # -- public ----------------------------------------------------------- #
    def __iter__(self):
        marker = b"--" + self.boundary
        while marker not in self.buf:
            if not self._fill(65536):
                raise ValueError("malformed upload (no multipart boundary)")
        self.buf = self.buf[self.buf.find(marker) + len(marker):]
        if not self._ensure(2) or self.buf.startswith(b"--"):
            return
        self.buf = self.buf[2:]

        while True:
            header = self._read_block_until(b"\r\n\r\n")
            if not header:
                return
            text = header.decode("utf-8", "replace")
            name_m = re.search(r'name="([^"]*)"', text)
            file_m = re.search(r'filename="([^"]*)"', text)
            self.name = name_m.group(1) if name_m else ""
            self.filename = os.path.basename(file_m.group(1)) if file_m else ""
            self._body_open = True
            yield self
            if self._body_open:
                self._drain_body()
                self._body_open = False
            if not self._after_boundary():
                return

    def save_to(self, path: str) -> int:
        with open(path, "wb") as fh:
            self._stream_body(fh)
        self._body_open = False
        return os.path.getsize(path)

    def read_text(self, limit: int = 65536) -> str:
        import io
        sink = io.BytesIO()
        self._stream_body(sink)
        self._body_open = False
        return sink.getvalue()[:limit].decode("utf-8", "replace").strip()


# --------------------------------------------------------------------------- #
# http handler
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "KhmerVT/1.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    def handle_one_request(self):
        # A visitor closing the tab mid-upload raises ConnectionResetError.
        # Swallow it so one dropped client cannot take the server down.
        try:
            super().handle_one_request()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True

    # -- helpers ---------------------------------------------------------- #
    def send_json(self, obj, code=200):
        payload = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def send_file(self, path, download_name=None):
        if not os.path.isfile(path):
            self.send_json({"error": "file not found"}, 404)
            return
        size = os.path.getsize(path)
        ctype = mimetypes.guess_type(download_name or path)[0] or "application/octet-stream"
        if path.endswith(".srt"):
            ctype = "text/plain; charset=utf-8"
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        partial = False
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
                partial = True
        length = max(0, end - start + 1)
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        if download_name:
            ascii_name = re.sub(r'[^A-Za-z0-9._-]', "_", download_name)
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % ascii_name)
        self.end_headers()
        with open(path, "rb") as fh:
            fh.seek(start)
            left = length
            while left > 0:
                chunk = fh.read(min(262144, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    def new_job(self, name: str, plan: list[str], opts: dict) -> str:
        job_id = uuid.uuid4().hex[:12]
        os.makedirs(os.path.join(JOBS_DIR, job_id), exist_ok=True)
        job = {"id": job_id, "name": name, "status": "running", "stage": "queued",
               "stage_pct": 0, "progress": 0, "message": "Starting", "outputs": [],
               "preview": [], "created": time.time(), "options": opts,
               "plan": plan, "download": bool(opts.get("url"))}
        with JOB_LOCK:
            JOBS[job_id] = job
        return job_id

    def start_job(self, job_id: str, src: str | None, opts: dict) -> None:
        thread = threading.Thread(target=run_job, args=(job_id, src, opts), daemon=True)
        with JOB_LOCK:
            JOBS[job_id]["thread"] = thread
        thread.start()

    def read_options(self, fields: dict) -> dict:
        return {
            "lang": fields.get("lang") or "auto",
            "voice": fields.get("voice") or "male",
            "rate": fields.get("rate") or "+0%",
            "model": fields.get("model") or DEFAULT_MODEL,
            "keep_original": str(fields.get("keep_original")) == "1",
            "burn_subs": str(fields.get("burn_subs")) == "1",
            "cookies": fields.get("cookies") or "",
        }

    # -- routes ----------------------------------------------------------- #
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self.send_file(os.path.join(STATIC, "index.html"))
            return
        if path == "/api/meta":
            self.send_json({
                "voices": [{"id": "male", "label": "Male - Piseth, deep narrator"},
                           {"id": "female", "label": "Female - Sreymom"}],
                "models": [{"id": k, "label": v[1],
                            "ready": os.path.isfile(os.path.join(pipeline.MODEL_DIR, v[0]))}
                           for k, v in MODELS.items()],
                "ffmpeg": pipeline.FFMPEG,
                "downloader": pipeline.YTDLP_AVAILABLE,
            })
            return
        if path == "/api/job":
            job_id = (query.get("id") or [""])[0]
            with JOB_LOCK:
                job = JOBS.get(job_id)
                payload = {k: v for k, v in job.items() if k != "thread"} if job else None
            if payload:
                self.send_json(payload)
                return
            meta = os.path.join(JOBS_DIR, job_id, "job.json")
            if os.path.isfile(meta):
                try:
                    with open(meta, encoding="utf-8-sig") as fh:
                        self.send_json(json.load(fh))
                except (OSError, ValueError):
                    self.send_json({"error": "job file is unreadable"}, 500)
                return
            self.send_json({"error": "unknown job"}, 404)
            return
        if path == "/api/file":
            job_id = (query.get("id") or [""])[0]
            name = (query.get("f") or [""])[0]
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", name or ""):
                self.send_json({"error": "bad name"}, 400)
                return
            target = os.path.join(JOBS_DIR, job_id, name)
            dl = (query.get("dl") or [""])[0]
            self.send_file(target, download_name=name if dl else None)
            return
        self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get("Content-Length") or 0)
        ctype = self.headers.get("Content-Type", "")

        if path == "/api/translate":
            self.handle_upload(length, ctype)
            return
        if path == "/api/fetch":
            body = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(body.decode("utf-8") or "{}")
            except ValueError:
                self.send_json({"error": "bad request"}, 400)
                return
            url = (data.get("url") or "").strip()
            if not re.match(r"^https?://", url):
                self.send_json({"error": "Paste a full link starting with https://"}, 400)
                return
            if not pipeline.YTDLP_AVAILABLE:
                self.send_json({"error": "The link downloader (yt-dlp) is not installed"}, 500)
                return
            opts = self.read_options({})
            for key in ("lang", "voice", "rate", "model"):
                if data.get(key):
                    opts[key] = str(data[key])
            opts["keep_original"] = bool(data.get("keep_original"))
            opts["burn_subs"] = bool(data.get("burn_subs"))
            opts["url"] = url
            opts["download_only"] = bool(data.get("download_only"))
            plan = ["download"] if opts["download_only"] else PLAN_LINK
            job_id = self.new_job(url[:120], plan, opts)
            self.start_job(job_id, None, opts)
            self.send_json({"id": job_id})
            return
        self.send_json({"error": "not found"}, 404)

    def handle_upload(self, length: int, ctype: str) -> None:
        m = re.search(r'boundary="?([^";]+)"?', ctype or "")
        if not m or length <= 0:
            self.send_json({"error": "empty upload"}, 400)
            return

        job_id = uuid.uuid4().hex[:12]
        workdir = os.path.join(JOBS_DIR, job_id)
        os.makedirs(workdir, exist_ok=True)

        reader = MultipartReader(self.rfile, m.group(1), length)
        fields: dict[str, str] = {}
        src = None
        original_name = "upload"
        try:
            for part in reader:
                if part.filename:
                    ext = os.path.splitext(part.filename)[1].lower()
                    if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext or ""):
                        ext = ".mp4"
                    src = os.path.join(workdir, "input" + ext)
                    original_name = part.filename
                    part.save_to(src)
                    fields["_uploaded"] = "1"
                else:
                    if len(fields) < 20:
                        fields[part.name] = part.read_text()
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(workdir, ignore_errors=True)
            self.send_json({"error": "Upload failed: %s" % exc}, 400)
            return

        if not src or not os.path.isfile(src) or os.path.getsize(src) == 0:
            shutil.rmtree(workdir, ignore_errors=True)
            self.send_json({"error": "no file received"}, 400)
            return

        opts = self.read_options(fields)
        opts["url"] = ""
        with JOB_LOCK:
            JOBS[job_id] = {"id": job_id, "name": original_name, "status": "running",
                            "stage": "queued", "stage_pct": 0, "progress": 0,
                            "message": "Starting", "outputs": [], "preview": [],
                            "created": time.time(), "options": opts,
                            "plan": PLAN_UPLOAD, "download": False}
        self.start_job(job_id, src, opts)
        self.send_json({"id": job_id})


def main():
    os.makedirs(STATIC, exist_ok=True)
    # Local use binds the loopback; a host (Docker/Render/etc.) sets HOST=0.0.0.0
    # and PORT, and keeps the browser closed.
    host = os.environ.get("HOST", "127.0.0.1")
    public = host not in ("127.0.0.1", "localhost", "")
    want = int(os.environ.get("PORT", "8765"))
    candidates = [want] if public else range(want, want + 25)
    server = None
    port = want
    for candidate in candidates:
        try:
            server = ThreadingHTTPServer((host, candidate), Handler)
            port = candidate
            break
        except OSError:
            continue
    if server is None:
        raise SystemExit("No free port on %s near %d" % (host, want))

    url = "http://%s:%d/" % ("127.0.0.1" if public else host, port)
    print("Khmer Video Translator")
    print("  ffmpeg : " + pipeline.FFMPEG)
    print("  whisper: " + pipeline.WHISPER_CLI)
    print("  yt-dlp : " + ("ready" if pipeline.YTDLP_AVAILABLE else "missing"))
    print("  open   : " + url)
    if not public and os.environ.get("NO_BROWSER") != "1":
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        print("\nstopped")


if __name__ == "__main__":
    main()
