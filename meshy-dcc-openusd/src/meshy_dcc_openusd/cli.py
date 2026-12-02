"""Command-line entry point for meshy-dcc-openusd.

Runs the service in the foreground or as a daemon, reports readiness (doctor,
verify), or prepares a project for ``meshy-dcc start-instance``
(``install-project``).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import time
from pathlib import Path
from typing import Optional

from meshy_dcc_openusd.__version__ import __version__
from meshy_dcc_openusd._safe_stop import attach_safe_stop
from meshy_dcc_openusd.doctor import evaluate
from meshy_dcc_openusd.server import OpenUsdMcpServer, start_server, stop_server

logger = logging.getLogger(__name__)


def main(argv: Optional[list[str]] = None) -> int:
    """Run the OpenUSD MCP server or its read-only verification surface."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["install-project"]:
        from meshy_dcc_openusd.project import install_project

        return install_project(arguments[1:])
    parser = _build_parser()
    args = parser.parse_args(arguments)

    _setup_logging(args.debug)

    if args.version:
        print(f"meshy-dcc-openusd {__version__}")
        return 0

    if args.command in {"doctor", "verify"}:
        report = evaluate(
            args.command,
            {
                "project_dir": args.project_dir,
                "port": args.port,
                "gateway_port": args.gateway_port,
                "registry_dir": args.registry_dir,
                "daemon_requested": args.daemon,
                "pidfile": args.pidfile,
                "metrics_enabled": args.metrics,
                "file_logging_enabled": not args.no_file_logging,
                "gateway_failover_enabled": args.enable_gateway_failover,
                "extra_skill_paths": list(args.extra_skill_paths or []),
            },
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return int(report["exit_code"])

    if args.project_dir:
        from meshy_dcc_openusd.project import enter_project

        try:
            args.project_dir = str(enter_project(Path(args.project_dir)))
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1

    # ── daemon mode ────────────────────────────────────────────────────
    if args.daemon:
        return _run_daemon(args)

    # ── foreground mode ────────────────────────────────────────────────
    server = _build_server(args)
    server.start()

    print(f"OpenUSD MCP server started: {server.mcp_url}")
    if server.gateway_url:
        print(f"Gateway URL: {server.gateway_url}")
    print("Press Ctrl+C to stop...")

    _install_signal_handlers()
    attach_safe_stop(server, _request_shutdown)

    try:
        _wait_for_shutdown(server)
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        stop_server()
    return 0


# ── CLI parser ────────────────────────────────────────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meshy-dcc-openusd",
        description="OpenUSD MCP Server — headless daemon for Pixar USD scene authoring over MCP",
    )
    parser.add_argument(
        "command",
        nargs="?",
        choices=("serve", "doctor", "verify"),
        default="serve",
        help="Run the server (default) or inspect runtime readiness; install-project prepares a project",
    )
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    parser.add_argument("--json", action="store_true", help="Emit the stable doctor/verify JSON contract")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")

    # Server networking
    net = parser.add_argument_group("networking")
    net.add_argument("--port", type=int, default=None, help="Instance port (default: OS-assigned)")
    net.add_argument("--gateway-port", type=int, default=None, help="Gateway port for multi-instance failover")
    net.add_argument("--registry-dir", default=None, help="Optional gateway registry directory")

    # OpenUSD context
    usd = parser.add_argument_group("openusd")
    usd.add_argument(
        "--project",
        "--project-dir",
        dest="project_dir",
        default=None,
        help="Project directory: the first workspace root and, when serving, the working directory",
    )

    # Gateway / failover
    gw = parser.add_argument_group("gateway")
    gw.add_argument(
        "--enable-gateway-failover",
        action="store_true",
        default=None,
        help="Enable automatic gateway failover election",
    )
    gw.add_argument(
        "--no-gateway-failover",
        action="store_false",
        dest="enable_gateway_failover",
        help="Disable gateway failover",
    )

    # Observability
    obs = parser.add_argument_group("observability")
    obs.add_argument("--metrics", action="store_true", help="Enable Prometheus metrics when supported by core")
    obs.add_argument("--no-file-logging", action="store_true", help="Disable rolling file logging")

    # Daemon
    dmn = parser.add_argument_group("daemon")
    dmn.add_argument("--daemon", action="store_true", help="Detach and run as a background daemon")
    dmn.add_argument("--pidfile", default=None, help="Write daemon PID to this file (default: auto-generated)")

    # Extra skills
    parser.add_argument(
        "--extra-skill-path",
        action="append",
        default=None,
        dest="extra_skill_paths",
        help="Additional skill directory (repeatable)",
    )

    return parser


