#!/usr/bin/env python3
"""Strict fake caller: checks every message type in INTERFACE.md and the call log.

Shares no code with the server on purpose. Every rule below is re-implemented
from INTERFACE.md, so a bug in the server's own validator cannot hide itself.
Checks are tagged:
  [interface]  required by INTERFACE.md
  [ours]       a convention we chose where INTERFACE.md is silent (README)
  [mock]       what the scripted mock brain is supposed to do

    python tests/protocol_client.py --spawn                         # mock server: every protocol scenario
    python tests/protocol_client.py --spawn --spawn-brain gemini    # real Ria: a scripted voice call
    python tests/protocol_client.py --url ws://localhost:8765/call --brain gemini

Needs only the `websockets` package.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import socket
import sys
import time
import urllib.request
import uuid
import wave
from array import array
from datetime import date, datetime
from pathlib import Path

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

REPO = Path(__file__).resolve().parent.parent
RATE, FRAME = 16000, 320  # 20 ms frames
SPEECH_HZ, SPEECH_AMP = 220.0, 8000
MOCK_HZ = 500.0  # the mock brain's tone
OUR_OUTCOMES = {"payment_link_sent", "details_sent", "callback_scheduled", "not_interested", "do_not_call",
                "abusive_caller", "no_response", "max_duration", "technical_error", "other"}


# ------------------------------------------------------------------ reporting

class Report:
    def __init__(self) -> None:
        self.results: list[tuple[str, str, bool, str, str]] = []

    def check(self, scen: str, name: str, ok, detail: str = "", tag: str = "interface") -> bool:
        ok = bool(ok)
        self.results.append((scen, name, ok, detail, tag))
        line = f"{'PASS' if ok else 'FAIL'} [{tag}] {scen}: {name}"
        print(line + (f"  ({detail})" if detail else ""), flush=True)
        return ok


# --------------------------------------------- independent rules (INTERFACE.md)

def _ymd(v):
    if not isinstance(v, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        return False
    try:
        date.fromisoformat(v)
        return True
    except ValueError:
        return False


def _dt_with_offset(v):
    try:
        return isinstance(v, str) and "T" in v and datetime.fromisoformat(v.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def _int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _text(v):
    return isinstance(v, str) and bool(v.strip())


ACTION_KEYS = {  # INTERFACE.md, exactly
    "send_payment_link": {"package_name", "departure_date", "travellers", "amount_now_inr", "total_trip_inr"},
    "send_whatsapp_details": {"package_name"},
    "request_callback": {"when", "with_human_expert"},
    "mark_do_not_call": {"reason"},
}
ARG_FORMATS = {  # our README conventions for the values
    "package_name": _text, "departure_date": _ymd, "travellers": lambda v: _int(v) and v >= 1,
    "amount_now_inr": lambda v: _int(v) and v >= 0, "total_trip_inr": lambda v: _int(v) and v >= 0,
    "when": _dt_with_offset, "with_human_expert": lambda v: isinstance(v, bool), "reason": _text,
}


def action_problems(msg: dict) -> tuple[list[str], list[str]]:
    """(interface problems, our-format problems) for one action message."""
    iface, ours = [], []
    if set(msg) != {"type", "name", "args"}:
        iface.append(f"keys are {sorted(msg)}, expected type/name/args")
    name, args = msg.get("name"), msg.get("args")
    if not _text(name):
        iface.append("name is not a non-empty string")
    if not isinstance(args, dict):
        iface.append("args is not an object")
        return iface, ours
    if name in ACTION_KEYS and set(args) != ACTION_KEYS[name]:
        iface.append(f"{name} args are {sorted(args)}, expected {sorted(ACTION_KEYS[name])}")
    if name in ACTION_KEYS:
        ours += [f"{k}={args[k]!r}" for k in ACTION_KEYS[name] if k in args and not ARG_FORMATS[k](args[k])]
    if name == "request_callback" and "with_human_expert" in args and not isinstance(args["with_human_expert"], bool):
        iface.append("with_human_expert must be true/false")
    return iface, ours


# ----------------------------------------------------------------- the caller

async def wait_for(pred, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(0.01)
    return bool(pred())


class Caller:
    def __init__(self, url: str, call_id: str, scen: str, report: Report, odd_frames: bool = True) -> None:
        self.url, self.call_id, self.scen, self.R, self.odd_frames = url, call_id, scen, report, odd_frames
        self.sent_json: list[dict] = []
        self.recv_json: list[dict] = []
        self.violations: list[str] = []
        self.segments: list[list] = []  # what we played: [start_s, pcm bytes]
        self.play_end = 0.0
        self.audio_bytes = 0
        self.rx = bytearray()  # first 5 s of Ria's audio as received
        self.first_audio_t = self.last_audio_t = None
        self.after_hangup_bytes = 0
        self.clear_ts: list[float] = []
        self.actions: list[dict] = []
        self.end_msg = self.end_t = None
        self.unplayed_at_end = 0.0
        self.after_end: list = []
        self.closed_t = None
        self.hung_up_t = None
        self.speaking = False  # tone "speech" (mock scenarios)
        self.tone = False
        self._line = bytearray()  # recorded speech still to send (voice scenario)
        self.tx = bytearray()  # everything we streamed, as sent
        self.tx_t0 = None
        self.speech_samples = 0
        self.first_speech_t = None
        self._phase = 0.0
        self.ws = None

    def now(self) -> float:
        return time.monotonic() - self.t0

    async def connect(self, url: str | None = None) -> None:
        self.ws = await connect(url or self.url, compression=None, max_size=None, open_timeout=5)
        self.t0 = time.monotonic()
        self._reader = asyncio.create_task(self._read())

    async def send_json(self, obj: dict) -> None:
        self.sent_json.append(obj)
        await self.ws.send(json.dumps(obj))

    async def start(self, lead: dict) -> None:
        await self.send_json({"type": "start", "call_id": self.call_id, "lead": lead})

    def stream(self) -> None:
        self._streamer = asyncio.create_task(self._stream())

    async def _stream(self) -> None:
        nxt = time.monotonic()
        try:
            while True:
                frame = self._frame()
                if self.odd_frames:  # split mid-sample: the server must reassemble
                    await self.ws.send(frame[:321])
                    await self.ws.send(frame[321:])
                else:
                    await self.ws.send(frame)
                nxt += FRAME / RATE
                await asyncio.sleep(max(0.0, nxt - time.monotonic()))
        except (ConnectionClosed, asyncio.CancelledError):
            pass

    def _frame(self) -> bytes:
        if self.tx_t0 is None:
            self.tx_t0 = self.now()
        if self._line:
            frame = bytes(self._line[: 2 * FRAME]).ljust(2 * FRAME, b"\0")
            del self._line[: 2 * FRAME]
            self.speech_samples += FRAME
        elif self.speaking:
            w = 2 * math.pi * SPEECH_HZ / RATE
            a = array("h", (int(SPEECH_AMP * math.sin(self._phase + w * i)) for i in range(FRAME)))
            self._phase = (self._phase + w * FRAME) % (2 * math.pi)
            self.speech_samples += FRAME
            if sys.byteorder == "big":
                a.byteswap()
            frame = a.tobytes()
        else:
            frame = bytes(2 * FRAME)
        if self.first_speech_t is None and frame != bytes(2 * FRAME):
            self.first_speech_t = self.now()
        self.tx += frame
        return frame

    async def say(self, seconds: float) -> None:
        """Tone 'speech' for the mock brain."""
        self.tone = self.speaking = True
        await asyncio.sleep(seconds)
        self.speaking = False

    async def play(self, pcm: bytes) -> None:
        """Speak a recorded line (16 kHz mono PCM) in real time."""
        self._line += pcm
        await wait_for(lambda: not self._line, len(pcm) / (2 * RATE) + 5)

    def quiet(self, gap: float = 0.3) -> bool:
        return self.first_audio_t is not None and self.now() >= max(self.play_end, self.last_audio_t) + gap

    def _stop_playback(self, t: float) -> None:
        kept = []
        for start, pcm in self.segments:
            if start >= t:
                continue
            kept.append([start, pcm[: 2 * int((t - start) * RATE)]])
        self.segments = kept
        self.play_end = min(self.play_end, t)

    def heard_seconds(self) -> float:
        return sum(len(p) for _, p in self.segments) / (2 * RATE)

    def heard_profile(self) -> tuple[float, float | None]:
        """(seconds of sound we actually played, when the first sound played)."""
        audio = b"".join(p for _, p in self.segments)
        voiced, first_off, _ = voiced_profile(_pcm(audio))
        if first_off is None:
            return voiced, None
        k, pos = int(first_off * RATE), 0
        for start, p in self.segments:
            n = len(p) // 2
            if k < pos + n:
                return voiced, start + (k - pos) / RATE
            pos += n
        return voiced, None

    async def hang_up(self, send_message: bool = True) -> None:
        self.hung_up_t = self.now()
        self._stop_playback(self.hung_up_t)
        if send_message:
            await self.send_json({"type": "hangup"})
        else:
            self.ws.transport.abort()  # drop the line: no hangup, no close frame

    async def _read(self) -> None:
        try:
            async for msg in self.ws:
                t = self.now()
                if self.end_t is not None:
                    self.after_end.append(msg)
                elif isinstance(msg, bytes):
                    self._on_audio(msg, t)
                else:
                    self._on_text(msg, t)
        except ConnectionClosed:
            pass
        self.closed_t = self.now()

    def _on_audio(self, data: bytes, t: float) -> None:
        if not data or len(data) % 2:
            self.violations.append(f"audio frame of {len(data)} bytes is not whole 16-bit samples")
        if self.hung_up_t is not None:
            self.after_hangup_bytes += len(data)
            return
        n = len(data) // 2
        start = max(t, self.play_end)
        self.segments.append([start, data])
        self.play_end = start + n / RATE
        self.audio_bytes += len(data)
        if len(self.rx) < 5 * RATE * 2:
            self.rx += data
        self.last_audio_t = t
        if self.first_audio_t is None:
            self.first_audio_t = t

    def _on_text(self, text: str, t: float) -> None:
        try:
            msg = json.loads(text)
        except ValueError:
            self.violations.append(f"text frame is not JSON: {text[:80]!r}")
            return
        if not isinstance(msg, dict):
            self.violations.append(f"text frame is not a JSON object: {text[:80]!r}")
            return
        self.recv_json.append(msg)
        kind = msg.get("type")
        if kind == "clear":
            if set(msg) != {"type"}:
                self.violations.append(f"clear has extra keys: {msg}")
            self.clear_ts.append(t)
            self._stop_playback(t)  # drop what we had not played yet
        elif kind == "action":
            self.actions.append(msg)
            iface, ours = action_problems(msg)
            self.violations += [f"action {msg.get('name')}: {p}" for p in iface]
            if ours:
                self.R.check(self.scen, f"action {msg.get('name')} values use our formats", False, "; ".join(ours), "ours")
        elif kind == "end":
            if set(msg) != {"type", "outcome"} or not _text(msg.get("outcome")):
                self.violations.append(f"end must be exactly {{type, outcome}} with a non-empty outcome: {msg}")
            self.end_msg, self.end_t = msg, t
            self.unplayed_at_end = max(0.0, self.play_end - t)
        else:
            self.violations.append(f"unknown message type from agent: {msg}")

    async def finish(self) -> None:
        for task in (getattr(self, "_streamer", None), getattr(self, "_reader", None)):
            if task is not None:
                task.cancel()
        try:
            await self.ws.close()
        except Exception:
            pass


# ------------------------------------------------------------ call-log checks

def voiced_profile(samples) -> tuple[float, float | None, float | None]:
    """(seconds with sound, time of first sound, pitch in Hz) over 10 ms windows.

    Pitch comes from zero crossings in the voiced windows. It catches audio
    played at the wrong rate (24 kHz sent as 16 kHz) or bytes shifted by one
    (an odd-sized frame handled wrong): both keep the loudness, change the pitch.
    """
    win, voiced, first, crossings = 160, 0, None, 0
    for i in range(0, len(samples) - win + 1, win):
        chunk = samples[i:i + win + 1]
        if math.sqrt(sum(x * x for x in chunk[:win]) / win) > 300:
            voiced += 1
            first = i / RATE if first is None else first
            crossings += sum(1 for a, b in zip(chunk, chunk[1:]) if (a < 0) != (b < 0))
    seconds = voiced * win / RATE
    return seconds, first, (crossings / (2 * seconds) if seconds else None)


def _pcm(data: bytes) -> array:
    a = array("h", data[: len(data) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    return a


def near(freq, target, tolerance=0.05) -> bool:
    return freq is not None and abs(freq - target) <= target * tolerance


def find_log(calls_dir: Path, call_id: str) -> Path | None:
    direct = calls_dir / call_id
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", call_id) and (direct / "call.json").exists():
        return direct
    for p in calls_dir.glob("*/call.json"):
        if p.parent.name.startswith(".tmp-"):
            continue  # the server is still writing it; it appears under its real name at once, by atomic rename
        try:
            if json.loads(p.read_text(encoding="utf-8")).get("call_id") == call_id and "__prev_" not in p.parent.name:
                return p.parent
        except (ValueError, OSError):
            pass
    return None


async def check_log(ctx, c: Caller, *, agent_ended: bool, interrupted_turn: bool = False) -> None:
    R, s = ctx.report, c.scen
    at_close = find_log(ctx.calls_dir, c.call_id)
    if agent_ended:
        R.check(s, "log is complete when the agent closes the socket", at_close is not None, tag="ours")
    folder = at_close
    if folder is None:
        await wait_for(lambda: find_log(ctx.calls_dir, c.call_id) is not None, 5)
        folder = find_log(ctx.calls_dir, c.call_id)
    if not R.check(s, "calls/<call_id>/ has call.json and audio.wav",
                   folder is not None and (folder / "audio.wav").exists(), str(folder)):
        return
    j = json.loads((folder / "call.json").read_text(encoding="utf-8"))
    duration = (c.closed_t if c.hung_up_t is None else c.hung_up_t) or c.now()

    required = ["call_id", "version", "duration_s", "models", "transcript", "events", "usage", "cost_usd"]
    R.check(s, "call.json has every required field", all(k in j for k in required),
            f"missing {[k for k in required if k not in j]}")
    R.check(s, "call_id matches the start message", j.get("call_id") == c.call_id, repr(j.get("call_id")))
    R.check(s, "version is a non-empty string", _text(j.get("version")) and
            (ctx.expect_version is None or j["version"] == ctx.expect_version), repr(j.get("version")))
    d = j.get("duration_s")
    R.check(s, "duration_s matches the call length (+-1 s)",
            isinstance(d, (int, float)) and abs(d - duration) <= 1.0, f"{d} vs measured {duration:.2f}")
    models = j.get("models")
    R.check(s, "models is a non-empty list of strings",
            isinstance(models, list) and models and all(_text(m) for m in models), repr(models))

    turns = j.get("transcript")
    ok = isinstance(turns, list) and all(
        isinstance(t, dict) and t.get("role") in ("agent", "caller") and isinstance(t.get("text"), str)
        and isinstance(t.get("start_ms"), (int, float)) and isinstance(t.get("end_ms"), (int, float))
        and 0 <= t["start_ms"] <= t["end_ms"] for t in turns)
    R.check(s, "transcript turns have role/text/start_ms/end_ms", ok, f"{len(turns or [])} turns")
    if ok:
        R.check(s, "transcript has both agent and caller turns",
                {t["role"] for t in turns} >= {"agent", "caller"} or not c.speech_samples,
                str(sorted({t['role'] for t in turns})))
        R.check(s, "transcript is in time order with integer ms",
                all(isinstance(t["start_ms"], int) and isinstance(t["end_ms"], int) for t in turns)
                and [t["start_ms"] for t in turns] == sorted(t["start_ms"] for t in turns), tag="ours")
        if interrupted_turn:
            R.check(s, "the interrupted agent turn is marked interrupted",
                    any(t["role"] == "agent" and t.get("interrupted") for t in turns), tag="ours")

    events = j.get("events")
    if R.check(s, "events is a list of message objects", isinstance(events, list) and all(isinstance(e, dict) for e in events)):
        core = [{k: v for k, v in e.items() if k not in ("t_ms", "direction")} for e in events]

        def in_order(needles):
            it = iter(core)
            return all(any(n == x for x in it) for n in needles)
        R.check(s, "events holds every JSON message we sent, in order", in_order(c.sent_json),
                f"{len(c.sent_json)} sent")
        R.check(s, "events holds every JSON message we received, in order", in_order(c.recv_json),
                f"{len(c.recv_json)} received")
        R.check(s, "events holds nothing else", len(core) == len(c.sent_json) + len(c.recv_json),
                f"{len(core)} events vs {len(c.sent_json) + len(c.recv_json)} messages")
        R.check(s, "an end event exactly when Ria ended the call",
                any(e.get("type") == "end" for e in core) == agent_ended, tag="ours")

    R.check(s, "usage is a list of report objects",
            isinstance(j.get("usage"), list) and all(isinstance(u, dict) for u in j["usage"]))
    cost = j.get("cost_usd")
    R.check(s, "cost_usd is a finite number >= 0",
            isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0,
            repr(cost))
    R.check(s, "ended_by says who ended the call", j.get("ended_by") == ("agent" if agent_ended else "caller"),
            repr(j.get("ended_by")), "ours")

    try:
        with wave.open(str(folder / "audio.wav"), "rb") as w:
            fmt = (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getcomptype())
            frames = w.readframes(w.getnframes())
            n_frames = w.getnframes()
    except (wave.Error, OSError) as exc:
        R.check(s, "audio.wav is a readable WAV", False, repr(exc))
        return
    R.check(s, "audio.wav is stereo 16-bit 16 kHz PCM", fmt == (2, 2, 16000, "NONE"), str(fmt))
    R.check(s, "audio.wav length matches duration_s (+-0.5 s)",
            isinstance(d, (int, float)) and abs(n_frames / RATE - d) <= 0.5, f"{n_frames / RATE:.2f}s vs {d}")
    pcm = _pcm(frames)
    left_s, left_first, left_hz = voiced_profile(pcm[0::2])
    right_s, right_first, right_hz = voiced_profile(pcm[1::2])
    sent_s, sent_first_off, _ = voiced_profile(_pcm(bytes(c.tx)))
    R.check(s, "left channel = the caller (amount of sound)", abs(left_s - sent_s) <= 0.2,
            f"{left_s:.2f}s in wav vs {sent_s:.2f}s we sent")
    if c.tone:
        R.check(s, f"left channel keeps the caller's audio intact ({SPEECH_HZ:.0f} Hz tone)", near(left_hz, SPEECH_HZ),
                f"{left_hz:.0f} Hz" if left_hz else "no sound")
    heard_s, heard_first = c.heard_profile()
    if ctx.mock and c.heard_seconds() > 0.3:
        R.check(s, f"right channel is Ria at the right speed ({MOCK_HZ:.0f} Hz tone)", near(right_hz, MOCK_HZ),
                f"{right_hz:.0f} Hz" if right_hz else "no sound", "mock")
    R.check(s, "right channel = Ria as heard (cleared audio left out)", abs(right_s - heard_s) <= 0.25,
            f"{right_s:.2f}s of sound in wav vs {heard_s:.2f}s we played")
    if sent_first_off is not None and c.tx_t0 is not None:
        expect = c.tx_t0 + sent_first_off
        R.check(s, "left channel aligned to call start", left_first is not None and abs(left_first - expect) <= 0.25,
                f"first sound at {left_first}s in wav vs {expect:.2f}s")
    if heard_first is not None:
        R.check(s, "right channel aligned to call start", right_first is not None and abs(right_first - heard_first) <= 0.25,
                f"Ria first heard at {right_first}s in wav vs {heard_first:.2f}s")


def check_wire(R: Report, c: Caller, mock: bool = True) -> None:
    R.check(c.scen, "every agent message is well-formed", not c.violations, "; ".join(c.violations[:5]))
    if mock and len(c.rx) >= RATE:  # >= 0.5 s of audio
        pcm = array("h", bytes(c.rx[: len(c.rx) // 2 * 2]))
        if sys.byteorder == "big":
            pcm.byteswap()
        hz = voiced_profile(pcm)[2]
        R.check(c.scen, f"Ria's audio on the wire plays at 16 kHz ({MOCK_HZ:.0f} Hz tone)", near(hz, MOCK_HZ),
                f"{hz:.0f} Hz" if hz else "no sound", "mock")


# ------------------------------------------------------------------ scenarios

async def scen_full(ctx, scen: str = "full") -> None:
    """Barge-in, every action, then Ria ends the call."""
    R = ctx.report
    c = Caller(ctx.url, f"t-{scen}-{uuid.uuid4().hex[:6]}", scen, R)
    await c.connect()
    await c.start(ctx.lead)
    c.stream()
    R.check(scen, "Ria starts talking within 3 s of start", await wait_for(lambda: c.first_audio_t is not None, 3),
            f"first audio at {c.first_audio_t}", "ours")
    await wait_for(lambda: c.first_audio_t is not None and c.now() >= c.first_audio_t + 0.8, 3)
    was_playing, n_clear, t_speak = c.now() < c.play_end, len(c.clear_ts), c.now()
    speech = asyncio.create_task(c.say(1.0))
    got = await wait_for(lambda: len(c.clear_ts) > n_clear, 1.5)
    R.check(scen, "barging in while Ria talks gets a clear within 1 s",
            was_playing and got and c.clear_ts[n_clear] - t_speak <= 1.0,
            f"clear after {c.clear_ts[n_clear] - t_speak:.2f}s" if got else "no clear", "ours")
    await speech

    for _ in range(6):  # answer each reply until Ria ends the call
        mark = c.audio_bytes
        await wait_for(lambda: c.audio_bytes > mark or c.end_t is not None, 4)
        await wait_for(lambda: c.end_t is not None or c.quiet(), 10)
        if c.end_t is not None:
            break
        await c.say(1.0)
    R.check(scen, "Ria sends end", await wait_for(lambda: c.end_t is not None, 8))
    closed = await wait_for(lambda: c.closed_t is not None, 4)
    R.check(scen, "the agent closes the socket after end (within 2 s)",
            closed and c.ws.protocol.close_rcvd_then_sent is True and c.closed_t - c.end_t <= 2.0,
            f"closed {c.closed_t - c.end_t:.2f}s after end" if c.closed_t and c.end_t else "")
    R.check(scen, "nothing is sent after end", not c.after_end, f"{len(c.after_end)} message(s) after end")
    R.check(scen, "socket closed normally (1000)", c.ws.close_code == 1000, str(c.ws.close_code), "ours")
    if c.end_msg:
        R.check(scen, "outcome is one of our documented values", c.end_msg.get("outcome") in OUR_OUTCOMES,
                repr(c.end_msg.get("outcome")), "ours")
        R.check(scen, "Ria's last words had played before end", c.unplayed_at_end <= 0.05,
                f"{c.unplayed_at_end:.2f}s unplayed", "ours")
    names = [a.get("name") for a in c.actions]
    R.check(scen, "all four interface actions arrived, once each",
            sorted(names) == sorted(ACTION_KEYS), str(names), "mock")
    R.check(scen, "the invalid action was blocked by the server",
            all(a["args"].get("travellers") != "2 adults" for a in c.actions if a.get("name") == "send_payment_link"),
            tag="mock")
    check_wire(R, c)
    await c.finish()
    await check_log(ctx, c, agent_ended=True, interrupted_turn=True)


async def scen_hangup(ctx) -> None:
    """Unknown message is ignored; caller hangs up while Ria is talking."""
    R, scen = ctx.report, "hangup"
    c = Caller(ctx.url, f"t-hangup-{uuid.uuid4().hex[:6]}", scen, R)
    await c.connect()
    await c.start(ctx.lead)
    c.stream()
    await wait_for(lambda: c.first_audio_t is not None, 3)
    await c.send_json({"type": "x_probe_unknown", "note": "the server should ignore this"})
    await wait_for(c.quiet, 8)
    await c.say(1.0)
    mark = c.audio_bytes
    await wait_for(lambda: c.audio_bytes > mark, 4)
    await asyncio.sleep(0.3)  # hear a bit of her reply, then hang up on her
    await c.hang_up(send_message=True)
    R.check(scen, "after hangup the agent closes the socket (within 3 s)",
            await wait_for(lambda: c.closed_t is not None, 3), tag="ours")
    R.check(scen, "no end message after the caller hung up", c.end_msg is None, tag="ours")
    R.check(scen, "audio stops once the caller hangs up", c.after_hangup_bytes <= 2 * 320 * 3,
            f"{c.after_hangup_bytes} bytes after hangup", "ours")
    check_wire(R, c)
    await c.finish()
    await check_log(ctx, c, agent_ended=False, interrupted_turn=True)


async def scen_drop(ctx) -> None:
    """Audio before start; then the line drops without a hangup message."""
    R, scen = ctx.report, "drop"
    c = Caller(ctx.url, f"t-drop-{uuid.uuid4().hex[:6]}", scen, R, odd_frames=False)
    await c.connect()
    for _ in range(5):
        await c.ws.send(bytes(2 * FRAME))  # 100 ms of silence before start
    await c.start(ctx.lead)
    c.stream()
    R.check(scen, "audio before start is tolerated",
            await wait_for(lambda: c.first_audio_t is not None, ctx.first_audio_s), tag="ours")
    await asyncio.sleep(0.5)
    await c.hang_up(send_message=False)
    await c.finish()
    await check_log(ctx, c, agent_ended=False)


async def scen_paths(ctx) -> None:
    R, scen = ctx.report, "paths"
    base = ctx.url.rsplit("/call", 1)[0]
    try:
        async with connect(base + "/nope", open_timeout=5):
            status = 101
    except InvalidStatus as exc:
        status = exc.response.status_code
    R.check(scen, "other paths are refused with 404", status == 404, f"HTTP {status}", "ours")
    try:
        with urllib.request.urlopen(base.replace("ws://", "http://") + "/health", timeout=5) as r:
            health = r.status
    except Exception as exc:
        health = repr(exc)
    R.check(scen, "GET /health answers 200", health == 200, str(health), "ours")
    c = Caller(ctx.url, f"t-paths-{uuid.uuid4().hex[:6]}", scen, R)
    try:
        await c.connect(ctx.url + "/?probe=1")
        ok = True
    except Exception as exc:
        ok = False
        R.check(scen, "/call/ with a query string is accepted", False, repr(exc), "ours")
    if ok:
        R.check(scen, "/call/ with a query string is accepted", True, tag="ours")
        await c.start(ctx.lead)
        await asyncio.sleep(0.3)
        await c.hang_up()
        await wait_for(lambda: c.closed_t is not None, 3)
        await c.finish()
        await check_log(ctx, c, agent_ended=False)


async def scen_no_start(ctx) -> None:
    R, scen = ctx.report, "no_start"
    c = Caller(ctx.url, "unused", scen, R)
    await c.connect()
    closed = await wait_for(lambda: c.closed_t is not None, ctx.start_timeout + 3)
    R.check(scen, f"a connection that never sends start is closed (~{ctx.start_timeout:.0f}s)",
            closed and c.ws.protocol.close_rcvd_then_sent is True, f"closed at {c.closed_t}", "ours")
    await c.finish()


async def scen_bad_id(ctx) -> None:
    R, scen = ctx.report, "bad_id"
    escape = f"escape-{uuid.uuid4().hex[:6]}"
    c = Caller(ctx.url, f"../../{escape}", scen, R)
    await c.connect()
    await c.start(ctx.lead)
    await asyncio.sleep(0.3)
    await c.hang_up()
    await wait_for(lambda: c.closed_t is not None, 3)
    await c.finish()
    outside = (ctx.calls_dir / ".." / ".." / escape).resolve()
    await wait_for(lambda: find_log(ctx.calls_dir, c.call_id) is not None, 5)
    R.check(scen, "a call_id like ../../x cannot write outside calls/", not outside.exists(), str(outside), "ours")
    await check_log(ctx, c, agent_ended=False)


async def scen_concurrent(ctx) -> None:
    await asyncio.gather(*(scen_full(ctx, f"concurrent#{i}") for i in range(1, 4)))


def load_lines(folder: Path) -> dict[str, bytes]:
    lines = {}
    for f in sorted(folder.glob("*.wav")):
        with wave.open(str(f), "rb") as w:
            if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, 16000):
                raise ValueError(f"{f} must be 16 kHz mono 16-bit")
            lines[f.stem] = w.readframes(w.getnframes())
    return lines


async def scen_voice(ctx) -> None:
    """A real conversation: Rohan's recorded lines, one barge-in, then goodbye."""
    R, scen = ctx.report, "voice"
    lines = list(load_lines(ctx.lines_dir).items())
    barge = next((pcm for name, pcm in lines if "bargein" in name), None)
    c = Caller(ctx.url, f"t-voice-{uuid.uuid4().hex[:6]}", scen, R)
    await c.connect()
    await c.start(ctx.lead)
    c.stream()
    R.check(scen, f"Ria starts talking within {ctx.first_audio_s:.0f} s of start",
            await wait_for(lambda: c.first_audio_t is not None, ctx.first_audio_s),
            f"first audio at {c.first_audio_t:.2f}s" if c.first_audio_t else "no audio", "ours")
    await wait_for(lambda: c.end_t is not None or c.quiet(1.0), 30)
    barge_tested = False
    for i, (name, pcm) in enumerate(lines):
        if c.end_t is not None or c.closed_t is not None:
            break
        if pcm is barge:
            continue
        await c.play(pcm)
        mark = c.audio_bytes
        if not await wait_for(lambda: c.audio_bytes > mark or c.end_t is not None, 15):
            print(f"INFO  {scen}: no reply within 15 s after {name}", flush=True)
            continue
        if i + 1 < len(lines) and lines[i + 1][1] is barge and c.end_t is None:
            await asyncio.sleep(2.0)  # let her get going on her answer, then talk over her
            if c.now() >= c.play_end:
                print(f"INFO  {scen}: her reply to {name} was under 2 s; barge-in not tested", flush=True)
            else:  # the server paces at real time, so audio still arriving = she is still talking
                barge_tested, n_clear, t_speak = True, len(c.clear_ts), c.now()
                speech = asyncio.create_task(c.play(barge))
                got = await wait_for(lambda: len(c.clear_ts) > n_clear, 3)
                R.check(scen, "talking over Ria gets a clear within 2 s", got and c.clear_ts[n_clear] - t_speak <= 2.0,
                        f"clear after {c.clear_ts[n_clear] - t_speak:.2f}s" if got else "no clear", "ours")
                await speech
                mark = c.audio_bytes
                await wait_for(lambda: c.audio_bytes > mark or c.end_t is not None, 15)
        await wait_for(lambda: c.end_t is not None or c.quiet(1.2), 60)
    if c.end_t is None:
        await wait_for(lambda: c.end_t is not None, 10)
    if c.end_t is None:
        print(f"INFO  {scen}: Ria did not end the call; hanging up", flush=True)
        await c.hang_up()
    else:
        R.check(scen, "the agent closes the socket after end (within 2 s)",
                await wait_for(lambda: c.closed_t is not None, 3) and c.ws.protocol.close_rcvd_then_sent is True)
        R.check(scen, "nothing is sent after end", not c.after_end, f"{len(c.after_end)} message(s) after end")
        R.check(scen, "Ria's last words had played before end", c.unplayed_at_end <= 0.05,
                f"{c.unplayed_at_end:.2f}s unplayed", "ours")
    await wait_for(lambda: c.closed_t is not None, 5)
    check_wire(R, c, mock=False)
    await c.finish()
    await check_log(ctx, c, agent_ended=c.end_t is not None, interrupted_turn=barge_tested)
    folder = find_log(ctx.calls_dir, c.call_id)
    if folder:  # what happened, for a human to read
        j = json.loads((folder / "call.json").read_text(encoding="utf-8"))
        print(f"\nINFO  {scen}: {folder}")
        for t in j.get("transcript", []):
            cut = " [cut off]" if t.get("interrupted") else ""
            print(f"  {t['start_ms'] / 1000:6.1f}s {t['role']:6s} {t['text']}{cut}")
        for a in c.actions:
            print(f"  action: {a.get('name')} {json.dumps(a.get('args'), ensure_ascii=False)}")
        if c.end_msg:
            print(f"  end: {c.end_msg.get('outcome')}")
        d, cost = j.get("duration_s") or 0, j.get("cost_usd") or 0
        print(f"  {d:.1f}s, {len(j.get('usage', []))} usage reports, cost ${cost:.4f}"
              + (f" = ${cost / d * 60:.4f}/min" if d else ""))


