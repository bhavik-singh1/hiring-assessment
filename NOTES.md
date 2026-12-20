# NOTES

## How it works, and why I built it this way

`ria/session.py` owns the call: it reads the caller's audio, paces Ria's audio at real time, records both channels as the caller heard them, and writes the log. A "brain" plugs into it; the real one (`ria/brains/gemini_live.py`) speaks to Gemini Live over the raw WebSocket, so every `usageMetadata` report is stored exactly as Gemini sent it. A scripted mock brain lets me test the protocol offline, for free.

Three decisions shaped everything:

1. **Safety lives in code, not in the prompt.** Early versions told the model "do not send a link before the customer agrees" and it did anyway. Now the server checks it: a payment link is refused unless the package, the date and the amounts match `data/`, Ria has said the amount, and the caller has answered; callback times are computed from the lead's call time; and the lead is not in the prompt at all until the caller proves they know the trip (a model cannot leak what it was not given); actions, spending, call length, silence, audio speed and lead size are all capped.
2. **Nothing about the trip is typed in by hand.** The prompt is a template; `ria/knowledge.py` reads `data/` and builds the options, totals and policies for whatever lead arrives (I checked its totals against `price_guide.md`, and tried a different lead: 4 people, from Delhi, 12 lakh). A lead for a destination we do not sell gets no options and goes to a human.
3. **I trusted no test I had not tried to break.** The protocol checker shares no code with the server, and I proved it by running it against 15 deliberately broken servers. The hostile-caller suite was run against the undefended server first (0 of 8 defended) and then again after the fixes.

## What I heard in the calls

- **Baseline:** quotes a total of 5.48 lakh as "comfortably within" a 5 lakh budget; says the builder trip has no flights when it does; asks two questions at once; replies of four or more sentences; never hangs up; repeats a whole sentence after sending WhatsApp. Cost: $0.22 a minute, because the whole 69,000-character data dump is re-billed on every turn.
- **v2:** claimed "I have sent the payment link" without ever calling the tool (found in my own call log, not by the tests); invented "less tiring flights" for a package; asked "is your 5 lakh budget flexible?", putting a number in the customer's mouth.
- **Your voice is not a test script.** In a live call one burst of my speech was too distorted for four different transcribers to agree, so a "10 lakh" may never have been heard. Ria also read a total aloud as "4,80,062" instead of 4,59,062: speech models mangle long digit strings, so amounts are now given as "4.59 lakh" and exact figures only pass through code.
- **My own bugs, heard in calls:** her goodbye never played (the call ended the instant she called `end_call`); the greeting was cut by a click at 0.2 s and she then stayed silent for 7 seconds; she repeated herself after tool calls.
- **v3:** natural, answers the price first, mirrors Hindi, reads amounts back, one question at a time (0% of turns have two questions; baseline 21%), mean 2.3 sentences a turn (baseline 4.1).

## What did not work

- **`thinkingLevel` on gemini-4-live** cut cost per turn by 63% in my first probe, then I found it stops the model making tool calls at all, so there are no actions. Unusable.
- **The cheaper gemini-3.1-flash-live model** (v3b) halves the cost but scored 43 of 48, prints tool syntax out loud and garbles words. Not used.
- **My text edge-case suite is noisy.** It scored 46 to 51 of 52 over five runs of the same code; several of my checks were too strict ("OPTIONS" matched the word "options") and I fixed those rather than hide them. It measures rule-following, not sales quality; it cannot tell me whether Ria sells well.

## Where the cost goes

A final-agent call costs about **$0.08 a minute** (7 recorded calls: $0.064 to $0.097), against $0.22 for the baseline. Gemini re-bills the whole context on every model turn, and a call has 6 to 7 turns a minute. For one 71-second call: 43% prompt tokens Gemini counts but does not break down by type, 22% the caller's audio re-sent each turn, 17% the text prompt, 14% Ria's speech, 3% thinking.
**An assumption you should check:** `promptTokenCount` is about twice the sum of `promptTokensDetails`; I price the difference at the text rate (`ria/pricing.py` explains why). If you bill only the broken-down tokens, our cost is overstated by about 40%.

## The improvement system, and what it taught me

`python -m improve --from baseline --rounds 3` (see the README). Six simulated customers, played by a second Gemini Live model that speaks to Ria over the real WebSocket, a judge that sees each customer's secret brief and the true facts, and a proposer that rewrites the prompt. From the starter prompt it reached judged quality 99.0 (from 57.5) and $0.066 a minute (from $0.177) in two accepted rounds, and my hand-made v3 scores 92.2 the same way.

Things I learned building it, mostly from the harness being wrong:
- **A judge rewards silence.** A call that crashed after two seconds was scored 100 because there was nothing to criticise, which inflated the baseline to 88. Calls that crash or last seconds are now retried and never scored, and the corrected baseline is 57.5.
- **Free-tier limits shape the design:** 20 text requests a day per model (so the judge scores all six calls in one request and falls back across models) and about 7 Live sessions at once.
- **The loop optimises what it measures.** My typed suite, which it never sees, scores its best version 62 of 76 and mine 80 of 82. The six customers do not ask for callbacks, do not offer a big budget the right premium package, and do not catch a link promised but not sent. I would widen the personas and add a second judge before trusting its choice over mine; that is why `final` stays on v3.

## What I did not finish (and what I would do with another week)

1. **Widen the improvement system:** more personas (callback, premium, injection, a noisy line), a second judge from a different model, two calls per persona to see the noise, and an automatic retry of a broken proposal.
2. **Tune the cheaper model.** gemini-3.1-flash-live halves the prompt tokens but scored 43 of 48 in my typed suite; the loop is the tool to close that gap and roughly halve the cost.
3. **Real-noise tests.** Everything automated uses clean synthetic speech or typed text.
4. **A Mac or Linux run.**
5. **Identity.** Callers are verified by what they know about the trip (two of: places, month, party size); the lead is not in the prompt until they pass. Someone who really knows those details passes; there is no OTP.
6. **Child fares** (the data has none; children are priced as adults).