# ── helpers ────────────────────────────────────────────────────────────────


def _setup_logging(debug: bool) -> None:
    level = logging.DEBUG if debug else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def _build_server(args: argparse.Namespace) -> OpenUsdMcpServer:
    """Construct an OpenUsdMcpServer from parsed CLI args + env.

    ``--port 0`` is preserved so core can let the OS assign a free port.
    """
    # Gateway failover: CLI flag wins, then env var, then server default
    enable_gateway_failover = args.enable_gateway_failover
    if enable_gateway_failover is None:
        env_val = os.environ.get("MESHY_DCC_OPENUSD_GATEWAY_FAILOVER", "").strip().lower()
        if env_val in ("1", "true", "yes"):
            enable_gateway_failover = True
        elif env_val in ("0", "false", "no"):
            enable_gateway_failover = False

    gateway_port = args.gateway_port
    if gateway_port is None:
        env_gw = os.environ.get("MESHY_DCC_OPENUSD_GATEWAY_PORT")
        if env_gw:
            gateway_port = int(env_gw)

    registry_dir = args.registry_dir or os.environ.get("MESHY_DCC_REGISTRY_DIR")

    return start_server(
        port=args.port,
        extra_skill_paths=args.extra_skill_paths,
        gateway_port=gateway_port,
        registry_dir=registry_dir,
        project_dir=args.project_dir,
        enable_gateway_failover=enable_gateway_failover,
        enable_file_logging=not args.no_file_logging,
        metrics_enabled=args.metrics,
    )


def _run_daemon(args: argparse.Namespace) -> int:
    """Daemonise the OpenUSD MCP server process."""
    pidfile = args.pidfile
    if not pidfile:
        import tempfile

        pidfile = os.path.join(tempfile.gettempdir(), "meshy-dcc-openusd.pid")

    try:
        from meshy_dcc_core.daemon_launch import Daemon

        daemon = Daemon(pidfile=pidfile)
        logger.info("Daemonizing meshy-dcc-openusd (pidfile=%s)", pidfile)
        daemon.daemonize()
        project_dir = getattr(args, "project_dir", None)
        if project_dir:
            # Daemonizing changes directory; relative tool paths resolve against the project.
            os.chdir(project_dir)

        # Now running as the detached daemon child.
        server = _build_server(args)
        server.start()

        logger.info(
            "[openusd] Daemon listening on %s (pid=%d)",
            server.mcp_url,
            daemon.pid,
        )

        # Run forever; the daemon owns its lifecycle.
        _install_signal_handlers()
        _wait_for_shutdown(server)
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logger.error("Daemon failed: %s", exc, exc_info=True)
        return 1
    finally:
        stop_server()
    return 0


# ── signal handling ───────────────────────────────────────────────────────


_signal_received: bool = False


def _handle_signal(signum: int, _frame: object) -> None:
    """Set the shutdown flag and tear down the server immediately.

    Does **not** call ``sys.exit`` — the main loop polls ``_signal_received``
    and exits cleanly through ``stop_server()`` in the ``finally`` block.
    The inline ``stop_server()`` here shortens the window before the next
    ``time.sleep(1)`` poll iteration.
    """
    global _signal_received
    _signal_received = True
    logger.info("Received signal %d, shutting down...", signum)
    try:
        stop_server()
    except Exception:
        pass


def _request_shutdown() -> None:
    """Leave the wait loop; ``main`` stops the server on the way out."""
    global _signal_received
    _signal_received = True


def _wait_for_shutdown(server: OpenUsdMcpServer) -> None:
    while server.is_running and not _signal_received:
        time.sleep(1)


def _install_signal_handlers() -> None:
    global _signal_received
    _signal_received = False
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass  # Not available on this platform or thread


if __name__ == "__main__":
    sys.exit(main())
