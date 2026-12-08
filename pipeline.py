"""
Video -> Khmer dubbing pipeline.

Steps: extract audio -> speech-to-text (whisper.cpp) -> translate zh/en -> km
       -> Khmer text-to-speech (edge-tts) -> time-fit + mix -> mux into video.

Free services only: whisper.cpp (local), Google translate web endpoint, edge-tts.
"""

from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
BIN_DIR = os.path.join(ROOT, "bin")
MODEL_DIR = os.path.join(ROOT, "models")
CACHE_DIR = os.path.join(ROOT, "cache")
TTS_CACHE = os.path.join(CACHE_DIR, "tts")
TRANS_CACHE_FILE = os.path.join(CACHE_DIR, "translations.json")
os.makedirs(TTS_CACHE, exist_ok=True)

def find_whisper() -> str:
    """Locate the whisper.cpp CLI: bundled build first, then PATH."""
    for parts in (("whisper", "Release", "whisper-cli.exe"),
                  ("whisper", "Release", "whisper-cli"),
                  ("whisper", "bin", "whisper-cli"),
                  ("whisper", "whisper-cli")):
        path = os.path.join(BIN_DIR, *parts)
        if os.path.isfile(path):
            return path
    return shutil.which("whisper-cli") or os.path.join(
        BIN_DIR, "whisper", "Release", "whisper-cli.exe")


WHISPER_CLI = find_whisper()

VOICES = {
    "female": "km-KH-SreymomNeural",
    "male": "km-KH-PisethNeural",
    "narrator": "km-KH-PisethNeural",
}

# Per-voice tweaks. "male" is the deep, slow story-channel delivery: Piseth
# pitched down a little, then warm bass, gentle compression and a short room
# tail so it stops sounding like a phone menu. "narrator" is kept only as an
# alias so older saved job settings keep working.
# "female" copies the movie-recap channel delivery: bright, close-mic, quick,
# slightly lifted so the review lines carry energy without shouting.
VOICE_PITCH = {
    "male": "-12Hz",
    "narrator": "-12Hz",
    "female": "+8Hz",
}

# Preset pace used when the speed menu is left on "Normal" ("+0%").
VOICE_RATE = {
    "male": "+0%",
    "narrator": "+0%",
    "female": "+10%",
}

NARRATOR_CHAIN = ",".join([
    "highpass=f=65",
    "lowpass=f=12500",
    "equalizer=f=115:t=q:w=0.9:g=4",
    "equalizer=f=260:t=q:w=1.0:g=1.5",
    "equalizer=f=2900:t=q:w=1.3:g=1.5",
    "equalizer=f=6800:t=q:w=1.6:g=-2.5",
    "acompressor=threshold=-19dB:ratio=3:attack=8:release=200:makeup=2",
    "aecho=0.87:0.55:24:0.09",
    "loudnorm=I=-16:TP=-1.5:LRA=11",
    "aresample=44100",
    "alimiter=limit=0.95",
])

RECAP_CHAIN = ",".join([
    "highpass=f=90",
    "lowpass=f=15000",
    "equalizer=f=180:t=q:w=1.0:g=-1.5",
    "equalizer=f=420:t=q:w=1.1:g=1",
    "equalizer=f=3400:t=q:w=1.2:g=2.5",
    "equalizer=f=6800:t=q:w=1.5:g=-1.5",
    "equalizer=f=9200:t=q:w=1.4:g=1.5",
    "acompressor=threshold=-21dB:ratio=3.2:attack=5:release=130:makeup=2",
    "loudnorm=I=-15:TP=-1.5:LRA=9",
    "aresample=44100",
    "alimiter=limit=0.95",
])

VOICE_CHAIN = {
    "male": NARRATOR_CHAIN,
    "narrator": NARRATOR_CHAIN,
    "female": RECAP_CHAIN,
}


def voice_style(voice_id: str) -> tuple[str, str, str]:
    """voice id -> (edge-tts voice, pitch, post filter chain)."""
    vid = voice_id if voice_id in VOICES else "male"
    return VOICES[vid], VOICE_PITCH.get(vid, "+0Hz"), VOICE_CHAIN.get(vid, "")

CREATE_NO_WINDOW = 0x08000000

try:
    import importlib.util
    YTDLP_AVAILABLE = importlib.util.find_spec("yt_dlp") is not None
