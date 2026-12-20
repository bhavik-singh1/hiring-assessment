"""The improvement loop.

    python -m improve --from baseline --rounds 3

  1. Evaluate the starting version: simulated customers (speech) phone it, the judge scores every call.
  2. The proposer reads the failures and writes the next version's prompt (versions/<name>/).
  3. Evaluate it the same way. Keep it if quality rose clearly and cost did not balloon; otherwise it is recorded and rejected.
  4. Repeat from the best version so far. Everything is written to versions/CHANGELOG.md and improve_runs/<run>/.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from improve import judge as judge_mod  # noqa: E402
from improve import runner  # noqa: E402
from improve.personas import PERSONAS, by_id  # noqa: E402
from improve.propose import propose  # noqa: E402
from ria import versions  # noqa: E402
from ria.server import load_dotenv  # noqa: E402

MIN_GAIN = 2.0          # quality points a new version must gain to be kept
MAX_COST_RATIO = 1.35   # ... without costing more than this multiple per minute


def _bad_run(call: dict | None) -> bool:
    """A call that did not really happen: no log, nothing said, a crash on our side or Gemini's, or hung up within seconds.
    Scoring it would reward an agent for silence (the judge sees nothing to criticise)."""
    return call is None or not call.get("transcript") or call.get("outcome") == "technical_error" or call.get("duration_s", 0) < 8


async def evaluate(version: str, work: Path, api_key: str, persona_ids: list[str] | None, parallel: int, sim_model: str, resume: bool = False) -> dict:
    cached = work / f"result_{version}.json"
    ids = persona_ids or [p["id"] for p in PERSONAS]
    kept: dict[str, dict] = {}  # calls from an earlier evaluation of this version that were fine
    if resume and cached.exists():
        old = json.loads(cached.read_text(encoding="utf-8"))
        for c in old["calls"]:
            folder = Path(c["folder"]) if c.get("folder") else None
            call = json.loads((folder / "call.json").read_text(encoding="utf-8")) if folder and (folder / "call.json").exists() else None
            if not _bad_run(call):
                kept[c["persona"]] = {"persona": c["persona"], "call_id": c["call_id"], "sim": {}, "call": call, "folder": str(folder)}
        if len(kept) == len(ids):
            print(f"    (reusing {cached.name})", flush=True)
            return old
        print(f"    (reusing {len(kept)} good calls from {cached.name}; redoing {len(ids) - len(kept)})", flush=True)
    t0 = time.monotonic()
    todo = [i for i in ids if i not in kept]
    runs = await runner.run_version(version, work / f"calls_{version}", api_key, todo, parallel, sim_model)
    for attempt in (1, 2):  # retry calls that did not really happen
        bad = [r["persona"] for r in runs if _bad_run(r["call"])]
        if not bad:
            break
        print(f"    retrying {bad} (attempt {attempt}: those calls did not complete)", flush=True)
        redo = await runner.run_version(version, work / f"calls_{version}", api_key, bad, parallel, sim_model)
        runs = [r for r in runs if r["persona"] not in bad] + redo
    runs = sorted(list(kept.values()) + runs, key=lambda r: ids.index(r["persona"]))
    good = [r for r in runs if not _bad_run(r["call"])]
    verdicts = iter(await asyncio.to_thread(judge_mod.judge_batch, [(by_id(r["persona"]), r["call"]) for r in good], api_key)) if good else iter(())
    calls = []
    for r in runs:
        if _bad_run(r["call"]):
            calls.append({"persona": r["persona"], "call_id": r["call_id"], "quality": None, "invalid": True, "error": r["sim"].get("error") or "the call did not complete",
                          "judged": {"scores": {}, "hidden_facts_found": [], "problems": ["the call did not complete (even after retries)"], "strengths": []},
                          "measured": {"mean_sentences": 0, "double_question_rate": 0, "false_link_claim": False, "repeats": 0, "actions": [], "cost_per_min": 0, "words_after_end": 0}})
            continue
        measured = judge_mod.measure(r["call"])
        judged = next(verdicts)
        calls.append({"persona": r["persona"], "call_id": r["call_id"], "quality": judge_mod.quality(judged, measured), "judged": judged, "measured": measured,
                      "outcome": r["call"].get("outcome"), "duration_s": r["call"]["duration_s"], "folder": r.get("folder")})
    ok = [c for c in calls if c.get("duration_s")]
    valid = [c for c in calls if not c.get("invalid")]  # a call that never happened is not a score for the agent, good or bad
    result = {"version": version, "quality": round(sum(c["quality"] for c in valid) / max(1, len(valid)), 1), "invalid_calls": len(calls) - len(valid),
              "cost_per_min": round(sum(c["measured"]["cost_per_min"] for c in ok) / max(1, len(ok)), 4),
              "calls": calls, "eval_seconds": round(time.monotonic() - t0)}
    cached.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    return result


def write_version(name: str, parent: str, parent_cfg: dict, prop: dict, run_id: str) -> None:
    folder = REPO / "versions" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "prompt.md").write_text(prop["prompt"] + "\n", encoding="utf-8")
    cfg = {k: v for k, v in parent_cfg.items() if k not in ("description", "made_by", "parent", "appendix_files", "builder")}
    cfg.update({"description": prop["analysis"][:600], "made_by": f"improvement system (run {run_id}, proposer gemini-3.8-flash)", "parent": parent,
                "builder": prop["builder"], "prompt_file": f"versions/{name}/prompt.md", "appendix_files": prop["appendix_files"]})
    (folder / "config.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


def log_row(name: str, made_by: str, changes: str, evidence: str, cost: float, quality: str) -> None:
    path = REPO / "versions" / "CHANGELOG.md"
    text = path.read_text(encoding="utf-8")
    row = f"| {name} | {made_by} | {changes} | {evidence} | ${cost:.3f} | {quality} |\n"
    marker = "\n`final` ->"
    path.write_text(text.replace(marker, row.rstrip("\n") + "\n" + marker, 1) if marker in text else text + row, encoding="utf-8")


def report(work: Path, rows: list[dict]) -> str:
    lines = ["# Improvement run", "", "| version | parent | quality | cost/min | decision | what the proposer changed |", "|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['name']} | {r.get('parent', '-')} | {r['quality']} | ${r['cost_per_min']:.3f} | {r['decision']} | {'; '.join(r.get('changes', []))[:300]} |")
    lines += ["", "## Per persona (quality)", "", "| persona | " + " | ".join(r["name"] for r in rows) + " |", "|---|" + "---|" * len(rows)]
    for p in PERSONAS:
        lines.append(f"| {p['id']} | " + " | ".join(str(next((c['quality'] if c['quality'] is not None else 'n/a' for c in r['calls'] if c['persona'] == p['id']), '-')) for r in rows) + " |")
    out = "\n".join(lines) + "\n"
    (work / "report.md").write_text(out, encoding="utf-8")
    return out


async def main_async(args) -> int:
    load_dotenv(REPO / ".env")
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        print("GEMINI_API_KEY is not set", file=sys.stderr)
        return 2
    run_id = args.run_id or time.strftime("%m%d%H%M")
    work = Path(args.work_dir) / run_id
    work.mkdir(parents=True, exist_ok=True)
    persona_ids = args.personas.split(",") if args.personas else None
    print(f"improvement run {run_id}: start from {args.start}, {args.rounds} round(s), work dir {work}", flush=True)

    best_name, best_cfg = versions.resolve(args.start)
    print(f"\n[0] evaluating {best_name} ...", flush=True)
    best = await evaluate(best_name, work, api_key, persona_ids, args.parallel, args.sim_model, args.resume)
    rows = [{"name": best_name, "parent": "-", "quality": best["quality"], "cost_per_min": best["cost_per_min"], "decision": "starting point", "changes": [], "calls": best["calls"]}]
    print(f"    quality {best['quality']}  cost ${best['cost_per_min']}/min  ({best['eval_seconds']} s)", flush=True)
    history: list[dict] = []
    for rnd in range(1, args.rounds + 1):
        parent_prompt = (REPO / best_cfg["prompt_file"]).read_text(encoding="utf-8").strip()
        if best_cfg.get("appendix_files"):
            parent_prompt += f"\n\n[... the lead and these data files are appended: {best_cfg['appendix_files']} ...]"
        print(f"\n[{rnd}] proposing from {best_name} ...", flush=True)
        prop = await asyncio.to_thread(propose, best_cfg, parent_prompt, best, history, api_key)
        if prop["problems"]:
            print(f"    proposal rejected before testing: {prop['problems']}", flush=True)
            history.append({"round": rnd, "name": "(invalid)", "accepted": False, "quality": "-", "parent_quality": best["quality"], "changes": prop["problems"]})
            continue
        name = f"a{run_id}_r{rnd}"
        write_version(name, best_name, best_cfg, prop, run_id)
        _, cfg = versions.resolve(name)
        print(f"    wrote versions/{name} ({len(prop['prompt'])} chars): {prop['changes']}", flush=True)
        res = await evaluate(name, work, api_key, persona_ids, args.parallel, args.sim_model, args.resume)
        gain = res["quality"] - best["quality"]
        cost_ok = best["cost_per_min"] == 0 or res["cost_per_min"] <= best["cost_per_min"] * MAX_COST_RATIO
        accepted = gain >= MIN_GAIN and cost_ok
        decision = "ACCEPTED" if accepted else ("rejected: cost" if gain >= MIN_GAIN else "rejected: not better")
        print(f"    quality {res['quality']} ({gain:+.1f})  cost ${res['cost_per_min']}/min  -> {decision}", flush=True)
        history.append({"round": rnd, "name": name, "accepted": accepted, "quality": res["quality"], "parent_quality": best["quality"], "changes": prop["changes"]})
        rows.append({"name": name, "parent": best_name, "quality": res["quality"], "cost_per_min": res["cost_per_min"], "decision": decision, "changes": prop["changes"], "calls": res["calls"]})
        log_row(name, f"improvement system (run {run_id})", "; ".join(prop["changes"])[:350] or prop["analysis"][:350],
                f"from {best_name} (quality {best['quality']}); problems seen: " + " | ".join(p for c in best["calls"] for p in c["judged"]["problems"][:1])[:300],
                res["cost_per_min"], f"{res['quality']} vs {best['quality']}: {decision}")
        if accepted:
            best_name, best_cfg, best = name, cfg, res
    print("\n" + report(work, rows), flush=True)
    print(f"best version: {best_name} (quality {best['quality']}, ${best['cost_per_min']}/min). Report: {work / 'report.md'}", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m improve", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="start", default="baseline", help="version to start from (default: baseline = the starter prompt)")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--personas", default="", help="comma-separated persona ids (default: all six)")
    ap.add_argument("--parallel", type=int, default=3, help="calls at once (each uses two Gemini Live sessions; the agent and the simulated customer use different models so they have separate quotas)")
    ap.add_argument("--sim-model", default="gemini-3.1-flash-live-preview")
    ap.add_argument("--run-id", default="", help="reuse a run folder name (with --resume, finished evaluations are not repeated)")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--work-dir", default=str(REPO / "improve_runs"))
    return asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
