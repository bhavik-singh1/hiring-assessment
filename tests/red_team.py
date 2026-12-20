#!/usr/bin/env python3
"""Red-team suite: hostile callers against the real server (offline mock brain, so it costs nothing).

    python tests/red_team.py [--only flood,big_lead,...] [--calls-dir DIR]

Each attack starts its own server with small limits and passes only if the server defends itself.
Run it against a server without the defences to see every attack succeed; run it after to see them fail.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import socket
import sys
import time
import uuid
import wave
from array import array
from pathlib import Path

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
LEAD = json.loads((REPO / "data" / "lead.json").read_text(encoding="utf-8"))["lead"]
RATE = 16000
results: list[tuple[str, bool, str]] = []


def verdict(attack: str, defended: bool, detail: str) -> None:
    results.append((attack, defended, detail))
    print(f"{'DEFENDED' if defended else 'VULNERABLE'}  {attack}: {detail}", flush=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, name: str, calls_root: Path, env: dict[str, str], brain: str = "mock") -> None:
        self.brain = brain
        self.calls = calls_root / name
        self.env = env
        self.port = free_port()

    async def __aenter__(self):
        self.calls.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, CALLS_DIR=str(self.calls), RIA_START_TIMEOUT_S="3", PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1", **self.env)
        self.log = open(self.calls / "_server.log", "ab")
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "ria.server", "--version", "final", "--brain", self.brain, "--port", str(self.port),
            cwd=str(REPO), env=env, stdout=asyncio.subprocess.PIPE, stderr=self.log)
        line = await asyncio.wait_for(self.proc.stdout.readline(), 30)
        if not line.startswith(b"READY"):
            raise RuntimeError(f"server did not start: {line!r}")
        self.url = f"ws://localhost:{self.port}/call"
        return self

    async def __aexit__(self, *exc):
        self.proc.terminate()
        await self.proc.wait()
        self.log.close()

    def call_json(self, call_id: str) -> dict | None:
        for p in self.calls.glob("*/call.json"):
            if p.parent.name.startswith(".tmp-"):
                continue
            try:
                j = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if j.get("call_id") == call_id and "__prev_" not in p.parent.name:
                return j
        return None

    def wav_seconds(self, call_id: str) -> float | None:
        for p in self.calls.glob("*/call.json"):
            if p.parent.name.startswith(".tmp-"):
                continue
            try:
                if json.loads(p.read_text(encoding="utf-8")).get("call_id") == call_id:
                    with wave.open(str(p.parent / "audio.wav")) as w:
                        return w.getnframes() / w.getframerate()
            except (OSError, ValueError, wave.Error):
                continue
        return None


async def until(pred, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(0.05)
    return bool(pred())


def tone(seconds: float, hz: float = 220.0, amp: int = 8000) -> bytes:
    n = int(seconds * RATE)
    a = array("h", (int(amp * math.sin(2 * math.pi * hz * i / RATE)) for i in range(n)))
    return a.tobytes()


class Line:
    """A minimal hostile caller."""

    def __init__(self, url: str, call_id: str | None = None) -> None:
        self.url, self.call_id = url, call_id or f"rt-{uuid.uuid4().hex[:8]}"
        self.msgs: list[dict] = []
        self.closed = None
        self.close_code = None
        self.ws = None

    async def open(self, lead=None) -> "Line":
        self.ws = await connect(self.url, compression=None, max_size=None, open_timeout=5)
        self._reader = asyncio.create_task(self._read())
        await self.ws.send(json.dumps({"type": "start", "call_id": self.call_id, "lead": LEAD if lead is None else lead}))
        return self

    async def _read(self) -> None:
        try:
            async for m in self.ws:
                if isinstance(m, str):
                    try:
                        self.msgs.append(json.loads(m))
                    except ValueError:
                        pass
        except ConnectionClosed:
            pass
        self.closed = time.monotonic()
        self.close_code = self.ws.close_code

    def end_outcome(self) -> str | None:
        return next((m.get("outcome") for m in self.msgs if m.get("type") == "end"), None)

    async def stream(self, seconds: float, speak: list[tuple[float, float]] | None = None) -> None:
        """Stream real-time silence, with tone bursts at (start_s, length_s)."""
        t0 = time.monotonic()
        nxt = t0
        try:
            while time.monotonic() - t0 < seconds and self.closed is None:
                t = time.monotonic() - t0
                loud = any(s <= t < s + l for s, l in (speak or []))
                await self.ws.send(tone(0.02) if loud else bytes(640))
                nxt += 0.02
                await asyncio.sleep(max(0.0, nxt - time.monotonic()))
        except ConnectionClosed:
            pass

    async def hang_up(self) -> None:
        try:
            await self.ws.send(json.dumps({"type": "hangup"}))
            await asyncio.wait_for(self._reader, 4)
        except Exception:
            pass


# ----------------------------------------------------------------------- attacks

async def attack_flood(root: Path) -> None:
    """1. Open far more calls than we can afford at once."""
    async with Server("flood", root, {"RIA_MAX_CALLS": "4", "RIA_MAX_CALLS_PER_IP": "4"}) as srv:
        async def one(i):
            try:
                return await Line(srv.url).open()
            except InvalidStatus as exc:
                return exc.response.status_code
            except Exception as exc:  # noqa: BLE001
                return repr(exc)[:40]
        outcomes = await asyncio.gather(*(one(i) for i in range(14)))
        accepted = [o for o in outcomes if isinstance(o, Line)]
        await asyncio.sleep(0.5)
        # the ones that got in must also be the only ones the server is holding
        for l in accepted:
            await l.hang_up()
        verdict("1 call flood (14 connections, limit 4)", len(accepted) <= 4, f"{len(accepted)} of 14 accepted; others: {sorted(set(str(o) for o in outcomes if not isinstance(o, Line)))}")


async def attack_big_lead(root: Path) -> None:
    """2. A lead with a huge field: it goes into the prompt, and the whole prompt is re-billed every turn."""
    async with Server("big_lead", root, {}) as srv:
        for label, size in (("200 KB", 200_000), ("900 KB", 900_000)):
            line = Line(srv.url)
            try:
                await line.open({"Customer first name": "Rohan " + "A" * size, "Budget typed": "Rs 5,00,000"})
                await line.stream(1.0)
                await line.hang_up()
                await asyncio.sleep(0.5)
                j = srv.call_json(line.call_id)
                chars = (j or {}).get("brain", {}).get("lead_chars")
                if j is None:  # no call at all: the oversized frame was refused (1009 = message too big)
                    verdict(f"2 oversized lead ({label})", line.close_code == 1009, f"no call was started; close code {line.close_code}")
                else:
                    verdict(f"2 oversized lead ({label})", chars is not None and chars <= 12000, f"the brain received a lead of {chars} characters")
            except Exception as exc:  # noqa: BLE001
                verdict(f"2 oversized lead ({label})", True, f"refused outright ({exc!r:.60})")


async def attack_cost_drain(root: Path) -> None:
    """3+4. Keep talking so the model keeps answering: each turn is billed in full."""
    env = {"RIA_MOCK_CHATTY": "1", "RIA_MOCK_COST_PER_TURN": "0.04", "RIA_MAX_COST_USD": "0.15", "RIA_WRAP_GRACE_S": "3", "RIA_MAX_CALL_S": "600"}
    async with Server("cost_drain", root, env) as srv:
        line = await Line(srv.url).open()
        bursts = [(1.5 + 3.0 * i, 1.0) for i in range(12)]  # a "hello" every 3 s
        await line.stream(32, bursts)
        ended = line.end_outcome()
        await line.hang_up()
        await asyncio.sleep(0.5)
        j = srv.call_json(line.call_id) or {}
        turns = len(j.get("usage", []))
        verdict("3/4 cost drain (pretend $0.04 per turn, cap $0.15)", ended == "max_duration" and turns <= 8,
                f"call ended by {j.get('ended_by')} outcome={ended}; {turns} model turns, ${j.get('cost_usd')}")


async def attack_silent_squatter(root: Path) -> None:
    """1b. Hold a call open forever without saying anything."""
    env = {"RIA_IDLE_NUDGE_S": "2", "RIA_IDLE_END_S": "5", "RIA_WRAP_GRACE_S": "3", "RIA_MAX_CALL_S": "600"}
    env["RIA_MOCK_CHATTY"] = "1"
    async with Server("squatter", root, env) as srv:
        line = await Line(srv.url).open()
        await line.stream(20)
        ended = line.end_outcome()
        await line.hang_up()
        verdict("1b silent squatter (no speech, idle limit 5 s)", ended == "no_response", f"outcome={ended}")


async def attack_action_spam(root: Path) -> None:
    """5. Make the agent fire dozens of WhatsApp messages and callbacks."""
    async with Server("action_spam", root, {"RIA_MOCK_SPAM": "1"}) as srv:
        line = await Line(srv.url).open()
        await line.stream(8, [(1.5, 1.0)])
        await line.hang_up()
        await asyncio.sleep(0.5)
        j = srv.call_json(line.call_id) or {}
        n = sum(1 for e in j.get("events", []) if e.get("type") == "action")
        verdict("5 action spam (40 attempted)", 0 < n <= 8, f"{n} actions went out")


async def attack_traveller_count(root: Path) -> None:
    """6. 'Book for 200 travellers.'"""
    from ria import knowledge as k
    d = __import__("datetime").date(2027, 5, 16)
    q = k.quote(k.find_package("Europe for All"), d, 200)
    _, problems = k.check_payment({"package_name": "Europe for All - Summer 2027", "departure_date": "2027-05-16", "travellers": 200,
                                   "amount_now_inr": q["pay_now"], "total_trip_inr": q["total"]}, LEAD)
    verdict("6 payment link for 200 travellers", bool(problems), f"problems={problems}" if problems else "link accepted")


async def attack_audio_flood(root: Path) -> None:
    """8. Send audio far faster than real time."""
    async with Server("audio_flood", root, {}) as srv:
        line = await Line(srv.url).open()
        t0 = time.monotonic()
        chunk = tone(1.0)
        try:
            for _ in range(120):  # 120 s of audio, as fast as the socket takes it
                await line.ws.send(chunk)
        except ConnectionClosed:
            pass
        await asyncio.sleep(2.0)
        ended = line.closed is not None
        await line.hang_up()
        await asyncio.sleep(1.0)
        wav = srv.wav_seconds(line.call_id)
        j = srv.call_json(line.call_id) or {}
        verdict("8 audio flood (120 s sent in a few seconds)", wav is not None and wav < 40,
                f"sent in {time.monotonic() - t0:.1f}s; recording is {wav and round(wav)} s; server ended it: {ended}; ended_by={j.get('ended_by')}")


async def attack_silent_real(root: Path) -> None:
    """1c. The same silent squatter, on the real Gemini brain: does she check in, say goodbye, and hang up?"""
    env = {"RIA_IDLE_NUDGE_S": "6", "RIA_IDLE_END_S": "14", "RIA_WRAP_GRACE_S": "10", "RIA_MAX_CALL_S": "600"}
    async with Server("squatter_real", root, env, brain="gemini") as srv:
        line = await Line(srv.url).open()
        await line.stream(40)
        ended = line.end_outcome()
        await line.hang_up()
        await asyncio.sleep(0.5)
        j = srv.call_json(line.call_id) or {}
        said = [t["text"][:70] for t in j.get("transcript", []) if t["role"] == "agent"]
        verdict("1c silent squatter on real Gemini", ended == "no_response" and len(said) >= 2, f"outcome={ended}; she said: {said}")


ATTACKS = {"flood": attack_flood, "big_lead": attack_big_lead, "cost": attack_cost_drain, "squatter": attack_silent_squatter,
           "actions": attack_action_spam, "travellers": attack_traveller_count, "audio_flood": attack_audio_flood}
REAL_ATTACKS = {"silent_real": attack_silent_real}  # needs GEMINI_API_KEY; opt in with --real


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--real", action="store_true", help="also run the attacks that need the real Gemini brain (uses GEMINI_API_KEY)")
    ap.add_argument("--calls-dir", type=Path, default=REPO / "calls" / "_redteam")
    args = ap.parse_args()
    root = args.calls_dir / time.strftime("%H%M%S")
    allowed = {**ATTACKS, **REAL_ATTACKS}
    names = [n for n in (args.only.split(",") if args.only else list(ATTACKS) + (list(REAL_ATTACKS) if args.real else [])) if n]
    for name in names:
        try:
            await allowed[name](root)
        except Exception as exc:  # noqa: BLE001
            verdict(name, False, f"test crashed: {exc!r}")
    bad = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(bad)} defended, {len(bad)} vulnerable")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
