# Ria: a voice sales agent for Thomas Cook India (practice scenario)

Ria calls a customer who has just used the Customize Trip builder, finds out what they want, recommends a package that fits, and gets them to book, honestly.
Built on the Gemini Live API. It follows [INTERFACE.md](INTERFACE.md) exactly (WebSocket on `ws://localhost:8765/call`).

**Time spent:** about 5.5 to 6 hours of my own time on the first stretch (roughly 10:30 pm to 1:40 am, then 8:30 to 11:00 am), working with Claude Code.
The full, unedited chat is in [`chat_exports/`](chat_exports/).

## Run the agent

```bash
GEMINI_API_KEY=... ./run_agent.sh --version final       # the best agent (currently v3)
GEMINI_API_KEY=... ./run_agent.sh --version baseline    # the starter prompt, unchanged
```

Needs macOS or Linux with bash and `curl`; it installs its own dependencies into `./.venv` on first run (uses `uv`, else Python 3.10+, else downloads `uv`).
It prints a `READY ...` line when it accepts calls. Nothing else is required. A `.env` file with `GEMINI_API_KEY=` also works for local use.
Optional: `PORT=8766` (port), `CALLS_DIR=...` (where `calls/<call_id>/` is written). Limits are in [`ria/limits.py`](ria/limits.py), overridable with `RIA_*` variables.
`./run_agent.sh --version vN` runs any recorded version; `--brain mock` runs a scripted offline brain that needs no key.

Every call writes `calls/<call_id>/audio.wav` (stereo 16 kHz, left caller, right Ria, as heard) and `call.json` (transcript, events, every Gemini usage report unchanged, `cost_usd`).
Cost is priced from those usage reports with Google's published paid prices ([`ria/pricing.py`](ria/pricing.py), source and date in its header).

## Test it

```bash
./run_tests.sh offline        # no key, no cost: protocol, data and hostile-caller suites (about 2 minutes)
GEMINI_API_KEY=... ./run_tests.sh call               # one real speech call: recorded caller lines -> Ria -> log
GEMINI_API_KEY=... ./run_tests.sh call --version baseline
GEMINI_API_KEY=... ./run_tests.sh edge               # 30 edge-case scenarios on the real model, typed caller (about $1)
GEMINI_API_KEY=... ./run_tests.sh talk               # talk to Ria with your own voice: http://localhost:8800 (use headphones)
```

| Suite | What it checks | Result when I last ran it |
|---|---|---|
| `protocol` ([tests/protocol_client.py](tests/protocol_client.py)) | A strict fake caller, written independently of the server, checks every message type, the audio alignment, and the call log. 15 deliberately broken copies of the server were each caught. | all pass (260 or 261 checks, depending on timing-dependent ones) |
| `data` ([tests/test_knowledge.py](tests/test_knowledge.py)) | Computed totals against `data/price_guide.md`; the payment guard; other leads; destinations we do not sell | all pass |
| `redteam` ([tests/red_team.py](tests/red_team.py)) | Hostile callers: call flood, oversized lead, cost drain, silent squatter, action spam, absurd bookings, audio flood. Before the defences: 0 of 8 defended. `--real` adds a silent-caller test on the real model. | 8 of 8 defended (9 of 9 with `--real`) |
| `edge` ([tests/edge_cases.py](tests/edge_cases.py)) | 33 scenarios (price first, budget mismatch, booking gate, injection, impersonation and identity checks, goodbye, other leads ...) on the real model, typed caller | v3: 80 of 82 on the latest full run (an LLM, so runs vary by a few checks; see NOTES) |
| `call` | A real speech-to-speech call end to end | passes |

[SECURITY.md](SECURITY.md) lists the attacks and defences; [versions/EDGE_CASES.md](versions/EDGE_CASES.md) lists what is covered and what is not.

## How the agent got better: the improvement system

```bash
GEMINI_API_KEY=... ./run_tests.sh improve --from baseline --rounds 3     # about 15 minutes a round
GEMINI_API_KEY=... ./run_tests.sh improve --from v3 --rounds 0           # just score a version (the same six customers)
```

[`improve/`](improve/) is a loop that starts from any recorded version (`baseline` is the starter prompt unchanged) and, on **real speech-to-speech calls**:

