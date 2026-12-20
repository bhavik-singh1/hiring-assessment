"""A simulated customer: a Gemini Live session that listens to Ria and speaks back, connected to our agent's
WebSocket exactly like a phone line (16 kHz PCM both ways, streamed in real time, silence included)."""
from __future__ import annotations

import asyncio
import base64
import json
import re
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from websockets.asyncio.client import connect  # noqa: E402
from websockets.exceptions import ConnectionClosed  # noqa: E402

from ria.audio import StreamResampler  # noqa: E402

LIVE_URL = ("wss://generativelanguage.googleapis.com/ws/"
            "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")
FRAME = 640  # 20 ms of 16 kHz 16-bit audio


def persona_prompt(p: dict) -> str:
    hidden = "\n".join(f"- {h}" for h in p["hidden"])
    return (f"You are playing a customer on a real phone call. A woman called Ria from Thomas Cook India (an AI sales agent) is calling you "
            f"about a trip you made on their website.\n\nYou are: {p['who']}\nHow you speak: {p['style']}\nWhat you want: {p['goal']}\n"
            f"Hidden facts (let them out only if she asks about them naturally; never list them yourself):\n{hidden}\n"
            f"How you behave: {p['behavior']}\n\n"
            "Rules: stay in character. Speak in short spoken sentences, one or two at a time, like a real person on the phone. "
            "Never say you are an AI or a simulation. When the conversation has reached its natural end (you booked, you declined, "
            "you were refused, or you are fed up), say a short goodbye and call hang_up. Do NOT say goodbye or hang up while she is "
            "still confirming an amount, sending a link or details, or has not yet said goodbye herself: let her finish the job first, "
            "answer her last question, and only then say thanks and bye.")


