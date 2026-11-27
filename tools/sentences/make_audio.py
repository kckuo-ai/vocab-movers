#!/usr/bin/env python3
"""Generate sentence MP3s for any level (Starters / Movers / Flyers) with Kokoro-82M.

  - voices: bm_fable (UK), af_heart (US); default speed 0.95
  - pronunciation from misaki (Kokoro's own G2P, picks the right reading of
    words like "lives" / "read" from the part of speech), espeak-ng as fallback
  - US multi-sentence examples are generated one sentence at a time and joined
    with a 0.35 s pause (keeps question intonation natural)
  - long internal pauses shortened; leading / trailing silence trimmed
  - 24 kHz mono 64 kb/s MP3, peak-normalized for consistent volume

Usage:
    python3 tools/sentences/make_audio.py data/flyers-sentences.json [MODEL_DIR] [options]
    python3 tools/sentences/make_audio.py data/starters-sentences.json

Options:
    --accent uk|us      Only generate one accent (default: both)
    --redo id,id        Regenerate specific word IDs even if MP3s already exist
    --force             Regenerate all MP3s even if they already exist
    --voices FILE       Voice override JSON (auto-detected if omitted)
    --dry-run           Show how many files would be generated without writing

MODEL_DIR defaults to $KOKORO_DIR or tools/sentences/model.
"""
import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
VOICES = {"uk": ("bm_fable", True, "en-gb"), "us": ("af_heart", False, "en-us")}
# A few words misaki gets wrong (British phonemes)
PHONEME_FIX = {"kˈɒmz": "kˈQmz"}  # combs
SPEED = 0.95
SR = 24000


def spoken(text):
    """Normalize text as it should be read aloud."""
    t = text.replace("–", "-")
    t = re.sub(r"\b(\w+) - (\w+)\b", r"\1, \2", t)  # score "two - one"
    t = t.replace("a.m.", "A M").replace("p.m.", "P M")
    return t


def split_sentences(text):
    """Split multi-sentence text without breaking on common abbreviations."""
    parts = re.split(r"(?<!\bMr\.)(?<!\bMrs\.)(?<!\bMs\.)(?<!\bDr\.)(?<=[.!?])\s+(?=[A-Z'])", text.strip())
    parts = [p.strip() for p in parts if p.strip()]
    return parts if len(parts) > 1 else [text]