except Exception:  # noqa: BLE001
    YTDLP_AVAILABLE = False


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def find_exe(name: str) -> str:
    """Find ffmpeg/ffprobe on PATH or in the WinGet package folder."""
    found = shutil.which(name)
    if found:
        return found
    base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Packages")
    if os.path.isdir(base):
        for root, _dirs, files in os.walk(base):
            if name + ".exe" in files:
                return os.path.join(root, name + ".exe")
    return name


FFMPEG = find_exe("ffmpeg")
FFPROBE = find_exe("ffprobe")


def run(cmd: list[str], timeout: int = 3600) -> subprocess.CompletedProcess:
    kwargs = {"capture_output": True, "timeout": timeout}
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    return subprocess.run(cmd, **kwargs)


def _check(res: subprocess.CompletedProcess, what: str) -> None:
    if res.returncode != 0:
        err = (res.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(f"{what} failed: {err[-900:]}")


def probe(path: str) -> dict:
    res = run([FFPROBE, "-v", "error", "-print_format", "json",
               "-show_format", "-show_streams", path], timeout=120)
    _check(res, "ffprobe")
    return json.loads(res.stdout.decode("utf-8", "replace"))


def media_info(path: str) -> dict:
    data = probe(path)
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    dur = float(fmt.get("duration") or 0)
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    has_video = vstream is not None
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    codec = (vstream or {}).get("codec_name", "") or ""
    return {"duration": dur, "has_video": has_video, "has_audio": has_audio,
            "video_codec": codec}


def audio_duration(path: str) -> float:
    res = run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
               "-of", "default=noprint_wrappers=1:nokey=1", path], timeout=120)
    try:
        return float(res.stdout.decode().strip() or 0)
    except ValueError:
        return 0.0


# --------------------------------------------------------------------------- #
# 0. download from a link (YouTube, TikTok, Facebook, Vimeo, ...)
# --------------------------------------------------------------------------- #
DOWNLOAD_FORMAT = ("bv*[height<=1080][vcodec^=avc1]+ba[ext=m4a]"
                   "/bv*[height<=1080]+ba/b[height<=1080]/b")


def download_media(url: str, workdir: str, cb, cookies: str | None = None) -> str:
    """Fetch a video from a site link with yt-dlp and return the local path."""
    if not YTDLP_AVAILABLE:
        raise RuntimeError("The link downloader is missing. Run: pip install yt-dlp")

    cb("download", 1, "Looking up the link")
    template = os.path.join(workdir, "source.%(ext)s")
    cmd = [sys.executable, "-m", "yt_dlp", "--no-playlist", "--newline", "--no-warnings",
           "--ffmpeg-location", os.path.dirname(FFMPEG),
           "--js-runtimes", "node",
           "--merge-output-format", "mp4",
           "-f", DOWNLOAD_FORMAT,
           "-o", template, url]
    if cookies:
        cmd += ["--cookies-from-browser", cookies]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            creationflags=(CREATE_NO_WINDOW if os.name == "nt" else 0))
    tail: list[str] = []
    seen = 0.0
    for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            continue
        tail.append(line)
        if len(tail) > 30:
            tail.pop(0)
        m = re.search(r"\[download\]\s+([\d.]+)%", line)
        if m:
            seen = max(seen, float(m.group(1)))
            cb("download", min(92, int(seen * 0.92)), "Downloading %.0f%%" % seen)
        elif "Destination:" in line:
            cb("download", max(3, min(92, int(seen * 0.92))),
               "Downloading %s" % line.split("Destination:")[-1].strip().split(os.sep)[-1])
        elif "[Merger]" in line or "Merging" in line:
            cb("download", 96, "Merging video and audio")
    proc.wait()
    if proc.returncode != 0:
        detail = " | ".join(tail[-4:]) or "unknown error"
        raise RuntimeError("Download failed: " + detail[:500])

    files = [f for f in glob.glob(os.path.join(workdir, "source.*"))
             if not f.endswith((".part", ".ytdl", ".temp"))]
    if not files:
        raise RuntimeError("The link produced no video file.")
    files.sort(key=os.path.getsize, reverse=True)
    pick = files[0]

    for other in files[1:]:
        try:
            a, b = media_info(other), media_info(pick)
        except Exception:  # noqa: BLE001
            continue
        if a["has_audio"] and not b["has_audio"]:
            merged = os.path.join(workdir, "source_merged.mp4")
            res = run([FFMPEG, "-y", "-v", "error", "-i", pick, "-i", other,
                       "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", merged])
            if res.returncode == 0:
                pick = merged
                break

    cb("download", 100, "Downloaded " + os.path.basename(pick))
    return pick


