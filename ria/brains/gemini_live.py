"""Ria's voice: one Gemini Live session per call, over the raw WebSocket protocol.

Why raw instead of the google-genai SDK: call.json must carry every usage
report unchanged. Here each usageMetadata object is stored exactly as it came
off the wire; an SDK would parse it into its own types and re-serialise it.

Flow: setup (system prompt + tools) -> a short text cue so Ria speaks first ->
caller audio streamed in 40 ms chunks -> Gemini's audio, transcripts, barge-in
(`interrupted`), tool calls and usage are handed to the CallSession.
"""
from __future__ import annotations

import asyncio
import base64
import difflib
import json
import logging
import re

import numpy as np
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .. import knowledge, limits, pricing, versions
from ..tools import DECLARATIONS, normalise_args
from .base import Brain

log = logging.getLogger("ria.gemini")

LIVE_URL = ("wss://generativelanguage.googleapis.com/ws/"
            "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")
SEND_CHUNK_BYTES = 1280  # 40 ms of 16 kHz 16-bit audio
TRACE_LIMIT = 2000


class GeminiError(RuntimeError):
    pass


class GeminiLiveBrain(Brain):
    def __init__(self, version_cfg: dict, api_key: str) -> None:
        self.cfg = version_cfg
        self._key = api_key
        self.model = version_cfg["model"]
        self.models = [self.model]
        self._ws = None
        self._audio_q: asyncio.Queue[bytes] = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []
        self._generating = False  # a model turn is in progress (its usage report is still to come)
        self._pending_outcome: str | None = None  # end_call was made; the call ends once her goodbye turn is complete
        self._greeted = False  # her first greeting has played to the end
        self._turn_cut = False
        self._last_audio_ms = 0.0
        self._payment_sent = False
        self._claim_nudges = 0
        self._verified = False  # the caller has shown they know the trip (verify_caller)
        self._verify_failures = 0
        self._dedupe_pending = False  # after a tool call: hold her next turn's first words to see if it repeats the last
        self._drop_turn = False  # the turn in progress is a repeat: its audio and text are discarded
        self._held: list[tuple] = []
        self._ref = ""  # what she said just before the tool call: a repeat starts like this
        self._new = ""  # what she has said since the tool call
        self._caller_count = 0  # caller utterances so far (typed lines in tests, transcription events on calls)
        self._cur_text = ""  # what Ria has said in the turn in progress
        self._turn_texts: list[tuple[str, int]] = []  # (what she said, caller_count when that turn finished)
        self._pay_gate: dict[tuple, str] = {}  # payment link -> "refused" -> "asked" -> "confirmed" (see _gate_payment)
        self._end_called = False  # end_call was answered: her goodbye turn is the last one we use
        self._sealed = False  # after the goodbye turn: Gemini sometimes says it all again; drop that
        self._turn_complete = asyncio.Event()
        self._trace: list[list] = []
        self.resumption_handle: str | None = None

    # -------------------------------------------------------------- lifecycle

    async def start(self, session) -> None:
        self.s = session
        setup = {"setup": {
            "model": f"models/{self.model}",
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.cfg["voice"]}}},
                # Setting this explicitly cut cost per turn by ~60%: with the default, hidden reasoning
                # tokens are carried in every turn's prompt (measured, see versions/CHANGELOG.md).
                **({"thinkingConfig": {"thinkingLevel": self.cfg["thinking_level"]}} if self.cfg.get("thinking_level") else {}),
            },
            "systemInstruction": {"parts": [{"text": versions.system_prompt(self.cfg, session.lead)}]},
            "tools": [{"functionDeclarations": DECLARATIONS}],
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
        }}
        try:
            self._ws = await connect(LIVE_URL, additional_headers={"x-goog-api-key": self._key},
                                     max_size=None, open_timeout=10, ping_interval=20, ping_timeout=20)
            await self._ws.send(json.dumps(setup))
            # The cue goes straight behind setup (measured: ~0.1 s sooner than waiting for setupComplete).
            cue = self.cfg.get("start_cue", "(The call has connected.)")
            await self._ws.send(json.dumps({"clientContent": {
                "turns": [{"role": "user", "parts": [{"text": cue}]}], "turnComplete": True}}))
            first = json.loads(await asyncio.wait_for(self._ws.recv(), 15))
        except ConnectionClosed as exc:
            raise GeminiError(f"Gemini closed the session during setup: code={exc.rcvd.code if exc.rcvd else None} "
                              f"reason={exc.rcvd.reason if exc.rcvd else ''!r}") from exc
        except (OSError, asyncio.TimeoutError) as exc:
            raise GeminiError(f"could not open a Gemini Live session: {exc!r}") from exc
        if "setupComplete" not in first:
            raise GeminiError(f"unexpected first message from Gemini: {str(first)[:300]}")
        self._note("setup_complete")
        self._tasks = [asyncio.create_task(self._receive(), name="gemini-recv"),
                       asyncio.create_task(self._send_audio(), name="gemini-send")]
        self._generating = True
        self._turn_complete.clear()

    async def inject_text(self, text: str) -> None:
        """Test hook: the caller 'says' this as typed text (tests/edge_cases.py). Not used on real calls."""
        self._generating = True
        self._turn_complete.clear()
        self._caller_spoke()
        await self._ws.send(json.dumps({"clientContent": {"turns": [{"role": "user", "parts": [{"text": text}]}],
                                                          "turnComplete": True}}))

    def limit(self, kind: str) -> None:
        cues = {
            "idle_nudge": "(The customer has been silent for a while. Ask once, briefly, if they are still there.)",
            "idle_end": "(The customer is not responding. Say a brief goodbye and call end_call with outcome no_response.)",
        }
        cue = cues.get(kind, "(This call has reached its time limit. Say a brief polite goodbye, say an expert will follow up if "
                             "they want to continue, and call end_call with outcome max_duration.)")
        asyncio.create_task(self._send_cue(cue))

    async def _send_cue(self, text: str) -> None:
        try:
            self._generating = True
            await self._ws.send(json.dumps({"clientContent": {"turns": [{"role": "user", "parts": [{"text": text}]}], "turnComplete": True}}))
        except (ConnectionClosed, AttributeError):
            pass

    def on_caller_audio(self, pcm16k: np.ndarray) -> None:
        # Outbound call: Ria opens it. Whatever the caller makes before her opener has finished ("hello?", a click,
        # breathing) is not sent to Gemini, so it cannot cut her off. After 15 s we stop waiting in any case.
        if not self._greeted and self.s.now_ms() < 15000:
            return
        self._audio_q.put_nowait(np.ascontiguousarray(pcm16k, dtype="<i2").tobytes())

    async def close(self) -> None:
        if self._generating and self._ws is not None:
            try:  # the turn in flight still owes us its usage report
                await asyncio.wait_for(self._turn_complete.wait(), 1.5)
            except asyncio.TimeoutError:
                self._note("closed_before_turn_complete")
        for t in self._tasks:
            t.cancel()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass

    def cost_usd(self, usage: list[dict]) -> float:
        return pricing.usage_cost(usage)

    def log_extras(self) -> dict:
        return {"brain": "gemini_live", "voice": self.cfg["voice"], "trace": self._trace}

    # ------------------------------------------------------------------- wire

    async def _send_audio(self) -> None:
        buf = bytearray()
        try:
            while True:
                buf += await self._audio_q.get()
                while not self._audio_q.empty():
                    buf += self._audio_q.get_nowait()
                if len(buf) < SEND_CHUNK_BYTES:
                    continue
                msg = {"realtimeInput": {"audio": {"data": base64.b64encode(bytes(buf)).decode("ascii"),
                                                   "mimeType": "audio/pcm;rate=16000"}}}
                buf.clear()
                await self._ws.send(json.dumps(msg))
        except ConnectionClosed:
            pass

    async def _receive(self) -> None:
        try:
            async for raw in self._ws:
                self._handle(json.loads(raw))
        except ConnectionClosed as exc:
            reason = exc.rcvd.reason if exc.rcvd else ""
            self._note("gemini_closed", f"{exc.rcvd.code if exc.rcvd else None} {reason}"[:200])
            log.warning("[%s] Gemini closed the session: %s", self.s.call_id, reason)
            if not self.s.finished.is_set():
                self.s.request_end("technical_error")
        except Exception:
            log.exception("[%s] Gemini receive loop failed", self.s.call_id)
            self.s.request_end("technical_error")

    def _handle(self, msg: dict) -> None:
        if "usageMetadata" in msg:
            self.s.add_usage(self.model, "live", msg["usageMetadata"])  # stored unchanged
            self._note("usage", msg["usageMetadata"].get("totalTokenCount"))
        sc = msg.get("serverContent")
        if sc and self._sealed:
            if sc.get("turnComplete"):
                self._generating = False
                self._turn_complete.set()
            return  # a repeat of the goodbye after end_call: usage was kept above, audio and text are not
        if sc:
            if sc.get("interrupted"):
                self._turn_cut = True  # the turn that is about to complete was cut off
                self._note("interrupted")
                self._held.clear()
                self._dedupe_pending = self._drop_turn = False
                self.s.interrupt()
            for part in (sc.get("modelTurn") or {}).get("parts", []):
                if part.get("thought"):
                    continue  # some models stream their reasoning as text: never spoken
                inline = part.get("inlineData") or {}
                if inline.get("mimeType", "").startswith("audio/pcm") and inline.get("data"):
                    rate = int((re.search(r"rate=(\d+)", inline["mimeType"]) or [0, 24000])[1])
                    pcm = np.frombuffer(base64.b64decode(inline["data"]), dtype="<i2")
                    self._generating = True
                    self._turn_complete.clear()
                    self._last_audio_ms = self.s.now_ms()
                    self._note("audio", round(len(pcm) / rate * 1000))
                    self._emit(("a", pcm, rate))
            if (sc.get("outputTranscription") or {}).get("text"):
                self._cur_text += sc["outputTranscription"]["text"]
                if self._dedupe_pending:
                    self._new += sc["outputTranscription"]["text"]
                self._note("agent_text")
                self._emit(("t", sc["outputTranscription"]["text"]))
            if (sc.get("inputTranscription") or {}).get("text"):
                self._caller_spoke()
                self._note("caller_text")
                self.s.caller_text(sc["inputTranscription"]["text"])
            if sc.get("turnComplete"):
                self._note("turn_complete")
                self._generating = False
                self._turn_complete.set()
                if self._dedupe_pending:
                    self._decide_repeat(force=True)
                if not self._greeted and not self._turn_cut:
                    self._greeted = True
                self._turn_cut = False
                if self._end_called and self._pending_outcome is not None:
                    self._fire_end()  # her goodbye turn is complete: now the call can end
                self.s.agent_turn_done()  # harmless if nothing of this turn was ever passed on
                kept = self._cur_text[: len(self._cur_text) - len(self._new)] if self._drop_turn else self._cur_text
                if kept.strip():
                    self._turn_texts.append((kept, self._caller_count))
                self._check_link_claim(kept)
                self._drop_turn = False
                self._cur_text = self._new = ""
                for key, state in self._pay_gate.items():
                    if state == "refused":  # she has now said the amounts aloud; the next thing the caller says is the answer
                        self._pay_gate[key] = "asked"
                if self._end_called:
                    self._sealed = True
        if "toolCall" in msg:
            calls = msg["toolCall"].get("functionCalls", [])
            self._note("tool_call", ",".join(c.get("name", "?") for c in calls))
            asyncio.create_task(self._run_tools(calls))
        if "toolCallCancellation" in msg:
            self._note("tool_call_cancelled")
        if "goAway" in msg:
            self._note("go_away", str(msg["goAway"].get("timeLeft")))
            log.warning("[%s] Gemini will close the session soon: %s", self.s.call_id, msg["goAway"])
        if "sessionResumptionUpdate" in msg:
            self.resumption_handle = msg["sessionResumptionUpdate"].get("newHandle") or self.resumption_handle

    async def _run_tools(self, calls: list[dict]) -> None:
        try:
            await self._answer_tools(calls)
        except Exception:
            log.exception("[%s] tool call failed", self.s.call_id)

    async def _answer_tools(self, calls: list[dict]) -> None:
        responses = []
        for call in calls:
            name, args = call.get("name", ""), normalise_args(call.get("args") or {})
            if name == "end_call" and not self._payment_sent and self._talked_of_a_link():
                result = {"ok": False, "error": "You told the customer a payment link is on its way, but send_payment_link has not run. "
                                                "Call send_payment_link now (they already agreed), or tell them honestly that it is not being sent. Then end the call."}
            elif name == "end_call" and args.get("outcome") == "payment_link_sent" and not self._payment_sent:
                result = {"ok": False, "error": "No payment link has been sent. If the customer agreed to book, call send_payment_link now; "
                                                "otherwise end_call with an outcome that is true. Never tell the customer a link was sent unless the tool returned ok."}
            elif name == "end_call":
                self._pending_outcome = args.get("outcome", "other")
                self._release_held()  # never hold back her goodbye
                asyncio.create_task(self._end_fallback())
                result = {"ok": True, "note": "Say a short goodbye now if you have not already. The line closes when you finish."}
            elif name == "verify_caller":
                result = knowledge.verify_caller(args, self.s.lead)
                if result["verified"]:
                    self._verified = True
                    if knowledge.needs_verification(self.s.lead):
                        result["their_lead_and_options"] = versions.lead_dossier(self.s.lead)  # released only now
                elif not result.get("need_more"):
                    self._verify_failures += 1
                    if self._verify_failures >= 3:
                        result["message"] = "Failed three times. Say nothing more about the trip, offer a callback to the person who built it, then end_call."
                result = {"ok": True, **result}
            elif name == "find_options" and not self._verified and knowledge.needs_verification(self.s.lead):
                result = {"ok": False, "error": "Not available until the caller is verified. Ask which places, month and how many are travelling, then call verify_caller."}
            elif name == "find_options" and isinstance(args.get("travellers"), (int, float)) and args["travellers"] > limits.current().max_travellers:
                result = {"ok": False, "error": f"parties of more than {limits.current().max_travellers} are handled by a human expert: use request_callback with with_human_expert=true"}
            elif name == "find_options":
                result = {"ok": True, "text": knowledge.render_options(self.s.lead, {
                    "travellers": args.get("travellers"), "budget_inr": args.get("budget_inr"), "start_date": args.get("start_date")})}
            elif name == "get_details":
                text = knowledge.get_details(args.get("package_name"), args.get("topic", ""))
                result = {"ok": True, "text": text} if text else {"ok": False, "error": "the data does not say; the expert will confirm"}
            else:
                problems = []
                if name == "request_callback":  # the model has no clock: we compute the timestamp from the lead's call time
                    args, problems = knowledge.resolve_callback(args, self.s.lead)
                if name == "send_payment_link" and not self._verified and knowledge.needs_verification(self.s.lead):
                    problems = ["The caller has not shown they are the person who built the trip. Ask them which places, month and how many "
                                "are travelling (do not say them yourself), then call verify_caller. No booking until it says verified."]
                elif name == "send_payment_link":  # amounts and dates must match the data, not the model's memory
                    args, problems = knowledge.check_payment(args, self.s.lead)
                    problems = problems or self._gate_payment(args)
                result = {"ok": False, "error": "; ".join(problems)} if problems else await self.s.do_action(name, args)
                if name == "send_payment_link" and result.get("ok"):
                    self._payment_sent = True
            self._note("tool_result", f"{name}:{'ok' if result.get('ok') else result.get('error', 'failed')}"[:200])
            responses.append({"id": call.get("id"), "name": name, "response": result})
        try:
            await self._ws.send(json.dumps({"toolResponse": {"functionResponses": responses}}))
            if any(c.get("name") == "end_call" for c in calls):
                self._end_called = True  # the next turn to complete is her goodbye; seal after it
            else:
                self._dedupe_pending = True  # Gemini often says the same thing again after a tool call
                self._ref = self._cur_text or (self._turn_texts[-1][0] if self._turn_texts else "")
                self._new = ""
        except ConnectionClosed:
            pass

    def _fire_end(self) -> None:
        outcome, self._pending_outcome = self._pending_outcome, None
        if outcome is not None:
            self.s.request_end(outcome)

    async def _end_fallback(self) -> None:
        await asyncio.sleep(8.0)  # if Gemini never completes the goodbye turn, still end the call
        self._fire_end()

    def _release_held(self) -> None:
        self._dedupe_pending = False
        held, self._held = self._held, []
        for it in held:
            self.s.agent_audio(it[1], it[2]) if it[0] == "a" else self.s.agent_text(it[1])

    def _emit(self, item: tuple) -> None:
        """Pass Ria's audio/text on to the call, unless it is a repeat of what she just said."""
        if self._drop_turn:
            return
        if self._dedupe_pending:
            self._held.append(item)
            if item[0] == "t":
                self._decide_repeat()
            return
        self.s.agent_audio(item[1], item[2]) if item[0] == "a" else self.s.agent_text(item[1])

    def _decide_repeat(self, force: bool = False) -> None:
        if len(self._new) < 30 and not force:
            return
        self._dedupe_pending = False
        norm = lambda t: re.sub(r"[^a-z0-9\u0900-\u097f]+", " ", t.lower()).strip()[:40]
        if self._ref and self._new and difflib.SequenceMatcher(None, norm(self._new), norm(self._ref)).ratio() >= 0.8:
            self._drop_turn = True
            self._held.clear()
            self._note("dropped_repeat", self._new[:40])
            return
        held, self._held = self._held, []
        for it in held:
            self.s.agent_audio(it[1], it[2]) if it[0] == "a" else self.s.agent_text(it[1])

    def _caller_spoke(self) -> None:
        self._caller_count += 1
        for key, state in self._pay_gate.items():
            if state == "asked":
                self._pay_gate[key] = "confirmed"

    _LINK_TALK = re.compile(r"payment\s*link|pay\s*link|link\s*(bhej|send|sent)|(bhej|send|sent).{0,25}link|पेमेंट\s*लिंक|लिंक\s*(भेज|भेजा|भेज)|भेज.{0,20}लिंक", re.I)

    def _check_link_claim(self, said: str) -> None:
        """She just said a payment link is on its way. If send_payment_link has not run, tell her now: the caller
        may hang up before she ends the call, and a customer must never be told "sent" when nothing was."""
        if self._payment_sent or self._end_called or self._claim_nudges >= 2:
            return
        if any(self._LINK_TALK.search(s) and "?" not in s for s in re.split(r"(?<=[.!।])\s+", said)):
            self._claim_nudges += 1
            self._note("link_claim_without_link")
            asyncio.create_task(self._send_cue("(You said a payment link is on its way, but send_payment_link has not run. If the customer agreed "
                                               "to book, call it now. If not, correct yourself and say nothing has been sent.)"))

    def _talked_of_a_link(self) -> bool:
        """Did her last couple of turns say a payment link is being or has been sent?"""
        recent = " ".join([t for t, _ in self._turn_texts[-2:]] + [self._cur_text])
        # an offer or a question ("shall I send the link?") is not a promise
        sentences = re.split(r"(?<=[.!।])\s+", recent)
        return any(self._LINK_TALK.search(s) and "?" not in s for s in sentences)

    def _gate_payment(self, args: dict) -> list[str]:
        """A payment link goes out only after Ria has said the amounts and the caller has answered.
        The prompt says so too, but this does not depend on the model remembering."""
        key = (args.get("package_name"), args.get("departure_date"), args.get("travellers"))
        state = self._pay_gate.get(key)
        if state == "confirmed":
            return []
        figure = knowledge.lakh(args["amount_now_inr"]).replace(" lakh", "")  # "2.06": how she says it aloud
        for text, count in reversed(self._turn_texts):
            if figure in text or knowledge.inr(args["amount_now_inr"]) in text:  # she read the amount out earlier...
                if self._caller_count > count:  # ...and the caller has spoken since
                    return []
                break
        if state is None:
            self._pay_gate[key] = "refused"
        return ["NOT SENT YET. First tell the customer the package, date, number of travellers and the pay-now amount, "
                "then wait for their yes. Only after they answer, call send_payment_link again."]

    def _note(self, kind: str, detail=None) -> None:
        """Compact timeline for debugging latency; consecutive audio chunks are merged."""
        t = round(self.s.now_ms())  # ms since the call connected, like everything in call.json
        if kind == "audio" and self._trace and self._trace[-1][1] == "audio":
            self._trace[-1][2] += detail
            return
        if len(self._trace) < TRACE_LIMIT:
            self._trace.append([t, kind, detail])
