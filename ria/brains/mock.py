"""A scripted stand-in for Gemini, for testing the protocol offline.

It "speaks" a tone at 24 kHz (Gemini Live's output rate, so the resampler is
exercised), bursts its audio faster than real time like Gemini does, stops
when the caller talks over it, and walks a fixed script that fires every
action in INTERFACE.md, including one invalid action (must be rejected) and
one repeat (must be deduplicated), then ends the call.
"""
from __future__ import annotations

import asyncio
import json
import math
import os

import numpy as np

from .base import Brain

RATE = 24000
CHUNK = 960  # 40 ms
TONE_HZ = 500.0
AMPLITUDE = 6000

DETAILS = ("send_whatsapp_details", {"package_name": "Europe for All - Summer 2027"})
PAYMENT_ARGS = {
    "package_name": "Europe for All - Summer 2027",
    "departure_date": "2027-05-16",
    "travellers": 2,
    "amount_now_inr": 206000,
    "total_trip_inr": 459000,
}

GREETING = (3.0, "Hi {name}, main Ria bol rahi hoon Thomas Cook se. Aapne abhi Paris aur Interlaken ka trip banaya tha, do minute baat kar sakte hain?")

# One step per caller turn: (actions to try, seconds of speech, text, end outcome)
SCRIPT = [
    ([DETAILS], 1.2, "Maine Europe for All ki details WhatsApp pe bhej di hain.", None),
    ([("request_callback", {"when": "2026-12-17T18:00:00+05:30", "with_human_expert": True})],
     1.0, "Kal shaam chhe baje hamare expert aapko call karenge.", None),
    ([("send_payment_link", dict(PAYMENT_ARGS, travellers="2 adults")),  # invalid: must be rejected
      ("send_payment_link", PAYMENT_ARGS),
      DETAILS],  # repeat: must be deduplicated
     1.0, "Payment link WhatsApp pe bhej diya hai.", None),
    ([("mark_do_not_call", {"reason": "Caller asked not to be called again"})],
     1.0, "Theek hai, ab aapko call nahi karenge. Bye!", "do_not_call"),
]


class MockBrain(Brain):
    models = ["mock-brain"]

    def __init__(self) -> None:
        self._vad: asyncio.Queue[str] = asyncio.Queue()
        self._speaking: asyncio.Task | None = None
        self._main: asyncio.Task | None = None
        self._turn = 0
        self._phase = 0.0
        self.action_results: list[tuple[str, dict]] = []

    def cost_usd(self, usage: list[dict]) -> float:
        return len(usage) * float(os.environ.get("RIA_MOCK_COST_PER_TURN", "0"))  # test knob: a pretend price per turn

    def log_extras(self) -> dict:
        return {"brain": "mock", "lead_chars": len(json.dumps(self.s.lead, ensure_ascii=False))}

    def limit(self, kind: str) -> None:
        """The server asks the brain to wrap up (time, cost, turns) or to check on a silent caller."""
        if kind == "idle_nudge":
            self._speak(1.0, "Hello, are you still there?")
        else:
            self._speak(1.0, "Sorry, we are out of time. Goodbye!", "no_response" if kind == "idle_end" else "max_duration")

    async def start(self, session) -> None:
        self.s = session
        name = session.lead.get("Customer first name") or "there"
        seconds, text = GREETING
        self._speak(seconds, text.format(name=name))
        self._main = asyncio.create_task(self._loop())

    def on_vad(self, kind: str, t_ms: float) -> None:
        self._vad.put_nowait(kind)

    async def _loop(self) -> None:
        while True:
            kind = await self._vad.get()
            if kind == "start":
                generating = self._speaking is not None and not self._speaking.done()
                if generating or self.s.agent_audible():
                    if generating:
                        self._speaking.cancel()
                    self.s.interrupt()
            elif kind == "end":
                self._turn += 1
                self.s.caller_text(f"(mock caller turn {self._turn})")
                if os.environ.get("RIA_MOCK_CHATTY"):  # test knob: never ends the call by itself
                    await asyncio.sleep(0.2)
                    self._speak(1.0, "Okay, tell me more.")
                    continue
                actions, seconds, text, end = SCRIPT[min(self._turn, len(SCRIPT)) - 1]
                await asyncio.sleep(0.2)  # "thinking"
                if os.environ.get("RIA_MOCK_SPAM") and self._turn == 1:  # test knob: a hostile model spamming actions
                    actions = [("send_whatsapp_details", {"package_name": f"Spam Package {i}"}) for i in range(30)] + \
                              [("request_callback", {"when": f"2026-12-{17 + i % 10}T10:00:00+05:30", "with_human_expert": True}) for i in range(10)]
                for name, args in actions:
                    self.action_results.append((name, await self.s.do_action(name, args)))
                self._speak(seconds, text, end)

    def _speak(self, seconds: float, text: str, end: str | None = None) -> None:
        self._speaking = asyncio.create_task(self._utter(seconds, text, end))

    async def _utter(self, seconds: float, text: str, end: str | None) -> None:
        n = int(seconds * RATE)
        words = text.split()
        n_chunks = math.ceil(n / CHUNK)
        said = 0
        for k, i in enumerate(range(0, n, CHUNK)):
            m = min(CHUNK, n - i)
            t = np.arange(m) / RATE
            pcm = (AMPLITUDE * np.sin(self._phase + 2 * np.pi * TONE_HZ * t)).astype(np.int16)
            self._phase = (self._phase + 2 * np.pi * TONE_HZ * m / RATE) % (2 * np.pi)
            self.s.agent_audio(pcm, RATE)
            upto = math.ceil((k + 1) / n_chunks * len(words))
            if upto > said:
                self.s.agent_text((" " if said else "") + " ".join(words[said:upto]))
                said = upto
            await asyncio.sleep(0.004)  # ~10x real time, like Gemini's bursts
        self.s.agent_turn_done()
        self.s.add_usage("mock-brain", "mock", {"promptTokenCount": 0, "responseTokenCount": 0, "totalTokenCount": 0})
        if end:
            self.s.request_end(end)

    async def close(self) -> None:
        for task in (self._main, self._speaking):
            if task is not None:
                task.cancel()
        # Test knob: a real brain takes a few hundred ms to close its upstream session. A slow close used to
        # stall the WebSocket close handshake (see tests/protocol_client.py --scenarios slow_close).
        await asyncio.sleep(float(os.environ.get("RIA_MOCK_CLOSE_DELAY", "0")))