# --------------------------------------------------------------------------- #
# 1. audio extraction
# --------------------------------------------------------------------------- #
def extract_audio(src: str, wav: str, cb) -> None:
    cb("audio", 0, "Extracting audio track")
    res = run([FFMPEG, "-y", "-v", "error", "-i", src, "-vn",
               "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav])
    _check(res, "audio extraction")
    cb("audio", 100, "Audio extracted")


# --------------------------------------------------------------------------- #
# 2. speech to text
# --------------------------------------------------------------------------- #
def transcribe(wav: str, model: str, lang: str, workdir: str, cb) -> tuple[str, list[dict]]:
    """Run whisper.cpp and return (detected_language, segments)."""
    if not os.path.isfile(WHISPER_CLI):
        raise RuntimeError(
            "whisper-cli is missing. Expected at: " + WHISPER_CLI)
    if not os.path.isfile(model):
        raise RuntimeError("Whisper model missing: " + model)

    cb("transcribe", 3, "Listening to the audio (this is the slow part)")
    prefix = os.path.join(workdir, "asr")
    cmd = [WHISPER_CLI, "-m", model, "-f", wav,
           "-l", ("auto" if lang in ("auto", "", None) else lang),
           "-oj", "-of", prefix, "-t", str(max(2, (os.cpu_count() or 4))),
           "-np"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            creationflags=(CREATE_NO_WINDOW if os.name == "nt" else 0))
    total = audio_duration(wav) or 1.0
    last = 0.0
    for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").strip()
        m = re.match(r"\[\s*([0-9:.]+)\s*-->\s*([0-9:.]+)\]", line)
        if m:
            last = _ts_to_sec(m.group(2))
            cb("transcribe", min(95, int(last / total * 95)), "Transcribing  %.0f%%" % (last / total * 100))
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError("whisper.cpp failed (exit %s)" % proc.returncode)

    with open(prefix + ".json", encoding="utf-8") as fh:
        data = json.load(fh)
    detected = (data.get("result") or {}).get("language") or (lang if lang != "auto" else "en")
    segs = []
    for item in data.get("transcription", []):
        text = (item.get("text") or "").strip()
        if not text:
            continue
        off = item.get("offsets") or {}
        start = float(off.get("from", 0)) / 1000.0
        end = float(off.get("to", 0)) / 1000.0
        if end <= start:
            continue
        segs.append({"start": start, "end": end, "text": text})
    cb("transcribe", 100, "Transcribed %d segments (%s)" % (len(segs), detected))
    return detected, segs


def _ts_to_sec(value: str) -> float:
    parts = value.replace(",", ".").split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(value)
    except ValueError:
        return 0.0


def merge_segments(segs: list[dict], max_dur: float = 6.5, max_chars: int = 90) -> list[dict]:
    """Join tiny whisper fragments into subtitle / TTS friendly lines."""
    out: list[dict] = []
    for s in segs:
        if out:
            prev = out[-1]
            joined = (prev["end"] - prev["start"]) + (s["end"] - s["start"])
            gap = s["start"] - prev["end"]
            if joined <= max_dur and len(prev["text"]) + len(s["text"]) <= max_chars and gap < 1.2:
                prev["end"] = s["end"]
                prev["text"] = prev["text"] + " " + s["text"]
                continue
        out.append(dict(s))
    return out


# --------------------------------------------------------------------------- #
# 3. translation (batched, cached, with fallback provider)
# --------------------------------------------------------------------------- #
SEP = " ||| "
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

_cache_lock = threading.Lock()
_trans_cache: dict[str, str] | None = None
_trans_dirty = 0
_google_down_until = 0.0


def _tkey(text: str, src: str, dst: str = "km") -> str:
    return "%s|%s|%s" % (src or "auto", dst, text.strip())


def _trans_load() -> dict:
    global _trans_cache
    with _cache_lock:
        if _trans_cache is None:
            try:
                with open(TRANS_CACHE_FILE, encoding="utf-8") as fh:
                    _trans_cache = json.load(fh)
            except Exception:  # noqa: BLE001 - missing or corrupt cache is fine
                _trans_cache = {}
        return _trans_cache


def _trans_flush() -> None:
    global _trans_dirty
    with _cache_lock:
        if not _trans_dirty or _trans_cache is None:
            return
        data = dict(_trans_cache)
        _trans_dirty = 0
    try:
        tmp = TRANS_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, TRANS_CACHE_FILE)
    except OSError:
        pass


class ProviderDown(RuntimeError):
    """Raised when a translation provider asks us to slow down (HTTP 429)."""


def google_translate(text: str, src: str, dst: str = "km") -> str:
    global _google_down_until
    if time.time() < _google_down_until:
        raise ProviderDown("google paused")
    body = urllib.parse.urlencode({
        "client": "gtx", "sl": src or "auto", "tl": dst, "dt": "t", "q": text,
    }).encode()
    req = urllib.request.Request(
        "https://translate.googleapis.com/translate_a/single", data=body,
        headers=dict(_UA, **{"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"}))
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (429, 403):
            _google_down_until = time.time() + 600
            raise ProviderDown("google rate-limited") from exc
        raise
    chunk = payload[0] or []
    result = "".join(part[0] for part in chunk if part and part[0]).strip()
    if not result:
        raise RuntimeError("empty translation")
    return result


def mymemory_translate(text: str, src: str, dst: str = "km") -> str:
    lang_src = src if src and src != "auto" else "en"
    url = ("https://api.mymemory.translated.net/get?q=%s&langpair=%s|%s"
           % (urllib.parse.quote(text), lang_src, dst))
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    out = ((data.get("responseData") or {}).get("translatedText") or "").strip()
    if not out or "MYMEMORY WARNING" in out.upper() or "QUERY LENGTH LIMIT" in out.upper():
        raise RuntimeError("fallback translation empty")
    return out


def translate_line(text: str, src: str, tries: int = 3) -> str:
    """One line, Google first, MyMemory when Google is throttling."""
    if not text.strip():
        return ""
    last = None
    for attempt in range(tries):
        try:
            return google_translate(text, src)
        except ProviderDown:
            break
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.6 * (attempt + 1))
    try:
        return mymemory_translate(text, src)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("translation failed: %s" % (last or exc))


