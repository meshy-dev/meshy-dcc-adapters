"""``meshy-dcc-c4d serve --mode maxon-mcp``: a Cinema 4D reached through its own MCP server.

For a Cinema 4D (2026.4 or later) without the Meshy DCC plugin, whose user
allowed its MCP server in Preferences > MCP and put the server's address and
token into ``MESHY_DCC_C4D_MCP_URL`` and ``MESHY_DCC_C4D_MCP_TOKEN``. The
process keeps running and looks at that server every 30 seconds (while
registered, every 5 seconds at whether Cinema 4D still runs):

* The process listening on the configured port must be the Cinema 4D GUI
  (not c4dpy, Commandline, Team Render or the Agent); the token is not sent
  to anything else.
* The server must take the token and serve the tools an import needs.
* When the Meshy DCC plugin is loaded in that Cinema 4D, or another ``c4d``
  instance in Meshy DCC Core's registry already serves its process, the
  plugin's instance serves it and this one does not register: one Cinema 4D
  is never two instances.

Then it registers that Cinema 4D as a ``c4d`` instance under Cinema 4D's
process id, with the ``cinema4d-scene`` skill and ``capabilities.scene_import``,
and unregisters when Cinema 4D quits or the plugin's instance appears.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from typing import Any, Callable, Mapping, Optional

from ..compat import parse_build
from .maxon_mcp import (
    ENV_TOKEN,
    ENV_URL,
    UNREACHABLE_PROMPT,
    MaxonMcpClient,
    MaxonMcpConfig,
    MaxonMcpTransport,
)
from .server import Cinema4dGuiServer, process_is_alive
from .transport import TransportError, use_transport

logger = logging.getLogger(__name__)

POLL_SECS = 30.0
RETRY_SECS = 10.0
#: While registered: whether Cinema 4D still runs and no other instance took over.
#: Local checks only; Cinema 4D's server is asked every ``POLL_SECS``.
WATCH_SECS = 5.0
#: The plugin's name in Cinema 4D's plugin list (``PLUGIN_NAME`` in the plugin).
PLUGIN_NAME = "Meshy DCC Bridge"
_NOT_GUI_NAMES = ("agent", "commandline", "team render", "teamrender", "c4dpy")


# ---------------------------------------------------------------------------
# Who listens on the port
# ---------------------------------------------------------------------------


def listening_pid(host: str, port: int) -> Optional[int]:
    """The process listening on *host*:*port* over TCP, or None."""
    try:
        if os.name == "nt":
            return _windows_listening_pid(host, port)
        return _lsof_listening_pid(host, port)
    except Exception as exc:  # noqa: BLE001 - unknown is an answer too
        logger.debug("listening process unknown: %s", exc)
        return None


def _lsof_listening_pid(host: str, port: int) -> Optional[int]:
    lsof = shutil.which("lsof") or ("/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else None)
    if lsof is None:
        return None
    completed = subprocess.run(
        [lsof, "-nP", "-iTCP:%d" % port, "-sTCP:LISTEN", "-Fpn"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    # The address itself, or every address of its family (``*``), as lsof names them.
    accepted = {"[%s]" % host, "*", "[::]"} if ":" in host else {host, "*", "0.0.0.0"}
    found = set()
    pid: Optional[int] = None
    for line in completed.stdout.splitlines():
        if line.startswith("p"):
            pid = int(line[1:]) if line[1:].isdigit() else None
        elif line.startswith("n") and pid is not None:
            if line[1:].rsplit(":", 1)[0] in accepted:
                found.add(pid)
    return found.pop() if len(found) == 1 else None


def _windows_listening_pid(host: str, port: int) -> Optional[int]:
    import ctypes
    import socket
    from ctypes import wintypes

    six = ":" in host
    family = socket.AF_INET6 if six else socket.AF_INET
    wanted = socket.inet_pton(family, host)
    table_class = 3  # TCP_TABLE_OWNER_PID_LISTENER
    iphlpapi = ctypes.WinDLL("iphlpapi")
    get_table = iphlpapi.GetExtendedTcpTable
    get_table.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
        wintypes.ULONG,
        ctypes.c_int,
        wintypes.ULONG,
    ]
    get_table.restype = wintypes.DWORD
    size = wintypes.DWORD(0)
    get_table(None, ctypes.byref(size), False, family, table_class, 0)
    for _ in range(3):
        buffer = ctypes.create_string_buffer(size.value)
        status = get_table(buffer, ctypes.byref(size), False, family, table_class, 0)
        if status == 0:
            break
        if status != 122:  # ERROR_INSUFFICIENT_BUFFER: the table grew
            return None
    else:
        return None
    raw = buffer.raw
    count = int.from_bytes(raw[0:4], "little")
    # MIB_TCPROW_OWNER_PID: state, local addr, local port, remote addr, remote port, pid.
    # MIB_TCP6ROW_OWNER_PID: local addr[16], scope, local port, remote addr[16], scope,
    # remote port, state, pid.
    row_size = 56 if six else 24
    found = set()
    for index in range(count):
        row = raw[4 + index * row_size : 4 + (index + 1) * row_size]
        if len(row) < row_size:
            break
        if six:
            address, local_port, pid = row[0:16], row[20:24], row[52:56]
        else:
            address, local_port, pid = row[4:8], row[8:12], row[20:24]
        # The port is in network order in the low two bytes.
        if int.from_bytes(local_port[0:2], "big") != port:
            continue
        if address == wanted or address == bytes(len(wanted)):
            found.add(int.from_bytes(pid, "little"))
    return found.pop() if len(found) == 1 else None


def process_name(pid: int) -> Optional[str]:
    """The executable path of process *pid*, or None."""
    try:
        if os.name == "nt":
            return _windows_process_name(pid)
        completed = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "comm="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        name = completed.stdout.strip()
        return name or None
    except Exception as exc:  # noqa: BLE001
        logger.debug("process name unknown: %s", exc)
        return None


def _windows_process_name(pid: int) -> Optional[str]:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return None
        return buffer.value
    finally:
        kernel32.CloseHandle(handle)


def is_cinema4d_gui(executable: Optional[str]) -> bool:
    """Whether *executable* is the interactive Cinema 4D (not c4dpy, Commandline, Team Render)."""
    name = re.split(r"[\\/]", str(executable or "").rstrip("/\\"))[-1].lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name.startswith("cinema 4d") and not any(part in name for part in _NOT_GUI_NAMES)


def host_version_label(build: Any) -> Optional[str]:
    """``2027.1.0`` from ``2027100``."""
    value = parse_build(build)
    if value is None or value < 2000000:
        return None
    return "%d.%d.%d" % (value // 1000, (value % 1000) // 100, value % 100)


# ---------------------------------------------------------------------------
# The other instances
# ---------------------------------------------------------------------------


def serving_instances(pid: int, own_instance_id: Optional[str] = None) -> list[str]:
    """Live ``c4d`` instances in Core's registry, other than ours, that serve Cinema 4D *pid*."""
    try:
        from meshy_dcc_core.install_lifecycle import query_runtime_state

        state = query_runtime_state(dcc_type="c4d", include_dead=False)
    except Exception as exc:  # noqa: BLE001 - an unreadable registry hides nothing we own
        logger.debug("registry unreadable: %s", exc)
        return []
    found = []
    for entry in state.get("entries") or []:
        metadata = entry.get("metadata") or {}
        if str(metadata.get("dcc_pid") or "") != str(pid):
            continue
        instance_id = entry.get("instance_id")
        if instance_id and instance_id != own_instance_id:
            found.append(str(instance_id))
    return found


