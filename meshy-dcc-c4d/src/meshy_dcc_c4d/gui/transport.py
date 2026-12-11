"""How the GUI sidecar reaches the Cinema 4D it serves.

The sidecar only needs four things from Cinema 4D: its status, the active
scene, a merge of one file into the active document, and a quit. ``SceneTransport``
names those. ``PluginBridgeTransport`` reaches the Meshy DCC plugin
(``c4d_plugin/meshy_dcc_c4d.pyp``) over its authenticated loopback socket;
``maxon_mcp.MaxonMcpTransport`` reaches Cinema 4D's own MCP server when the
plugin is not loaded.
"""

from __future__ import annotations

import abc
import hmac
import json
import os
import socket
import time
from dataclasses import dataclass
from typing import Any, Mapping, Optional
from uuid import uuid4

MAX_MESSAGE_BYTES = 1024 * 1024
HEALTH_TIMEOUT_SECS = 8.0
# Meshy DCC Core gives a scene import call 120 s in all. The merge gets at most
# this; the plugin drops it unrun if Cinema 4D's main thread cannot start it in
# time, and the answer (with its 5 s grace) still arrives before Core gives up.
IMPORT_TIMEOUT_SECS = 100.0
QUIT_TIMEOUT_SECS = 60.0
INSPECT_TIMEOUT_SECS = 30.0

ENV_HOST = "MESHY_DCC_C4D_BRIDGE_HOST"
ENV_PORT = "MESHY_DCC_C4D_BRIDGE_PORT"
ENV_TOKEN = "MESHY_DCC_C4D_BRIDGE_TOKEN"