def translate_block(texts: list[str], src: str, dst: str = "km") -> list[str] | None:
    """Translate many short lines in a single request. Returns None if the
    provider will not keep the line separators intact."""
    if len(texts) == 1:
        return [translate_line(texts[0], src)]
    joined = SEP.join(texts)
    out = None
    try:
        out = google_translate(joined, src, dst)
    except ProviderDown:
        return None
    except Exception:  # noqa: BLE001
        return None
    parts = [p.strip() for p in out.split("|||")]
    if len(parts) != len(texts) or not all(parts):
        return None
    return parts


def translate_segments(segs: list[dict], src: str, cb) -> None:
    total = len(segs)
    if not total:
        return
    cache = _trans_load()
    keys = [_tkey(s["text"], src) for s in segs]

    missing: dict[str, str] = {}
    for seg, key in zip(segs, keys):
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        hit = cache.get(key)
        if hit:
            seg["km"] = hit
        elif key not in missing:
            missing[key] = text

    cached = total - len(missing)
    cb("translate", 5, "Translating %d lines to Khmer%s"
       % (len(missing), " (%d from cache)" % cached if cached else ""))

    items = list(missing.items())
    done = {"n": 0}
    results: dict[str, str] = {}
    lock = threading.Lock()

    def record(chunk: list[tuple[str, str]], outs: list[str]) -> None:
        global _trans_dirty
        with lock:
            for (key, _text), out in zip(chunk, outs):
                if out:
                    results[key] = out
                    cache[key] = out
                    _trans_dirty = 1
            done["n"] += len(chunk)
            cb("translate", min(99, int(done["n"] / max(1, len(items)) * 100)),
               "Translating %d/%d lines" % (done["n"], len(items)))

    leftovers: list[tuple[str, str]] = []
    if items and time.time() >= _google_down_until:
        # phase 1: one request per block of up to 12 lines (fast, few requests)
        blocks = [items[i:i + 12] for i in range(0, len(items), 12)]

        def work_block(block: list[tuple[str, str]]) -> None:
            if time.time() < _google_down_until:
                with lock:
                    leftovers.extend(block)
                return
            outs = translate_block([text for _key, text in block], src)
            if outs is None:
                with lock:
                    leftovers.extend(block)
            else:
                record(block, outs)

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(work_block, blocks))
    else:
        leftovers = items

    if leftovers:
        # phase 2: line by line in parallel, so a throttled Google (or a short
        # block) still finishes quickly on the fallback provider
        def work_line(item: tuple[str, str]) -> None:
            key, text = item
            try:
                out = translate_line(text, src)
            except Exception:  # noqa: BLE001
                out = ""
            record([(key, text)], [out])

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(work_line, leftovers))

    for seg, key in zip(segs, keys):
        if not seg.get("km"):
            out = results.get(key)
            if out:
                seg["km"] = out
    _trans_flush()

    failed = sum(1 for s in segs if (s.get("text") or "").strip() and not s.get("km"))
    cb("translate", 100, "Translated %d lines" % (total - failed)
       + ("" if not failed else " (%d failed)" % failed))


