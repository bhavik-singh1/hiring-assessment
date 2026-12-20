"""Audio plumbing: frame reassembly, resampling, voice detection, and the two
tracks that become audio.wav.

All positions are sample indexes at 16 kHz counted from the moment the call
connected (sample 0 = WebSocket accepted). 16 samples = 1 ms.
"""
from __future__ import annotations

from collections import deque

import numpy as np
import soxr

RATE = 16000
SAMPLES_PER_MS = RATE // 1000


def ms_to_samples(ms: float) -> int:
    return int(round(ms * SAMPLES_PER_MS))


class PcmReassembler:
    """Turns arbitrary binary frames into whole int16 samples.

    The interface does not fix a frame size, so a frame may end in the middle
    of a sample; the odd byte is carried into the next frame.
    """

    def __init__(self) -> None:
        self._carry = b""

    def push(self, data: bytes) -> np.ndarray:
        data = self._carry + data
        if len(data) % 2:
            self._carry, data = data[-1:], data[:-1]
        else:
            self._carry = b""
        return np.frombuffer(data, dtype="<i2").astype(np.int16)


class StreamResampler:
    """Stateful resampler to 16 kHz for one agent utterance (Gemini speaks 24 kHz)."""

    def __init__(self, in_rate: int) -> None:
        self.in_rate = in_rate
        self._stream = None if in_rate == RATE else soxr.ResampleStream(in_rate, RATE, 1, dtype="int16", quality="HQ")

    def push(self, pcm: np.ndarray) -> np.ndarray:
        pcm = np.asarray(pcm, dtype=np.int16)
        return pcm if self._stream is None else self._stream.resample_chunk(pcm)

    def flush(self) -> np.ndarray:
        if self._stream is None:
            return np.zeros(0, np.int16)
        return self._stream.resample_chunk(np.zeros(0, np.int16), last=True)


class EnergyVAD:
    """Small energy-based voice detector over the caller's track.

    Used to timestamp caller turns (Gemini's transcription has no timestamps)
    and, for the offline mock brain, to notice barge-in. Emits
    ("start", sample) and ("end", sample) with the sample where speech began
    or where the last voiced frame ended.
    """

    FRAME = 320  # 20 ms

    def __init__(self, threshold_rms: float = 500.0, start_ms: int = 60, end_ms: int = 500) -> None:
        self.threshold = threshold_rms
        self.start_frames = max(1, start_ms // 20)
        self.end_frames = max(1, end_ms // 20)
        self._pending = np.zeros(0, np.int16)
        self._pos = 0  # sample index of _pending[0]
        self.speaking = False
        self._run = 0  # consecutive frames contradicting the current state
        self._run_start = 0
        self._last_voiced_end = 0

    def feed(self, pcm: np.ndarray) -> list[tuple[str, int]]:
        events: list[tuple[str, int]] = []
        buf = np.concatenate([self._pending, pcm]) if len(self._pending) else pcm
        n_frames = len(buf) // self.FRAME
        for i in range(n_frames):
            frame = buf[i * self.FRAME:(i + 1) * self.FRAME].astype(np.float32)
            voiced = float(np.sqrt(np.mean(frame * frame))) >= self.threshold
            frame_start = self._pos + i * self.FRAME
            if not self.speaking:
                if voiced:
                    if self._run == 0:
                        self._run_start = frame_start
                    self._run += 1
                    if self._run >= self.start_frames:
                        self.speaking, self._run = True, 0
                        self._last_voiced_end = frame_start + self.FRAME
                        events.append(("start", self._run_start))
                else:
                    self._run = 0
            else:
                if voiced:
                    self._run = 0
                    self._last_voiced_end = frame_start + self.FRAME
                else:
                    self._run += 1
                    if self._run >= self.end_frames:
                        self.speaking, self._run = False, 0
                        events.append(("end", self._last_voiced_end))
        used = n_frames * self.FRAME
        self._pending = buf[used:].copy()
        self._pos += used
        return events


class CallerTrack:
    """Left channel: the caller's samples, placed where they were heard.

    The caller streams in real time, silence included, so the sample count is
    the clock: samples are laid end to end from the first frame's arrival.
    Network jitter (a late frame followed by a catch-up burst) must not add
    time, so silence is inserted only when the track has stayed behind the
    wall clock for a whole second, i.e. the caller's stream really stopped.
    """

    TOLERANCE_MS = 120
    WINDOW_MS = 1000

    def __init__(self) -> None:
        self._chunks: list[np.ndarray] = []
        self.n = 0
        self._lags: deque[tuple[float, float]] = deque()  # (arrival_ms, how far the track is behind)

    def append(self, pcm: np.ndarray, arrival_ms: float) -> list[np.ndarray]:
        """Add a frame; returns what was appended, in order, padding included."""
        added = []
        if self.n == 0:  # anchor the first frame where it arrived
            lead_in = ms_to_samples(arrival_ms) - len(pcm)
            if lead_in > 0:
                added.append(np.zeros(lead_in, np.int16))
        added.append(pcm)
        self._extend(added)

        self._lags.append((arrival_ms, arrival_ms - self.n / SAMPLES_PER_MS))
        while self._lags and arrival_ms - self._lags[0][0] > self.WINDOW_MS:
            self._lags.popleft()
        spans_window = arrival_ms - self._lags[0][0] >= self.WINDOW_MS * 0.9
        behind = min(lag for _, lag in self._lags)
        if spans_window and behind > self.TOLERANCE_MS:
            gap = [np.zeros(ms_to_samples(behind), np.int16)]
            self._extend(gap)
            added += gap
            self._lags.clear()
        return added

    def _extend(self, chunks: list[np.ndarray]) -> None:
        for chunk in chunks:
            self._chunks.append(chunk)
            self.n += len(chunk)

    def array(self) -> np.ndarray:
        return np.concatenate(self._chunks) if self._chunks else np.zeros(0, np.int16)


class AgentTrack:
    """Right channel: Ria's audio as the caller played it.

    Each chunk is placed at the moment the caller starts playing it. When the
    caller interrupts (clear) or hangs up, everything not yet played is cut,
    so the recording matches what was heard, not what Gemini generated.
    """

    def __init__(self) -> None:
        self.segments: list[list] = []  # [start_sample, pcm, turn_id]

    def add(self, start: int, pcm: np.ndarray, turn_id: int) -> None:
        self.segments.append([start, pcm, turn_id])

    def truncate_at(self, sample: int) -> set[int]:
        """Drop audio at or after `sample`; return turn ids that lost audio."""
        cut_turns: set[int] = set()
        kept = []
        for start, pcm, turn_id in self.segments:
            if start >= sample:
                cut_turns.add(turn_id)
                continue
            if start + len(pcm) > sample:
                pcm = pcm[: sample - start]
                cut_turns.add(turn_id)
            kept.append([start, pcm, turn_id])
        self.segments = kept
        return cut_turns

    def end(self) -> int:
        return max((s + len(p) for s, p, _ in self.segments), default=0)

    def array(self, n: int) -> np.ndarray:
        out = np.zeros(n, np.int16)
        for start, pcm, _ in self.segments:
            stop = min(n, start + len(pcm))
            if stop > start:
                out[start:stop] = pcm[: stop - start]
        return out


def stereo_frames(left: np.ndarray, right: np.ndarray, n: int) -> np.ndarray:
    """Interleave caller (left) and Ria (right) into an n-frame int16 array."""
    stereo = np.zeros((n, 2), dtype="<i2")
    stereo[: min(n, len(left)), 0] = left[:n]
    stereo[: min(n, len(right)), 1] = right[:n]
    return stereo