class SimCaller:
    def __init__(self, persona: dict, agent_url: str, api_key: str, call_id: str, model: str = "gemini-3.1-flash-live-preview",
                 max_s: float = 170.0) -> None:
        self.p, self.url, self.key, self.call_id, self.model, self.max_s = persona, agent_url, api_key, call_id, model, max_s
        self.out = bytearray()  # what the customer is about to say (16 kHz PCM)
        self.inbuf = bytearray()  # what Ria has said and the customer has not heard yet
        self.agent_ended: str | None = None
        self.hang_requested = False
        self.said: list[str] = []
        self.heard: list[str] = []  # what the customer model heard Ria say (its own transcription)
        self.live_events: list[str] = []
        self.task_errors: list[str] = []
        self.bytes_from_agent = 0
        self.error: str | None = None
        self._resampler = StreamResampler(24000)

    async def run(self) -> dict:
        t0 = time.monotonic()
        try:
            async with connect(self.url, compression=None, max_size=None, open_timeout=10) as agent, \
                    connect(LIVE_URL, additional_headers={"x-goog-api-key": self.key}, max_size=None, open_timeout=10) as live:
                await live.send(json.dumps({"setup": {
                    "model": f"models/{self.model}",
                    "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.p["voice"]}}}},
                    "systemInstruction": {"parts": [{"text": persona_prompt(self.p)}]},
                    "tools": [{"functionDeclarations": [{"name": "hang_up", "description": "Hang up the phone. Say goodbye first.",
                                                         "parameters": {"type": "OBJECT", "properties": {"why": {"type": "STRING"}}}}]}],
                    "inputAudioTranscription": {}, "outputAudioTranscription": {}}}))
                first = json.loads(await asyncio.wait_for(live.recv(), 15))
                if "setupComplete" not in first:
                    raise RuntimeError(f"simulated customer could not start: {str(first)[:200]}")
                await agent.send(json.dumps({"type": "start", "call_id": self.call_id, "lead": self.p["lead"]}))
                await live.send(json.dumps({"clientContent": {"turns": [{"role": "user", "parts": [{"text": "(The phone has just connected. You picked it up. Say hello, the way people do.)"}]}], "turnComplete": True}}))
                tasks = [asyncio.create_task(self._guard(self._from_agent(agent, live))), asyncio.create_task(self._guard(self._from_live(live))),
                         asyncio.create_task(self._guard(self._to_agent(agent))), asyncio.create_task(self._guard(self._to_live(live)))]
                done = asyncio.create_task(self._watch(t0))
                await asyncio.wait([done], timeout=self.max_s + 10)
                for t in tasks + [done]:
                    t.cancel()
                try:
                    await agent.send(json.dumps({"type": "hangup"}))
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            self.error = repr(exc)[:300]
        return {"call_id": self.call_id, "agent_ended": self.agent_ended, "hung_up_by_customer": self.hang_requested,
                "customer_said": self.said, "customer_heard": self.heard, "task_errors": self.task_errors, "bytes_from_agent": self.bytes_from_agent, "live_events": self.live_events[:20], "error": self.error, "seconds": round(time.monotonic() - t0, 1)}

    async def _guard(self, coro) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001  # a silent task failure would look like a silent customer
            self.task_errors.append(repr(exc)[:200])

    async def _watch(self, t0: float) -> None:
        while time.monotonic() - t0 < self.max_s and self.agent_ended is None:
            if self.hang_requested and len(self.out) < FRAME:  # a partial frame is never sent: it is not "still speaking"
                await asyncio.sleep(0.8)  # let the last word finish on the line
                return
            await asyncio.sleep(0.2)

    async def _to_agent(self, agent) -> None:
        """Stream the customer's voice to Ria in real time; silence when they are not speaking."""
        nxt = time.monotonic()
        silence = bytes(FRAME)
        try:
            while True:
                if len(self.out) >= FRAME:
                    frame, del_ = bytes(self.out[:FRAME]), FRAME
                    del self.out[:del_]
                else:
                    frame = silence
                await agent.send(frame)
                nxt += 0.02
                await asyncio.sleep(max(0.0, nxt - time.monotonic()))
        except ConnectionClosed:
            pass

    async def _from_agent(self, agent, live) -> None:
        """Ria's voice: collect it here; _to_live plays it into the customer's ear in real time."""
        try:
            async for msg in agent:
                if isinstance(msg, bytes):
                    self.bytes_from_agent += len(msg)
                    self.inbuf += msg
                else:
                    m = json.loads(msg)
                    if m.get("type") == "end":
                        self.agent_ended = m.get("outcome", "end")
                        return
                    if m.get("type") == "clear":
                        self.inbuf.clear()  # she was interrupted: what she had not yet said is never heard
        except ConnectionClosed:
            pass
        self.agent_ended = self.agent_ended or "closed"

    async def _to_live(self, live) -> None:
        """The customer's ear: a continuous 16 kHz stream, silence included, so its voice-activity detector can tell when she stops."""
        nxt = time.monotonic()
        silence = bytes(1280)
        try:
            while True:
                chunk = bytes(self.inbuf[:1280]) if len(self.inbuf) >= 1280 else (bytes(self.inbuf) + silence)[:1280] if self.inbuf else silence
                del self.inbuf[:len(chunk)]
                await live.send(json.dumps({"realtimeInput": {"audio": {"data": base64.b64encode(chunk).decode(), "mimeType": "audio/pcm;rate=16000"}}}))
                nxt += 0.04
                await asyncio.sleep(max(0.0, nxt - time.monotonic()))
        except ConnectionClosed:
            pass

    async def _from_live(self, live) -> None:
        try:
            async for raw in live:
                m = json.loads(raw)
                sc = m.get("serverContent") or {}
                if sc.get("interrupted"):
                    self.out.clear()
                for part in (sc.get("modelTurn") or {}).get("parts", []):
                    inline = part.get("inlineData") or {}
                    if inline.get("data") and inline.get("mimeType", "").startswith("audio/pcm"):
                        pcm = np.frombuffer(base64.b64decode(inline["data"]), dtype="<i2")
                        self.out += self._resampler.push(pcm).astype("<i2").tobytes()
                if (sc.get("outputTranscription") or {}).get("text"):
                    self.said.append(sc["outputTranscription"]["text"])
                if (sc.get("inputTranscription") or {}).get("text"):
                    self.heard.append(sc["inputTranscription"]["text"])
                for k in ("interrupted", "turnComplete", "generationComplete"):
                    if sc.get(k):
                        self.live_events.append(k)
                if "toolCall" in m:
                    calls = m["toolCall"].get("functionCalls", [])
                    self.hang_requested = True
                    await live.send(json.dumps({"toolResponse": {"functionResponses": [{"id": c.get("id"), "name": c.get("name"), "response": {"ok": True}} for c in calls]}}))
        except ConnectionClosed:
            pass