# --------------------------------------------------------------------------- #
# 4. Khmer text to speech
# --------------------------------------------------------------------------- #
def _tts_one(text: str, voice: str, rate: str, path: str, pitch: str = "+0Hz",
             tries: int = 4, timeout: float = 25.0) -> str | None:
    """Synthesize one line. Each attempt is hard-capped so a dead socket
    cannot stall the whole job (edge-tts has no timeout of its own)."""
    import edge_tts

    async def go():
        comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
        await asyncio.wait_for(comm.save(path), timeout=timeout)

    for attempt in range(tries):
        try:
            asyncio.run(go())
        except Exception:  # noqa: BLE001 - timeouts / resets are expected
            pass
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return path
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass
        time.sleep(0.8 * (attempt + 1))
    return None


def _tts_cached(text: str, voice: str, rate: str, workdir: str, index: int,
                pitch: str = "+0Hz") -> str | None:
    """Reuse a Khmer line that was already spoken in an earlier job."""
    import hashlib
    key = hashlib.sha1(("%s|%s|%s|%s" % (voice, rate, pitch, text)).encode("utf-8")).hexdigest()
    cached = os.path.join(TTS_CACHE, key + ".mp3")
    if os.path.isfile(cached) and os.path.getsize(cached) > 0:
        return cached
    out = os.path.join(workdir, "tts_%03d.mp3" % index)
    if not _tts_one(text, voice, rate, out, pitch):
        return None
    try:
        shutil.copyfile(out, cached)
    except OSError:
        pass
    return out


def synthesize(segs: list[dict], voice: str, rate: str, workdir: str, cb,
               pitch: str = "+0Hz") -> list[str | None]:
    total = len(segs)
    paths: list[str | None] = [None] * total

    groups: dict[str, list[int]] = {}
    for index, seg in enumerate(segs):
        text = (seg.get("km") or "").strip()
        if text:
            groups.setdefault(text, []).append(index)
    items = list(groups.items())
    if not items:
        cb("tts", 100, "Khmer voice ready")
        return paths

    cb("tts", 2, "Generating Khmer voice (%d unique lines)" % len(items))
    done = {"n": 0}
    lock = threading.Lock()

    def work(item: tuple[str, list[int]]) -> None:
        text, indexes = item
        path = _tts_cached(text, voice, rate, workdir, indexes[0], pitch)
        for i in indexes:
            paths[i] = path
        with lock:
            done["n"] += 1
            cb("tts", min(99, int(done["n"] / len(items) * 100)),
               "Voice line %d/%d" % (done["n"], len(items)))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(work, items))

    missing = sum(1 for p in paths if not p)
    cb("tts", 100, "Khmer voice ready" + ("" if not missing else " (%d line(s) silent)" % missing))
    return paths


