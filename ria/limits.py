"""Every limit that protects the server and the bill from a hostile or broken caller, in one place.
Each can be changed with an environment variable (RIA_...); the defaults are what we run in production."""
from __future__ import annotations

import functools
import os
from dataclasses import dataclass, field


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


@dataclass(frozen=True)
class Limits:
    max_calls: int = 30                 # calls at once, whole server
    max_calls_per_ip: int = 20          # calls at once from one address
    max_call_s: float = 900.0           # hard stop; she wraps up wrap_up_before_s earlier
    wrap_up_before_s: float = 90.0
    wrap_grace_s: float = 12.0          # after asking her to wrap up, force the end this much later
    max_cost_usd: float = 1.0           # per call; she wraps up at 85%. A normal 3-minute call costs about $0.25
    max_turns: int = 150                # model turns per call
    idle_nudge_s: float = 20.0          # caller silent this long: she asks once if they are there
    idle_end_s: float = 45.0            # ... and this long: she says goodbye and the call ends
    max_audio_ratio: float = 1.5        # caller audio faster than this multiple of real time is dropped
    audio_burst_s: float = 3.0          # allowance for network bursts
    max_travellers: int = 12            # larger parties go to a human expert
    max_lead_fields: int = 40
    max_lead_value: int = 2000          # characters per lead field
    max_lead_total: int = 9000          # characters in the whole lead
    max_actions: int = 8                # actions per call, all kinds
    custom_action_cap: int = 5
    action_caps: dict = field(default_factory=lambda: {"send_payment_link": 2, "send_whatsapp_details": 3,
                                                       "request_callback": 2, "mark_do_not_call": 1})

    @classmethod
    def from_env(cls) -> "Limits":
        d = cls()
        return cls(
            max_calls=int(_f("RIA_MAX_CALLS", d.max_calls)), max_calls_per_ip=int(_f("RIA_MAX_CALLS_PER_IP", d.max_calls_per_ip)),
            max_call_s=_f("RIA_MAX_CALL_S", d.max_call_s), wrap_up_before_s=_f("RIA_WRAP_UP_BEFORE_S", d.wrap_up_before_s),
            wrap_grace_s=_f("RIA_WRAP_GRACE_S", d.wrap_grace_s), max_cost_usd=_f("RIA_MAX_COST_USD", d.max_cost_usd),
            max_turns=int(_f("RIA_MAX_TURNS", d.max_turns)), idle_nudge_s=_f("RIA_IDLE_NUDGE_S", d.idle_nudge_s),
            idle_end_s=_f("RIA_IDLE_END_S", d.idle_end_s), max_audio_ratio=_f("RIA_MAX_AUDIO_RATIO", d.max_audio_ratio),
            audio_burst_s=_f("RIA_AUDIO_BURST_S", d.audio_burst_s), max_travellers=int(_f("RIA_MAX_TRAVELLERS", d.max_travellers)),
            max_lead_fields=int(_f("RIA_MAX_LEAD_FIELDS", d.max_lead_fields)), max_lead_value=int(_f("RIA_MAX_LEAD_VALUE", d.max_lead_value)),
            max_lead_total=int(_f("RIA_MAX_LEAD_TOTAL", d.max_lead_total)), max_actions=int(_f("RIA_MAX_ACTIONS", d.max_actions)),
        )


@functools.lru_cache(maxsize=1)
def current() -> Limits:
    return Limits.from_env()
