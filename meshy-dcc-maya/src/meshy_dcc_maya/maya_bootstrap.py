"""Bootstrap meshy-dcc-maya with the core HostAdapter runtime."""

# Import future modules
from __future__ import annotations

# Import built-in modules
import os
import signal
import threading
from typing import Any, Dict, Optional

# Import local modules
from meshy_dcc_maya._plugin_dispatcher import (
    install_plugin_host_startup,
    resolve_plugin_host_startup,
)
from meshy_dcc_maya.server import start_server, stop_server

_STOP = threading.Event()


def _maya_is_background() -> bool:
    try:
        import maya.cmds as cmds  # noqa: PLC0415

        return bool(cmds.about(batch=True))
    except ImportError:
        return True


def _server_kwargs() -> Dict[str, Any]:
    gateway_raw = os.environ.get("MESHY_DCC_GATEWAY_PORT", "0")
    try:
        gateway_port: Optional[int] = int(gateway_raw)
    except ValueError:
        gateway_port = None
    if gateway_port is not None and gateway_port <= 0:
        gateway_port = None
    return {
        "gateway_port": gateway_port,
        "registry_dir": os.environ.get("MESHY_DCC_REGISTRY_DIR") or None,
    }


def _install_signal_handlers(stop_server_now: bool) -> None:
    def _stop(_signum: int, _frame: object) -> None:
        _STOP.set()
        if stop_server_now:
            stop_server()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)


def main() -> Any:
    """Start the Maya MCP server and drive its host dispatcher."""
    is_background = _maya_is_background()
    startup = resolve_plugin_host_startup(is_background)
    install_plugin_host_startup(startup)
    handle = start_server(host_dispatcher=startup.dispatcher, **_server_kwargs())
    # In the background the main loop below stops the server once _STOP is
    # set. The handler interrupts that loop on this thread, possibly inside
    # the dispatcher it pumps, so it must not stop the server itself.
    _install_signal_handlers(stop_server_now=not is_background)
    if startup.host is not None:
        if is_background:
            try:
                startup.host.run_headless(stop_event=_STOP)
            finally:
                stop_server()
        else:
            startup.host.start()
        return handle

    if is_background:
        try:
            _serve_until_stopped(startup.dispatcher)
        finally:
            stop_server()
    return handle


def _serve_until_stopped(dispatcher: Any) -> None:
    """Block until stopped; pump a dispatcher that needs this main thread."""
    drain = getattr(dispatcher, "drain_queue", None)
    if not callable(drain):
        _STOP.wait()
        return
    while not _STOP.is_set():
        _executed, remaining = drain(8)
        if not remaining:
            _STOP.wait(0.01)


if __name__ == "__main__":
    main()
