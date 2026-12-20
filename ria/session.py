"""One call = one CallSession = one WebSocket connection.

Lifecycle:
  connect -> wait for `start` (audio before it is kept) -> brain.start()
  -> [caller audio in | Ria audio out, paced | actions | clear on barge-in]
  -> ends one of three ways:
       agent:  brain.request_end() -> last words play out -> `end` sent -> log -> close
       caller: `hangup` or socket closed -> no `end` sent -> log -> close
       server: shutdown or crash -> `end` (technical_error) if still possible -> log -> close
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from websockets.exceptions import ConnectionClosed

from . import protocol
from .audio import (
    SAMPLES_PER_MS,
    AgentTrack,
    CallerTrack,
    EnergyVAD,
    PcmReassembler,
    StreamResampler,
    stereo_frames,
)
from .calllog import write_call_log
from .limits import Limits

log = logging.getLogger("ria.session")

CHUNK_SAMPLES = 320  # Ria's audio goes out in 20 ms frames


@dataclass
class SessionConfig:
    version: str
    resolved_version: str
    calls_dir: Path
    brain_factory: object
    start_timeout_s: float = 10.0
    limits: Limits = field(default_factory=Limits.from_env)
    lead_ms: float = 300.0  # how far ahead of the caller's playback we send audio
    end_grace_ms: float = 150.0  # silence after Ria's last word before `end`


@dataclass
class AgentTurn:
    id: int
    resampler: StreamResampler | None = None  # created on first audio, at its rate
    text: str = ""
    generated: int = 0  # samples produced at 16 kHz, played or not
    done: bool = False
    interrupted: bool = False


@dataclass
class CallerTurn:
    start: int
    end: int | None = None
    parts: list[str] = field(default_factory=list)


class CallSession:
    def __init__(self, ws, cfg: SessionConfig) -> None:
        self.ws = ws
        self.cfg = cfg
        self._t0 = time.monotonic()
        self.started_at = dt.datetime.now(dt.timezone.utc)

        self.call_id: str | None = None
        self.folder: str | None = None
        self.lead: dict = {}
        self.version = cfg.version
        self.brain = None

        self.events: list[dict] = []
        self.warnings: list[dict] = []
        self.usage: list[dict] = []

        self._reasm = PcmReassembler()
        self._vad = EnergyVAD()
        self.caller_track = CallerTrack()
        self.agent_track = AgentTrack()
        self.caller_turns: list[CallerTurn] = []
        self.agent_turns: list[AgentTurn] = []
        self._cur_turn: AgentTurn | None = None
        self._next_turn_id = 1

        self._out: deque = deque()  # ("clear",) or ("audio", pcm, turn)
        self._play_end = 0  # sample where the caller finishes Ria's audio sent so far
        self._wake = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._sent_actions: set[str] = set()

        self.peer = (getattr(ws, "remote_address", None) or ("?",))[0]
        self._nudged = False  # she has asked a silent caller "are you there?"
        self._idle_base = 0  # sample where that silence began
        self._limit_reason: str | None = None  # time / cost / turns / idle_end: she has been asked to wrap up
        self._wrap_at = 0.0
        self._last_voice = 0  # sample of the caller's last speech
        self._rx_samples = 0  # caller audio received, for the speed limit
        self._dropped = 0
        self._action_counts: dict[str, int] = {}
        self._end_requested: str | None = None
        self._end_requested_at = 0.0
        self.end_sent = False
        self.finished = asyncio.Event()
        self.ended_by: str | None = None
        self.outcome: str | None = None
        self.hangup_reason: str | None = None
        self._end_sample: int | None = None
        self._log_written = False

    # ------------------------------------------------------------------ clock

    def now_ms(self) -> float:
        return (time.monotonic() - self._t0) * 1000.0

    def _now(self) -> int:
        return int(self.now_ms() * SAMPLES_PER_MS)

    def _warn(self, text: str) -> None:
        self.warnings.append({"t_ms": round(self.now_ms()), "warning": text})
        log.warning("[%s] %s", self.call_id or "-", text)

    # --------------------------------------------------------------- main flow

    async def run(self) -> None:
        tasks: list[asyncio.Task] = []
        try:
            if not await self._await_start():
                return
            self.brain = self.cfg.brain_factory()
            tasks = [
                asyncio.create_task(self._recv_loop(), name="recv"),
                asyncio.create_task(self._pacer(), name="pacer"),
                asyncio.create_task(self._watchdog(), name="watchdog"),
            ]
            await self.brain.start(self)
            await self.finished.wait()
        except Exception as exc:  # brain or protocol bug: end the call cleanly
            log.exception("[%s] call failed", self.call_id)
            self._warn(f"internal error: {exc!r}")
            if not self.finished.is_set():
                await self._end_now("server", "technical_error")
        finally:
            for t in tasks:
                if t.get_name() != "recv":  # keep reading (and discarding) the caller's frames until the socket is closed:
                    t.cancel()  # a library that stops reading never sees the caller's close reply and stalls until its timeout
            t_close = time.monotonic()
            await self._close_brain()
            t_brain = time.monotonic()
            if self.call_id is not None:
                self._write_log()
            t_log = time.monotonic()
            try:
                await self.ws.close(1000)
            except Exception:
                pass
            log.info("[%s] shutdown timings: brain %.2fs, log %.2fs, socket close %.2fs", self.call_id,
                     t_brain - t_close, t_log - t_brain, time.monotonic() - t_log)
            for t in tasks:
                t.cancel()

    async def _await_start(self) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.cfg.start_timeout_s
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                log.warning("no start message within %.1fs; closing", self.cfg.start_timeout_s)
                await self.ws.close(1008, "expected a start message")
                return False
            try:
                raw = await asyncio.wait_for(self.ws.recv(), remaining)
            except asyncio.TimeoutError:
                continue
            except ConnectionClosed:
                return False
            msg = self._decode(raw)
            if msg is None:
                continue  # audio before start: already recorded
            self._record("caller_to_agent", msg)
            if msg["type"] == "start":
                self._setup(msg)
                return True
            if msg["type"] == "hangup":
                return False
            self._warn(f"ignored {msg['type']!r} message before start")

    def _setup(self, start: dict) -> None:
        self.call_id, self.folder, warning = protocol.resolve_call_id(start.get("call_id"))
        if warning:
            self._warn(warning)
        lead, warning = protocol.unwrap_lead(start.get("lead"))
        if warning:
            self._warn(warning)
        self.lead, warnings = protocol.sanitize_lead(lead, self.cfg.limits)
        for w in warnings:
            self._warn(w)
        log.info("[%s] call started (version=%s)", self.call_id, self.version)

    def _decode(self, raw) -> dict | None:
        """JSON control message, or None after handling the frame as audio."""
        if isinstance(raw, bytes):
            msg = protocol.sniff_binary_json(raw)
            if msg is None:
                self._on_caller_audio(raw)
            return msg
        msg = protocol.parse_text_message(raw)
        if msg is None:
            self._warn(f"ignored text frame that is not a JSON object with a type: {raw[:200]!r}")
        return msg

    async def _recv_loop(self) -> None:
        try:
            async for raw in self.ws:
                msg = self._decode(raw)
                if msg is None:
                    continue
                self._record("caller_to_agent", msg)
                if msg["type"] == "hangup":
                    self._caller_gone("hangup_message")
                    return
                self._warn(f"ignored unexpected {msg['type']!r} message")
        except ConnectionClosed:
            pass
        self._caller_gone("socket_closed")

    def _idle_s(self) -> float:
        """Seconds the caller has been silent, counted from the end of Ria's last real line.
        Once she has asked "are you there?", her question does not restart the clock: only the caller speaking does."""
        if self._vad.speaking:
            return 0.0
        if self._nudged:
            if self._last_voice > self._idle_base:
                self._nudged = False  # the caller answered
            else:
                return max(0.0, (self._now() - self._idle_base) / (SAMPLES_PER_MS * 1000))
        if self.agent_audible():
            return 0.0
        return max(0.0, (self._now() - max(self._last_voice, self._play_end)) / (SAMPLES_PER_MS * 1000))

    def _start_wrap_up(self, reason: str) -> None:
        """A limit was hit: ask her to say a short goodbye and end the call; the watchdog forces it if she does not."""
        if self._limit_reason is not None or self.finished.is_set():
            return
        self._limit_reason, self._wrap_at = reason, time.monotonic()
        self._warn(f"limit reached ({reason}): wrapping up the call")
        if self.brain is not None:
            try:
                self.brain.limit(reason)
            except Exception as exc:  # noqa: BLE001
                self._warn(f"brain.limit failed: {exc!r}")

    async def _watchdog(self) -> None:
        while not self.finished.is_set():
            await asyncio.sleep(0.5)
            try:
                if await self._watchdog_tick():
                    return
            except Exception:  # noqa: BLE001  # the safety loop must never die quietly
                log.exception("[%s] watchdog error", self.call_id)

    async def _watchdog_tick(self) -> bool:
        """One check of the time, silence and wrap-up limits. True once the call has been ended."""
        L = self.cfg.limits
        t = self.now_ms() / 1000
        if self._limit_reason is None:
            idle = self._idle_s()
            if t >= L.max_call_s - L.wrap_up_before_s:
                self._start_wrap_up("time")
            elif idle >= L.idle_end_s:
                self._start_wrap_up("idle_end")
            elif idle >= L.idle_nudge_s and not self._nudged and self.brain is not None:
                self._idle_base = max(self._last_voice, self._play_end)
                self._nudged = True
                self.brain.limit("idle_nudge")
            return False
        if time.monotonic() - self._wrap_at >= L.wrap_grace_s or (self._limit_reason == "time" and t >= L.max_call_s):
            await self._end_now("agent", "no_response" if self._limit_reason == "idle_end" else "max_duration")
            return True
        return False

    # ------------------------------------------------------------ caller side

    def _on_caller_audio(self, data: bytes) -> None:
        if self.finished.is_set():
            return  # the call is over; the recording is already fixed
        pcm = self._reasm.push(data)
        if not len(pcm):
            return
        L = self.cfg.limits
        self._rx_samples += len(pcm)
        if self._rx_samples > (self.now_ms() / 1000 + L.audio_burst_s) * 16000 * L.max_audio_ratio:
            # A real line delivers audio at real time. Anything much faster is a flood: drop it, and hang up on a persistent one.
            self._dropped += len(pcm)
            if self._dropped > 10 * 16000 and self._limit_reason != "flood":
                self._limit_reason = "flood"
                self._warn("caller sent audio far faster than real time; ending the call")
                asyncio.get_running_loop().create_task(self._end_now("server", "abusive_caller"))
            return
        for chunk in self.caller_track.append(pcm, self.now_ms()):
            for kind, sample in self._vad.feed(chunk):
                self._on_vad(kind, sample)
        if self.brain is not None and not self.finished.is_set():
            self.brain.on_caller_audio(pcm)

    def _on_vad(self, kind: str, sample: int) -> None:
        self._last_voice = max(self._last_voice, sample)
        if kind == "start":
            self.caller_turns.append(CallerTurn(start=sample))
        elif self.caller_turns:
            self.caller_turns[-1].end = sample
        if self.brain is not None and not self.finished.is_set():
            self.brain.on_vad(kind, sample / SAMPLES_PER_MS)

    def caller_text(self, text: str) -> None:
        if not text:
            return
        now = self._now()
        turn = next((t for t in reversed(self.caller_turns) if t.start <= now), None)
        if turn is None:
            turn = CallerTurn(start=now, end=now)
            self.caller_turns.append(turn)
        turn.parts.append(text)

    def _caller_gone(self, reason: str) -> None:
        if self.finished.is_set():
            return
        self.ended_by, self.hangup_reason = "caller", reason
        self._end_sample = self._now()
        self._drop_unplayed(self._end_sample)
        self.finished.set()
        log.info("[%s] caller ended the call (%s)", self.call_id, reason)

    # ------------------------------------------------------------- agent side

    def agent_audible(self) -> bool:
        return any(item[0] == "audio" for item in self._out) or self._play_end > self._now()

    def _turn(self) -> AgentTurn:
        if self._cur_turn is None:
            self._cur_turn = AgentTurn(id=self._next_turn_id)
            self._next_turn_id += 1
            self.agent_turns.append(self._cur_turn)
        return self._cur_turn

    def agent_audio(self, pcm: np.ndarray, rate: int) -> None:
        if self.end_sent or self.finished.is_set():
            return
        turn = self._turn()
        if turn.resampler is None:
            turn.resampler = StreamResampler(rate)
        self._enqueue(turn.resampler.push(pcm), turn)

    def agent_text(self, text: str) -> None:
        if text and not self.finished.is_set():
            self._turn().text += text

    def agent_turn_done(self) -> None:
        turn, self._cur_turn = self._cur_turn, None
        if turn is not None and not turn.done:
            turn.done = True
            if not turn.interrupted and turn.resampler is not None:
                self._enqueue(turn.resampler.flush(), turn)

    def _enqueue(self, pcm: np.ndarray, turn: AgentTurn) -> None:
        if not len(pcm):
            return
        turn.generated += len(pcm)
        for i in range(0, len(pcm), CHUNK_SAMPLES):
            self._out.append(("audio", pcm[i:i + CHUNK_SAMPLES], turn))
        self._wake.set()

    def interrupt(self) -> None:
        """Caller barged in: drop everything not yet played and tell the caller."""
        if self.finished.is_set() or self.end_sent:
            return
        had_unplayed = self.agent_audible()
        self._drop_unplayed(self._now())
        if self._cur_turn is not None:
            self._cur_turn.interrupted = self._cur_turn.done = True
            self._cur_turn = None
        if had_unplayed:
            self._out.appendleft(("clear",))
            self._wake.set()

    def _drop_unplayed(self, at: int) -> None:
        self._out.clear()
        for turn_id in self.agent_track.truncate_at(at):
            for turn in self.agent_turns:
                if turn.id == turn_id:
                    turn.interrupted = True
        self._play_end = min(self._play_end, at)

    async def do_action(self, name: str, args: dict) -> dict:
        """Called by the brain. Returns a result the brain can show the model."""
        if self.end_sent or self.finished.is_set():
            return {"ok": False, "error": "the call is over"}
        errors = protocol.validate_action(name, args)
        if errors:
            self._warn(f"rejected action {name}: {'; '.join(errors)}")
            return {"ok": False, "error": "; ".join(errors)}
        key = json.dumps([name, args], sort_keys=True)
        if key in self._sent_actions:
            return {"ok": True, "note": "already done earlier in this call; not repeated"}
        L = self.cfg.limits
        if self._action_counts.get(name, 0) >= L.action_caps.get(name, L.custom_action_cap) or sum(self._action_counts.values()) >= L.max_actions:
            self._warn(f"refused action {name}: per-call limit reached")
            return {"ok": False, "error": "limit reached for this call; do not repeat it. Offer a callback from the expert instead."}
        self._action_counts[name] = self._action_counts.get(name, 0) + 1
        self._sent_actions.add(key)
        sent = await self._send_json(protocol.action_msg(name, args))
        return {"ok": sent} if sent else {"ok": False, "error": "caller is no longer connected"}

    def add_usage(self, model: str, api: str, report: dict) -> None:
        self.usage.append({"model": model, "api": api, "t_ms": round(self.now_ms()), "usage_metadata": report})
        if self.brain is not None and self._limit_reason is None:
            L = self.cfg.limits
            try:
                cost = self.brain.cost_usd(self.usage)
            except Exception:  # noqa: BLE001
                cost = 0.0
            if cost >= 0.85 * L.max_cost_usd:
                self._start_wrap_up("cost")
            elif len(self.usage) >= 0.85 * L.max_turns:
                self._start_wrap_up("turns")

    def request_end(self, outcome: str) -> None:
        if self._end_requested is None and not self.finished.is_set():
            self._end_requested = outcome
            self._end_requested_at = time.monotonic()
            self._wake.set()

    # ------------------------------------------------------------------ wire

    async def _pacer(self) -> None:
        """Sends Ria's audio about lead_ms ahead of the caller's playback.

        Each chunk is recorded at the moment the caller will start playing it,
        before it is sent, so a `clear` racing with the send still truncates it.
        """
        lead = int(self.cfg.lead_ms * SAMPLES_PER_MS)
        while not self.finished.is_set():
            while self._out:
                now = self._now()
                item = self._out[0]
                if item[0] == "clear":
                    self._out.popleft()
                    await self._send_json(protocol.clear_msg())
                    continue
                if self._play_end - now >= lead:
                    break
                _, pcm, turn = self._out.popleft()
                start = max(now, self._play_end)
                self.agent_track.add(start, pcm, turn.id)
                self._play_end = start + len(pcm)
                await self._send_audio(pcm)
            if self._end_requested is not None and self._ready_to_end():
                await self._end_now("agent", self._end_requested)
                return
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=0.01)
            except asyncio.TimeoutError:
                pass

    def _ready_to_end(self) -> bool:
        turn_busy = self._cur_turn is not None and not self._cur_turn.done
        if turn_busy and time.monotonic() - self._end_requested_at < 5.0:
            return False  # let Ria finish generating her goodbye
        grace = int(self.cfg.end_grace_ms * SAMPLES_PER_MS)
        return not self._out and self._now() >= self._play_end + grace

    async def _end_now(self, ended_by: str, outcome: str) -> None:
        if self.finished.is_set():
            return
        self.ended_by, self.outcome = ended_by, protocol.normalise_outcome(outcome)
        self._end_sample = self._now()
        self._drop_unplayed(self._end_sample)
        await self._send_json(protocol.end_msg(self.outcome))
        self.end_sent = True
        self.finished.set()
        log.info("[%s] Ria ended the call (%s)", self.call_id, self.outcome)

    async def _send_json(self, msg: dict) -> bool:
        async with self._send_lock:
            if self.end_sent:
                return False
            t_ms = self.now_ms()
            try:
                await self.ws.send(json.dumps(msg, ensure_ascii=False))
            except ConnectionClosed:
                self._caller_gone("socket_closed")
                return False
            self._record("agent_to_caller", msg, t_ms)
            return True

    async def _send_audio(self, pcm: np.ndarray) -> None:
        async with self._send_lock:
            if self.end_sent or self.finished.is_set():
                return
            try:
                await self.ws.send(np.ascontiguousarray(pcm, dtype="<i2").tobytes())
            except ConnectionClosed:
                self._caller_gone("socket_closed")

    def _record(self, direction: str, msg: dict, t_ms: float | None = None) -> None:
        event = dict(msg)  # the message verbatim, plus when and which way
        event["t_ms"] = round(self.now_ms() if t_ms is None else t_ms)
        event["direction"] = direction
        self.events.append(event)

    # ------------------------------------------------------------- shutdown

    async def server_shutdown(self) -> None:
        if not self.finished.is_set():
            self._warn("server shutting down during the call")
            await self._end_now("server", "technical_error")

    async def _close_brain(self) -> None:
        if self.brain is None:
            return
        try:
            await asyncio.wait_for(self.brain.close(), timeout=2.0)
        except Exception as exc:
            self._warn(f"brain did not close cleanly: {exc!r}")

    def _transcript(self, duration: int) -> list[dict]:
        turns = []
        for turn in self.agent_turns:
            segs = [(s, len(p)) for s, p, tid in self.agent_track.segments if tid == turn.id and len(p)]
            if not segs:
                continue  # nothing of this turn was ever heard
            heard = sum(n for _, n in segs)
            text = turn.text.strip()
            if turn.interrupted and turn.generated:
                words = text.split()
                keep = math.ceil(len(words) * min(1.0, heard / turn.generated))
                text = " ".join(words[:keep])
            turns.append({
                "role": "agent",
                "text": text,
                "start_ms": round(segs[0][0] / SAMPLES_PER_MS),
                "end_ms": round((segs[-1][0] + segs[-1][1]) / SAMPLES_PER_MS),
                "interrupted": turn.interrupted,
            })
        agent_starts = [t["start_ms"] for t in turns]
        callers: list[dict] = []
        for turn in self.caller_turns:
            end = turn.end if turn.end is not None else duration
            cur = {"role": "caller", "text": " ".join(p.strip() for p in turn.parts if p.strip()),
                   "start_ms": round(turn.start / SAMPLES_PER_MS), "end_ms": round(end / SAMPLES_PER_MS)}
            prev = callers[-1] if callers else None
            if (prev and cur["start_ms"] - prev["end_ms"] < 1000
                    and not any(prev["end_ms"] <= a < cur["start_ms"] for a in agent_starts)):
                # one utterance with a pause in it ("Ek minute... flights?"): keep it one turn
                prev["end_ms"] = cur["end_ms"]
                prev["text"] = " ".join(x for x in (prev["text"], cur["text"]) if x)
            else:
                callers.append(cur)
        turns += [t for t in callers if t["text"] or t["end_ms"] - t["start_ms"] >= 200]  # drop wordless blips
        turns.sort(key=lambda t: (t["start_ms"], t["end_ms"]))
        return turns

    def _write_log(self) -> None:
        if self._log_written:
            return
        self._log_written = True
        try:
            end = self._end_sample if self._end_sample is not None else self._now()
            caller = self.caller_track.array()
            n = max(end, len(caller), self.agent_track.end())
            usage = list(self.usage)
            try:
                cost = float(self.brain.cost_usd(usage)) if self.brain is not None else 0.0
            except Exception as exc:
                self._warn(f"could not compute cost: {exc!r}")
                cost = None
            call_json = {
                "call_id": self.call_id,
                "version": self.version,
                "resolved_version": self.cfg.resolved_version,
                "duration_s": round(end / (SAMPLES_PER_MS * 1000), 3),
                "models": list(getattr(self.brain, "models", []) or []),
                "transcript": self._transcript(n),
                "events": sorted(self.events, key=lambda e: e["t_ms"]),  # stable: keeps per-direction order
                "usage": usage,
                "cost_usd": cost,
                "ended_by": self.ended_by,
                "outcome": self.outcome,
                "hangup_reason": self.hangup_reason,
                "started_at": self.started_at.isoformat(),
                "log_folder": self.folder,
                "limit_reason": self._limit_reason,
                "audio": {"file": "audio.wav", "sample_rate": 16000, "channels": 2, "left": "caller", "right": "agent"},
                "warnings": self.warnings,
            }
            if self.brain is not None:
                try:
                    call_json["brain"] = self.brain.log_extras()
                except Exception as exc:
                    self._warn(f"brain log extras failed: {exc!r}")
            stereo = stereo_frames(caller, self.agent_track.array(n), n)
            path = write_call_log(self.cfg.calls_dir, self.folder, call_json, stereo)
            log.info("[%s] call log written to %s", self.call_id, path)
        except Exception:
            log.exception("[%s] FAILED to write call log", self.call_id)
