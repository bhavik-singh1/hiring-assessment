"""Ria's call server, per INTERFACE.md: ws://localhost:8765/call, one call per
WebSocket connection, any number of calls at once.

    python -m ria.server --version final [--brain mock] [--port 8765]

Prints a line starting with READY once it is accepting calls.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import signal
import sys
import time
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit

from websockets.asyncio.server import serve

from . import limits, versions
from .brains import BrainUnavailable, brain_factory
from .session import CallSession, SessionConfig

REPO = Path(__file__).resolve().parent.parent
VERSION_NAME = re.compile(r"^(final|baseline|[a-z][a-z0-9_]{0,30})$")  # recorded versions, including ones the improvement system writes
log = logging.getLogger("ria.server")


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="run_agent.sh", description="Start Ria's call server.")
    p.add_argument("--version", required=True, help="final, baseline, or a recorded version such as v3")
    p.add_argument("--brain", choices=("gemini", "mock"), default=os.environ.get("RIA_BRAIN", "gemini"),
                   help="gemini (the real agent) or mock (scripted, offline, for protocol tests)")
    p.add_argument("--host", default=os.environ.get("HOST", "localhost"),
                   help="'localhost' binds 127.0.0.1 and ::1 (default); never 0.0.0.0 unless you ask")
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8765")))
    p.add_argument("--calls-dir", type=Path, default=Path(os.environ.get("CALLS_DIR", REPO / "calls")))
    args = p.parse_args(argv)
    if not VERSION_NAME.fullmatch(args.version):
        p.error(f"--version must be final, baseline or vN, not {args.version!r}")
    return args


def _route(connection, request):
    path = urlsplit(request.path).path
    if path == "/health":
        return connection.respond(HTTPStatus.OK, "ok\n")
    if path.rstrip("/") != "/call":
        return connection.respond(HTTPStatus.NOT_FOUND, "not found: calls connect to /call\n")
    return None  # proceed with the WebSocket handshake


def load_dotenv(path: Path) -> None:
    """Local convenience: fill in variables missing from the environment.

    Never overrides what the caller set (graders pass GEMINI_API_KEY directly).
    """
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


async def run_server(args: argparse.Namespace) -> None:
    resolved, version_cfg = versions.resolve(args.version)
    cfg = SessionConfig(
        version=args.version,
        resolved_version=resolved,
        calls_dir=args.calls_dir.resolve(),
        brain_factory=brain_factory(args.brain, version_cfg),
        start_timeout_s=float(os.environ.get("RIA_START_TIMEOUT_S", "10")),
        limits=limits.current(),
    )
    L = cfg.limits
    active: set[CallSession] = set()
    pending: dict[int, tuple[str, float]] = {}  # connections that passed the handshake check but have no session yet

    def route(connection, request):
        response = _route(connection, request)
        if response is not None:
            return response
        now = time.monotonic()
        for key in [k for k, (_, t) in pending.items() if now - t > 15]:
            pending.pop(key, None)  # a handshake that never completed must not hold a slot
        ip = (getattr(connection, "remote_address", None) or ("?",))[0]
        per_ip = sum(1 for s in active if s.peer == ip) + sum(1 for i, _ in pending.values() if i == ip)
        if len(active) + len(pending) >= L.max_calls or per_ip >= L.max_calls_per_ip:
            log.warning("refusing a call from %s: %d active (limit %d, %d from this address)", ip, len(active), L.max_calls, per_ip)
            return connection.respond(HTTPStatus.SERVICE_UNAVAILABLE, "busy: too many calls at once\n")
        pending[id(connection)] = (ip, now)
        return None

    async def handle(ws) -> None:
        pending.pop(id(ws), None)
        session = CallSession(ws, cfg)
        active.add(session)
        try:
            await session.run()
        finally:
            active.discard(session)

    options = dict(process_request=route, compression=None, max_size=2**18,
                   ping_interval=20, ping_timeout=60, close_timeout=2)
    hosts = ["127.0.0.1", "::1"] if args.host == "localhost" else [args.host]
    try:
        server = await serve(handle, hosts, args.port, **options)
    except OSError:
        if len(hosts) == 1:
            raise
        hosts = hosts[:1]  # no IPv6 loopback on this machine
        server = await serve(handle, hosts, args.port, **options)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass  # Windows: Ctrl+C arrives as KeyboardInterrupt instead

    model = version_cfg["model"] if args.brain == "gemini" else "mock-brain"
    print(f"READY ws://localhost:{args.port}/call version={args.version}->{resolved} brain={args.brain} model={model} "
          f"hosts={','.join(hosts)} calls_dir={cfg.calls_dir}", flush=True)
    try:
        await stop.wait()
    finally:
        log.info("shutting down: ending %d active call(s)", len(active))
        server.close(close_connections=False)  # stop accepting new calls
        await asyncio.gather(*(s.server_shutdown() for s in list(active)), return_exceptions=True)
        deadline = time.monotonic() + 5
        while active and time.monotonic() < deadline:  # let them write their logs
            await asyncio.sleep(0.05)
        server.close()
        await server.wait_closed()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("websockets").setLevel(logging.WARNING)
    args = parse_args(sys.argv[1:] if argv is None else argv)
    load_dotenv(REPO / ".env")
    try:
        asyncio.run(run_server(args))
    except versions.VersionNotFound as exc:
        print(f"run_agent: {exc}", file=sys.stderr)
        return 2
    except BrainUnavailable as exc:
        print(f"run_agent: cannot start --brain {args.brain}: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"run_agent: cannot listen on port {args.port}: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
