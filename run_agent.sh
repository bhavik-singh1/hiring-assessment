#!/usr/bin/env bash
# Start Ria's call server (see INTERFACE.md).
#
#   GEMINI_API_KEY=... ./run_agent.sh --version final       # best agent
#   GEMINI_API_KEY=... ./run_agent.sh --version baseline    # starter prompt, unchanged
#   ./run_agent.sh --version final --brain mock             # offline protocol testing, no key needed
#
# Listens on ws://localhost:8765/call (PORT overrides the port) and prints a line starting with READY
# once it accepts calls. On first run it installs its own dependencies into ./.venv (see env.sh).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
. "$ROOT/env.sh"
ensure_env
cd "$ROOT"
exec "$PY" -m ria.server "$@"
