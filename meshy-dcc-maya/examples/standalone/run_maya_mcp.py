"""Run meshy-dcc-maya from mayapy / maya.standalone.

Usage:
    mayapy examples/standalone/run_maya_mcp.py

Environment:
    MESHY_DCC_MAYA_PORT=<optional fixed instance port>
    MESHY_DCC_GATEWAY_PORT=0
    MESHY_DCC_MAYA_SKILL_PATHS=/path/to/custom-skills

Scene requests run on the thread that initialized Maya.  ``serve_headless()``
pumps them on this main thread until Ctrl+C.  A custom host that passes a
``MayaStandaloneDispatcher`` to ``start_server()`` must call
``dispatcher.drain_queue(budget_ms=8)`` from its main loop instead of blocking
on ``Event.wait()``, and must stop the server before
``maya.standalone.uninitialize()``.
"""

from __future__ import annotations

import os
import signal
import threading

import maya.standalone

from meshy_dcc_maya.headless import serve_headless

stop_event = threading.Event()


def _handle_stop(_signum, _frame) -> None:
    stop_event.set()


def main() -> None:
    maya.standalone.initialize(name="python")

    gateway_raw = os.environ.get("MESHY_DCC_GATEWAY_PORT", "0")
    gateway_port = int(gateway_raw) if gateway_raw and gateway_raw != "0" else None

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    def announce(server) -> None:
        print("[meshy-dcc-maya] standalone MCP:", server.mcp_url, flush=True)
        print("[meshy-dcc-maya] press Ctrl+C to stop", flush=True)

    try:
        serve_headless(gateway_port=gateway_port, stop_event=stop_event, on_started=announce)
    finally:
        maya.standalone.uninitialize()


if __name__ == "__main__":
    main()
