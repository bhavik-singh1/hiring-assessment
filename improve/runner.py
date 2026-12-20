"""Run a set of simulated customers against one version of the agent and collect the call logs."""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from improve.personas import PERSONAS  # noqa: E402
from improve.sim_caller import SimCaller  # noqa: E402


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _find_log(calls_dir: Path, call_id: str) -> Path | None:
    for f in calls_dir.glob("*/call.json"):
        if f.parent.name.startswith(".tmp-"):
            continue  # still being written
        try:
            if json.loads(f.read_text(encoding="utf-8")).get("call_id") == call_id:
                return f.parent
        except (OSError, ValueError):
            continue
    return None


async def run_version(version: str, calls_dir: Path, api_key: str, persona_ids: list[str] | None = None,
                      parallel: int = 2, sim_model: str = "gemini-3.1-flash-live-preview") -> list[dict]:
    """Start the agent for `version`, put each persona on the phone with it, stop the agent.
    Returns [{persona, call_id, sim: {...}, call: <call.json or None>}]."""
    calls_dir.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    env = dict(os.environ, CALLS_DIR=str(calls_dir), GEMINI_API_KEY=api_key, PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1")
    log = open(calls_dir / "_agent.log", "ab")
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "ria.server", "--version", version, "--brain", "gemini",
                                                "--port", str(port), cwd=str(REPO), env=env, stdout=asyncio.subprocess.PIPE, stderr=log)
    try:
        line = await asyncio.wait_for(proc.stdout.readline(), 40)
        if not line.startswith(b"READY"):
            raise RuntimeError(f"agent for {version} did not start: {line!r}")
        url = f"ws://localhost:{port}/call"
        sem = asyncio.Semaphore(parallel)
        chosen = [p for p in PERSONAS if not persona_ids or p["id"] in persona_ids]

        async def one(p: dict) -> dict:
            call_id = f"{version}-{p['id']}-{uuid.uuid4().hex[:5]}"
            async with sem:
                sim = await SimCaller(p, url, api_key, call_id, model=sim_model).run()
            return {"persona": p["id"], "call_id": call_id, "sim": sim}

        results = await asyncio.gather(*(one(p) for p in chosen))
        # The agent writes each call's log just after the customer hangs up. Stopping it now would lose the last one.
        deadline = asyncio.get_running_loop().time() + 30
        while asyncio.get_running_loop().time() < deadline and not all(_find_log(calls_dir, r["call_id"]) for r in results):
            await asyncio.sleep(0.5)
    finally:
        proc.terminate()
        await proc.wait()
        log.close()
    for r in results:
        r["call"], found = None, _find_log(calls_dir, r["call_id"])
        if found:
            r["call"], r["folder"] = json.loads((found / "call.json").read_text(encoding="utf-8")), str(found)
    return results
