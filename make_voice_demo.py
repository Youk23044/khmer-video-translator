"""Render the Khmer voice presets to short MP3 samples.

Usage:  python make_voice_demo.py
Writes samples/voice_<id>.mp3 next to this file so you can hear each preset
before running a whole video through it.
"""

from __future__ import annotations

import asyncio
import os

import pipeline

LINE = ("សួស្តី! ខ្ញុំជាអ្នកនិទានរឿង។ "
        "ថ្ងៃនេះ ខ្ញុំនឹងបកប្រែវីដេអូនេះជាភាសាខ្មែរ ដើម្បីឱ្យអ្នកស្តាប់បានយល់ច្បាស់។")

OUT = os.path.join(pipeline.ROOT, "samples")


async def speak(text: str, voice: str, rate: str, pitch: str, path: str) -> None:
    import edge_tts

    comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
    await asyncio.wait_for(comm.save(path), timeout=40)


def render(voice_id: str, rate: str = "", chain: str = "", tag: str = "") -> str:
    voice, pitch, preset_chain = pipeline.voice_style(voice_id)
    chain = preset_chain if chain == "" else chain
    rate = rate or pipeline.VOICE_RATE.get(voice_id, "+0%")
    raw = os.path.join(OUT, "_raw_%s%s.mp3" % (voice_id, tag))
    if not pipeline._tts_one(LINE, voice, rate, raw, pitch, tries=8, timeout=40):
        raise RuntimeError("edge-tts kept dropping the connection for %s - try again later" % voice_id)

    out = os.path.join(OUT, "voice_%s%s.mp3" % (voice_id, tag))
    cmd = [pipeline.FFMPEG, "-y", "-v", "error", "-i", raw]
    if chain:
        cmd += ["-af", chain]
    cmd += ["-c:a", "libmp3lame", "-b:a", "160k", "-ar", "44100", out]
    res = pipeline.run(cmd, timeout=120)
    pipeline._check(res, "demo render")
    os.remove(raw)
    return out


# A softer reading of the same female voice, in case the bright version is too much.
FEMALE_SOFT = ",".join([
    "highpass=f=85",
    "lowpass=f=14000",
    "equalizer=f=200:t=q:w=1.0:g=1.5",
    "equalizer=f=3200:t=q:w=1.2:g=1.5",
    "equalizer=f=6600:t=q:w=1.5:g=-2",
    "acompressor=threshold=-20dB:ratio=2.5:attack=10:release=180:makeup=1.5",
    "aecho=0.8:0.4:30:0.06",
    "loudnorm=I=-16:TP=-1.5:LRA=11",
    "aresample=44100",
    "alimiter=limit=0.95",
])


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    for vid in ("male", "female"):
        path = render(vid)
        print("%-9s -> %s  (%.1fs)" % (vid, path, pipeline.audio_duration(path) or 0))
    path = render("female", rate="+4%", chain=FEMALE_SOFT, tag="_soft")
    print("%-9s -> %s  (%.1fs)" % ("f_soft", path, pipeline.audio_duration(path) or 0))
    stale = os.path.join(OUT, "voice_narrator.mp3")
    if os.path.exists(stale):
        os.remove(stale)  # old name - the "male" preset now carries this sound
