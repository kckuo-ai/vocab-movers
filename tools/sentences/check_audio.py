#!/usr/bin/env python3
"""Listen to sentence MP3s with Whisper small.en (sherpa-onnx) and flag
ones whose transcript does not match the expected text.

Usage:
    python3 tools/sentences/check_audio.py data/flyers-sentences.json [WHISPER_DIR] [options]
    python3 tools/sentences/check_audio.py data/starters-sentences.json --accent uk

Options:
    --accent uk|us      Only check one accent (default: both)
    --only id,id        Only check specific word IDs
    --threshold FLOAT   Minimum SequenceMatcher ratio (default: 0.85)
    --strict            Require exact normalized match (threshold = 1.0)

WHISPER_DIR defaults to $WHISPER_DIR or tools/sentences/whisper.
"""
import argparse
import difflib
import json
import os
import pathlib
import re
import subprocess
import sys

try:
    from num2words import num2words
except ImportError:
    num2words = None

ROOT = pathlib.Path(__file__).resolve().parents[2]
NUM = {
    "0": "zero", "1": "one", "2": "two", "3": "three", "4": "four", "5": "five",
    "6": "six", "7": "seven", "8": "eight", "9": "nine", "10": "ten",
    "11": "eleven", "12": "twelve", "20": "twenty", "30": "thirty",
    "50": "fifty", "100": "hundred", "1st": "first",
}
SAME = {
    "mum": "mom", "colour": "color", "favourite": "favorite", "grey": "gray",
    "ok": "okay", "t shirt": "tshirt",
}
CONTRACTIONS = (
    ("we're", "we are"), ("you're", "you are"), ("they're", "they are"),
    ("i'm", "i am"), ("it's", "it is"), ("there's", "there is"),
    ("that's", "that is"), ("i've", "i have"), ("you've", "you have"),
    ("she's", "she is"), ("he's", "he is"), ("what's", "what is"),
    ("where's", "where is"), ("here's", "here is"), ("let's", "let us"),
    ("isn't", "is not"), ("don't", "do not"), ("can't", "cannot"),
    ("can not", "cannot"),
)


def num_to_words(token):
    if token in NUM:
        return NUM[token]
    if num2words and token.isdigit():
        return num2words(int(token)).replace("-", " ").replace(",", "")
    return token


def norm(text):
    t = text.lower().replace("’", "'").replace("–", " ").replace("-", " ")
    t = t.replace("a.m.", "am").replace("p.m.", "pm")
    t = re.sub(r"\ba m\b", "am", t)
    t = re.sub(r"\bp m\b", "pm", t)
    t = t.replace("mr ", "mister ").replace("mr. ", "mister ")
    t = re.sub(r"(\d)([a-z])", r"\1 \2", t)
    t = re.sub(r"\ba\.?m\b\.?", "am", t)
    t = re.sub(r"\bp\.?m\b\.?", "pm", t)
    for a, b in CONTRACTIONS:
        t = t.replace(a, b)
    words = re.findall(r"[a-z0-9']+", t)
    expanded = []
    for w in words:
        w = w.replace("'", "")
        if not w:
            continue
        for part in num_to_words(w).split():
            expanded.append(SAME.get(part, part))
    joined = " ".join(expanded).replace("t shirt", "tshirt")
    return joined.split()


def load(path):
    pcm = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
        capture_output=True, check=True,
    ).stdout
    return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768


def parse_args():
    p = argparse.ArgumentParser(description="Verify sentence MP3s with Whisper small.en.")
    p.add_argument("sentences", type=pathlib.Path, help="Path to data/*-sentences.json")
    p.add_argument("whisper_dir", nargs="?", type=pathlib.Path,
                   default=pathlib.Path(os.environ.get("WHISPER_DIR", pathlib.Path(__file__).with_name("whisper"))),
                   help="Whisper sherpa-onnx directory (default: $WHISPER_DIR or tools/sentences/whisper)")
    p.add_argument("--accent", choices=["uk", "us"], help="Only check uk or us")
    p.add_argument("--only", default="", help="Comma-separated word IDs to check")
    p.add_argument("--threshold", type=float, default=0.85, help="Similarity threshold (default: 0.85)")
    p.add_argument("--strict", action="store_true", help="Require exact normalized match")
    return p.parse_args()


def main():
    args = parse_args()
    global np
    import numpy as np
    import sherpa_onnx
    doc = json.loads(args.sentences.read_text(encoding="utf-8"))
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    accents = [args.accent] if args.accent else ["uk", "us"]
    threshold = 1.0 if args.strict else args.threshold

    rec = sherpa_onnx.OfflineRecognizer.from_whisper(
        encoder=str(args.whisper_dir / "small.en-encoder.int8.onnx"),
        decoder=str(args.whisper_dir / "small.en-decoder.int8.onnx"),
        tokens=str(args.whisper_dir / "small.en-tokens.txt"),
        language="en",
        task="transcribe",
        num_threads=4,
    )

    bad = []
    checked = 0
    for acc in accents:
        for wid, s in doc["sentences"].items():
            if only and wid not in only:
                continue
            for tkey, akey in (("en", "audio"), ("pic", "paudio"), ("pfalse", "pfaudio")):
                if not s.get(tkey) or not s.get(akey):
                    continue
                f = ROOT / "audio" / acc / f"{s[akey]}.mp3"
                if not f.exists():
                    continue
                st = rec.create_stream()
                if hasattr(st, "set_option"):
                    st.set_option("max_tokens_per_second", "12")
                st.accept_waveform(16000, load(f))
                rec.decode_stream(st)
                heard = st.result.text.strip()
                a, b = norm(s[tkey]), norm(heard)
                ratio = difflib.SequenceMatcher(None, a, b).ratio()
                checked += 1
                key = norm(s["hl"]) if (tkey == "en" and s.get("hl")) else []
                missing_key = bool(key and not all(k in b for k in key))
                if missing_key or ratio < threshold:
                    severity = "HIGH" if missing_key else "LOW"
                    bad.append((severity, acc, wid, s[akey], round(ratio, 2), s[tkey], heard))

    for x in bad:
        print("\t".join(map(str, x)))
    high = sum(1 for x in bad if x[0] == "HIGH")
    print(f"checked {checked}, flagged {len(bad)} (HIGH: {high}, LOW: {len(bad) - high})", file=sys.stderr)


if __name__ == "__main__":
    main()
