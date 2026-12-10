"""Authenticated loopback client for the SketchUp Ruby extension."""

from __future__ import annotations

import hmac
import json
import os
import socket
import time
from dataclasses import dataclass
from typing import Any, Optional
from uuid import uuid4

from .write_contract import WRITE_VERIFICATION_CODE, WriteVerificationError

MAX_MESSAGE_BYTES = 1024 * 1024
_LOOPBACK_HOSTS = {"127.0.0.1"}

# Timeout for the live host handshake the doctor runs. Deliberately short: the
# sidecar is launched by SketchUp and answers bridge.health immediately, so a
# long timeout would only make an unreachable host look slow rather than absent.
STATUS_TIMEOUT_SECS = 8.0


# Host data allowed to travel next to a host error to the caller. Anything else
# the host sends stays in ``BridgeError.data`` and never reaches a result.
HOST_ERROR_CONTEXT_KEYS = ("last_stop",)


class BridgeError(RuntimeError):
    """Raised when the SketchUp host bridge rejects or cannot complete a call.

    ``code`` is the host's error code when SketchUp answered with one (for
    example ``unsaved_changes``), and ``None`` when the bridge itself failed.
    ``data`` is what the host sent with the error (for example ``last_stop``
    when a status query finds no model focused), empty otherwise. ``sent`` is
    False when the request never reached SketchUp (no connection could be
    made), so the command did not run; otherwise it may have.
    """

    def __init__(
        self,
        message: str,
        code: Optional[str] = None,
        data: Optional[dict[str, Any]] = None,
        *,
        sent: Optional[bool] = None,
    ):
        super().__init__(message)
        self.code = code
        self.data = dict(data or {})
        self.sent = sent

    @property
    def context(self) -> dict[str, Any]:
        """The host data a caller may show next to the error: known keys only."""
        return {key: self.data[key] for key in HOST_ERROR_CONTEXT_KEYS if key in self.data}


@dataclass(frozen=True)
class BridgeConfig:
    """Validated connection settings shared by all SketchUp skill wrappers."""

    host: str
    port: int
    token: str
    timeout: float = 620.0

    @classmethod
    def from_env(cls) -> "BridgeConfig":
        host = os.environ.get("MESHY_DCC_SKETCHUP_BRIDGE_HOST", "127.0.0.1").strip()
        port_text = os.environ.get("MESHY_DCC_SKETCHUP_BRIDGE_PORT", "0").strip()
        token = os.environ.get("MESHY_DCC_SKETCHUP_BRIDGE_TOKEN", "")
        timeout_text = os.environ.get("MESHY_DCC_SKETCHUP_BRIDGE_TIMEOUT", "620").strip()
        try:
            port = int(port_text)
        except ValueError as exc:
            raise BridgeError("MESHY_DCC_SKETCHUP_BRIDGE_PORT must be an integer") from exc
        try:
            timeout = float(timeout_text)
        except ValueError as exc:
            raise BridgeError("MESHY_DCC_SKETCHUP_BRIDGE_TIMEOUT must be numeric") from exc
        return cls(host=host, port=port, token=token, timeout=timeout)

    def __post_init__(self) -> None:
        if self.host.casefold() not in _LOOPBACK_HOSTS:
            raise BridgeError("SketchUp bridge host must be loopback")
        if not 1 <= self.port <= 65535:
            raise BridgeError("MESHY_DCC_SKETCHUP_BRIDGE_PORT must be between 1 and 65535")
        if not self.token:
            raise BridgeError("MESHY_DCC_SKETCHUP_BRIDGE_TOKEN is required")
        if not 0 < self.timeout <= 3600:
            raise BridgeError(
                "MESHY_DCC_SKETCHUP_BRIDGE_TIMEOUT must be between 0 and 3600 seconds"
            )