class TransportError(RuntimeError):
    """Cinema 4D refused a request or could not be reached.

    ``code`` is Cinema 4D's error code when it answered (``unsaved_changes``,
    ``merge_failed``, ``timeout`` ...) and ``unreachable`` when it did not.
    ``outcome_unknown`` is true when the request may still have run.
    """

    def __init__(
        self,
        message: str,
        code: str = "unreachable",
        data: Optional[Mapping[str, Any]] = None,
        outcome_unknown: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.data = dict(data or {})
        self.outcome_unknown = outcome_unknown


class SceneTransport(abc.ABC):
    """What the sidecar asks of the Cinema 4D it serves."""

    #: Short label stored in the registry entry and returned by ``get_status``.
    kind: str = "unknown"
    #: Whether ``request_quit`` can work, so a safe stop is worth offering.
    supports_safe_stop: bool = True

    @abc.abstractmethod
    def health(self) -> dict[str, Any]:
        """Cinema 4D build, Python, active document (name, folder, changed, fps)."""

    @abc.abstractmethod
    def inspect_scene(self) -> dict[str, Any]:
        """Top-level objects, materials and layers of the active document."""

    @abc.abstractmethod
    def import_file(
        self, path: str, *, materials: bool = True, timeout: Optional[float] = None
    ) -> dict[str, Any]:
        """Merge *path* into the active document as one undo step.

        Returns the new top-level ``objects`` (``name``, ``type``,
        ``descendants``), ``materials``, ``layers``, ``restored_settings``
        (document settings the importer changed and that were put back),
        ``textures`` and ``missing_textures``. A merge that fails or adds no
        object leaves nothing in the scene and raises ``merge_failed`` or
        ``nothing_imported``. *timeout* (seconds, at most
        ``IMPORT_TIMEOUT_SECS``) is how long the merge may take to start and
        answer; a merge Cinema 4D could not start by then never runs.
        """

    @abc.abstractmethod
    def request_quit(self, discard_unsaved: bool) -> dict[str, Any]:
        """Ask Cinema 4D to quit; refused with ``unsaved_changes`` unless discarding."""

    def import_document(
        self, health: Mapping[str, Any], deadline: Optional[float] = None
    ) -> Optional[Mapping[str, Any]]:
        """The active document an import goes into, from a ``health`` answer.

        *deadline* (``time.monotonic()``) is when the import's time runs out.
        """
        document = health.get("document")
        return document if isinstance(document, Mapping) else None

    def describe(self) -> dict[str, Any]:
        return {"transport": self.kind}


@dataclass(frozen=True)
class BridgeConfig:
    host: str
    port: int
    token: str

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "BridgeConfig":
        source = os.environ if environ is None else environ
        host = source.get(ENV_HOST, "127.0.0.1").strip()
        try:
            port = int(source.get(ENV_PORT, "0").strip())
        except ValueError as exc:
            raise TransportError("%s must be an integer" % ENV_PORT, "invalid_config") from exc
        return cls(host=host, port=port, token=source.get(ENV_TOKEN, ""))

    def __post_init__(self) -> None:
        if self.host != "127.0.0.1":
            raise TransportError("The Cinema 4D bridge must be on 127.0.0.1", "invalid_config")
        if not 1 <= self.port <= 65535:
            raise TransportError("%s must be between 1 and 65535" % ENV_PORT, "invalid_config")
        if len(self.token) < 32:
            raise TransportError("%s is missing" % ENV_TOKEN, "invalid_config")


class PluginBridgeTransport(SceneTransport):
    """JSON-RPC over the Meshy DCC plugin's loopback socket, one request per connection."""

    kind = "plugin_bridge"

    def __init__(self, config: BridgeConfig) -> None:
        self._config = config

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "PluginBridgeTransport":
        return cls(BridgeConfig.from_env(environ))

    @property
    def endpoint(self) -> str:
        return "%s:%d" % (self._config.host, self._config.port)

    def describe(self) -> dict[str, Any]:
        return {"transport": self.kind, "bridge": self.endpoint}

    def health(self) -> dict[str, Any]:
        return self.call("bridge.health", timeout=HEALTH_TIMEOUT_SECS)

    def inspect_scene(self) -> dict[str, Any]:
        return self.call("scene.inspect", timeout=INSPECT_TIMEOUT_SECS)

    def import_file(
        self, path: str, *, materials: bool = True, timeout: Optional[float] = None
    ) -> dict[str, Any]:
        limit = IMPORT_TIMEOUT_SECS if timeout is None else min(timeout, IMPORT_TIMEOUT_SECS)
        return self.call("scene.import", timeout=limit, path=path, materials=materials)

    def request_quit(self, discard_unsaved: bool) -> dict[str, Any]:
        return self.call(
            "session.quit", timeout=QUIT_TIMEOUT_SECS, discard_unsaved=discard_unsaved
        )

    def call(self, method: str, *, timeout: float, **params: Any) -> dict[str, Any]:
        request_id = uuid4().hex
        envelope = {
            "jsonrpc": "2.0",
            "id": request_id,
            "token": self._config.token,
            "method": method,
            "params": params,
            # The plugin drops a request its main thread reaches after this.
            "deadline_unix_ms": int((time.time() + timeout) * 1000),
        }
        payload = json.dumps(envelope, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(payload) > MAX_MESSAGE_BYTES:
            raise TransportError("Request exceeds 1 MiB", "bad_request")
        # Once an import is sent, anything short of a proper answer leaves its outcome unknown.
        unknown = method == "scene.import"
        sent = False
        try:
            with socket.create_connection(
                (self._config.host, self._config.port), timeout=min(timeout, 10.0)
            ) as connection:
                connection.sendall(payload + b"\n")
                sent = True
                # A little longer than the plugin's own deadline, so its timeout answer arrives.
                raw = _read_line(connection, time.monotonic() + timeout + 5.0)
        except TransportError as exc:
            exc.outcome_unknown = unknown
            raise
        except OSError as exc:
            raise TransportError(
                "Cinema 4D did not answer at %s (%s)" % (self.endpoint, type(exc).__name__),
                "timeout_running" if sent else "unreachable",
                outcome_unknown=sent and unknown,
            ) from exc
        try:
            response = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise TransportError(
                "Cinema 4D returned invalid JSON", "bad_response", outcome_unknown=unknown
            ) from exc
        if not isinstance(response, dict) or response.get("jsonrpc") != "2.0":
            raise TransportError(
                "Cinema 4D returned an invalid response", "bad_response", outcome_unknown=unknown
            )
        # Bytes: compare_digest refuses str with characters outside ASCII.
        if not hmac.compare_digest(
            str(response.get("id") or "").encode("utf-8"), request_id.encode("utf-8")
        ):
            raise TransportError(
                "Cinema 4D answered another request", "bad_response", outcome_unknown=unknown
            )
        error = response.get("error")
        if error is not None:
            if not isinstance(error, dict):
                raise TransportError(str(error), "host_error", outcome_unknown=unknown)
            code = str(error.get("code") or "host_error")
            data = error.get("data")
            raise TransportError(
                str(error.get("message") or "Cinema 4D refused %s" % method),
                code,
                data if isinstance(data, dict) else None,
                outcome_unknown=code == "timeout_running" and method == "scene.import",
            )
        result = response.get("result")
        if not isinstance(result, dict):
            raise TransportError(
                "Cinema 4D returned no result for %s" % method,
                "bad_response",
                outcome_unknown=unknown,
            )
        return result


def _read_line(connection: Any, deadline: Optional[float] = None) -> bytes:
    """One answer line of at most ``MAX_MESSAGE_BYTES``, all of it before *deadline*."""
    data = bytearray()
    while True:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout("Cinema 4D's answer did not arrive in time")
            connection.settimeout(remaining)
        chunk = connection.recv(65536)
        if not chunk:
            break
        newline = chunk.find(b"\n")
        if newline >= 0:
            chunk = chunk[:newline]
        if len(data) + len(chunk) > MAX_MESSAGE_BYTES:
            raise TransportError("Cinema 4D's answer exceeds 1 MiB", "bad_response")
        data.extend(chunk)
        if newline >= 0:
            return bytes(data)
    if not data:
        raise TransportError("Cinema 4D closed the connection without an answer", "bad_response")
    return bytes(data)


_ACTIVE: Optional[SceneTransport] = None


def use_transport(transport: Optional[SceneTransport]) -> None:
    """Make *transport* the one the skill's tools use in this process."""
    global _ACTIVE
    _ACTIVE = transport


def transport_from_env(environ: Optional[Mapping[str, str]] = None) -> SceneTransport:
    """The transport this sidecar was started with.

    ``serve --mode maxon-mcp`` sets its transport with ``use_transport``; the
    plugin's sidecar reaches the plugin named in its environment.
    """
    if environ is None and _ACTIVE is not None:
        return _ACTIVE
    return PluginBridgeTransport.from_env(environ)
