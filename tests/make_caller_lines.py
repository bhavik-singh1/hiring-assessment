#!/usr/bin/env python3
"""Synthesise a scripted caller's lines with Gemini TTS into 16 kHz mono WAVs.

    python tests/make_caller_lines.py tests/fixtures/caller/rohan_basic [--force]

Reads <dir>/lines.json ({"voice", "style", "lines": {name: text}}) and writes
<dir>/<name>.wav, trimmed to the speech. Existing WAVs are kept unless --force.
Leave "style" empty: this TTS model reads any directive aloud ("say casually
..."), so every new WAV is transcribed back and checked against its line.
GEMINI_API_KEY comes from the environment or the repo's .env.
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

import numpy as np
import soxr

REPO = Path(__file__).resolve().parent.parent
TTS_MODEL = "gemini-3.8-flash-tts"  # the lite TTS model allows only 10 requests/day on the free tier
CHECK_MODEL = "gemini-3.5-flash-lite"


def api_key() -> str:
    key = os.environ.get("GEMINI_API_KEY", "")
    env = REPO / ".env"
    if not key and env.exists():
        for line in env.read_text(encoding="utf-8-sig").splitlines():
            if line.strip().startswith("GEMINI_API_KEY="):
                key = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not key:
        sys.exit("GEMINI_API_KEY is not set")
    return key


def synthesise(text: str, voice: str, style: str, key: str) -> np.ndarray:
    prompt = f"{style}\n\n{text}" if style.strip() else text
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseModalities": ["AUDIO"],
                                 "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}}}
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{TTS_MODEL}:generateContent",
        data=json.dumps(body).encode(), headers={"x-goog-api-key": key, "Content-Type": "application/json"})
    resp = post(req)
    inline = resp["candidates"][0]["content"]["parts"][0]["inlineData"]
    rate = int((re.search(r"rate=(\d+)", inline["mimeType"]) or [0, 24000])[1])
    pcm = np.frombuffer(base64.b64decode(inline["data"]), dtype="<i2")
    pcm = soxr.resample(pcm, rate, 16000).astype(np.int16) if rate != 16000 else pcm
    return trim(pcm)


def post(req: urllib.request.Request) -> dict:
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 5:
                raise
            wait = int(exc.headers.get("Retry-After") or 20)
            print(f"  rate limited; retrying in {wait}s", flush=True)
            time.sleep(wait)
    raise RuntimeError("unreachable")


def transcribe(wav_path: Path, key: str) -> str:
    """What the WAV actually says, via a cheap Gemini model."""
    body = {"contents": [{"parts": [
        {"text": "Transcribe exactly what is spoken, verbatim, in Latin script, including any instructions "
                 "read aloud. Output only the transcript."},
        {"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(wav_path.read_bytes()).decode()}}]}]}
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{CHECK_MODEL}:generateContent",
        data=json.dumps(body).encode(), headers={"x-goog-api-key": key, "Content-Type": "application/json"})
    return post(req)["candidates"][0]["content"]["parts"][0]["text"].strip()


def trim(pcm: np.ndarray, pad: int = 1600) -> np.ndarray:
    """Cut leading/trailing silence, keeping 100 ms either side."""
    n = len(pcm) // 320 * 320
    rms = np.sqrt((pcm[:n].astype(np.float32).reshape(-1, 320) ** 2).mean(1))
    voiced = np.flatnonzero(rms > 300)
    if not len(voiced):
        return pcm
    return pcm[max(0, voiced[0] * 320 - pad): min(len(pcm), (voiced[-1] + 1) * 320 + pad)]


def main() -> None:
    folder = Path(sys.argv[1])
    force = "--force" in sys.argv[2:]
    spec = json.loads((folder / "lines.json").read_text(encoding="utf-8"))
    key = api_key()
    for name, text in spec["lines"].items():
        out = folder / f"{name}.wav"
        if out.exists() and not force:
            continue
        pcm = synthesise(text, spec["voice"], spec["style"], key)
        with wave.open(str(out), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(pcm.tobytes())
        heard = transcribe(out, key)
        extra = len(heard.split()) > 1.4 * len(text.split()) + 2
        print(f"{out.name}: {len(pcm) / 16000:.1f}s\n   line:  {text}\n   heard: {heard}"
              + ("\n   <-- MORE WORDS THAN THE LINE: check it" if extra else ""), flush=True)


if __name__ == "__main__":
    main()
