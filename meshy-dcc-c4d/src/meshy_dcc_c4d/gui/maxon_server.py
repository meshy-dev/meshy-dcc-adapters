"""``meshy-dcc-c4d serve --mode maxon-mcp``: a Cinema 4D reached through its own MCP server.

For a Cinema 4D (2026.4 or later) without the Meshy DCC plugin, whose user
allowed its MCP server in Preferences > MCP and put the server's address and
token into ``MESHY_DCC_C4D_MCP_URL`` and ``MESHY_DCC_C4D_MCP_TOKEN``. The
process keeps running and looks at that server every 30 seconds (while
registered, every 5 seconds at whether Cinema 4D still runs and still owns
the port):

* The process listening on the configured port must be the Cinema 4D GUI
  (not c4dpy, Commandline, Team Render or the Agent), and the only process
  listening for that address; the token is not sent to anything else. Every
  request checks that again (at most once a second).
* Only one such service serves one Cinema 4D: it holds a lock file for that
  process in Meshy DCC Core's registry folder.
* The server must take the token and serve the tools an import needs.
* When the Meshy DCC plugin is loaded in that Cinema 4D, or another ``c4d``
  instance in Meshy DCC Core's registry already serves its process, the
  plugin's instance serves it and this one does not register: one Cinema 4D
  is never two instances. (A plugin that is loaded but has registered no
  instance after ``PLUGIN_GRACE_SECS``, its bridge switched off or failed,
  does not keep that Cinema 4D without an instance.)

Then it registers that Cinema 4D as a ``c4d`` instance under Cinema 4D's
process id, with the ``cinema4d-scene`` skill and ``capabilities.scene_import``.
It unregisters when Cinema 4D quits, when another process takes the port,
when the server refuses the token (401 or 403; nothing more is sent to it),
or when the plugin's instance appears.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Union

from ..compat import parse_build
from .maxon_mcp import (
    ENV_TOKEN,
    ENV_URL,
    TOKEN_PROMPT,
    UNREACHABLE_PROMPT,
    MaxonMcpClient,
    MaxonMcpConfig,
    MaxonMcpTransport,
)
from .process_lock import ProcessLock
from .server import Cinema4dGuiServer, process_is_alive
from .transport import TransportError, use_transport

logger = logging.getLogger(__name__)

POLL_SECS = 30.0
RETRY_SECS = 10.0
#: While registered: whether Cinema 4D still runs and no other instance took over.
#: Local checks only; Cinema 4D's server is asked every ``POLL_SECS``.
WATCH_SECS = 5.0
#: How long a request may rely on the last look at who listens on the port.
OWNER_CHECK_SECS = 1.0
#: When that look fails (lsof or the TCP table give no answer), how long the last
#: confirmed answer still holds. Any answer other than Cinema 4D alone is a no at once.
OWNER_UNKNOWN_SECS = 10.0
#: What ``listening_pid`` answers when it looked and found nobody listening for the
#: address, or more than one process: neither is the Cinema 4D the token is for.
NO_LISTENER = 0
SEVERAL_LISTENERS = -1
#: How long the plugin, once loaded, has to register its own instance before this
#: service serves that Cinema 4D anyway (the plugin's bridge is off or failed).
PLUGIN_GRACE_SECS = 60.0
#: The plugin's name in Cinema 4D's plugin list (``PLUGIN_NAME`` in the plugin).
PLUGIN_NAME = "Meshy DCC Bridge"
_NOT_GUI_NAMES = ("agent", "commandline", "team render", "teamrender", "c4dpy")


# ---------------------------------------------------------------------------
# Who listens on the port
# ---------------------------------------------------------------------------


def listening_pid(host: str, port: int) -> Optional[int]:
    """Who listens for *host*:*port* over TCP.

    The process id when exactly one process does. ``NO_LISTENER`` or
    ``SEVERAL_LISTENERS`` when the look found nobody, or more than one process
    (one on every address and another that took the loopback address next to
    it, which then gets the loopback connections). None only when the look
    itself failed: no lsof, an error, a timeout.
    """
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
    six = ":" in host
    # Only sockets that take connections of the host's address family: an IPv6-only
    # socket on [::] (lsof names it ``*``) does not serve 127.0.0.1.
    try:
        completed = subprocess.run(
            [lsof, "-nP", "-i%sTCP:%d" % ("6" if six else "4", port), "-sTCP:LISTEN", "-Fpn"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("lsof failed: %s", exc)
        return None
    # The address itself, or every address of its family (``*``), as lsof names them.
    accepted = {"[%s]" % host, "*", "[::]"} if six else {host, "*", "0.0.0.0"}
    found = set()
    pid: Optional[int] = None
    for line in completed.stdout.splitlines():
        if line.startswith("p"):
            pid = int(line[1:]) if line[1:].isdigit() else None
        elif line.startswith("n") and pid is not None:
            if line[1:].rsplit(":", 1)[0] in accepted:
                found.add(pid)
    if not found and (completed.returncode not in (0, 1) or completed.stderr.strip()):
        # lsof exits 1, silently, when nothing matches; anything else is a failed look.
        return None
    return _one_listener(found)


def _one_listener(found: set[int]) -> int:
    if len(found) == 1:
        return found.pop()
    return SEVERAL_LISTENERS if found else NO_LISTENER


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
    return _one_listener(found)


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


def serving_instances(pid: int, own_instance_id: Optional[str] = None) -> list[dict[str, Any]]:
    """Live ``c4d`` instances in Core's registry, other than ours, that serve Cinema 4D *pid*.

    Each is ``{"instance_id", "transport"}``: ``transport`` is its
    ``c4d_transport`` label (``plugin_bridge``, ``maxon_mcp``), or None while
    it is not written yet. An instance counts from the moment it registers:
    Core writes the row's ``host_pid`` then, and ``metadata.dcc_pid`` and the
    label only with a later heartbeat.
    """
    try:
        from meshy_dcc_core.install_lifecycle import query_runtime_state

        state = query_runtime_state(dcc_type="c4d", include_dead=False)
    except Exception as exc:  # noqa: BLE001 - an unreadable registry hides nothing we own
        logger.debug("registry unreadable: %s", exc)
        return []
    rows = _registry_rows(state.get("registry_dir"))
    found = []
    for entry in state.get("entries") or []:
        instance_id = str(entry.get("instance_id") or "")
        if not instance_id or instance_id == own_instance_id:
            continue
        row = rows.get(instance_id) or {}
        metadata = entry.get("metadata") if isinstance(entry.get("metadata"), Mapping) else {}
        if str(pid) not in (str(row.get("host_pid") or ""), str(metadata.get("dcc_pid") or "")):
            continue
        extras = row.get("extras") if isinstance(row.get("extras"), Mapping) else {}
        label = extras.get("c4d_transport") or metadata.get("c4d_transport")
        found.append({"instance_id": instance_id, "transport": str(label) if label else None})
    return found


def _registry_rows(folder: Any) -> dict[str, Mapping[str, Any]]:
    """The registry's rows as Core wrote them, by instance id.

    ``query_runtime_state`` leaves out ``host_pid`` and ``extras``, which are
    there from the start.
    """
    if not folder:
        return {}
    try:
        rows = json.loads((Path(str(folder)) / "services.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.debug("registry rows unreadable: %s", exc)
        return {}
    if not isinstance(rows, list):
        return {}
    return {str(row.get("instance_id")): row for row in rows if isinstance(row, Mapping)}


def makes_way_for(own_instance_id: Optional[str], others: list[Mapping[str, Any]]) -> list[str]:
    """The instances an instance of this service steps back for.

    The plugin's (or one not labelled yet) always. Another of this service
    only from the outside (*own_instance_id* None, not registered yet) or when
    its id sorts first, so of two at most one steps back.
    """
    return [
        str(item.get("instance_id"))
        for item in others
        if item.get("transport") != MaxonMcpTransport.kind
        or own_instance_id is None
        or str(item.get("instance_id")) < own_instance_id
    ]


def lock_path(pid: int, folder: Union[str, Path, None] = None) -> Optional[Path]:
    """The lock file of the service that serves Cinema 4D *pid*, in Core's registry folder.

    By process, not by address: two services configured with two addresses of
    one Cinema 4D (``127.0.0.1`` and ``[::1]``) still take turns.
    """
    if folder is None:
        try:
            from meshy_dcc_core.install_lifecycle import default_registry_dir

            folder = default_registry_dir()
        except Exception as exc:  # noqa: BLE001 - then without a lock
            logger.debug("registry folder unknown: %s", exc)
            return None
    return Path(folder) / ("c4d-maxon-mcp-%d.lock" % int(pid))


class _ListenerCheck:
    """Whether Cinema 4D *pid* still listens on the port, asked before each request.

    A yes holds ``OWNER_CHECK_SECS``. When the look fails, the last yes holds
    ``OWNER_UNKNOWN_SECS``. Any answer but Cinema 4D alone (another process,
    more than one, nobody) is a no at once.
    """

    def __init__(
        self,
        find_pid: Callable[[str, int], Optional[int]],
        config: MaxonMcpConfig,
        pid: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._find_pid = find_pid
        self._config = config
        self._pid = pid
        self._clock = clock
        self._lock = threading.Lock()
        self._confirmed = clock()

    def __call__(self) -> bool:
        with self._lock:
            now = self._clock()
            if now - self._confirmed < OWNER_CHECK_SECS:
                return True
            owner = self._find_pid(self._config.host, self._config.port)
            if owner == self._pid:
                self._confirmed = now
                return True
            return owner is None and now - self._confirmed < OWNER_UNKNOWN_SECS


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
        peers: Callable[[int, Optional[str]], list[dict[str, Any]]] = serving_instances,
        lock_dir: Union[str, Path, None] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._server_factory = server_factory
        self._find_pid = find_pid
        self._name_of = name_of
        self._is_alive = is_alive
        self._peers = peers
        self._lock_dir = lock_dir
        self._clock = clock
        self._lock = ProcessLock(None)
        self.server: Optional[Any] = None
        self.transport: Optional[MaxonMcpTransport] = None
        self.pid: Optional[int] = None
        self.state = "starting"
        self._said: Optional[str] = None
        # Looks in a row that could not tell who listens on the port.
        self._owner_unknown = 0
        # (pid, code, message) of the Cinema 4D whose server refused the token: it is not
        # asked again with that token until another Cinema 4D listens.
        self._refusal: Optional[tuple[int, str, str]] = None
        # pid -> when the plugin was first seen loaded in that Cinema 4D.
        self._plugin_seen: dict[int, float] = {}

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
        config = self.config
        if not self._is_alive(self.pid):
            self._unregister("waiting", "Cinema 4D (process %d) quit; waiting for it" % self.pid)
            return RETRY_SECS
        owner = self._find_pid(config.host, config.port)
        # A failed look once can be a slow lookup; twice ends it. Any answer but
        # Cinema 4D alone (another process, more than one, nobody) ends it at once.
        self._owner_unknown = self._owner_unknown + 1 if owner is None else 0
        if (owner is not None and owner != self.pid) or self._owner_unknown >= 2:
            if owner == SEVERAL_LISTENERS:
                why = "Another process listens at %s next to Cinema 4D (process %d)" % (
                    config.endpoint,
                    self.pid,
                )
            else:
                why = "Cinema 4D (process %d) no longer listens at %s" % (self.pid, config.endpoint)
            self._unregister(
                "waiting", "%s; the token is not sent there. Waiting for its server" % why
            )
            return RETRY_SECS
        refused = self.transport.client.refused if self.transport is not None else None
        if refused:
            message = _refusal_note(refused, config)
            self._refusal = (self.pid, refused, message)
            self._unregister(refused, message)
            return POLL_SECS
        own = getattr(self.server, "instance_id", None)
        others = makes_way_for(own, self._peers(self.pid, own))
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
                "owner_unknown",
                "Could not tell which process listens at %s; the token is not sent"
                % config.endpoint,
            )
            return RETRY_SECS
        if pid == NO_LISTENER:
            self._note(
                "unreachable",
                "Nothing listens at %s. %s" % (config.endpoint, UNREACHABLE_PROMPT),
            )
            return RETRY_SECS
        if pid == SEVERAL_LISTENERS:
            self._note(
                "not_cinema4d",
                "More than one process listens at %s; the token is not sent" % config.endpoint,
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
        if self._refusal is not None and self._refusal[0] == pid:
            # The token is the one it refused; only a restart with another token helps.
            self._note(self._refusal[1], self._refusal[2])
            return POLL_SECS
        self._refusal = None
        self._lock = ProcessLock(lock_path(pid, self._lock_dir))
        if self._lock.acquire() is False:
            self._note(
                "deferred",
                "Another meshy-dcc-c4d serve --mode maxon-mcp serves this Cinema 4D (process "
                "%d); this one waits" % pid,
            )
            return POLL_SECS
        try:
            return self._register(pid)
        finally:
            if self.server is None:
                self._lock.release()

    def _register(self, pid: int) -> float:
        config = self.config
        transport = MaxonMcpTransport(
            MaxonMcpClient(config, listener_check=_ListenerCheck(self._find_pid, config, pid))
        )
        try:
            ping = transport.probe()
        except TransportError as exc:
            if exc.code in ("unauthorized", "forbidden"):
                self._refusal = (pid, exc.code, _refusal_note(exc.code, config))
            self._note(exc.code, str(exc))
            return RETRY_SECS if exc.code in ("unreachable", "timeout") else POLL_SECS
        plugin = transport.plugin_loaded(PLUGIN_NAME)
        if plugin:
            first = self._plugin_seen.setdefault(pid, self._clock())
            if self._clock() - first < PLUGIN_GRACE_SECS:
                self._note(
                    "deferred",
                    "The Meshy DCC plugin is loaded in this Cinema 4D (process %d); its own "
                    "instance serves the scene" % pid,
                )
                return POLL_SECS
        else:
            self._plugin_seen.pop(pid, None)
        others = makes_way_for(None, self._peers(pid, None))
        if others:
            self._note(
                "deferred",
                "Another instance (%s) serves this Cinema 4D (process %d)"
                % (", ".join(others), pid),
            )
            return POLL_SECS
        if plugin:
            # Loaded, but its bridge is off or failed: no instance of its own came. A plugin
            # instance that registers later still wins (see _watch).
            logger.warning(
                "The Meshy DCC plugin is loaded in this Cinema 4D (process %d) but served no "
                "instance for %d seconds; serving it through its MCP server",
                pid,
                PLUGIN_GRACE_SECS,
            )
        version = host_version_label(ping.get("c4d_version"))
        use_transport(transport)
        server = self._server_factory(transport, pid, version, poll_secs=POLL_SECS)
        try:
            server.register_builtin_actions()
            server.start()
        except Exception:
            transport.close()
            use_transport(None)
            raise
        self.server, self.transport, self.pid = server, transport, pid
        self._owner_unknown = 0
        self._note(
            "registered",
            "Registered Cinema 4D %s (process %d) through its MCP server at %s"
            % (version or "", pid, config.endpoint),
        )
        return WATCH_SECS

    def _unregister(self, state: str, message: str) -> None:
        server, transport = self.server, self.transport
        self.server, self.transport, self.pid = None, None, None
        try:
            if transport is not None:
                transport.close()  # nothing more goes out with the token
            if server is not None:
                try:
                    server.stop()
                except Exception as exc:  # noqa: BLE001 - keep supervising
                    logger.warning("stopping the instance failed: %s", exc)
        finally:
            # Only now: a tool call while the instance stops still finds its transport.
            use_transport(None)
            self._lock.release()
        self._note(state, message)

    def close(self) -> None:
        if self.server is not None:
            self._unregister("stopped", "Stopped")
        self._lock.release()


def _refusal_note(code: str, config: MaxonMcpConfig) -> str:
    if code == "unauthorized":
        return "Cinema 4D's MCP server at %s refused the token (401). %s" % (
            config.endpoint,
            TOKEN_PROMPT,
        )
    return "Cinema 4D's MCP server at %s refused this client (403)" % config.endpoint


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
