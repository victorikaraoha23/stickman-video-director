#!/usr/bin/env python3
"""
Piper TTS narration generator for Stickman Video Director.
Produces narration.wav, narration.m4a, captions.json, timings.json, words.json
in the same output format as edge-tts-narrate.mjs so autopilot.mjs can consume them.

Usage:
  python3 scripts/piper-narrate.py <script.json> <output_dir> [--model MODEL_PATH]

Requires: piper-tts (pip install piper-tts) and ffmpeg on PATH.
"""

import json
import sys
import os
import subprocess
import urllib.request
from pathlib import Path

DEFAULT_MODEL_URL = "https://github.com/rhasspy/piper/releases/download/v0.0.3/en_US-lessac-medium.onnx"
DEFAULT_MODEL_CONFIG = "https://github.com/rhasspy/piper/releases/download/v0.0.3/en_US-lessac-medium.onnx.json"


def download(url, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        print(f"Downloading {url} -> {dest}", file=sys.stderr)
        urllib.request.urlretrieve(url, dest)


def main():
    if len(sys.argv) < 3:
        print("Usage: piper-narrate.py <script.json> <output_dir> [--model MODEL.onnx]", file=sys.stderr)
        sys.exit(1)

    script_path = Path(sys.argv[1])
    out_dir = Path(sys.argv[2])
    out_dir.mkdir(parents=True, exist_ok=True)

    model_arg = None
    if "--model" in sys.argv:
        idx = sys.argv.index("--model")
        if idx + 1 < len(sys.argv):
            model_arg = Path(sys.argv[idx + 1])

    spec = json.loads(script_path.read_text(encoding="utf-8"))
    voice = spec.get("voice", "en_US-lessac-medium")
    rate = spec.get("rate", "+0%")
    lead_sec = float(spec.get("leadSec", 0.20))
    tail_sec = float(spec.get("tailSec", 0.45))
    lines = spec.get("lines", [])

    if not lines:
        print("script.json must contain a non-empty lines array", file=sys.stderr)
        sys.exit(1)

    full_text = " ".join(str(l.get("text", "")).strip() for l in lines if str(l.get("text", "")).strip())

    # Determine model path
    model_path = model_arg
    if model_path is None:
        model_path = out_dir / "models" / f"{voice}.onnx"
        config_path = out_dir / "models" / f"{voice}.onnx.json"
        try:
            download(DEFAULT_MODEL_URL, model_path)
            download(DEFAULT_MODEL_CONFIG, config_path)
        except Exception as e:
            print(f"Failed to download default Piper model: {e}", file=sys.stderr)
            print("Please provide --model /path/to/model.onnx", file=sys.stderr)
            sys.exit(1)

    # Generate audio with Piper
    raw_wav = out_dir / "tts_lines" / "continuous_raw.wav"
    raw_wav.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        "piper",
        "--model", str(model_path),
        "--output_file", str(raw_wav),
    ]

    proc = subprocess.run(cmd, input=full_text, capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"Piper failed: {proc.stderr}", file=sys.stderr)
        sys.exit(1)

    # Convert to 48kHz mono PCM WAV (matching edge-tts output format)
    conv_wav = out_dir / "tts_lines" / "continuous_conv.wav"
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-i", str(raw_wav),
        "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le",
        str(conv_wav)
    ], check=True)

    # Add lead/tail silence
    lead_wav = out_dir / "tts_lines" / "lead.wav"
    tail_wav = out_dir / "tts_lines" / "tail.wav"
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
        "-t", str(lead_sec), str(lead_wav)
    ], check=True)
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
        "-t", str(tail_sec), str(tail_wav)
    ], check=True)

    list_path = out_dir / "tts_lines" / "concat.txt"
    list_path.write_text(
        f"file '{lead_wav}'\nfile '{conv_wav}'\nfile '{tail_wav}'\n",
        encoding="utf-8"
    )

    narration_wav = out_dir / "narration.wav"
    narration_m4a = out_dir / "narration.m4a"
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "concat", "-safe", "0", "-i", str(list_path),
        "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", str(narration_wav)
    ], check=True)
    subprocess.run([
        "ffmpeg", "-v", "error", "-y",
        "-i", str(narration_wav),
        "-c:a", "aac", "-b:a", "192k", str(narration_m4a)
    ], check=True)

    # Get total duration
    dur_proc = subprocess.run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(narration_wav)
    ], capture_output=True, text=True, check=True)
    total_dur = round(float(dur_proc.stdout.strip()), 3)

    # Synthesize word boundaries by splitting text into words
    # and distributing evenly across the duration
    words = []
    word_list = full_text.split()
    if word_list:
        per_word = total_dur / len(word_list)
        for i, w in enumerate(word_list):
            start = round(i * per_word, 3)
            end = round(min(total_dur, (i + 1) * per_word), 3)
            words.append({
                "index": i,
                "word": w,
                "clean": w.lower().strip(".,!?:;"),
                "start": start,
                "end": end,
            })

    # Build captions and shots from lines
    captions = []
    shot_bounds = {}
    word_idx = 0
    for li, line in enumerate(lines):
        text = str(line.get("text", ""))
        caption = str(line.get("caption", text))
        shot_id = int(line.get("shot", li + 1))
        expected_words = text.split()
        if not expected_words:
            continue
        start_idx = word_idx
        matched = 0
        while word_idx < len(words) and matched < len(expected_words):
            word_idx += 1
            matched += 1
        if matched == 0:
            continue
        first_word = words[max(start_idx, 0)]
        last_word = words[min(word_idx - 1, len(words) - 1)]
        start = round(first_word["start"], 3)
        next_word = words[word_idx] if word_idx < len(words) else None
        if li == len(lines) - 1:
            raw_end = round(min(total_dur - 0.12, last_word["end"] + 0.18), 3)
        else:
            raw_end = round(max(last_word["end"], (last_word["end"] + next_word["start"]) / 2), 3) if next_word else round(last_word["end"], 3)
        captions.append({"start": start, "end": raw_end, "text": caption, "shot": shot_id})
        if shot_id not in shot_bounds:
            shot_bounds[shot_id] = {"shot": shot_id, "start": start, "end": raw_end}
        else:
            shot_bounds[shot_id]["end"] = raw_end

    ordered_shots = sorted(shot_bounds.values(), key=lambda s: s["shot"])
    shots = []
    for idx, s in enumerate(ordered_shots):
        if idx == 0:
            shot_start = 0.0
        else:
            shot_start = round((ordered_shots[idx - 1]["end"] + s["start"]) / 2, 3)
        if idx == len(ordered_shots) - 1:
            shot_end = total_dur
        else:
            shot_end = round((s["end"] + ordered_shots[idx + 1]["start"]) / 2, 3)
        shots.append({"shot": s["shot"], "start": shot_start, "end": shot_end})

    result = {
        "voice": str(model_path),
        "rate": rate,
        "leadSec": lead_sec,
        "tailSec": tail_sec,
        "duration": total_dur,
        "words": words,
        "captions": captions,
        "shots": shots,
    }

    timings_path = out_dir / "timings.json"
    with open(timings_path, "w", encoding="utf-8") as f:
        f.write(json.dumps(result, indent=2) + "\n")

    captions_path = out_dir / "captions.json"
    with open(captions_path, "w", encoding="utf-8") as f:
        f.write(json.dumps([{"start": c["start"], "end": c["end"], "text": c["text"]} for c in captions], indent=2) + "\n")

    words_path = out_dir / "words.json"
    with open(words_path, "w", encoding="utf-8") as f:
        f.write(json.dumps(words, indent=2) + "\n")

    print(json.dumps({
        "narrationWav": str(narration_wav),
        "narrationM4a": str(narration_m4a),
        "duration": total_dur,
        "wordCount": len(words),
        "captionCount": len(captions),
        "shotCount": len(shots),
    }))


if __name__ == "__main__":
    main()