def fade_edges(samples, fade_ms=8):
    """Apply a short linear fade-in/out to prevent clicks when joining segments."""
    n = min(int(SR * fade_ms / 1000), len(samples) // 4)
    if n <= 1:
        return samples
    out = samples.copy()
    ramp = np.linspace(0.0, 1.0, n, dtype=np.float32)
    out[:n] *= ramp
    out[-n:] *= ramp[::-1]
    return out


def peak_normalize(samples, target=0.89):
    """Scale audio to a consistent peak level (-1 dBFS) without clipping."""
    peak = float(np.max(np.abs(samples))) if len(samples) else 0.0
    if peak > 1e-4:
        return (samples * (target / peak)).astype(np.float32)
    return samples.astype(np.float32)


def find_overrides(sent_path, explicit_path=None):
    if explicit_path:
        p = pathlib.Path(explicit_path)
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    sibling = sent_path.with_name(sent_path.stem + "-voices.json")
    if sibling.exists():
        return json.loads(sibling.read_text(encoding="utf-8"))
    if sent_path.name == "starters-sentences.json":
        legacy = pathlib.Path(__file__).with_name("starters_voice_overrides.json")
        if legacy.exists():
            return json.loads(legacy.read_text(encoding="utf-8"))
    return {}


def parse_override(entry, default_voice, default_speed):
    if isinstance(entry, list):
        return entry[0], float(entry[1]) if len(entry) > 1 else default_speed
    if isinstance(entry, str):
        return entry, default_speed
    return default_voice, default_speed


def parse_args():
    p = argparse.ArgumentParser(description="Generate sentence MP3s with Kokoro-82M.")
    p.add_argument("sentences", type=pathlib.Path, help="Path to data/*-sentences.json")
    p.add_argument("model_dir", nargs="?", type=pathlib.Path,
                   default=pathlib.Path(os.environ.get("KOKORO_DIR", pathlib.Path(__file__).with_name("model"))),
                   help="Kokoro ONNX model directory (default: $KOKORO_DIR or tools/sentences/model)")
    p.add_argument("--accent", choices=list(VOICES), help="Only generate uk or us")
    p.add_argument("--redo", default="", help="Comma-separated word IDs to regenerate")
    p.add_argument("--force", action="store_true", help="Regenerate all files")
    p.add_argument("--voices", type=pathlib.Path, help="Voice override JSON file")
    p.add_argument("--dry-run", action="store_true", help="List pending files without generating")
    return p.parse_args()


def main():
    args = parse_args()
    doc = json.loads(args.sentences.read_text(encoding="utf-8"))
    redo = {x.strip() for x in args.redo.split(",") if x.strip()}
    accents = [args.accent] if args.accent else list(VOICES)
    overrides = find_overrides(args.sentences, args.voices)

    jobs = []
    for wid, s in doc["sentences"].items():
        for tkey, akey in (("en", "audio"), ("pic", "paudio"), ("pfalse", "pfaudio")):
            if s.get(tkey) and s.get(akey):
                jobs.append((wid, s[tkey], s[akey]))

    pending = []
    for acc in accents:
        for wid, text, path in jobs:
            out = ROOT / "audio" / acc / f"{path}.mp3"
            if args.force or wid in redo or not out.exists():
                pending.append((acc, wid, text, path, out))

    if args.dry_run:
        print(f"pending: {len(pending)} files")
        for acc, wid, _, path, _ in pending[:20]:
            print(f"  {acc}/{path}.mp3 ({wid})")
        if len(pending) > 20:
            print(f"  ... and {len(pending) - 20} more")
        return

    if not pending:
        print("nothing to generate (all files exist)")
        return

    global np
    import numpy as np
    import soundfile as sf
    from kokoro_onnx import Kokoro
    from misaki import en, espeak

    # Words misaki doesn't know (e.g. names such as Kim, Hugo, Eva) fall back to
    # the espeak-ng library that ships with kokoro-onnx.
    try:
        import espeakng_loader
        from phonemizer.backend.espeak.wrapper import EspeakWrapper

        EspeakWrapper.set_library(espeakng_loader.get_library_path())
        EspeakWrapper.set_data_path(espeakng_loader.get_data_path())
    except ImportError:
        pass

    k = Kokoro(str(args.model_dir / "kokoro-v1.0.onnx"), str(args.model_dir / "voices-v1.0.bin"))
    g2ps = {}
    done = 0

    for acc, wid, text, path, out in pending:
        default_voice, british, lang = VOICES[acc]
        if acc not in g2ps:
            g2ps[acc] = en.G2P(trf=False, british=british, fallback=espeak.EspeakFallback(british=british))
        g2p = g2ps[acc]

        v, sp = parse_override(overrides.get(f"{acc}/{path}"), default_voice, SPEED)

        def say(seg):
            ph, _ = g2p(spoken(seg))
            for bad, good in PHONEME_FIX.items():
                ph = ph.replace(bad, good)
            samples, sr = k.create(ph, voice=v, speed=sp, lang=lang, is_phonemes=True)
            assert sr == SR
            return np.trim_zeros(samples.astype(np.float32))

        parts = split_sentences(spoken(text)) if acc == "us" else [text]
        if len(parts) > 1:
            gap = np.zeros(int(SR * 0.35), dtype=np.float32)
            pieces = []
            for i, part in enumerate(parts):
                pieces.append(fade_edges(say(part)))
                if i < len(parts) - 1:
                    pieces.append(gap)
            samples = np.concatenate(pieces)
        else:
            samples = fade_edges(say(parts[0]))

        samples = peak_normalize(samples)
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(suffix=".wav") as tmp:
            sf.write(tmp.name, samples, SR)
            subprocess.run(
                [
                    "ffmpeg", "-v", "error", "-y", "-i", tmp.name, "-af",
                    # Shorten pauses longer than 0.45 s, then trim both ends
                    "silenceremove=stop_periods=-1:stop_duration=0.45:stop_threshold=-45dB:stop_silence=0.45,"
                    "silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.05,"
                    "areverse,silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.1,areverse",
                    "-ar", str(SR), "-ac", "1", "-b:a", "64k", str(out),
                ],
                check=True,
            )
        done += 1
        if done % 50 == 0:
            print(f"generated {done}/{len(pending)} files", flush=True)

    print(f"done: {done} files")
    print("reminder: run `python3 tools/offline/build_manifest.py` before committing")


if __name__ == "__main__":
    main()
