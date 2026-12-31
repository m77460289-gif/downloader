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
# Argos packages live under the workspace home; systemd would
# otherwise look in /root and find no translator.
os.environ["HOME"] = str(BASE.parents[4])
_MEDIUM = BASE / "models" / "faster-whisper-medium"
MODEL_DIR = _MEDIUM if (_MEDIUM / "model.bin").is_file() else (
    BASE / "models" / "faster-whisper-small")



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



NLLB_DIR = BASE / "models" / "nllb-600m"
# Whisper language code -> NLLB language code, for direct translation
# into Persian without the lossy English middle step.
NLLB_LANGS = {
    "en": "eng_Latn", "ar": "arb_Arab", "tr": "tur_Latn",
    "de": "deu_Latn", "fr": "fra_Latn", "es": "spa_Latn",
    "ru": "rus_Cyrl", "ja": "jpn_Jpan", "ko": "kor_Hang",
    "zh": "zho_Hans", "ur": "urd_Arab", "hi": "hin_Deva",
    "it": "ita_Latn", "pt": "por_Latn", "nl": "nld_Latn",
    "pl": "pol_Latn", "uk": "ukr_Cyrl", "az": "azj_Latn",
    "ps": "pbt_Arab", "ku": "ckb_Arab", "sv": "swe_Latn",
    "da": "dan_Latn", "no": "nob_Latn", "fi": "fin_Latn",
    "el": "ell_Grek", "he": "heb_Hebr", "th": "tha_Thai",
    "vi": "vie_Latn", "id": "ind_Latn", "ms": "zsm_Latn",
}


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
    out = []
    batch_size = 20
    for i in range(0, len(texts), batch_size):
        batch = texts[i:i + batch_size]
        numbered = "\n".join(f"{j + 1}. {t}" for j, t in enumerate(batch))
        prompt = ("Translate these subtitle lines into natural spoken "
                  "Persian. Keep the same numbering, one translation "
                  "per line, no explanation. Translate idioms and "
                  "metaphors by their meaning, not word by word. "
                  "Keep names unchanged.\n\n" + numbered)
        resp = llm.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.1, max_tokens=1500)
        content = resp["choices"][0]["message"]["content"]
        parsed = {}
        for line in content.splitlines():
            m = _re.match(r"\s*(\d+)[.)]\s*(.+)", line)
            if m:
                parsed[int(m.group(1))] = m.group(2).strip()
        if len(parsed) < len(batch):
            print(f"hymt2 batch incomplete {len(parsed)}/{len(batch)}",
                  flush=True)
            return None
        out.extend(parsed[j + 1] for j in range(len(batch)))
        print(f"hymt2 translated {len(out)}/{len(texts)}", flush=True)
    del llm
    return out


def translate_to_fa(texts: list[str], lang: str) -> list[str]:
    """Hy-MT2 first, NLLB-200 fallback, Argos last."""
    try:
        result = hymt2_translate(texts, lang)
        if result:
            return result
    except Exception as exc:
        print(f"Hy-MT2 failed, falling back to NLLB: {exc}", flush=True)
    src = NLLB_LANGS.get(lang)
    if src and (NLLB_DIR / "model.bin").is_file():
        try:
            import ctranslate2
            import sentencepiece as spm
            sp = spm.SentencePieceProcessor(
                model_file=str(NLLB_DIR / "sentencepiece.bpe.model"))
            translator = ctranslate2.Translator(
                str(NLLB_DIR), device="cpu", compute_type="int8")
            batch = [[src] + sp.encode(fix_idioms(t), out_type=str)
                     + ["</s>"] if t else [src, "</s>"] for t in texts]
            out = []
            for i in range(0, len(batch), 16):
                part = batch[i:i + 16]
                results = translator.translate_batch(
                    part, target_prefix=[["pes_Arab"]] * len(part),
                    beam_size=2)
                out.extend(sp.decode(r.hypotheses[0][1:])
                           for r in results)
            return [o if t else t for o, t in zip(out, texts)]
        except Exception as exc:
            print(f"NLLB failed, falling back to Argos: {exc}", flush=True)
    from argostranslate import translate
    return [translate.translate(fix_idioms(t), "en", "fa") if t else t
            for t in texts]


