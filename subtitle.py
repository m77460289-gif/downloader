#!/usr/bin/env python3
"""Persian burned-in subtitles for Matin's video bot.

Pipeline (all local, no Muse in the loop):
  video -> audio -> faster-whisper (small, int8) transcription in the
  original language -> Argos Translate to Persian when needed ->
  fa.srt -> ffmpeg burns the subtitles into the video.

Usage: subtitle.py <input_video> <output_video> <output_srt>
Run with .venv-alt/bin/python (faster-whisper + argostranslate live there).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("ARGOS_CHUNK_TYPE", "MINISBD")

BASE = Path(__file__).resolve().parent
_MEDIUM = BASE / "models" / "faster-whisper-medium"
MODEL_DIR = _MEDIUM if (_MEDIUM / "model.bin").is_file() else (
    BASE / "models" / "faster-whisper-small")


def srt_time(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def main() -> int:
    src, out_video, out_srt = (Path(a) for a in sys.argv[1:4])
    workdir = out_video.parent
    audio = workdir / "subtitle-audio.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(src),
         "-vn", "-ac", "1", "-ar", "16000", str(audio)],
        check=True, timeout=900)

    import wave

    import numpy as np
    with wave.open(str(audio)) as wav:
        frames = wav.readframes(wav.getnframes())
    samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0

    from faster_whisper import WhisperModel
    model = WhisperModel(str(MODEL_DIR), device="cpu", compute_type="int8")
    segments, info = model.transcribe(samples, vad_filter=True)
    segments = list(segments)
    lang = info.language or "en"
    print(f"language={lang} segments={len(segments)}", flush=True)
    if not segments:
        print("no speech found", file=sys.stderr)
        return 2

    texts = [seg.text.strip() for seg in segments]
    if lang != "fa":
        # Whisper can translate any language to English; Argos then
        # translates English to Persian offline. For English audio the
        # first step is skipped.
        if lang != "en":
            en_segments, _ = model.transcribe(
                samples, task="translate", vad_filter=True)
            en_texts = [seg.text.strip() for seg in en_segments]
            if len(en_texts) == len(texts):
                texts = en_texts
        from argostranslate import translate
        texts = [translate.translate(t, "en", "fa") if t else t
                 for t in texts]

    lines = []
    for i, (seg, text) in enumerate(zip(segments, texts), 1):
        lines.append(f"{i}\n{srt_time(seg.start)} --> {srt_time(seg.end)}\n"
                     f"{text}\n")
    out_srt.write_text("\n".join(lines), encoding="utf-8")
    audio.unlink(missing_ok=True)

    style = ("FontName=Noto Sans Arabic,FontSize=20,Bold=1,"
             "PrimaryColour=&HFFFFFF,OutlineColour=&H80000000,"
             "BorderStyle=3,Outline=2,Shadow=0,MarginV=28,Alignment=2")
    srt_arg = str(out_srt).replace("\\", "/").replace(":", "\\:")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(src),
         "-vf", f"subtitles='{srt_arg}':force_style='{style}'",
         "-c:a", "copy", str(out_video)],
        check=True, timeout=3600)
    print("burned ok", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
