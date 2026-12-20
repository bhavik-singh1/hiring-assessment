# Version record

| Version | Made by | What changed | Why (evidence) | Cost/min | Quality |
|---|---|---|---|---|---|
| baseline | starting point | `starter_prompt.md` unchanged + lead + all `data/` files pasted in (69k chars) | the brief's starting point | $0.21-0.22 (2 scripted calls) | wrong budget claim, said builder had no flights, repeated herself after a tool call, never hung up |
| v1 | human + Claude | hand-written 4.4k-char prompt: persona, honesty rules, 4-option table, money rules, tool rules, safety | cost: 85% of baseline spend was the 21k-token data dump re-billed every turn | $0.057 (1 live call, 54 s) | dodged the price question, 2 questions in one turn, English to a Hindi speaker, missed a 50-lakh vs 5-lakh budget, long opening, said "bhai" |
| v2 | human + Claude | edge-case prompt (4.7k chars): answer first, one question, mirror language, budget cross-check, premium options, AI disclosure, silence, human hand-off, do-not-call, abuse, injection | the five v1 problems above, plus likely edge cases | $0.080-0.083 (3 scripted calls, 71-84 s) | one question per turn; mirrors language; exact package names (a code normaliser also maps short names); still opens in English and sometimes skips the ballpark price. Found by testing v2: WhatsApp action used a short package name, fixed in prompt + code |
| v3 | human + Claude | nothing typed in by hand: generic 3.9k-char template; OPTIONS, MONEY and the date are built from `data/` for each lead (`ria/knowledge.py`); tools `get_details` and `find_options`; payment links checked and corrected against the data; payment confirmation gate; callback times computed by the server; goodbye sealed, repeats dropped; amounts spoken in lakh | live call 3 on v2: stalled on the price, anchored on the lead's 5 lakh, never heard a 10-lakh budget, invented "less tiring flights", sent a link without stating the amount | $0.078-0.098/min (5 scripted audio calls, 77-110 s) | text suite 46-52 of 52 (baseline 42/48, v2 43/48 on the shared 25 scenarios); 2.3 sentences per turn and 0% double questions (baseline 4.1 and 21%) |
| v3b | human + Claude | v3 on gemini-3.1-flash-live-preview | no hidden thinking tokens: half the prompt tokens, suite cost $0.51 vs $0.99 | not run on audio; suite $0.021/scenario vs $0.039 | 43 of 48: prints tool syntax as speech, garbles words, drifts off topic. Not used. |
| amain1_r2 | improvement system (run main1) | Switched to 'knowledge' builder with required {{NOW}}, {{LEAD}}, {{OPTIONS}}, and {{MONEY}} placeholders to drastically lower cost per turn.; Added strict verification rule: greet generically, ask destination/month/party size, call verify_caller, and never reveal lead details or address by name until verified.; Enforced short turns (1-2 brief sente | from baseline (quality 57.5); problems seen: Failed to discover it was a honeymoon or that the wife is vegetarian. | Hallucinated non-existent discounts ('Kuch packages mein toh 15% tak off chal raha hai'). | Recommended Swiss French Delight which totals ~10.96 lakh for 4 travellers, exceeding the customer's 8 lakh budget. | Leaked all lead de | $0.066 | 92.1 vs 57.5: ACCEPTED |
| amain1_r3 | improvement system (run main1) | Clarified verification state transition: once verify_caller succeeds, immediately use the customer's verified name from {{LEAD}} and stop re-verifying.; Instructed agent to match the customer's conversational Hindi/Hinglish fluidly without awkward formal English injections.; Emphasized single-minded execution of send_payment_link: read exact amount | from amain1_r2 (quality 92.1); problems seen: Agent got slightly confused about sending the payment link, saying 'Actually, wait, maine abhi tak link nahi bheja hai' before finally sending it. | Agent initially addressed the customer as Rohan instead of Sandeep ('Rohan ji, verify karne ke liye shukriya!'). | Agent repeatedly triggered unnecessa | $0.066 | 99.0 vs 92.1: ACCEPTED |

`final` -> v3 (versions/aliases.json).

## Improvement run `main1` (made by the system, not by hand)

`python -m improve --from baseline --rounds 3`: six speech-to-speech simulated customers (a second Gemini Live model, with secret briefs) phone the version, a judge scores every call, a proposer writes the next prompt. Results are in [`improve_runs/main1/`](../improve_runs/main1/).

| version | judged quality (0-100, same six customers) | cost/min | decision |
|---|---|---|---|
| baseline (starter prompt) | 57.5 | $0.177 | starting point |
| amain1_r2 (system) | 92.1 | $0.066 | accepted |
| amain1_r3 (system) | 99.0 | $0.066 | accepted |
| v3 (mine, scored the same way afterwards) | 92.2 | $0.060 | for comparison |

**Independent check, which the loop never saw** (my 33 typed edge-case scenarios, `tests/edge_cases.py`): v3 passes 80 of 82 checks; the system's best, amain1_r3, passes 62 of 76. It misses callbacks, does not offer premium options for a big budget, and once told a customer a payment link was on its way when none had been sent.
So the system reliably took the starter prompt from 57.5 to the level of careful hand-work within two rounds, and halved the prompt, but the six customers and the judge do not test everything: the loop optimises what they measure. `final` stays on v3.


## What was tried for cost, and the result

| Idea | Result |
|---|---|
| Explicit `thinkingLevel` on gemini-4-live | Prompt tokens per turn fall from 6-10k to 2-2.8k (-63% cost), **but the model then never emits tool calls** (says "connecting you" and nothing happens). Unusable. |
| `thinkingBudget: 0` | Rejected by the model. |
| gemini-3.1-flash-live-preview (v3b) | -48% suite cost, quality 43/48. Needs prompt work before it can replace v3. |
| gemini-2.5-flash-native-audio | Cheapest text prices, but its tool call did not fire in the probe. |
| gemini-3.8-live | More expensive than gemini-4-live (6.5-8k prompt tokens per turn). |
| Shorter prompt | Small effect: about 1 prompt token in 3 is the 1,050-token fixed overhead plus hidden doubling; cutting 1k characters saves about 2%. |
| Silent tool responses (`scheduling: SILENT`) | No effect on repeats. |
| Shorter tool descriptions | 56 tokens. |

Where a v3 minute goes (a 71 s v2 call, the same shape as v3): about 43% prompt tokens Gemini counts but does not break down (priced as text, see `ria/pricing.py`), 22% caller audio re-sent each turn, 17% text prompt, 14% Ria's speech, 3% thinking.
Each model turn re-bills the whole context, and a call has about 6-7 turns a minute.

Infrastructure that applies to every version: opening cue sent straight after setup (~0.1 s); test page plays Ria as one stream; socket-close stall fixed (the server now keeps reading the caller's frames until the socket is closed).