TINYASR_PACKS = {"en": "en-fa.tzf", "fa": "en-fa.tzf", "ja": "ja.tzf"}


def tinyasr_transcribe(audio):
    """Telegram TinyASR: ~35MB packs, far faster/lighter than Whisper.

    Returns (segments, lang) or None to fall back to Whisper.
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
    proc = run_cli("en-fa.tzf", "auto")
    if proc.returncode != 0:
        print(f"tinyasr failed: {proc.stderr[-300:]}", flush=True)
        return None
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    lang = _json.loads(lines[0]).get("lang", "en")
    if lang == "ja":
        proc = run_cli("ja.tzf", "ja")
        if proc.returncode != 0:
            return None
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()][1:]
    elif lang not in TINYASR_PACKS:
        print(f"tinyasr: no pack for {lang}, whisper fallback", flush=True)
        return None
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

    import wave

    import numpy as np
    with wave.open(str(audio)) as wav:
        frames = wav.readframes(wav.getnframes())
    samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0

    tiny = None
    try:
        tiny = tinyasr_transcribe(audio)
    except Exception as exc:
        print(f"tinyasr error, whisper fallback: {exc}", flush=True)
    if tiny:
        segments, lang = tiny
        model = None
        samples = None
        texts = [seg.text.strip() for seg in segments]
        if lang != "fa":
            try:
                if lang in NLLB_LANGS:
                    texts = translate_to_fa(texts, lang)
            except Exception as exc:
                print(f"translation failed, keeping original: {exc}",
                      flush=True)
        return finish(src, out_video, out_srt, segments, texts)
    from faster_whisper import WhisperModel
    # Long videos use the small model: medium is accurate but takes
    # longer than the video itself on CPU.
    duration_s = len(samples) / 16000
    small = BASE / "models" / "faster-whisper-small"
    model_dir = small if duration_s > 600 and small.is_dir() else MODEL_DIR
    print(f"whisper model={model_dir.name} duration={duration_s:.0f}s",
          flush=True)
    model = WhisperModel(str(model_dir), device="cpu",
                         compute_type="int8", cpu_threads=2)
    # Transcribe in 5-minute chunks: whole-audio transcription of a
    # long video peaks over the memory limit and gets OOM-killed.
    from types import SimpleNamespace
    segments, lang = [], None
    chunk = 300 * 16000
    for start in range(0, len(samples), chunk):
        part = samples[start:start + chunk]
        segs, info = model.transcribe(part, vad_filter=True, beam_size=1)
        offset = start / 16000
        for seg in segs:
            segments.append(SimpleNamespace(
                start=seg.start + offset, end=seg.end + offset,
                text=seg.text))
        lang = lang or info.language
        print(f"chunk {offset:.0f}s done, segments={len(segments)}",
              flush=True)
    lang = lang or "en"
    print(f"language={lang} segments={len(segments)}", flush=True)
    if not segments:
        print("no speech found", file=sys.stderr)
        return 2

    texts = [seg.text.strip() for seg in segments]
    # Free Whisper before loading the translator / burning, or the
    # combined peak memory gets the process OOM-killed on long videos.
    if lang == "fa" or lang in NLLB_LANGS:
        del model, samples
        import gc
        gc.collect()
    if lang != "fa":
        # Direct NLLB translation from the detected language when
        # possible; otherwise Whisper translates to English first and
        # that goes to Persian. Translation failure never loses the
        # video: original text is burned instead.
        try:
            if lang in NLLB_LANGS:
                texts = translate_to_fa(texts, lang)
            else:
                en_segments, _ = model.transcribe(
                    samples, task="translate", vad_filter=True, beam_size=1)
                en_texts = [seg.text.strip() for seg in en_segments]
                if len(en_texts) == len(texts):
                    texts = en_texts
                del model, samples
                import gc
                gc.collect()
                texts = translate_to_fa(texts, "en")
        except Exception as exc:
            print(f"translation failed, keeping original text: {exc}",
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