# --------------------------------------------------------------------------- #
# 5. timing fit + mix
# --------------------------------------------------------------------------- #
def build_voice_track(segs: list[dict], files: list[str | None], total: float,
                      out_m4a: str, keep_original: bool, video: str, cb,
                      voice_chain: str = "") -> None:
    cb("mix", 3, "Fitting Khmer voice to the timeline")
    usable = [(i, f) for i, f in enumerate(files) if f]
    if not usable:
        raise RuntimeError("No Khmer voice was generated - nothing to mix.")

    parts, labels = [], []
    for n, (idx, path) in enumerate(usable):
        seg = segs[idx]
        slot = max(0.4, seg["end"] - seg["start"])
        have = audio_duration(path) or slot
        tempo = 1.0
        if have > slot * 1.05:
            tempo = min(2.5, have / slot)
        ms = int(seg["start"] * 1000)
        chain = ("[%d:a]aresample=44100" % (n + 1))
        if abs(tempo - 1.0) > 0.02:
            chain += ",atempo=%.3f" % tempo
        chain += ",adelay=%d:all=1[v%d]" % (ms, n)
        parts.append(chain)
        labels.append("[v%d]" % n)
    total_ms = int(max(total, 1) * 1000) + 500
    graph = ";".join(parts)
    # The style chain already normalises loudness, so it replaces the plain boost.
    tail = "," + voice_chain if voice_chain else ",volume=2.2,alimiter=limit=0.94"
    graph += ";%samix=inputs=%d:normalize=0:dropout_transition=0:duration=longest,apad=whole_dur=%d%s[vox]" % (
        "".join(labels), len(labels), total_ms, tail)

    inputs = ["-i", video]
    for _idx, path in usable:
        inputs += ["-i", path]

    if keep_original:
        graph += ";[0:a]volume=0.10[bg];[vox][bg]amix=inputs=2:normalize=0:duration=first[mfinal]"
        map_target = "[mfinal]"
    else:
        map_target = "[vox]"

    cmd = [FFMPEG, "-y", "-v", "error"] + inputs + [
        "-filter_complex", graph, "-map", map_target,
        "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "44100",
        "-t", "%.3f" % (total + 0.2), out_m4a]
    res = run(cmd, timeout=3600)
    _check(res, "voice mix")
    cb("mix", 100, "Timeline fitted")


def make_srt(segs: list[dict], path: str, key: str) -> None:
    def stamp(t: float) -> str:
        h, rem = divmod(max(0.0, t), 3600)
        m, s = divmod(rem, 60)
        return "%02d:%02d:%02d,%03d" % (int(h), int(m), int(s), int((s % 1) * 1000))

    with open(path, "w", encoding="utf-8") as fh:
        n = 0
        for seg in segs:
            text = (seg.get(key) or "").strip()
            if not text:
                continue
            n += 1
            fh.write("%d\n%s --> %s\n%s\n\n" % (n, stamp(seg["start"]), stamp(seg["end"]), text))


# --------------------------------------------------------------------------- #
# 6. mux
# --------------------------------------------------------------------------- #
def mux(video: str, audio: str, out_path: str, info: dict, srt: str | None, cb) -> None:
    cb("mux", 10, "Putting the new voice into the video")
    if info["has_video"]:
        codec = (info.get("video_codec") or "").lower()
        if codec in ("h264", "hevc"):
            vargs = ["-c:v", "copy"]
        else:
            # webm / vp9 / av1 sources: re-encode so the MP4 plays everywhere
            cb("mux", 25, "Re-encoding picture for compatibility")
            vargs = ["-c:v", "libx264", "-crf", "21", "-preset", "veryfast",
                     "-pix_fmt", "yuv420p"]
        cmd = [FFMPEG, "-y", "-v", "error", "-i", video, "-i", audio,
               "-map", "0:v:0", "-map", "1:a:0"] + vargs + [
               "-c:a", "copy", "-movflags", "+faststart", "-shortest", out_path]
    else:
        cmd = [FFMPEG, "-y", "-v", "error", "-i", audio, "-c", "copy",
               "-movflags", "+faststart", out_path]
    res = run(cmd, timeout=3600)
    _check(res, "mux")
    cb("mux", 100, "Video ready")


def burn_subs(video: str, srt: str, out_path: str) -> bool:
    """Optional: render Khmer subtitles into the picture."""
    safe = srt.replace("\\", "/").replace(":", "\\:")
    style = "FontName=Leelawadee UI,FontSize=20,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=0,MarginV=28"
    cmd = [FFMPEG, "-y", "-v", "error", "-i", video,
           "-vf", "subtitles=filename='%s':force_style='%s'" % (safe, style),
           "-c:a", "copy", "-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
           "-movflags", "+faststart", out_path]
    try:
        return run(cmd, timeout=7200).returncode == 0
    except Exception:  # noqa: BLE001
        return False
