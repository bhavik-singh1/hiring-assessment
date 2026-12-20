"""Google's published paid prices, and how one usage report becomes dollars.

Source: https://aistudio.google.com/docs/pricing (ai.google.dev/gemini-api/docs/pricing
redirects there), Standard paid tier, read 2026-12-20. USD per 1M tokens.

How a report is priced, so anyone can recompute cost_usd from call.json:
  input   every promptTokensDetails entry at its modality's input price;
          promptTokenCount minus what the details cover, at the TEXT input price
          (on the Live models these uncovered tokens are the model's own
          instructions and tool definitions: text);
  output  every responseTokensDetails entry at its modality's output price;
          responseTokenCount minus what the details cover, at the TEXT output price;
          thoughtsTokenCount at the TEXT output price (Google bills thinking as output);
  tools   toolUsePromptTokenCount at the TEXT input price.
Live sends one report per model turn, and each report counts that turn's full
context, so a call's cost is the sum over all its reports.
Check: the AUDIO tokens in responseTokensDetails match the audio Ria actually
spoke (about 25 tokens per second), so uncovered output tokens are not audio.
"""
from __future__ import annotations

_LIVE_3 = {"in": {"TEXT": 0.75, "AUDIO": 3.00, "IMAGE": 1.00, "VIDEO": 1.00},
           "out": {"TEXT": 4.50, "AUDIO": 12.00}}

PRICES: dict[str, dict] = {
    "gemini-4-live": _LIVE_3,
    "gemini-3.8-live": _LIVE_3,
    "gemini-3.8-live-extended-thinking": _LIVE_3,
    "gemini-3.1-flash-live-preview": _LIVE_3,
    "gemini-2.5-flash-native-audio-preview-12-2025": {
        "in": {"TEXT": 0.50, "AUDIO": 3.00, "IMAGE": 3.00, "VIDEO": 3.00},
        "out": {"TEXT": 2.00, "AUDIO": 12.00},
    },
}
PRICES_SOURCE = "https://aistudio.google.com/docs/pricing (Standard paid tier, read 2026-12-20)"


def _priced(total: int, details, table: dict) -> float:
    covered, dollars = 0, 0.0
    for d in details or []:
        n = int(d.get("tokenCount", 0))
        covered += n
        dollars += n * table.get(d.get("modality"), table["TEXT"])
    return dollars + max(0, int(total or 0) - covered) * table["TEXT"]


def report_cost(model: str, u: dict) -> float:
    """USD for one usage report. Unknown model: KeyError (never guess a price)."""
    p = PRICES[model]
    micro = _priced(u.get("promptTokenCount", 0), u.get("promptTokensDetails"), p["in"])
    micro += _priced(u.get("responseTokenCount", u.get("candidatesTokenCount", 0)),
                     u.get("responseTokensDetails", u.get("candidatesTokensDetails")), p["out"])
    micro += int(u.get("thoughtsTokenCount", 0)) * p["out"]["TEXT"]
    micro += _priced(u.get("toolUsePromptTokenCount", 0), u.get("toolUsePromptTokensDetails"), p["in"])
    return micro / 1_000_000


def usage_cost(usage: list[dict]) -> float:
    """Sum over a call's usage entries ({model, api, t_ms, usage_metadata})."""
    return sum(report_cost(e["model"], e["usage_metadata"]) for e in usage)
