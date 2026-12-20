# Shared by run_agent.sh and run_tests.sh: makes sure ./.venv exists with our dependencies, then sets $PY.
# Uses uv if present, else Python >= 3.10, else downloads uv (which fetches Python 3.12). Idempotent.
ROOT="${ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
VENV="$ROOT/.venv"
REQ="$ROOT/requirements.txt"
STAMP="$VENV/.requirements.cksum"

say() { echo "[ria] $*" >&2; }

venv_python() {
  if [ -x "$VENV/bin/python" ]; then echo "$VENV/bin/python"; else echo "$VENV/Scripts/python.exe"; fi
}

system_python() {
  for c in python3.13 python3.12 python3.11 python3.10 python3 python; do
    if command -v "$c" >/dev/null 2>&1 &&
      "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      echo "$c"
      return 0
    fi
  done
  return 1
}

find_uv() {
  if command -v uv >/dev/null 2>&1; then echo uv; return 0; fi
  if [ -x "$ROOT/.uv/uv" ]; then echo "$ROOT/.uv/uv"; return 0; fi
  return 1
}

install_with_uv() {
  [ -d "$VENV" ] || "$1" venv --python 3.12 "$VENV" >&2
  "$1" pip install --python "$(venv_python)" -r "$REQ" >&2
}

install_deps() {
  if uv_bin="$(find_uv)"; then
    if install_with_uv "$uv_bin"; then return 0; fi
  fi
  if py="$(system_python)"; then
    if { [ -d "$VENV" ] || "$py" -m venv "$VENV" >&2; } &&
      "$(venv_python)" -m pip install --disable-pip-version-check -q -r "$REQ" >&2; then
      return 0
    fi
    rm -rf "$VENV"
  fi
  say "no usable Python >= 3.10 with venv; downloading uv into $ROOT/.uv"
  curl -LsSf https://astral.sh/uv/install.sh |
    env UV_INSTALL_DIR="$ROOT/.uv" UV_NO_MODIFY_PATH=1 INSTALLER_NO_MODIFY_PATH=1 sh >&2
  install_with_uv "$ROOT/.uv/uv"
}

ensure_env() {
  want="$(cksum < "$REQ")"
  if [ ! -f "$STAMP" ] || [ "$(cat "$STAMP")" != "$want" ]; then
    say "installing dependencies into .venv (first run only)..."
    install_deps
    echo "$want" > "$STAMP"
  fi
  PY="$(venv_python)"
}
