# Interface

This is the only fixed part of the assignment. Our automated callers connect to your agent through it, so follow it exactly.

## Starting the agent
```bash
GEMINI_API_KEY=... ./run_agent.sh --version final       # your best agent
GEMINI_API_KEY=... ./run_agent.sh --version baseline    # the starter prompt, unchanged
```
- It runs on macOS or Linux and installs its own dependencies.
- It listens on `ws://localhost:8765/call`: one call per WebSocket connection, several calls at once allowed.
- We provide `GEMINI_API_KEY`. Anything else it needs, document it in your README.

## The call (WebSocket)
**Audio:** binary frames, raw PCM 16-bit little-endian, mono, 16 kHz, in both directions.

**Caller → agent**
| Message | Meaning |
|---|---|
| `{"type": "start", "call_id": "abc123", "lead": { ... }}` | First message. `lead` has the shape of the `lead` object in `data/lead.json`; we may use other leads of the same shape. |
| binary audio | The caller's line, streamed in real time for the whole call, silence included |
| `{"type": "hangup"}` | The caller hung up |

**Agent → caller**
| Message | Meaning |
|---|---|
| binary audio | Ria's voice. It may be sent faster than real time; the caller plays it in real time. |
| `{"type": "clear"}` | Drop Ria's audio that hasn't played yet, e.g. when the caller interrupts |
| `{"type": "action", "name": "...", "args": { ... }}` | Ria did something on the customer's behalf (see below) |
| `{"type": "end", "outcome": "..."}` | Ria ended the call. The agent then closes the socket. |

**Actions.** Whenever Ria does one of these things, send the event with these names and arguments:

| `name` | `args` |
|---|---|
| `send_payment_link` | `package_name`, `departure_date`, `travellers`, `amount_now_inr`, `total_trip_inr` |
| `send_whatsapp_details` | `package_name` |
| `request_callback` | `when`, `with_human_expert` (true/false) |
| `mark_do_not_call` | `reason` |

Ria can do other things too; give them any names you like.

## The call log
For every call, write `calls/<call_id>/` containing:
- `audio.wav`: stereo, 16 kHz, left = caller, right = Ria, as heard on the line, aligned from the moment the call connected.
- `call.json` with at least:
  - `call_id`, `version`, `duration_s`, `models`;
  - `transcript`: each turn with `role` (`agent` or `caller`), `text`, `start_ms`, `end_ms`;
  - `events`: every message sent above;
  - `usage`: **every** usage report from **every** Gemini API call made during the call, copied unchanged;
  - `cost_usd`: your total for the call.

We recompute cost from `usage` ourselves, so a missing or edited report counts as a wrong cost.