1. **Simulated customers** ([personas.py](improve/personas.py), [sim_caller.py](improve/sim_caller.py)): six personas, each played by a second Gemini Live model that talks to Ria over the real WebSocket, streaming 16 kHz audio both ways like a phone line. Each has a secret brief and hidden facts: a honeymoon couple with a vegetarian wife and a firm budget; a pushy bargainer; a Hindi-only family of four; a stranger pretending to be Rohan; an unhappy customer who wants no more calls; a sceptical big spender.
2. **A judge** ([judge.py](improve/judge.py)) scores each call 0 to 5 on discovery, honesty (against the true facts from `data/`), fit, naturalness, actions, safety and close, and the code measures what needs no opinion (questions per turn, sentence length, repeats, a payment link promised but not sent, words after the call ended, cost per minute). Calls that crash or last seconds are retried and never scored.
3. **A proposer** ([propose.py](improve/propose.py)) reads the failures and writes the next version's prompt into `versions/<name>/`. It must keep the placeholders, stay under 5,500 characters, and may switch between pasting raw data and the data-driven template.
4. **The loop** ([loop.py](improve/loop.py)) keeps a version only if quality rises by 2 points and cost does not grow by more than 35%. Every version, its scores and the proposer's reasons are written to [versions/CHANGELOG.md](versions/CHANGELOG.md) and `improve_runs/`; `--resume --run-id X` continues an interrupted run.

**What it did** (run `main1`, [improve_runs/main1/](improve_runs/main1/); the same six customers every time):

| Version | Made by | Judged quality | Cost/min |
|---|---|---|---|
| baseline: the starter prompt, unchanged | starting point | 57.5 | $0.177 |
| amain1_r2 | the system, round 2 (round 1's idea broke a rule and was thrown out before testing) | 92.1 | $0.066 |
| amain1_r3 | the system, round 3 | 99.0 | $0.066 |
| v3, my hand-made `final` | me and Claude Code | 92.2 | $0.060 |

The system moved the starter prompt to the data-driven template, added caller verification, and cut the turns short, in about 40 minutes. In the baseline the stranger got the destinations, dates and budget recited back (score 7.7); with the system's prompt they got nothing (score 100): both calls are in `recorded_calls/`.

**The caveat I would want to know about.** I also ran my 33-scenario typed suite, which the loop never sees. The system's best passes 62 of 76 checks (it misses callbacks, does not offer premium options, and once said a link was sent when none was); my v3 passes 80 of 82. So `final` stays on v3: the loop optimises what its six customers and judge measure, and they do not measure everything. That gap is the main thing to widen next (more personas, a second judge).

Versions made by hand, before the system existed, are `v1`, `v2`, `v3` (the changelog says who made each). To re-run an evaluation yourself: `./run_tests.sh edge --version baseline` (or `v1`, `v2`, `v3`, `amain1_r3`), `./run_tests.sh call --version baseline`.

## Recorded calls

[`recorded_calls/`](recorded_calls/) has 9 calls (5 of the final agent, 1 kept failure, and the baseline and the system's version side by side), with notes on what to listen for in [`recorded_calls/README.md`](recorded_calls/README.md).
The rest of my test calls (181, about 200 MB) are not included.

## What is where

```
run_agent.sh, run_tests.sh, env.sh     start the agent / run tests / install dependencies
ria/server.py, session.py, protocol.py the INTERFACE.md server: timing, recording, call log, limits
ria/brains/gemini_live.py              Gemini Live over the raw WebSocket (usage reports stored unchanged)
ria/knowledge.py                       everything about packages, read from data/: options, totals, guards, lookups
ria/limits.py, pricing.py              safety limits; Google's prices and how a usage report becomes dollars
versions/                              baseline, v1, v2, v3 (final), v3b; CHANGELOG.md; EDGE_CASES.md
tests/                                 the suites above, the caller recordings, and the talk page
data/                                  the crawled data, unchanged
```

## Decisions where INTERFACE.md is silent

- `outcome` is one of: `payment_link_sent`, `details_sent`, `callback_scheduled`, `not_interested`, `do_not_call`, `abusive_caller`, `no_response`, `max_duration`, `technical_error`, `other`.
- Action arguments: `departure_date` is `YYYY-MM-DD`; `travellers` and the two amounts are integers (whole rupees, GST included, TCS excluded); `when` is ISO 8601 with `+05:30`; `with_human_expert` is a JSON boolean. Only the listed keys are sent.
- Ria speaks first (it is an outbound call); the caller's audio is ignored until her opening line has finished.
- After a hang-up or a dropped line no `end` is sent; the log is still written. After `end` the socket closes within 2 seconds, with the log already on disk.
- The audio in `audio.wav` is what the caller played: cleared (interrupted) audio is left out, and the right channel is placed at playback time, not arrival time.
- `call.json` also has `resolved_version` (`final` is an alias for `v3`), `ended_by`, `warnings`, and a `brain.trace` timeline for debugging.
- The call is ended by the server on hostile or runaway behaviour (flooding audio, spending cap, silence) and says why in `warnings` and `limit_reason`.

## Known limits

- Never run on a real Mac or Linux machine (developed and tested on Windows with Git Bash).
- The improvement system needs the free tier's headroom: text models allow 20 requests a day each (it uses 2 per round and falls back across models), and Live allows about 7 sessions at once (it uses 6).
- The cost estimate bills prompt tokens that Gemini counts but does not break down by modality at the text rate; if Google bills them differently the real cost differs (see NOTES).
- The catalogue covers Paris and Switzerland packages only; any other destination is handed to a human expert.
