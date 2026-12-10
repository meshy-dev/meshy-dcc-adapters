"""Godot MCP server composition and lifecycle."""

from __future__ import annotations

import os
import signal
import threading
from pathlib import Path
from typing import Any, Optional

from meshy_dcc_core import AdapterReadinessBinder, DccServerOptions, HostExecutionBridge
from meshy_dcc_core.host import QueueDispatcher, StandaloneHost
from meshy_dcc_core.server_base import DccServerBase

from .__version__ import __version__
from ._scene_import_capability import publish_scene_import
from .bridge import call_host, get_bridge, start_bridge, stop_bridge
from .context import GodotContextMonitor, GodotContextPublisher
from .dispatcher import GodotBridgeDispatcher
from .readiness import BridgeReadinessMonitor

DEFAULT_PORT = 0
_server: Optional["GodotMcpServer"] = None


class GodotMcpServer(DccServerBase):
    """Meshy DCC server backed by the bundled Godot EditorPlugin."""

    def __init__(self, port: Optional[int] = None, *, dcc_pid: Optional[int] = None) -> None:
        self._host_dispatcher = QueueDispatcher()
        self._host_driver = StandaloneHost(
            self._host_dispatcher,
            thread_name="meshy-dcc-godot-host",
        )
        execution_bridge = HostExecutionBridge(
            dispatcher=GodotBridgeDispatcher(),
            host_dispatcher=self._host_dispatcher,
            default_thread_affinity="main",
            default_execution="sync",
            default_timeout_hint_secs=60,
        )
        options = DccServerOptions.from_env(
            "godot",
            Path(__file__).resolve().parent / "skills",
            port=port,
            server_name="meshy-dcc-godot",
            server_version=__version__,
            execution_bridge=execution_bridge,
            dcc_pid=dcc_pid,
        )
        super().__init__(options=options)
        self._readiness_binder = AdapterReadinessBinder(
            self,
            dcc_ready_probe=self._bridge_connected,
        )
        self._readiness_monitor = BridgeReadinessMonitor(
            self._readiness_binder,
            self._bridge_connected,
        )
        self._context_publisher = GodotContextPublisher(
            call_host=call_host,
            publish=self.update_gateway_metadata,
        )
        self._context_monitor = GodotContextMonitor(
            self._context_publisher,
            is_connected=self._bridge_connected,
        )

    def start(self, **kwargs: Any) -> Any:
        start_bridge()
        try:
            self._host_driver.start()
            self._readiness_monitor.start()
            handle = super().start(**kwargs)
            # Declare scene import as soon as the instance is registered, not on first use.
            self._gateway_capabilities = publish_scene_import(
                handle, getattr(self, "_gateway_capabilities", None)
            )
            self._context_monitor.start()
            from ._safe_stop import attach_safe_stop

            attach_safe_stop(self)
            return handle
        except Exception:
            self._context_monitor.stop()
            self._readiness_monitor.stop()
            self._host_driver.stop()
            stop_bridge()
            raise

    def stop(self) -> None:
        try:
            self._context_monitor.stop()
            self._readiness_monitor.stop()
            super().stop()
        finally:
            try:
                self._host_driver.stop()
            finally:
                stop_bridge()

    def _version_string(self) -> str:
        return os.environ.get("MESHY_DCC_GODOT_VERSION", "unknown")

    @staticmethod
    def _bridge_connected() -> bool:
        """Return the current process-wide bridge state, including after restart."""
        return get_bridge().is_connected()


def start_server(port: Optional[int] = None, *, dcc_pid: Optional[int] = None) -> GodotMcpServer:
    global _server
    if _server is None or not _server.is_running:
        _server = GodotMcpServer(port, dcc_pid=dcc_pid)
        _server.register_builtin_actions()
        _server.start()
    return _server


def stop_server() -> None:
    global _server
    if _server is not None:
        _server.stop()
        _server = None


def _watch_host(pid: int, stopped: threading.Event) -> None:
    from meshy_dcc_core._install_lifecycle_process import is_pid_alive

    while not stopped.wait(1.0):
        if not is_pid_alive(pid):
            stopped.set()


def main(watch_pid: Optional[int] = None) -> None:
    """Run the standalone adapter until interrupted or ``watch_pid`` exits."""
    stopped = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    start_server(dcc_pid=watch_pid)
    if watch_pid:
        threading.Thread(
            target=_watch_host, args=(watch_pid, stopped), name="meshy-dcc-godot-watch", daemon=True
        ).start()
    try:
        stopped.wait()
    finally:
        stop_server()


if __name__ == "__main__":
    main()