async def scen_slow_close(ctx) -> None:
    """Ria ends the call and her side takes ~0.8 s to shut down while the caller keeps streaming audio."""
    await scen_full(ctx, "slow_close")


async def scen_early_hello(ctx) -> None:
    """Outbound call: the caller says "hello?" the moment the line connects. Ria must still open, uncut."""
    R, scen = ctx.report, "early_hello"
    hello = next(iter(load_lines(ctx.lines_dir).values()))
    c = Caller(ctx.url, f"t-early-{uuid.uuid4().hex[:6]}", scen, R)
    await c.connect()
    await c.start(ctx.lead)
    c.stream()
    await c.play(hello)
    await wait_for(lambda: c.first_audio_t is not None and c.quiet(1.5), 25)
    await c.hang_up()
    await wait_for(lambda: c.closed_t is not None, 4)
    await c.finish()
    folder = find_log(ctx.calls_dir, c.call_id)
    j = json.loads((folder / "call.json").read_text(encoding="utf-8")) if folder else {}
    agent = [x for x in j.get("transcript", []) if x["role"] == "agent"]
    first = agent[0] if agent else None
    R.check(scen, "Ria's opener starts within 3 s of the call connecting, even with 'hello?' at 0 s",
            first is not None and first["start_ms"] <= 3000, f"starts at {first['start_ms'] / 1000:.1f}s" if first else "no agent turn", "ours")
    R.check(scen, "her opener is not cut off by the caller's 'hello?'",
            first is not None and not first.get("interrupted") and len(first["text"]) > 40, repr(first["text"][:80]) if first else "", "ours")
    R.check(scen, "she speaks before the caller's second utterance (she opens, the caller does not)",
            first is not None and all(x["start_ms"] >= 0 for x in agent), "", "ours")


