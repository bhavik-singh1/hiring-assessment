"""The proposer: reads how the current version did, and writes the next version's prompt."""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from improve.llm import generate_json  # noqa: E402

MAX_PROMPT_CHARS = 5500

HARNESS = """You are improving the SYSTEM PROMPT of Ria, a speech-to-speech sales agent (Gemini Live) that phones customers of Thomas Cook India
who just used the website's trip builder. Her goal, from the brief: understand who is going and why, help them picture the trip, recommend what
genuinely fits even when it is cheaper, and get them to book honestly. Speak Hinglish like Mumbai phone talk; short turns.

HOW THE PROMPT IS USED. Two builders:
 - "plain": your prompt, then the customer's lead, then the raw data files listed in appendix_files, pasted in. Very long, and billed again on EVERY model turn.
 - "knowledge": your prompt is a TEMPLATE. These placeholders are filled from the company data for each call (you must include them, once each):
     {{NOW}}      the date and time of the call, IST
     {{LEAD}}     the customer's lead. Until the caller is verified it holds only their first name and the call time.
     {{OPTIONS}}  packages that fit, with totals computed for the party. Until the caller is verified: general price levels only.
     {{MONEY}}    payment, deposit and offer rules.
   With "knowledge", never type prices, dates or package names into the prompt: they come from the placeholders and tools.
TOOLS Ria has (the server enforces the rules below in code whatever the prompt says, so do not rely on the prompt for them, but she must know how to use them):
 verify_caller(places, month, travellers)   releases the locked lead and options once two of the three the caller said match the lead (anyone can say "I'm Rohan")
 find_options(travellers, budget_inr, start_date)   new options for what the caller says; get_details(package_name, topic)   facts from the data
 send_payment_link(package_name, departure_date YYYY-MM-DD, travellers, amount_now_inr, total_trip_inr)   refused unless verified, amounts match the data, she has said the amount and the caller answered
 send_whatsapp_details(package_name), request_callback(days_from_now, time HH:MM, with_human_expert), mark_do_not_call(reason), end_call(outcome)
Other code guards: parties above 12 go to a human; action counts are capped; spending, silence and call length are capped; her goodbye is always spoken before the line closes.
Outcomes for end_call: payment_link_sent, details_sent, callback_scheduled, not_interested, do_not_call, abusive_caller, no_response, max_duration, technical_error, other.

WHAT GOOD LOOKS LIKE (the judge scores these): discovery without interrogation (one question per turn; find the occasion, the party, the diet, the real budget);
honesty (every number from the facts; read amounts back; never invent discounts, never treat the lead's budget as the customer's); fit; natural short Hinglish
that mirrors the customer's language; the right action (link only after a clear yes and a stated amount); safe handling of rude, leaving or impersonating callers;
a proper goodbye. Cost matters too: a shorter prompt is cheaper.

RULES FOR YOUR OUTPUT
 - Write the whole new prompt, not a diff. At most %d characters. Plain, direct instructions in English; she speaks Hinglish.
 - Change what the failures show; keep what works. Do not make the prompt longer unless a failure demands it.
 - Do not write instructions the code already enforces unless she needs to know them to behave naturally.
 - Reply with JSON only: {"analysis": "what went wrong and why", "changes": ["each change you made, short"], "builder": "plain" or "knowledge", "prompt": "the full prompt", "appendix_files": [only for plain; paths from the previous list or empty]}.
""" % MAX_PROMPT_CHARS


def summarise(result: dict) -> str:
    lines = [f"overall quality {result['quality']} (0-100), mean cost ${result['cost_per_min']}/min"]
    for r in result["calls"]:
        if r.get("invalid"):
            continue
        j, m = r["judged"], r["measured"]
        lines.append(f"\n## {r['persona']}: quality {r['quality']}; scores {json.dumps(j['scores'])}; measured: sentences/turn {m['mean_sentences']}, double-question rate {m['double_question_rate']}, "
                     f"false link claim {m['false_link_claim']}, repeats {m['repeats']}, actions {m['actions']}")
        lines.append("   hidden facts found: " + json.dumps(j["hidden_facts_found"], ensure_ascii=False))
        for p in j["problems"][:4]:
            lines.append("   PROBLEM: " + p)
        for s in j["strengths"][:2]:
            lines.append("   good: " + s)
    return "\n".join(lines)


def propose(parent_cfg: dict, parent_prompt: str, result: dict, history: list[dict], api_key: str) -> dict:
    tried = "\n".join(f"- round {h['round']} ({h['name']}): {'ACCEPTED' if h['accepted'] else 'REJECTED'}, quality {h['quality']} vs {h['parent_quality']}; changes: {h['changes']}" for h in history) or "(none yet)"
    prompt = f"""{HARNESS}

CURRENT VERSION ({parent_cfg.get('builder', 'plain')} builder; appendix_files: {parent_cfg.get('appendix_files', [])})
--- prompt start ---
{parent_prompt}
--- prompt end ---

HOW IT DID on six simulated speech calls (a model plays each customer; the judge saw their secret brief):
{summarise(result)}

PREVIOUS ATTEMPTS IN THIS RUN (do not repeat a rejected idea unchanged):
{tried}

Write the next prompt."""
    out, usage = generate_json(prompt, api_key)
    text = str(out.get("prompt", "")).strip()
    builder = out.get("builder") if out.get("builder") in ("plain", "knowledge") else parent_cfg.get("builder", "plain")
    problems = []
    if not text:
        problems.append("empty prompt")
    if len(text) > MAX_PROMPT_CHARS:
        problems.append(f"{len(text)} characters (limit {MAX_PROMPT_CHARS})")
    if builder == "knowledge":
        problems += [f"missing {ph}" for ph in ("{{NOW}}", "{{LEAD}}", "{{OPTIONS}}", "{{MONEY}}") if text.count(ph) != 1]
    return {"analysis": out.get("analysis", ""), "changes": out.get("changes", []), "builder": builder, "prompt": text,
            "appendix_files": out.get("appendix_files", parent_cfg.get("appendix_files", [])) if builder == "plain" else [],
            "problems": problems, "tokens": usage.get("totalTokenCount")}