# ---------------------------------------------------------------------------
# Supervisor
# ---------------------------------------------------------------------------


class MaxonSupervisor:
    """Registers the Cinema 4D behind one MCP server while it is there and has no plugin."""

    def __init__(
        self,
        config: MaxonMcpConfig,
        *,
        server_factory: Callable[..., Any] = Cinema4dGuiServer,
        find_pid: Callable[[str, int], Optional[int]] = listening_pid,
        name_of: Callable[[int], Optional[str]] = process_name,
        is_alive: Callable[[int], bool] = process_is_alive,
        peers: Callable[[int, Optional[str]], list[str]] = serving_instances,
    ) -> None:
        self.config = config
        self._server_factory = server_factory
        self._find_pid = find_pid
        self._name_of = name_of
        self._is_alive = is_alive
        self._peers = peers
        self.server: Optional[Any] = None
        self.transport: Optional[MaxonMcpTransport] = None
        self.pid: Optional[int] = None
        self.state = "starting"
        self._said: Optional[str] = None

    def _note(self, state: str, message: str) -> None:
        """Log *message* once per change of state."""
        self.state = state
        if message == self._said:
            return
        self._said = message
        if state == "registered":
            logger.info("%s", message)
        else:
            logger.warning("%s", message)

    def step(self) -> float:
        """Look once; return how long to wait before the next look."""
        if self.server is not None:
            return self._watch()
        return self._try_register()

    def _watch(self) -> float:
        assert self.pid is not None
        if not self._is_alive(self.pid):
            self._unregister("waiting", "Cinema 4D (process %d) quit; waiting for it" % self.pid)
            return RETRY_SECS
        own = getattr(self.server, "instance_id", None)
        others = self._peers(self.pid, own)
        if others:
            self._unregister(
                "deferred",
                "Another instance (%s) serves this Cinema 4D; this one stepped back"
                % ", ".join(others),
            )
            return POLL_SECS
        return WATCH_SECS

    def _try_register(self) -> float:
        config = self.config
        pid = self._find_pid(config.host, config.port)
        if pid is None:
            self._note(
                "unreachable",
                "Nothing listens at %s. %s" % (config.endpoint, UNREACHABLE_PROMPT),
            )
            return RETRY_SECS
        executable = self._name_of(pid)
        if not is_cinema4d_gui(executable):
            self._note(
                "not_cinema4d",
                "%s is served by %s (process %d), not by the Cinema 4D GUI; the token is not sent"
                % (config.endpoint, os.path.basename(str(executable or "an unknown program")), pid),
            )
            return RETRY_SECS
        transport = MaxonMcpTransport(MaxonMcpClient(config))
        try:
            ping = transport.probe()
        except TransportError as exc:
            self._note(exc.code, str(exc))
            return RETRY_SECS if exc.code in ("unreachable", "timeout") else POLL_SECS
        if transport.plugin_loaded(PLUGIN_NAME):
            self._note(
                "deferred",
                "The Meshy DCC plugin is loaded in this Cinema 4D (process %d); its own "
                "instance serves the scene" % pid,
            )
            return POLL_SECS
        others = self._peers(pid, None)
        if others:
            self._note(
                "deferred",
                "Another instance (%s) serves this Cinema 4D (process %d)"
                % (", ".join(others), pid),
            )
            return POLL_SECS
        version = host_version_label(ping.get("c4d_version"))
        use_transport(transport)
        server = self._server_factory(transport, pid, version, poll_secs=POLL_SECS)
        try:
            server.register_builtin_actions()
            server.start()
        except Exception:
            use_transport(None)
            raise
        self.server, self.transport, self.pid = server, transport, pid
        self._note(
            "registered",
            "Registered Cinema 4D %s (process %d) through its MCP server at %s"
            % (version or "", pid, config.endpoint),
        )
        return WATCH_SECS

    def _unregister(self, state: str, message: str) -> None:
        server, self.server = self.server, None
        self.transport, self.pid = None, None
        use_transport(None)
        if server is not None:
            try:
                server.stop()
            except Exception as exc:  # noqa: BLE001 - keep supervising
                logger.warning("stopping the instance failed: %s", exc)
        self._note(state, message)

    def close(self) -> None:
        if self.server is not None:
            self._unregister("stopped", "Stopped")


def run_maxon_mcp(environ: Optional[Mapping[str, str]] = None) -> int:
    source = os.environ if environ is None else environ
    try:
        config = MaxonMcpConfig.from_env(source)
    except TransportError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if config is None:
        print(
            "Set %s (for example http://127.0.0.1:5556/mcp) and %s to the address and Auth "
            "Token in Cinema 4D's Preferences > MCP." % (ENV_URL, ENV_TOKEN),
            file=sys.stderr,
        )
        return 2
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stopped = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    supervisor = MaxonSupervisor(config)
    try:
        while not stopped.is_set():
            try:
                wait = supervisor.step()
            except Exception:  # noqa: BLE001 - keep supervising; the log has the details
                logger.exception("Cinema 4D's MCP server could not be served")
                wait = POLL_SECS
            stopped.wait(wait)
    finally:
        supervisor.close()
    return 0
