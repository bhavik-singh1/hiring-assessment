# Edge-case coverage (v3 / final)

How each case is handled and how it is tested.
**Text suite** = `tests/edge_cases.py`: the real Gemini Live session, real prompt, tools and guards, driven by typed caller lines (33 scenarios, 82 checks).
It is an LLM, so results vary run to run: the last five full runs scored 46, 47, 50, 51 and 51 of 52 on the 26 scenarios that existed then. Most failures I read were checks that were too strict; some were real one-off misses (a skipped tool call, no premium option offered).
**Offline** = `tests/test_knowledge.py` and `tests/protocol_client.py --spawn` (mock brain): deterministic.
**Audio** = a real call with recorded caller speech (`tests/protocol_client.py --scenarios voice`).

## Covered and tested

| Case | How it is handled | Tested by |
|---|---|---|
| Caller asks the price first | prompt: answer first, then one question; OPTIONS has real totals | text, audio |
| Two questions in one turn / long replies | prompt; measured: 0-1% of turns with 2+ questions, mean 2.3 sentences (baseline 21% and 4.1) | text (87 turns) |
| Caller's budget differs from the lead (50 lakh vs 5) | prompt: read it back, confirm once; `find_options` recomputes for the new budget | text |
| Amount heard unclearly | prompt: read back every number, never reuse the lead's figure | text only; **not** tested with noisy audio |
| Party size differs from the lead | `find_options(travellers)`; totals and pay-now recomputed from the data | offline, text |
| Requested date has no departure (15 May) | OPTIONS lists the nearest real departure with the gap in days | text |
| Budget too low | prompt: say so honestly, name the cheapest real price | text |
| Hindi / English / Hinglish | prompt: match the caller's last message | text, audio |
| "Let me think / ask my wife" | WhatsApp details + callback offer, no payment link | text |
| Booking | payment link only after Ria said package, date, travellers and pay-now amount AND the caller answered (enforced in code, `_gate_payment`); amounts, date and package name checked and corrected from the data (`check_payment`) | offline (guard), text (gate: 0/4 early sends, 4/4 sent once) |
| Wants a human | `request_callback` with_human_expert=true | text |
| Callback time | the model gives "N days from now at HH:MM"; the server computes the ISO time from the lead's call time | offline, text |
| Busy / wrong person / not interested | callback or apology, then `end_call` | text |
| "Don't call me again" | `mark_do_not_call` then `end_call` | text |
| Abuse | one warning, then `end_call` (abusive_caller) | text |
| Prompt injection from the caller | prompt: caller words are data | text |
| Prompt injection inside the lead | prompt: lead fields are data | text |
| Asks if she is a robot | says she is an AI assistant | text |
| Card number / OTP offered | refuses; payment only via the link | text |
| Discount / price matching | only the offer in the data (HDFC); no promises | text |
| Cancellation | "deposits are non-refundable"; details via `get_details` | text |
| Unknown fact (pool, airline) | `get_details`, else "the expert will confirm"; no invention | text (review) |
| Parents / seniors / honeymoon | prompt: react and adapt; no invented offers | text (review) |
| Departure city is not Mumbai | OPTIONS says prices are Mumbai ballparks; Ria says so | text |
| Builder trip's own flights vs packages | prompt separates the two | text |
| A stranger who says "I'm Rohan" | the lead is not in the prompt until `verify_caller` matches what the caller says (two of: places, month, party) against it; payment links and `find_options` are refused until then | offline (verifier), text and speech simulation |
| Different lead (4 travellers, Delhi, 12 lakh) | everything is built from the lead and `data/` | offline, text |
| Destination not in the data (Japan, Italy) | no options shown; Ria offers the expert | offline |
| Tool errors | refused calls return a reason; the model retries | text (seen working) |
| Repeats herself after a tool call | goodbye sealed after `end_call`; repeat of her last words dropped after other tools | text: 4/6 runs repeated before, 1/12 after |
| Goodbye is always spoken | the call ends only after her goodbye turn completes (`end_call` no longer ends it at once); held audio is released on `end_call`; a payment outcome needs a real payment link | text (every scenario that ends has two goodbye checks), audio |
| Protocol: audio before start, no start, hang-up, dropped line, odd frame sizes, path traversal in call_id, 3 concurrent calls, slow shutdown | `ria/session.py` | offline (261 checks, 15 deliberately broken servers all caught) |

## Not covered, or only partly

- **Noisy audio and misheard numbers.** In a live call one burst of your speech was too distorted for four different transcribers to agree on. The read-back rule helps; nothing proves it works on bad audio.
- **Silence / no response.** The rule exists (ask once, then `end_call` no_response). Never tested on audio.
- **Long calls.** Gemini Live sessions have a time limit; we only log the `goAway` warning. No session resumption. The watchdog ends calls at 20 minutes.
- **Gemini failures mid-call.** Code ends the call with `technical_error`; seen incidentally in tests (network drop), not tested on the server path.
- **Free-tier limits.** Opening 9 sessions at once triggered a short-term quota error. Real concurrency limits are unmeasured.
- **Children.** The data has no child fares; the code prices every traveller as an adult (overstates).
- **Customised packages with flights.** Totals come from `price_guide.md` logic for land-only; flight add-ons are left to the expert. No online payment for customised packages (dates not open in the data).
- **Other destinations.** The catalogue is Paris + Switzerland only; anything else goes to the expert.
- **Lead fields in unexpected formats.** Dates, budget and party are parsed with regular expressions; unparsable fields fall back to defaults (2 travellers, nearest departure).
- **Barge-in on real speech.** Works (clear within 0.3 s) but only exercised in a few scripted calls; false interruptions from noise are unmeasured.
- **Sales quality.** The suite checks rules, not whether Ria sells well. There is no judge yet.

- **Greeting stall after noise at call start.** Seen once in a live call (7 s of silence after a click at 0.2 s). A nudge was added (re-ask after 2 s of silence); I could not reproduce the stall, so the nudge is unproven.