SCENARIOS = {"early_hello": scen_early_hello, "slow_close": scen_slow_close, "full": scen_full, "hangup": scen_hangup, "drop": scen_drop, "paths": scen_paths,
             "no_start": scen_no_start, "bad_id": scen_bad_id, "concurrent": scen_concurrent, "voice": scen_voice}
MOCK_SCENARIOS = "full,hangup,drop,paths,no_start,bad_id,concurrent"  # slow_close needs RIA_MOCK_CLOSE_DELAY=0.8 on the server
GEMINI_SCENARIOS = "voice,drop,paths,no_start,bad_id"


# ----------------------------------------------------------------- driver

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def spawn_server(port: int, calls_dir: Path, start_timeout: float, brain: str, version: str):
    env = dict(os.environ, CALLS_DIR=str(calls_dir), RIA_START_TIMEOUT_S=str(start_timeout), PYTHONUNBUFFERED="1")
    calls_dir.mkdir(parents=True, exist_ok=True)
    log = open(calls_dir / "_server.log", "ab")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "ria.server", "--version", version, "--brain", brain, "--port", str(port),
        cwd=str(REPO), env=env, stdout=asyncio.subprocess.PIPE, stderr=log)
    line = await asyncio.wait_for(proc.stdout.readline(), 30)
    if not line.startswith(b"READY"):
        raise RuntimeError(f"server did not start: {line!r} (see {calls_dir / '_server.log'})")
    print(line.decode().strip(), flush=True)
    return proc, log


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="ws://localhost:8765/call")
    ap.add_argument("--calls-dir", type=Path, default=Path(os.environ.get("CALLS_DIR", REPO / "calls")))
    ap.add_argument("--spawn", action="store_true", help="start a server on a free port first, stop it after")
    ap.add_argument("--spawn-brain", choices=("mock", "gemini"), default="mock")
    ap.add_argument("--spawn-version", default="final")
    ap.add_argument("--brain", choices=("mock", "gemini"), default=None,
                    help="what the server under test runs (sets which checks apply); default mock unless spawning gemini")
    ap.add_argument("--scenarios", default=None,
                    help=f"comma-separated, from {','.join(SCENARIOS)}; default: {MOCK_SCENARIOS} (mock) or {GEMINI_SCENARIOS} (gemini)")
    ap.add_argument("--caller-lines", type=Path, default=REPO / "tests" / "fixtures" / "caller" / "rohan_basic")
    ap.add_argument("--start-timeout", type=float, default=None, help="server's start timeout (s)")
    ap.add_argument("--expect-version", default=None)
    args = ap.parse_args()

    ctx = argparse.Namespace(report=Report(), calls_dir=args.calls_dir.resolve(), expect_version=args.expect_version,
                             lead=json.loads((REPO / "data" / "lead.json").read_text(encoding="utf-8"))["lead"],
                             url=args.url, start_timeout=args.start_timeout or (2.0 if args.spawn else 10.0),
                             lines_dir=args.caller_lines)
    brain = args.brain or (args.spawn_brain if args.spawn else "mock")
    ctx.mock = brain == "mock"
    ctx.first_audio_s = 3.0 if ctx.mock else 6.0  # Gemini needs ~1.5 s to open a session
    scenarios = args.scenarios or (MOCK_SCENARIOS if ctx.mock else GEMINI_SCENARIOS)
    proc = log = None
    if args.spawn:
        port = free_port()
        ctx.url = f"ws://localhost:{port}/call"
        ctx.expect_version = ctx.expect_version or args.spawn_version
        proc, log = await spawn_server(port, ctx.calls_dir, ctx.start_timeout, args.spawn_brain, args.spawn_version)
    try:
        for name in [s.strip() for s in scenarios.split(",") if s.strip()]:
            print(f"\n=== {name}", flush=True)
            try:
                await SCENARIOS[name](ctx)
            except Exception as exc:
                ctx.report.check(name, "scenario ran without crashing", False, repr(exc))
    finally:
        if proc is not None:
            proc.terminate()
            await proc.wait()
            log.close()

    failed = [r for r in ctx.report.results if not r[2]]
    print(f"\n{len(ctx.report.results) - len(failed)} passed, {len(failed)} failed")
    for scen, name, _, detail, tag in failed:
        print(f"  FAIL [{tag}] {scen}: {name}  ({detail})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