class SketchupBridge:
    """Call the bounded command map owned by one SketchUp process."""

    def __init__(self, config: BridgeConfig):
        self._config = config

    @classmethod
    def from_env(cls) -> "SketchupBridge":
        return cls(BridgeConfig.from_env())

    @property
    def endpoint(self) -> str:
        return f"{self._config.host}:{self._config.port}"

    def status(self) -> dict[str, Any]:
        try:
            result = self.call("bridge.health", timeout=STATUS_TIMEOUT_SECS)
        except (BridgeError, OSError, ValueError) as exc:
            return {
                **(exc.context if isinstance(exc, BridgeError) else {}),
                "ready": False,
                "bridge": self.endpoint,
                "mode": "SketchUp Ruby extension + external Meshy DCC sidecar",
                "error": str(exc),
            }
        if not isinstance(result, dict):
            raise BridgeError("SketchUp bridge health response must be an object")
        return {
            "ready": True,
            "bridge": self.endpoint,
            "mode": "SketchUp Ruby extension + external Meshy DCC sidecar",
            **result,
        }

    def call(self, method: str, *, timeout: Optional[float] = None, **params: Any) -> Any:
        if not isinstance(method, str) or not method.strip():
            raise ValueError("method must be a non-empty string")
        request_timeout = self._config.timeout if timeout is None else float(timeout)
        if not 0 < request_timeout <= 3600:
            raise ValueError("timeout must be between 0 and 3600 seconds")

        request_id = uuid4().hex
        request_params = dict(params)
        if method != "bridge.health":
            request_params["_meshy_dcc_deadline_unix_ms"] = int(
                (time.time() + request_timeout) * 1000
            )
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "token": self._config.token,
                "method": method,
                "params": request_params,
            },
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if len(payload) > MAX_MESSAGE_BYTES:
            raise ValueError("SketchUp bridge request exceeds 1 MiB")

        try:
            connection = socket.create_connection(
                (self._config.host, self._config.port),
                timeout=min(request_timeout, 10.0),
            )
        except OSError as exc:
            raise BridgeError(
                f"SketchUp bridge unavailable at {self.endpoint}", sent=False
            ) from exc
        try:
            with connection:
                connection.settimeout(request_timeout)
                connection.sendall(payload + b"\n")
                response = _read_line(connection)
        except OSError as exc:
            raise BridgeError(f"SketchUp bridge unavailable at {self.endpoint}") from exc

        try:
            envelope = json.loads(response.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BridgeError("SketchUp bridge returned invalid JSON") from exc
        if not isinstance(envelope, dict):
            raise BridgeError("SketchUp bridge returned a non-object response")
        if envelope.get("jsonrpc") != "2.0":
            raise BridgeError("SketchUp bridge returned an invalid JSON-RPC version")
        response_id = str(envelope.get("id", ""))
        if not hmac.compare_digest(response_id, request_id):
            raise BridgeError(
                "SketchUp bridge response id does not match the request "
                f"(expected {request_id}, received {response_id or '<missing>'})"
            )
        error = envelope.get("error")
        if error:
            if isinstance(error, dict):
                code = str(error.get("code") or "host_error")
                message = str(error.get("message") or "SketchUp command failed")
                if code == WRITE_VERIFICATION_CODE:
                    # A read-back disagreement carries its structured payload
                    # under `data`. Rebuild the exception here so the caller
                    # branches on check/expected/actual instead of parsing prose.
                    payload = error.get("data")
                    if isinstance(payload, dict):
                        raise WriteVerificationError.from_payload(payload)
                data = error.get("data")
                raise BridgeError(
                    f"{code}: {message}", code=code, data=data if isinstance(data, dict) else None
                )
            raise BridgeError(str(error))
        if "result" not in envelope:
            raise BridgeError("SketchUp bridge response is missing result")
        return envelope["result"]


def _read_line(connection: socket.socket) -> bytes:
    chunks = bytearray()
    while len(chunks) <= MAX_MESSAGE_BYTES:
        chunk = connection.recv(min(65536, MAX_MESSAGE_BYTES + 1 - len(chunks)))
        if not chunk:
            break
        newline = chunk.find(b"\n")
        chunks.extend(chunk if newline < 0 else chunk[:newline])
        if newline >= 0:
            break
    if len(chunks) > MAX_MESSAGE_BYTES:
        raise BridgeError("SketchUp bridge response exceeds 1 MiB")
    if not chunks:
        raise BridgeError("SketchUp bridge closed without a response")
    return bytes(chunks)


def get_bridge() -> SketchupBridge:
    return SketchupBridge.from_env()


def is_connected() -> bool:
    """Return whether the configured SketchUp bridge completed a health call."""
    try:
        return bool(get_bridge().status().get("ready"))
    except (BridgeError, OSError, ValueError):
        return False
