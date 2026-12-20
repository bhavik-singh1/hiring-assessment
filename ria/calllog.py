"""Writes calls/<call_id>/{audio.wav, call.json} atomically.

Both files are written into a hidden temp folder first and the folder is
renamed into place, so anyone reading calls/<call_id>/ sees either nothing or
the complete log, never a half-written file.
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import uuid
import wave
from pathlib import Path

import numpy as np

from .audio import RATE


def write_call_log(calls_dir: Path, folder: str, call_json: dict, stereo: np.ndarray) -> Path:
    calls_dir.mkdir(parents=True, exist_ok=True)
    final = calls_dir / folder
    tmp = calls_dir / f".tmp-{folder}-{uuid.uuid4().hex[:8]}"
    tmp.mkdir()
    try:
        with wave.open(str(tmp / "audio.wav"), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(np.ascontiguousarray(stereo, dtype="<i2").tobytes())
        with open(tmp / "call.json", "w", encoding="utf-8") as f:
            json.dump(call_json, f, ensure_ascii=False, indent=2)
            f.write("\n")
        if final.exists():
            # Same call_id seen before: keep the old log beside the new one.
            stamp = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
            final.rename(calls_dir / f"{folder}__prev_{stamp}_{uuid.uuid4().hex[:4]}")
        tmp.rename(final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return final
