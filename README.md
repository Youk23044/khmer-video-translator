# Khmer Video Translator · ឧបករណ៍បកប្រែវីដេអូជាភាសាខ្មែរ

Upload a **Chinese or English** video (or audio file) — or paste a link from
**YouTube, TikTok, Facebook, Instagram, Vimeo, Douyin, Bilibili** — and get back:

* a **Khmer dubbed video** (Khmer voice fitted to the original timing)
* **Khmer subtitles** (`khmer.srt`)
* the **original transcript** (`original.srt`)
* optional: Khmer subtitles burned into the picture

No API key, no paid service. Everything runs on this PC.

---

## Start it

Double-click **`run.bat`** — or:

```powershell
cd C:\Users\ASUS\Documents\Strata\Workspace\khmer-video-translator
python app.py
```

The page opens at <http://127.0.0.1:8765/>. Leave the console window open;
closing it stops the tool.

## How to use

1. Either **drag a file** (any size — MP4 / MOV / MKV / MP3 / WAV / M4A) onto
   the page, **or paste a link** into the link box.
2. Source language: **Detect automatically** (or force Chinese / English).
3. Pick voice, speed, accuracy model.
4. Press **Translate to Khmer** and watch the stages:
   Download (links only) → Audio → Transcribe → Translate → Khmer voice → Timing → Video.
5. Download the dubbed video and the `.srt` file.

**Download only** (next to the main button) grabs the link and gives you the
original file with no translation — the quick way to save a video.

To stop the app, close the console window that `run.bat` opened.

### Speed

Measured on this machine with a 29-second, 5-line English clip:

| | time |
|---|---|
| first run | 14 s |
| same video again | 4 s |

Three things keep it fast:

* **Batched translation** — up to 12 lines per request instead of one request
  per line (~10× fewer calls, so Google is far less likely to answer 429).
* **Fallback provider** — when Google Translate throttles this IP, lines are
  translated through MyMemory in parallel instead of retrying in a loop.
* **Cache** — translated lines and Khmer voice clips are stored in `cache/`
  and reused, so re-running a video (or a video with repeated lines) skips
  most of the work. Delete the `cache` folder any time to start fresh.

A 1-minute video takes roughly 1–3 minutes on this machine (speech
recognition is the slow part).

### Links

* Supported sites are whatever `yt-dlp` handles: YouTube, TikTok, Facebook,
  Instagram, Vimeo, Douyin, Bilibili, Twitter/X, Twitch and about a thousand more.
* **Private / age-restricted / "log in to view" links** — pick your browser under
  *Site cookies*. The tool reads that browser's existing login, so close it first
  on some setups.
* YouTube needs **Node.js** for the newer stream formats; it is already
  installed here and wired up automatically.

## What each part does

| Stage | Engine |
|---|---|
| Link → file | `yt-dlp` + `ffmpeg` |
| Speech → text | `whisper.cpp` (local, multilingual model, auto language detect) |
| zh/en → km | Google Translate web endpoint (free, no key) |
| Khmer voice | Microsoft Edge TTS — `km-KH-SreymomNeural` (female), `km-KH-PisethNeural` (male / narrator) |
| Timing, mixing, muxing | `ffmpeg` |

### Voice presets

* **Male — Piseth, deep narrator** (default) — Piseth pitched down 12 Hz, then
  bass lift, gentle compression, small room tail and loudness normalising.
  Slow, deep story-channel delivery like a Khmer narrated video. Filter chain
  lives in `NARRATOR_CHAIN` in `pipeline.py`.
* **Female — Sreymom, bright recap** — Sreymom lifted 8 Hz and a little faster
  (10 % when speed is on *Normal*), mud cut, presence at 3.4 kHz and air at
  9 kHz, tighter compression: the close-mic movie-review delivery. Filter
  chain lives in `RECAP_CHAIN` in `pipeline.py`.

Hear them without processing a video:

```
python make_voice_demo.py
```

That writes `samples/voice_male.mp3`, `voice_female.mp3` and a softer
alternative `voice_female_soft.mp3` (same voice, warmer and slower).

## Options worth knowing

* **Keep original sound low in background** — original audio stays at 10 %
  under the Khmer voice (nice for music / ambience).
* **Burn Khmer subtitles into video** — renders the `.srt` into the picture
  (slower: the video is re-encoded).
* **Accuracy model** — `base` is the default and is already downloaded.
  For Chinese, `small` is noticeably better. Install it once:

  ```powershell
  curl.exe -L -o models\ggml-small.bin https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small.bin
  ```

  (`tiny` = fastest but weakest, `base` = 148 MB, `small` = 466 MB.)

## Limits and honest notes

* Free Google Translate gives good Khmer for normal sentences; names and
  slang can come out odd, and the Khmer voice reads exactly what is written.
* Google's free endpoint rate-limits by IP. The tool batches requests, and when
  it does hit a limit it switches to MyMemory for 10 minutes, so jobs keep
  moving — but a burst of heavy use can make the first run slower.
* Speech recognition is not perfect — background music, crosstalk and strong
  accents lower accuracy. Pick `small` if the words look wrong.
* Khmer speech is squeezed up to 2.5× when a translation is longer than its
  time slot; the very last line is cut at the end of the video.
* Internet is needed for translation and voice, and for link downloads
  (speech recognition itself is offline).
* **Upload size is unlimited** — bytes go straight to disk, never into memory.
  The only real limits are free disk space and your patience: a 2-hour video
  takes a long time to transcribe. Measured here: receiving an 89 MB file kept
  the program at 60 MB of memory.
* Downloading needs the `yt-dlp` package (`pip install yt-dlp`); it is already
  installed here.

## Files

```
khmer-video-translator/
├─ app.py            web server + job runner (no third-party web framework)
├─ pipeline.py       audio → text → Khmer → voice → video
├─ static/index.html the page you see
├─ run.bat           launcher
├─ bin/whisper/      whisper.cpp binaries (not in git — downloaded below)
├─ models/           ggml-base.bin (not in git — 141 MB, downloaded below)
├─ samples/          two short test clips + voice demos
├─ cache/            reused translations + Khmer voice clips (created on first run)
└─ jobs/             one folder per job (inputs, outputs, error.log)
```

## Setting up a fresh clone

`models/` and `bin/whisper/` are too big for GitHub, so they are not committed.
After `git clone`, run these once from the project folder:

```powershell
pip install edge-tts yt-dlp
winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements

# whisper.cpp Windows build
curl.exe -L -o whisper.zip https://github.com/ggml-org/whisper.cpp/releases/download/v1.7.6/whisper-bin-x64.zip
Expand-Archive whisper.zip -DestinationPath bin\whisper -Force
Remove-Item whisper.zip

# multilingual speech model (141 MB)
curl.exe -L -o models\ggml-base.bin https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin

python app.py
```

Already tested here: a 9-second Chinese clip and a 10-second English clip both
produced a dubbed video with Khmer voice and Khmer subtitles in under 40 seconds,
a YouTube link was downloaded and dubbed end-to-end from the page, and the
**Download only** button saved a YouTube video with no translation in ~10 s.

## Why this cannot run on Vercel

Vercel runs short-lived serverless functions: no `ffmpeg`, no 141 MB model, no
long-running background jobs, no unlimited uploads, and no local disk to keep the
finished video. The working version runs on a PC (this one). A Vercel-hosted
page can only be a showcase/landing page, or the app would have to be rewritten
around paid APIs (speech-to-text, translation and Khmer voice) with size and time
limits.
