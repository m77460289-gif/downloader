#!/usr/bin/env python3
"""Persian burned-in subtitles for Matin's video bot.

Pipeline (all local, one model per job):
  video -> audio -> Telegram TinyASR transcription -> Hy-MT2-1.8B
  translation to Persian -> fa.srt -> ffmpeg burns it in.

Usage: subtitle.py <input_video> <output_video> <output_srt>
Run with .venv-alt/bin/python (llama-cpp-python lives there).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent



# Argos translates idioms literally ("No way!" -> "نه راه!"), so common
# English idioms are rewritten to plain English before translation.
IDIOMS = [
    (r"\bno way\b", "I can't believe it"),
    (r"\boh my god\b", "oh God"),
    (r"\bcome on\b", "hurry up"),
    (r"\bshut up\b", "be quiet"),
    (r"\bwhat the hell\b", "what is this"),
    (r"\bwhat the fuck\b", "what is this"),
    (r"\bdamn it\b", "oh no"),
    (r"\bhold on\b", "wait"),
    (r"\bhang on\b", "wait"),
    (r"\bnever mind\b", "forget it"),
    (r"\bby the way\b", "also"),
    (r"\bof course\b", "certainly"),
    (r"\bfor sure\b", "certainly"),
    (r"\bright now\b", "immediately"),
    (r"\blook out\b", "be careful"),
    (r"\bwatch out\b", "be careful"),
    (r"\bget out of here\b", "leave here"),
    (r"\bgo ahead\b", "continue"),
    (r"\bhurry up\b", "be quick"),
    (r"\bcalm down\b", "be calm"),
    (r"\bshut the hell up\b", "be quiet"),
    (r"\bi got it\b", "I understand"),
    (r"\bgot it\b", "understood"),
    (r"\bthat's it\b", "that is enough"),
    (r"\blet's go\b", "let us go"),
    (r"\bthank god\b", "thanks to God"),
    (r"\bfor god's sake\b", "please"),
    (r"\bwhat's wrong\b", "what happened"),
    (r"\bwhat's up\b", "how are you"),
    (r"\bso what\b", "it does not matter"),
    (r"\bwho cares\b", "it does not matter"),
    (r"\bno problem\b", "it is fine"),
    (r"\bmy bad\b", "my mistake"),
    (r"\bwell done\b", "good job"),
    (r"\bgood luck\b", "I wish you success"),
    (r"\bshut your mouth\b", "be quiet"),
    (r"\bget lost\b", "go away"),
    (r"\bleave me alone\b", "do not bother me"),
    (r"\bi'm sorry\b", "I apologize"),
    (r"\bexcuse me\b", "pardon me"),
]


def fix_idioms(text: str) -> str:
    import re
    for pattern, plain in IDIOMS:
        text = re.sub(pattern, plain, text, flags=re.IGNORECASE)
    return text


def srt_time(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"





HYMT2_LANGS = {"en", "ja", "ar", "tr", "de", "fr", "es", "ru", "ko",
               "zh", "hi", "ur", "it", "pt", "nl", "pl", "uk", "th",
               "vi", "id", "ms", "he", "bn", "ta", "te", "mr", "gu"}


def hymt2_translate(texts, lang):
    """Hy-MT2-1.8B: context-aware subtitle translation in batches,
    so idioms/metaphors are translated by meaning. None on failure."""
    model_path = BASE / "models" / "hymt2" / "Hy-MT2-1.8B-Q6_K.gguf"
    if lang not in HYMT2_LANGS or not model_path.is_file():
        return None
    import re as _re
    from llama_cpp import Llama
    llm = Llama(str(model_path), n_ctx=4096, n_threads=2, verbose=False)

    def ask(prompt):
        resp = llm.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2, max_tokens=1500)
        return resp["choices"][0]["message"]["content"].strip()

    def translate_batch(batch):
        numbered = "\n".join(f"{j + 1}. {t}" for j, t in enumerate(batch))
        prompt = ("Translate these anime subtitle lines into natural, "
                  "emotional spoken Persian (colloquial, like Persian "
                  "anime dubbing). The lines come from speech "
                  "recognition, so silently fix obvious misheard words "
                  "from context (for example 'which' where 'witch' is "
                  "meant). Keep the same numbering, one translation "
                  "per line, no explanation. Translate idioms and "
                  "metaphors by their meaning and feeling, not word "
                  "by word. Keep each line short enough to read as a "
                  "subtitle. Keep names unchanged.\n\n" + numbered)
        content = ask(prompt)
        parsed = {}
        plain = []
        for line in content.splitlines():
            line = line.strip()
            if not line:
                continue
            m = _re.match(r"(\d+)[.)]\s*(.+)", line)
            if m:
                parsed[int(m.group(1))] = m.group(2).strip()
            else:
                plain.append(line)
        if len(parsed) >= len(batch):
            return [parsed[j + 1] for j in range(len(batch))]
        if len(plain) == len(batch):
            return plain
        if len(batch) == 1:
            single = ask("Translate this anime subtitle line into "
                         "natural, emotional spoken Persian. It comes "
                         "from speech recognition, so silently fix "
                         "obvious misheard words from context. Output "
                         "only the Persian translation, nothing else:"
                         "\n\n" + batch[0])
            return [single.splitlines()[0].strip()] if single else None
        mid = len(batch) // 2
        left = translate_batch(batch[:mid])
        right = translate_batch(batch[mid:]) if left else None
        return left + right if left and right else None

    out = []
    batch_size = 15
    for i in range(0, len(texts), batch_size):
        result = translate_batch(texts[i:i + batch_size])
        if not result:
            print("hymt2 batch failed", flush=True)
            del llm
            return None
        out.extend(result)
        print(f"hymt2 translated {len(out)}/{len(texts)}", flush=True)
    del llm
    return out


def translate_to_fa(texts: list[str], lang: str) -> list[str]:
    """Hy-MT2 only; original text if it cannot run."""
    result = hymt2_translate(texts, lang)
    return result if result else texts


TINYASR_PACKS = {
    "en": "en-fa.tzf", "fa": "en-fa.tzf", "ja": "ja.tzf",
    "ar": "ar.tzf", "es": "en-es-it-pt.tzf", "it": "en-es-it-pt.tzf",
    "pt": "en-es-it-pt.tzf", "ru": "en-ru-uk.tzf", "uk": "en-ru-uk.tzf",
    "fr": "fr-de.tzf", "de": "fr-de.tzf", "hi": "hi-mr-ur.tzf",
    "mr": "hi-mr-ur.tzf", "ur": "hi-mr-ur.tzf", "id": "id-ms.tzf",
    "ms": "id-ms.tzf", "ko": "ko.tzf", "tr": "tr-az.tzf",
    "az": "tr-az.tzf", "zh": "zh.tzf", "ku": "ku.tzf",
}


def tinyasr_transcribe(audio, forced_lang=None):
    """Telegram TinyASR: ~35MB packs, far faster/lighter than Whisper.

    Returns (segments, lang) or None.
    """
    import json as _json
    from types import SimpleNamespace
    cli = BASE / "tinyasr_cli"
    pack_dir = BASE / "models" / "tinyasr"
    if not cli.is_file():
        return None
    raw = audio.with_suffix(".raw")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(audio),
                    "-ar", "16000", "-ac", "1", "-f", "s16le", str(raw)],
                   check=True, timeout=900)
    # Detect language with the en-fa pack first; ja needs its own pack.
    def run_cli(pack, lang):
        return subprocess.run(
            [str(cli), str(pack_dir / pack),
             str(pack_dir / "silero_vad.onnx"), lang,
             str(pack_dir / "tinylid.bin"), str(raw)],
            capture_output=True, text=True, timeout=7200)
    proc = run_cli(TINYASR_PACKS.get(forced_lang, "en-fa.tzf"),
                   forced_lang or "auto")
    if proc.returncode != 0:
        print(f"tinyasr failed: {proc.stderr[-300:]}", flush=True)
        return None
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    lang = _json.loads(lines[0]).get("lang", "en")
    pack = TINYASR_PACKS.get(lang)
    if pack is None:
        print(f"tinyasr: no pack for {lang}", flush=True)
        return None
    if pack != "en-fa.tzf":
        proc = run_cli(pack, lang)
        if proc.returncode != 0:
            return None
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()][1:]
    else:
        lines = lines[1:]
    words = []
    for ln in lines:
        words.extend(_json.loads(ln))
    if not words:
        return None
    # Group words into subtitle segments.
    segments, cur = [], [words[0]]
    for w in words[1:]:
        gap = w["start"] - cur[-1]["end"]
        span = w["end"] - cur[0]["start"]
        if gap > 0.8 or span > 7 or cur[-1]["text"].endswith(
                (".", "!", "?", "。", "؟")):
            segments.append(cur)
            cur = [w]
        else:
            cur.append(w)
    segments.append(cur)
    joiner = "" if lang == "ja" else " "
    result = [SimpleNamespace(
        start=s[0]["start"], end=s[-1]["end"],
        text=joiner.join(w["text"] for w in s)) for s in segments]
    print(f"tinyasr lang={lang} segments={len(result)}", flush=True)
    return result, lang


def main() -> int:
    src, out_video, out_srt = (Path(a) for a in sys.argv[1:4])
    workdir = out_video.parent
    audio = workdir / "subtitle-audio.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(src),
         "-vn", "-ac", "1", "-ar", "16000", str(audio)],
        check=True, timeout=900)
    tiny = tinyasr_transcribe(audio)
    if not tiny:
        print("no speech found", file=sys.stderr)
        return 2
    segments, lang = tiny
    # Dialogue buried under music is missed by ASR. When speech ends
    # long before the video does, isolate vocals (Kim Vocal 2) and
    # merge in any extra dialogue it reveals.
    import wave as _wave
    with _wave.open(str(audio)) as wav:
        duration = wav.getnframes() / wav.getframerate()
    if duration < 600 and segments[-1].end < duration * 0.6:
        try:
            print("low speech coverage, isolating vocals", flush=True)
            raw44 = workdir / "subtitle-44k.wav"
            vocals = workdir / "subtitle-vocals.wav"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-vn",
                 "-ar", "44100", "-ac", "2", str(raw44)],
                check=True, timeout=900)
            subprocess.run(
                [sys.executable, str(BASE / "vocal.py"), str(raw44),
                 str(vocals)], check=True, timeout=3600)
            # ASR on the whole vocal track still misses lines under
            # music; 10-second windows with offsets reveal them.
            extra_segments = []
            offset = 0.0
            while offset < duration:
                window = workdir / "subtitle-window.wav"
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-ss", str(offset),
                     "-t", "10", "-i", str(vocals), "-ac", "1",
                     "-ar", "16000", str(window)],
                    check=True, timeout=300)
                part = tinyasr_transcribe(window, forced_lang=lang)
                if part:
                    for seg in part[0]:
                        seg.start += offset
                        seg.end += offset
                        extra_segments.append(seg)
                offset += 5
            if extra_segments:
                for seg in extra_segments:
                    if all(abs(seg.start - s.start) > 1.0
                           for s in segments):
                        segments.append(seg)
                segments.sort(key=lambda s: s.start)
                print(f"merged segments={len(segments)}", flush=True)
            raw44.unlink(missing_ok=True)
            vocals.unlink(missing_ok=True)
        except Exception as exc:
            print(f"vocal isolation failed: {exc}", flush=True)
    texts = [seg.text.strip() for seg in segments]
    if lang != "fa":
        try:
            texts = translate_to_fa(texts, lang)
        except Exception as exc:
            print(f"translation failed, keeping original: {exc}",
                  flush=True)
    return finish(src, out_video, out_srt, segments, texts, audio)


def finish(src, out_video, out_srt, segments, texts, audio=None):
    lines = []
    for i, (seg, text) in enumerate(zip(segments, texts), 1):
        lines.append(f"{i}\n{srt_time(seg.start)} --> {srt_time(seg.end)}\n"
                     f"{text}\n")
    out_srt.write_text("\n".join(lines), encoding="utf-8")
    for seg, text in zip(segments, texts):
        print(f"[{seg.start:.1f}-{seg.end:.1f}] {text}", flush=True)
    if audio is not None:
        audio.unlink(missing_ok=True)

    font_size = os.environ.get("SUB_FONT_SIZE", "19")
    colour = ("&H00FFFF" if os.environ.get("SUB_FONT_COLOR") == "yellow"
              else "&HFFFFFF")
    # Anime style: bold white text, thick black outline, no box.
    style = (f"FontName=Vazirmatn,FontSize={font_size},Bold=1,"
             f"PrimaryColour={colour},OutlineColour=&H000000,"
             "BorderStyle=1,Outline=3,Shadow=1,MarginV=18,Alignment=2")
    srt_arg = str(out_srt).replace("\\", "/").replace(":", "\\:")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(src),
         "-vf", (f"subtitles='{srt_arg}':fontsdir='{BASE / 'fonts'}'"
                 f":force_style='{style}'"),
         "-c:v", "libx264", "-preset", "veryfast", "-threads", "2",
         "-c:a", "copy", str(out_video)],
        check=True, timeout=3600)
    print("burned ok", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
