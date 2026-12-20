#!/usr/bin/env bash
# One entry point for every test. Installs dependencies on first run (same as run_agent.sh).
#
#   ./run_tests.sh offline          no key, no cost: protocol (mock brain, 260+ checks), data layer, red-team attacks
#   ./run_tests.sh protocol         the INTERFACE.md protocol suite only
#   ./run_tests.sh redteam          hostile-caller attacks against the server (mock brain)
#   ./run_tests.sh data             prices and guards checked against data/price_guide.md
#   GEMINI_API_KEY=... ./run_tests.sh edge [--version final]    edge cases on the real model, typed caller (about $1)
#   GEMINI_API_KEY=... ./run_tests.sh call [--version final]    one real speech call: recorded caller lines -> Ria
#   GEMINI_API_KEY=... ./run_tests.sh talk [--version final]    talk to Ria yourself: starts the agent and a mic page at http://localhost:8800
#   GEMINI_API_KEY=... ./run_tests.sh improve --from baseline --rounds 3    the improvement system (see README; about 15 minutes a round)
#
# Results and call logs go to ./calls (CALLS_DIR overrides).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
. "$ROOT/env.sh"
ensure_env
cd "$ROOT"
export CALLS_DIR="${CALLS_DIR:-$ROOT/calls}"
export PYTHONDONTWRITEBYTECODE=1
suite="${1:-offline}"; shift || true

need_key() { [ -n "${GEMINI_API_KEY:-}" ] || [ -f "$ROOT/.env" ] || { echo "This suite uses the real model: set GEMINI_API_KEY" >&2; exit 2; }; }

case "$suite" in
  offline)
    "$PY" tests/test_knowledge.py
    "$PY" tests/protocol_client.py --spawn --calls-dir "$CALLS_DIR/_tests"
    "$PY" tests/red_team.py --calls-dir "$CALLS_DIR/_redteam" ;;
  protocol) "$PY" tests/protocol_client.py --spawn --calls-dir "$CALLS_DIR/_tests" "$@" ;;
  redteam)  "$PY" tests/red_team.py --calls-dir "$CALLS_DIR/_redteam" "$@" ;;
  data)     "$PY" tests/test_knowledge.py ;;
  edge)     need_key; "$PY" tests/edge_cases.py --out "$CALLS_DIR/_edge" "$@" ;;
  call)
    need_key
    ver="final"; [ "${1:-}" = "--version" ] && ver="${2:-final}"
    "$PY" tests/protocol_client.py --spawn --spawn-brain gemini --spawn-version "$ver" --scenarios voice --calls-dir "$CALLS_DIR" ;;
  talk)
    need_key
    ver="final"; [ "${1:-}" = "--version" ] && ver="${2:-final}"
    "$PY" -m ria.server --version "$ver" --brain gemini --calls-dir "$CALLS_DIR" &
    agent=$!
    trap 'kill $agent 2>/dev/null || true' EXIT
    sleep 3
    echo "Open http://localhost:8800 (use headphones), click Start call. Ctrl+C to stop." >&2
    "$PY" tests/talk/serve.py 8800 ;;
  improve) need_key; "$PY" -m improve --work-dir "${IMPROVE_DIR:-$ROOT/improve_runs}" "$@" ;;
  *) echo "unknown suite '$suite' (offline, protocol, redteam, data, edge, call, talk, improve)" >&2; exit 2 ;;
esac
