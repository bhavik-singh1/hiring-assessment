"""The seam between the call protocol and whatever produces Ria's voice.

A brain never touches the WebSocket. It hears the caller through the methods
below and acts only through the CallSession it is given:

    session.lead / .call_id / .version     what the call is about
    session.agent_audio(pcm, rate)         Ria speaks (any rate; resampled to 16 kHz)
    session.agent_text(text)               transcript text for what Ria is saying
    session.agent_turn_done()              Ria finished this utterance
    session.interrupt()                    caller barged in: drop unplayed audio, send `clear`
    await session.do_action(name, args)    validated, deduplicated, sent as an `action`
    session.caller_text(text)              transcript text for what the caller said
    session.add_usage(model, api, report)  a Gemini usage report, stored unchanged
    session.request_end(outcome)           end after Ria's last words have played
    session.agent_audible()                is Ria's audio still playing on the line?

The protocol layer owns timing, recording, the call log and every message on
the wire, so a brain cannot break the interface.
"""
from __future__ import annotations

import numpy as np


class Brain:
    models: list[str] = []

    async def start(self, session) -> None:
        """Called once, right after the `start` message. Begin the call."""
        raise NotImplementedError

    def on_caller_audio(self, pcm16k: np.ndarray) -> None:
        """Every chunk of caller audio (int16, 16 kHz, mono), silence included."""

    def on_vad(self, kind: str, t_ms: float) -> None:
        """Local voice detector: kind is 'start' or 'end' of caller speech."""

    async def close(self) -> None:
        """Call is over. Stop work and flush any last usage reports (kept short)."""

    def limit(self, kind: str) -> None:
        """The server hit a limit: 'time', 'cost' or 'turns' (wrap up), 'idle_nudge' (check the caller is there)
        or 'idle_end' (say goodbye, nobody is answering). Say a short line and end the call via request_end."""

    def log_extras(self) -> dict:
        """Brain-specific details for call.json (under "brain")."""
        return {}

    def cost_usd(self, usage: list[dict]) -> float:
        """Total cost of the usage reports this brain produced."""
        return 0.0
