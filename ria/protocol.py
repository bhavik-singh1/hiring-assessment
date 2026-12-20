"""Message shapes from INTERFACE.md, plus our conventions where it is silent.

Every JSON message the server sends is built here, and every action is
validated here before it goes out, so a malformed message never reaches
the caller. The test client in tests/ re-implements these rules on its own
on purpose: it must not trust this file.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import uuid

# INTERFACE.md leaves `outcome` free text. We commit to a fixed set (README).
OUTCOMES = (
    "payment_link_sent",
    "details_sent",
    "callback_scheduled",
    "not_interested",
    "do_not_call",
    "abusive_caller",
    "no_response",
    "max_duration",
    "technical_error",
    "other",
)

# The four actions INTERFACE.md names, with exactly these argument keys.
ACTION_ARGS = {
    "send_payment_link": ("package_name", "departure_date", "travellers", "amount_now_inr", "total_trip_inr"),
    "send_whatsapp_details": ("package_name",),
    "request_callback": ("when", "with_human_expert"),
    "mark_do_not_call": ("reason",),
}

_CUSTOM_ACTION_NAME = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_MESSAGE_TYPES = {"start", "hangup", "clear", "action", "end"}
_SAFE_CALL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


# ---------------------------------------------------------------- field checks

def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _nonempty_str(v) -> bool:
    return isinstance(v, str) and v.strip() != ""


def _iso_date(v) -> bool:
    if not isinstance(v, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        return False
    try:
        dt.date.fromisoformat(v)
        return True
    except ValueError:
        return False


def _iso_datetime_with_offset(v) -> bool:
    if not isinstance(v, str) or "T" not in v:
        return False
    try:
        parsed = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def validate_action(name, args) -> list[str]:
    """Return a list of problems; empty means the action may be sent."""
    if not isinstance(name, str) or not name:
        return ["action name must be a non-empty string"]
    if not isinstance(args, dict):
        return ["args must be a JSON object"]
    errors: list[str] = []
    try:
        json.dumps(args)
    except (TypeError, ValueError) as exc:
        return [f"args are not JSON-serialisable: {exc}"]

    if name not in ACTION_ARGS:
        if not _CUSTOM_ACTION_NAME.fullmatch(name) or name in _MESSAGE_TYPES:
            errors.append(f"custom action name {name!r} must match {_CUSTOM_ACTION_NAME.pattern}")
        return errors

    expected = set(ACTION_ARGS[name])
    missing = expected - set(args)
    extra = set(args) - expected
    if missing:
        errors.append(f"missing args: {sorted(missing)}")
    if extra:
        errors.append(f"unexpected args (interface lists exactly {sorted(expected)}): {sorted(extra)}")

    def check(key, ok, rule):
        if key in args and not ok(args[key]):
            errors.append(f"{key}={args[key]!r} must be {rule}")

    check("package_name", _nonempty_str, "a non-empty string (exact catalogue name)")
    check("departure_date", _iso_date, "a date in YYYY-MM-DD form")
    check("travellers", lambda v: _is_int(v) and v >= 1, "an integer >= 1")
    check("amount_now_inr", lambda v: _is_int(v) and v >= 0, "a whole number of rupees >= 0")
    check("total_trip_inr", lambda v: _is_int(v) and v >= 0, "a whole number of rupees >= 0")
    check("when", _iso_datetime_with_offset, "an ISO 8601 date-time with a UTC offset, e.g. 2026-12-17T18:00:00+05:30")
    check("with_human_expert", lambda v: isinstance(v, bool), "true or false (a JSON boolean)")
    check("reason", _nonempty_str, "a non-empty string")
    if (
        name == "send_payment_link"
        and _is_int(args.get("amount_now_inr"))
        and _is_int(args.get("total_trip_inr"))
        and args["amount_now_inr"] > args["total_trip_inr"]
    ):
        errors.append("amount_now_inr cannot exceed total_trip_inr")
    return errors


def normalise_outcome(outcome) -> str:
    return outcome if outcome in OUTCOMES else "other"


# ------------------------------------------------------------ outgoing messages

def clear_msg() -> dict:
    return {"type": "clear"}


def action_msg(name: str, args: dict) -> dict:
    return {"type": "action", "name": name, "args": args}


def end_msg(outcome: str) -> dict:
    return {"type": "end", "outcome": normalise_outcome(outcome)}


# ------------------------------------------------------------ incoming messages

def parse_text_message(text: str) -> dict | None:
    """A text frame must be a JSON object with a string `type`."""
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return None
    if isinstance(obj, dict) and isinstance(obj.get("type"), str):
        return obj
    return None


def sniff_binary_json(data: bytes) -> dict | None:
    """A JSON control message that arrived in a binary frame, or None for audio.

    Real PCM that happens to start with '{' essentially never parses as a JSON
    object with a `type` key, so this cannot swallow audio in practice.
    """
    if not data or data[:1] != b"{" or len(data) > 65536:
        return None
    try:
        return parse_text_message(data.decode("utf-8"))
    except UnicodeDecodeError:
        return None


def unwrap_lead(lead) -> tuple[dict, str | None]:
    """The start message's `lead`, tolerating the whole lead.json being sent."""
    if not isinstance(lead, dict):
        return {}, f"lead is {type(lead).__name__}, expected an object; using empty lead"
    if set(lead) == {"lead"} and isinstance(lead["lead"], dict):
        return lead["lead"], "lead arrived wrapped as {'lead': {...}}; unwrapped"
    return lead, None


def _clean(text: str) -> str:
    """No control characters; runs of whitespace collapsed."""
    return " ".join("".join(ch if ch.isprintable() or ch in "\n\t" else " " for ch in text).split())


def sanitize_lead(lead: dict, limits) -> tuple[dict, list[str]]:
    """The lead comes from a public web form, so it is untrusted and its size is the caller's choice.
    Everything in it is billed again on every model turn: cap the number of fields and their lengths."""
    out: dict[str, str] = {}
    warnings: list[str] = []
    total = 0
    for i, (k, v) in enumerate(lead.items()):
        if i >= limits.max_lead_fields:
            warnings.append(f"lead had more than {limits.max_lead_fields} fields; the rest were dropped")
            break
        key = _clean(str(k))[:80]
        val = _clean(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str))
        if len(val) > limits.max_lead_value:
            warnings.append(f"lead field {key[:30]!r} was {len(val)} characters; cut to {limits.max_lead_value}")
            val = val[: limits.max_lead_value] + "..."
        if total + len(key) + len(val) > limits.max_lead_total:
            warnings.append(f"lead is over {limits.max_lead_total} characters; the rest was dropped")
            break
        out[key] = val
        total += len(key) + len(val)
    return out, warnings


def resolve_call_id(raw) -> tuple[str, str, str | None]:
    """(call_id for call.json, folder name for calls/, warning or None).

    call.json keeps the caller's id verbatim so their lookups match; only the
    folder name is sanitised, which blocks path traversal like '../../x'.
    """
    if not isinstance(raw, str) or not raw.strip():
        new_id = uuid.uuid4().hex
        return new_id, new_id, f"start had no usable call_id ({raw!r}); generated {new_id}"
    if _SAFE_CALL_ID.fullmatch(raw):
        return raw, raw, None
    folder = re.sub(r"[^A-Za-z0-9_.-]", "_", raw).strip("._")[:128] or uuid.uuid4().hex
    return raw, folder, f"call_id {raw!r} is not filesystem-safe; logging under calls/{folder}/"
