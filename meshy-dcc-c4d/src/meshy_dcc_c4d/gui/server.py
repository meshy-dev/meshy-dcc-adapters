"""The sidecar for one running Cinema 4D: ``meshy-dcc-c4d serve --mode gui-bridge``.

The Meshy DCC plugin inside Cinema 4D starts this process with the bridge's
address in ``MESHY_DCC_C4D_BRIDGE_*`` and Cinema 4D's process id in
``MESHY_DCC_C4D_HOST_PID``. It registers that Cinema 4D with Meshy DCC Core as
a ``c4d`` instance, declares ``capabilities.scene_import``, and serves the
``cinema4d-scene`` skill, whose tools run on Cinema 4D's main thread through
the plugin. It unregisters and exits when Cinema 4D quits, when the plugin
closes the sidecar's standard input, or on SIGTERM.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from meshy_dcc_core import DccServerOptions, HostExecutionBridge
from meshy_dcc_core.host import QueueDispatcher, StandaloneHost
from meshy_dcc_core.readiness import AdapterReadinessBinder
from meshy_dcc_core.server_base import DccServerBase

from ..__version__ import __version__
from ..capability import publish_scene_import
from .transport import SceneTransport, TransportError, transport_from_env

logger = logging.getLogger(__name__)

SKILLS_DIR = Path(__file__).resolve().parent / "skills"
HOST_PID_ENV = "MESHY_DCC_C4D_HOST_PID"
HOST_VERSION_ENV = "MESHY_DCC_C4D_HOST_VERSION"
START_OPERATION_ENV = "MESHY_DCC_START_OPERATION_ID"
SCENE_POLL_SECS = 5.0
HOST_RETRY_SECS = 2.0
# Refused connections in a row before the instance stops counting as ready:
# the plugin's listener is gone. A busy Cinema 4D (a dialog, a render) still
# accepts and only answers late, which never counts.
UNREACHABLE_LIMIT = 3
UNSAVED_DETAIL = (
    "Cinema 4D has unsaved changes. Save what should be kept, then stop with "
    "--discard-unsaved once the user agrees to lose the rest."
)


class _InlineDispatcher:
    """Run tool wrappers inline; the plugin owns the hop onto Cinema 4D's main thread."""

    def dispatch_callable(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        for key in (
            "affinity",
            "context",
            "action_name",
            "skill_name",
            "execution",
            "timeout_hint_secs",
            "thread_affinity",
        ):
            kwargs.pop(key, None)
        return func(*args, **kwargs)


class Cinema4dGuiServer(DccServerBase):
    """Meshy DCC server for a Cinema 4D GUI reached through the Meshy DCC plugin."""

    def __init__(
        self,
        transport: SceneTransport,
        host_pid: int,
        host_version: Optional[str] = None,
        port: Optional[int] = None,
        poll_secs: float = SCENE_POLL_SECS,
    ) -> None:
        if host_pid <= 0:
            raise ValueError("A live Cinema 4D process id is required")
        self._transport = transport
        self._poll_secs = poll_secs
        # After a failed look: soon, but not much more often than a third of the usual pace.
        self._retry_secs = min(poll_secs, max(HOST_RETRY_SECS, poll_secs / 3.0))
        self._host_pid = host_pid
        self._host_version = host_version or "unknown"
        self._host_dispatcher = QueueDispatcher()
        self._host_driver = StandaloneHost(self._host_dispatcher, thread_name="meshy-dcc-c4d-host")
        execution_bridge = HostExecutionBridge(
            dispatcher=_InlineDispatcher(),
            host_dispatcher=self._host_dispatcher,
            default_thread_affinity="main",
            default_execution="sync",
            default_timeout_hint_secs=120,
        )
        options = DccServerOptions.from_env(
            "c4d",
            SKILLS_DIR,
            port=port,
            server_name="meshy-dcc-c4d",
            server_version=__version__,
            adapter_version=__version__,
            dcc_pid=host_pid,
            dcc_version=self._host_version,
            instance_type="gui",
            execution_bridge=execution_bridge,
        )
        super().__init__(options=options)
        self._readiness = AdapterReadinessBinder(self)
        self._stop_monitor = threading.Event()
        self._monitor: Optional[threading.Thread] = None
        self._scene: Optional[str] = None
        self._capabilities: dict[str, Any] = {}
        self._skill_loaded = False
        self._unreachable = 0
        self.ready = False

    def _version_string(self) -> str:
        return self._host_version

    def start(self, **kwargs: Any) -> Any:
        self._host_driver.start()
        try:
            handle = super().start(**kwargs)
        except Exception:
            self._host_driver.stop()
            raise
        self._capabilities = publish_scene_import(handle, self._capabilities)
        try:
            handle.update_gateway_extras({"c4d_transport": self._transport.kind})
        except Exception as exc:  # noqa: BLE001 - only a label
            logger.debug("transport label not published: %s", exc)
        self._set_ready(False)
        try:
            attach_safe_stop(self, self._transport)
        except Exception as exc:  # noqa: BLE001 - tools still work without a safe stop
            logger.warning("Cinema 4D safe stop unavailable: %s", exc)
        self._monitor = threading.Thread(
            target=self._watch_host, name="meshy-dcc-c4d-monitor", daemon=True
        )
        self._monitor.start()
        return handle

    def stop(self) -> None:
        self._stop_monitor.set()
        monitor, self._monitor = self._monitor, None
        if monitor is not None and monitor is not threading.current_thread():
            monitor.join(timeout=2.0)
        try:
            super().stop()
        finally:
            self._host_driver.stop()

    def _set_ready(self, ready: bool) -> None:
        if ready and not self._skill_loaded:
            self.load_skill("cinema4d-scene")
            self._skill_loaded = True
        self.ready = ready
        handle = self._handle
        if handle is not None:
            handle.update_gateway_metadata(
                {
                    "dispatch_status": "ready" if ready else "booting",
                    "dcc_pid": str(self._host_pid),
                    "dcc_version": self._host_version,
                    "adapter_version": __version__,
                    "c4d_transport": self._transport.kind,
                }
            )
        self._readiness.mark_dispatcher_ready(
            ready,
            host_execution_bridge_ready=ready,
            main_thread_executor_ready=ready,
            dcc_ready=ready,
        )

    def _watch_host(self) -> None:
        """Mark the instance ready while Cinema 4D answers; keep the scene name current."""
        interval = 1.0
        while not self._stop_monitor.wait(interval):
            interval = self._check_host()

    def _check_host(self) -> float:
        """Look at Cinema 4D once; return when to look again."""
        try:
            health = self._transport.health()
        except TransportError as exc:
            # A busy Cinema 4D only answers late; these mean it will not answer at all.
            if exc.code in ("unreachable", "unauthorized", "forbidden", "listener_changed"):
                self._unreachable += 1
                if self.ready and self._unreachable >= UNREACHABLE_LIMIT:
                    logger.warning(
                        "Cinema 4D stopped answering through %s (%s); "
                        "the instance is not ready until it answers again",
                        self._transport.kind,
                        exc,
                    )
                    self._set_ready(False)
            return self._retry_secs
        self._unreachable = 0
        if not self.ready:
            self._set_ready(True)
        self._label_scene(health)
        return self._poll_secs

    def _label_scene(self, health: Mapping[str, Any]) -> None:
        document = health.get("document") or {}
        scene = str(document.get("name") or "") or None
        if scene != self._scene:
            self._scene = scene
            try:
                self.update_gateway_metadata(scene=scene)
            except Exception as exc:  # noqa: BLE001 - only a label
                logger.debug("scene label not updated: %s", exc)


# ---------------------------------------------------------------------------
# Safe stop
# ---------------------------------------------------------------------------


def handle_stop_request(body: Mapping[str, Any], instance_id: Any, transport: SceneTransport):
    """Decide one ``meshy-dcc stop-instance`` request for the Cinema 4D behind *transport*."""
    if not instance_id or body.get("instance_id") != instance_id:
        return 409, {"stopping": False, "reason": "instance_mismatch"}
    discard = body.get("discard_unsaved") is True
    try:
        result = transport.request_quit(discard)
    except TransportError as exc:
        if exc.code in ("unsaved_changes", "discard_failed"):
            return 409, {
                "stopping": False,
                "reason": exc.code,
                "detail": UNSAVED_DETAIL if exc.code == "unsaved_changes" else str(exc),
                "documents": list(exc.data.get("documents") or []),
            }
        logger.warning("safe stop could not reach Cinema 4D: %s", exc)
        return 409, {"stopping": False, "reason": "host_refused", "detail": str(exc)}
    discarded = list(result.get("discarded") or [])
    return 202, {"stopping": True, "discarded_unsaved": bool(discarded) and discard}


def attach_safe_stop(server: Any, transport: SceneTransport) -> Optional[str]:
    """Serve and advertise ``safe_stop_url`` when start-instance launched this Cinema 4D.

    Not for a transport that cannot quit Cinema 4D (its own MCP server): the
    stop would only ever be refused.
    """
    if not os.environ.get(START_OPERATION_ENV):
        return None
    if not getattr(transport, "supports_safe_stop", True):
        return None
    handle = getattr(server, "_handle", None)
    if handle is None:
        return None
    from meshy_dcc_core.host.safe_stop import serve_safe_stop

    url = serve_safe_stop(lambda body: handle_stop_request(body, server.instance_id, transport))
    # Reaches the registry row on the next heartbeat (within about 5 s).
    handle.update_gateway_metadata({"safe_stop_url": url})
    return url


# ---------------------------------------------------------------------------
# Process
# ---------------------------------------------------------------------------


def process_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _watch_stdin(stopped: threading.Event) -> None:
    """The plugin closes our standard input when Cinema 4D shuts down.

    A read error counts as closed too: on Windows, reading a pipe whose writer
    is gone can raise instead of returning end of file.
    """
    stream = getattr(sys.stdin, "buffer", None) if sys.stdin is not None else None
    if stream is None:
        return
    try:
        while stream.read(4096):
            pass
    except (OSError, ValueError):
        pass
    finally:
        stopped.set()


def run_gui_bridge(environ: Optional[Mapping[str, str]] = None) -> int:
    source = os.environ if environ is None else environ
    try:
        host_pid = int(source.get(HOST_PID_ENV, "0"))
    except ValueError:
        host_pid = 0
    if host_pid <= 0:
        print("%s must name the Cinema 4D process" % HOST_PID_ENV, file=sys.stderr)
        return 2
    try:
        transport = transport_from_env(source)
    except TransportError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    stopped = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    if source.get("MESHY_DCC_C4D_LIFELINE", "stdin") == "stdin":
        threading.Thread(
            target=_watch_stdin, args=(stopped,), name="meshy-dcc-c4d-lifeline", daemon=True
        ).start()

    server = Cinema4dGuiServer(transport, host_pid, source.get(HOST_VERSION_ENV))
    server.register_builtin_actions()
    server.start()
    try:
        while not stopped.wait(1.0):
            if not process_is_alive(host_pid):
                break
    finally:
        server.stop()
    return 0
