"""Cinema 4D's own MCP server (Cinema 4D 2026.4 and later) as a way into the open scene.

Used only when the Meshy DCC plugin is not loaded: ``meshy-dcc-c4d serve --mode
maxon-mcp`` (``gui/maxon_server.py``) connects to the server the user allowed in
Cinema 4D's Preferences > MCP and registers that Cinema 4D with Meshy DCC Core.

Configuration is the user's own: ``MESHY_DCC_C4D_MCP_URL`` (an ``http`` URL on
``127.0.0.1`` or ``[::1]``, for example ``http://127.0.0.1:5556/mcp``) and
``MESHY_DCC_C4D_MCP_TOKEN`` (the Auth Token shown in that preference page).
Nothing here reads Cinema 4D's preference folder or any other Maxon file, and
the token never appears in a log line, an error or a result.

The client speaks MCP Streamable HTTP: every JSON-RPC message is one POST to
the URL, answered with JSON or a server-sent event stream. It never uses a
proxy, so a loopback request cannot leave the machine.
"""

from __future__ import annotations

import codecs
import functools
import hashlib
import http.client
import ipaddress
import itertools
import json
import logging
import os
import posixpath
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlsplit

from .transport import (
    HEALTH_TIMEOUT_SECS,
    IMPORT_TIMEOUT_SECS,
    SceneTransport,
    TransportError,
)

logger = logging.getLogger(__name__)

ENV_URL = "MESHY_DCC_C4D_MCP_URL"
ENV_TOKEN = "MESHY_DCC_C4D_MCP_TOKEN"
PROTOCOL_VERSION = "2025-06-18"
CALL_TIMEOUT_SECS = 20.0
CONNECT_TIMEOUT_SECS = 5.0
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_TOKEN_CHARS = 4096
#: How much of an error page is read, and how much of it (once redacted) an error shows.
ERROR_READ_BYTES = 64 * 1024
ERROR_DETAIL_CHARS = 200
#: Longest protocol version or session id taken from the server for a request header.
MAX_HEADER_CHARS = 1024
CLIENT_INFO = {"name": "meshy-dcc-c4d", "version": "0"}
_LOOPBACK = (ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1"))
_BEARER = re.compile(r"\bBearer\s+\S+", re.IGNORECASE)
_LINE_END = re.compile(r"\r\n|\r|\n")
#: Answers after which nothing more is sent to the server.
_REFUSALS = ("unauthorized", "forbidden")
#: Errors that say Cinema 4D's server cannot be used at all right now.
_FATAL = ("unreachable", "unauthorized", "forbidden", "listener_changed")

UNREACHABLE_PROMPT = (
    "Start Cinema 4D 2026.4 or later and allow its server in Preferences > MCP > Allow MCP "
    "Server, or install the Meshy DCC plugin (meshy-dcc-c4d install --gui)."
)
TOKEN_PROMPT = (
    "Copy the Auth Token from Cinema 4D's Preferences > MCP into %s, then start the "
    "connector again." % ENV_TOKEN
)


@dataclass(frozen=True)
class MaxonMcpConfig:
    """Where Cinema 4D's MCP server listens and the token it expects.

    Only an ``http`` URL on 127.0.0.1 or ::1, with a port and without a query
    or fragment, is accepted: the server has no TLS, and the token must not
    travel beyond this machine.
    """

    url: str
    token: str = field(repr=False)
    host: str = field(init=False, repr=False)
    port: int = field(init=False, repr=False)
    path: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        url = self.url
        # urlsplit drops tabs and line breaks and keeps spaces; refuse them all up front.
        if any(not 0x21 <= ord(char) <= 0x7E for char in url) or "?" in url or "#" in url:
            raise TransportError(
                "%s must be a plain URL: visible ASCII only, without spaces, a query or a "
                "fragment" % ENV_URL,
                "invalid_config",
            )
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError as exc:
            raise TransportError("%s is not a valid URL" % ENV_URL, "invalid_config") from exc
        if parts.scheme != "http":
            raise TransportError(
                "%s must be an http:// URL (Cinema 4D's MCP server has no TLS)" % ENV_URL,
                "invalid_config",
            )
        if parts.username is not None or parts.password is not None:
            raise TransportError(
                "%s must not carry a user name or password" % ENV_URL, "invalid_config"
            )
        host = parts.hostname or ""
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address not in _LOOPBACK:
            raise TransportError(
                "%s must point at this machine: 127.0.0.1 or [::1], not %r" % (ENV_URL, host),
                "invalid_config",
            )
        if port is None or not 1 <= port <= 65535:
            raise TransportError(
                "%s must name the port (1-65535), for example :5556" % ENV_URL, "invalid_config"
            )
        token = self.token
        if not token:
            raise TransportError("%s is not set" % ENV_TOKEN, "invalid_config")
        if len(token) > MAX_TOKEN_CHARS or any(not 0x21 <= ord(char) <= 0x7E for char in token):
            raise TransportError(
                "%s must be the token text only, without spaces or line breaks" % ENV_TOKEN,
                "invalid_config",
            )
        object.__setattr__(self, "host", str(address))
        object.__setattr__(self, "port", port)
        object.__setattr__(self, "path", parts.path or "/")

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> Optional["MaxonMcpConfig"]:
        """The configured server, or None when neither variable is set."""
        source = os.environ if environ is None else environ
        url = (source.get(ENV_URL) or "").strip()
        token = (source.get(ENV_TOKEN) or "").strip()
        if not url and not token:
            return None
        if not url:
            raise TransportError("%s is not set" % ENV_URL, "invalid_config")
        return cls(url=url, token=token)

    @property
    def endpoint(self) -> str:
        """The URL without the token, for messages."""
        host = "[%s]" % self.host if ":" in self.host else self.host
        return "http://%s:%d%s" % (host, self.port, self.path)


def deadline_for(timeout: Optional[float] = None, deadline: Optional[float] = None) -> float:
    """A ``time.monotonic()`` deadline: *deadline*, *timeout* from now, or the sooner of both."""
    if deadline is None:
        return time.monotonic() + (CALL_TIMEOUT_SECS if timeout is None else timeout)
    if timeout is None:
        return deadline
    return min(deadline, time.monotonic() + timeout)


class MaxonMcpClient:
    """A minimal MCP Streamable HTTP client for one Cinema 4D MCP server.

    ``call_tool`` returns the tool's structured result (or its JSON text
    content). Every failure is a ``TransportError`` whose message never holds
    the token: ``unreachable`` (nothing listens), ``unauthorized`` (401),
    ``forbidden`` (403), ``timeout`` (no answer in time; ``timeout_running``
    once the request was sent), ``tool_unavailable`` (the tool is not served,
    for example its tool group is switched off), ``tool_error`` (the tool
    refused; ``exec_python_disabled`` when the preference blocks it),
    ``listener_changed`` (``listener_check`` says the port is no longer the
    Cinema 4D this client was made for) and ``bad_response``.

    Each call has one deadline on the monotonic clock; no request waits past
    it. After a 401 or 403 nothing more is sent: the token is not offered
    again to a server that refused it. Threads may share a client.
    """

    def __init__(
        self, config: MaxonMcpConfig, *, listener_check: Optional[Callable[[], bool]] = None
    ) -> None:
        self.config = config
        #: Asked before every connection; False means the token is not sent.
        self.listener_check = listener_check
        self._session: Optional[str] = None
        self._protocol: Optional[str] = None
        self._server: dict[str, Any] = {}
        self._refused: Optional[str] = None
        self._closed = False
        self._ids = itertools.count(1)
        # One initialization at a time; ``_state`` guards the fields above.
        self._lock = threading.Lock()
        self._state = threading.Lock()

    # -- public ------------------------------------------------------------

    @property
    def server_info(self) -> dict[str, Any]:
        return dict(self._server)

    @property
    def refused(self) -> Optional[str]:
        """``unauthorized`` or ``forbidden`` once the server refused the token, else None."""
        return self._refused

    def close(self) -> None:
        """Send nothing more: the instance this client served is gone."""
        with self._state:
            self._closed = True

    def initialize(
        self, timeout: Optional[float] = None, *, deadline: Optional[float] = None
    ) -> dict[str, Any]:
        until = deadline_for(timeout, deadline)
        self._acquire(until)
        try:
            return self._initialize(until)
        finally:
            self._lock.release()

    def list_tools(
        self, timeout: Optional[float] = None, *, deadline: Optional[float] = None
    ) -> dict[str, dict[str, Any]]:
        until = deadline_for(timeout, deadline)
        for attempt in (1, 2):
            self._ensure(until)
            try:
                return self._list_tools(until)
            except TransportError as exc:
                # The server restarted and forgot the session: once more in a new one.
                if exc.code == "session_lost" and attempt == 1:
                    continue
                raise
        raise AssertionError("unreachable")  # pragma: no cover

    def call_tool(
        self,
        name: str,
        arguments: Optional[Mapping[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
        deadline: Optional[float] = None,
        changes_scene: bool = False,
    ) -> Any:
        """Run one tool and return its result.

        *changes_scene*: once such a call is sent, anything short of an answer
        is ``outcome_unknown`` (the tool may have run in Cinema 4D). A server
        that forgot the session (it restarted) is asked once more in a new one;
        it never ran the call it did not know the session of.
        """
        until = deadline_for(timeout, deadline)
        params = {"name": name, "arguments": dict(arguments or {})}
        for attempt in (1, 2):
            self._ensure(until)
            try:
                result = self._call("tools/call", params, until)
            except TransportError as exc:
                if exc.code == "session_lost" and attempt == 1:
                    continue
                # An error answer (HTTP or JSON-RPC) may come while the tool still runs.
                if changes_scene and exc.code in ("timeout_running", "bad_response", "host_error"):
                    exc.outcome_unknown = True
                raise
            return self._tool_result(name, result, changes_scene)
        raise AssertionError("unreachable")  # pragma: no cover

    # -- protocol ----------------------------------------------------------

    def _acquire(self, deadline: float) -> None:
        if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise TransportError(
                "Cinema 4D's MCP server could not be asked in time", "timeout"
            )

    def _ensure(self, deadline: float) -> None:
        if self._protocol is not None:
            return
        self._acquire(deadline)
        try:
            if self._protocol is None:
                self._initialize(deadline)
        finally:
            self._lock.release()

    def _initialize(self, deadline: float) -> dict[str, Any]:
        with self._state:
            self._session = None
            self._protocol = None
        result, session = self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": dict(CLIENT_INFO),
            },
            deadline,
            None,
            None,
        )
        if not isinstance(result, dict):
            raise TransportError("Cinema 4D's MCP server sent no initialize result", "bad_response")
        protocol = _header_value(
            result.get("protocolVersion") or PROTOCOL_VERSION, "protocol version"
        )
        self._post(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            deadline,
            session=session,
            protocol=protocol,
        )
        # Only a complete handshake counts; a failed one starts over next time.
        info = result.get("serverInfo")
        self._server = dict(info) if isinstance(info, dict) else {}
        with self._state:
            self._session, self._protocol = session, protocol
        return result

    def _list_tools(self, deadline: float) -> dict[str, dict[str, Any]]:
        tools: dict[str, dict[str, Any]] = {}
        cursor = None
        for _ in range(20):
            params: dict[str, Any] = {"cursor": cursor} if cursor else {}
            result = self._call("tools/list", params, deadline)
            if not isinstance(result, dict):
                raise TransportError("Cinema 4D's MCP server sent no tool list", "bad_response")
            listed = result.get("tools")
            if not isinstance(listed, list):
                raise TransportError("Cinema 4D's MCP server sent no tool list", "bad_response")
            for tool in listed:
                if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                    tools[tool["name"]] = tool
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def _call(self, method: str, params: Mapping[str, Any], deadline: float) -> Any:
        """One request in the current session; a session the answer names is kept."""
        with self._state:
            session, protocol = self._session, self._protocol
        result, named = self._request(method, params, deadline, session, protocol)
        if named and named != session:
            with self._state:
                if self._session == session:
                    self._session = named
        return result

    def _redact(self, text: Any) -> str:
        value = str(text)
        token = self.config.token
        if token and token in value:
            value = value.replace(token, "<token>")
        # Whatever else an answer calls a bearer credential.
        return _BEARER.sub("Bearer <token>", value)

    def _request(
        self,
        method: str,
        params: Mapping[str, Any],
        deadline: float,
        session: Optional[str],
        protocol: Optional[str],
    ) -> tuple[Any, Optional[str]]:
        request_id = next(self._ids)
        messages, named = self._post(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)},
            deadline,
            request_id=request_id,
            session=session,
            protocol=protocol,
        )
        for message in messages:
            if not isinstance(message, dict) or message.get("id") != request_id:
                continue
            error = message.get("error")
            if error is not None:
                detail = error.get("message") if isinstance(error, dict) else error
                code = error.get("code") if isinstance(error, dict) else None
                text = self._redact(detail or "error")
                if code == -32602 and method == "tools/call" and "tool" in text.lower():
                    raise TransportError(
                        "Cinema 4D's MCP server does not serve %s: %s"
                        % (params.get("name"), text),
                        "tool_unavailable",
                    )
                raise TransportError(
                    "Cinema 4D's MCP server refused %s: %s" % (method, text), "host_error"
                )
            return message.get("result"), named
        raise TransportError(
            "Cinema 4D's MCP server sent no answer to %s" % method, "bad_response"
        )

    def _post(
        self,
        message: Mapping[str, Any],
        deadline: float,
        *,
        request_id: Optional[int] = None,
        session: Optional[str] = None,
        protocol: Optional[str] = None,
    ) -> tuple[list[Any], Optional[str]]:
        """POST one message; return the JSON-RPC messages of the answer and the session it names.

        For a request (*request_id*), an event stream is read only until the
        answer with that id arrives.
        """
        config = self.config
        with self._state:
            closed, refused = self._closed, self._refused
        if closed:
            raise TransportError(
                "The connector no longer uses %s; nothing was sent" % config.endpoint,
                "unreachable",
            )
        if refused:
            raise TransportError(
                "%s The token is not sent to it again." % _refusal(refused, config.endpoint),
                refused,
            )
        if self.listener_check is not None and not self.listener_check():
            raise TransportError(
                "%s is no longer served by the Cinema 4D this connector registered; the token "
                "is not sent" % config.endpoint,
                "listener_changed",
            )
        body = json.dumps(message, separators=(",", ":"), allow_nan=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + config.token,
        }
        if session:
            headers["Mcp-Session-Id"] = session
        if protocol:
            headers["MCP-Protocol-Version"] = protocol
        left = deadline - time.monotonic()
        if left <= 0:
            raise TransportError(
                "No time was left to ask Cinema 4D's MCP server", "timeout"
            )
        connection = http.client.HTTPConnection(
            config.host, config.port, timeout=min(CONNECT_TIMEOUT_SECS, left)
        )
        sent = False
        try:
            try:
                connection.connect()
            except OSError as exc:
                raise TransportError(
                    "Cinema 4D's MCP server is not reachable at %s (%s)"
                    % (config.endpoint, type(exc).__name__),
                    "unreachable",
                ) from exc
            # The connection lets go of its socket once a closing answer arrives;
            # the answer is still read through it.
            sock = connection.sock
            try:
                sock.settimeout(_remaining(deadline))
                connection.request("POST", config.path, body=body, headers=headers)
                sent = True
                sock.settimeout(_remaining(deadline))
                response = connection.getresponse()
                return self._answer(response, sock, deadline, message, request_id, session)
            except (socket.timeout, TimeoutError) as exc:
                raise TransportError(
                    "Cinema 4D's MCP server did not answer in time",
                    "timeout_running" if sent else "timeout",
                ) from exc
            except (OSError, http.client.HTTPException) as exc:
                raise TransportError(
                    "The connection to Cinema 4D's MCP server broke (%s)" % type(exc).__name__,
                    "bad_response" if sent else "unreachable",
                ) from exc
        finally:
            connection.close()

    def _answer(
        self,
        response: http.client.HTTPResponse,
        sock: socket.socket,
        deadline: float,
        message: Mapping[str, Any],
        request_id: Optional[int],
        session: Optional[str],
    ) -> tuple[list[Any], Optional[str]]:
        config = self.config
        status = response.status
        if status in (401, 403):
            code = _REFUSALS[0] if status == 401 else _REFUSALS[1]
            with self._state:
                self._refused = code
            raise TransportError(_refusal(code, config.endpoint), code)
        if 300 <= status < 400:
            raise TransportError(
                "Cinema 4D's MCP server at %s answered with a redirect (HTTP %d); the connector "
                "does not follow redirects" % (config.endpoint, status),
                "host_error",
            )
        if status == 404 and session and message.get("method") != "initialize":
            # The server forgot the session this request named (Cinema 4D or its server restarted).
            with self._state:
                if self._session == session:
                    self._session = None
                    self._protocol = None
            raise TransportError(
                "Cinema 4D's MCP server ended the session; it restarted", "session_lost"
            )
        if status >= 400:
            detail = self._error_detail(response, sock, deadline)
            raise TransportError(
                "Cinema 4D's MCP server answered HTTP %d%s"
                % (status, ": " + detail if detail else ""),
                "host_error",
            )
        if status not in (200, 202):
            raise TransportError(
                "Cinema 4D's MCP server answered HTTP %d, which MCP does not use here" % status,
                "bad_response",
            )
        named = response.getheader("mcp-session-id") or None
        if named is not None:
            _header_value(named, "session id")
        if status == 202 or request_id is None:
            return [], named
        kind = (response.getheader("content-type") or "").split(";", 1)[0].strip().lower()
        if kind == "text/event-stream":
            return _read_events(response, sock, deadline, request_id), named
        return _json_messages(_read_body(response, sock, deadline)), named

    def _error_detail(
        self, response: http.client.HTTPResponse, sock: socket.socket, deadline: float
    ) -> str:
        """The start of an error page, the token taken out before it is cut short."""
        try:
            raw = _read_body(response, sock, deadline, limit=ERROR_READ_BYTES, cut=True)
        except Exception:  # noqa: BLE001 - the status says enough without the page
            return ""
        text = self._redact(raw.decode("utf-8", "replace"))
        if len(raw) >= ERROR_READ_BYTES:
            # Cut short: the page may end in the start of the token, which redaction
            # cannot match; that start goes too.
            text = _without_token_start(text, self.config.token)
        return " ".join(text.split())[:ERROR_DETAIL_CHARS]

    def _tool_result(self, name: str, result: Any, changes_scene: bool) -> Any:
        if not isinstance(result, dict):
            raise TransportError(
                "Cinema 4D's MCP server sent no result for %s" % name,
                "bad_response",
                outcome_unknown=changes_scene,
            )
        texts = [
            str(item.get("text") or "")
            for item in result.get("content") or []
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        if result.get("isError"):
            text = self._redact(" ".join(texts).strip() or "the tool failed")
            code = "tool_error"
            if name == "exec_python" and _exec_refused(text):
                code = "exec_python_disabled"
            raise TransportError("Cinema 4D refused %s: %s" % (name, text), code)
        structured = result.get("structuredContent")
        if structured is not None:
            return structured
        joined = "".join(texts).strip()
        if not joined:
            return {}
        try:
            return json.loads(joined)
        except ValueError:
            return {"text": joined}


def _refusal(code: str, endpoint: str) -> str:
    if code == "unauthorized":
        return "Cinema 4D's MCP server at %s refused the token (401). %s" % (endpoint, TOKEN_PROMPT)
    return "Cinema 4D's MCP server at %s refused this client (403)." % endpoint


def _header_value(value: Any, what: str) -> str:
    """*value*, from the server, as a request header: visible ASCII only, as MCP asks."""
    if (
        not isinstance(value, str)
        or len(value) > MAX_HEADER_CHARS
        or any(not 0x21 <= ord(char) <= 0x7E for char in value)
    ):
        raise TransportError(
            "Cinema 4D's MCP server sent a %s that is too long or not visible ASCII" % what,
            "bad_response",
        )
    return value


def _without_token_start(text: str, token: str) -> str:
    """*text* without the start of *token* it may end with."""
    for size in range(min(len(token) - 1, len(text)), 0, -1):
        if text.endswith(token[:size]):
            return text[:-size]
    return text


def _exec_refused(text: str) -> bool:
    """Whether *text* is the refusal of ``exec_python`` while its preference is off."""
    lowered = text.lower()
    return "execpythondisabled" in lowered or "exec_python is disabled" in lowered


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise socket.timeout("deadline passed")
    return left


def _read_body(
    response: http.client.HTTPResponse,
    sock: socket.socket,
    deadline: float,
    *,
    limit: int = MAX_RESPONSE_BYTES,
    cut: bool = False,
) -> bytes:
    """The answer's body, all of it before *deadline*; past *limit* cut short or refused."""
    chunks: list[bytes] = []
    size = 0
    while True:
        # A response read to its end closes itself, and its socket with it.
        if response.isclosed():
            return b"".join(chunks)
        sock.settimeout(_remaining(deadline))
        chunk = response.read1(65536)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        size += len(chunk)
        if size > limit:
            if cut:
                return b"".join(chunks)[:limit]
            raise TransportError("Cinema 4D's MCP server answer is too large", "bad_response")


def _read_events(
    response: http.client.HTTPResponse, sock: socket.socket, deadline: float, request_id: int
) -> list[Any]:
    """The JSON-RPC messages of an event stream, read until the answer to *request_id*.

    The server may keep the stream open after that answer, so reading stops
    there instead of at the end of the stream.
    """
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    events = _EventStream()
    messages: list[Any] = []
    size = 0
    while True:
        chunk = b""
        if not response.isclosed():
            sock.settimeout(_remaining(deadline))
            chunk = response.read1(65536)
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            raise TransportError("Cinema 4D's MCP server answer is too large", "bad_response")
        last = not chunk
        for payload in events.feed(decoder.decode(chunk, last), last):
            found = _payload_messages(payload)
            messages.extend(found)
            if any(
                isinstance(item, dict)
                and item.get("id") == request_id
                and ("result" in item or "error" in item)
                for item in found
            ):
                return messages
        if last:
            return messages


class _EventStream:
    """Server-sent events, fed as they arrive; yields each event's data.

    Comments (``:``), fields other than ``data`` and events without data
    (keep-alives) give nothing. Lines end with CR, LF or CRLF, even when a
    CRLF is split between two reads.
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._scan = 0
        self._data: list[str] = []

    def feed(self, text: str, last: bool = False) -> list[str]:
        self._buffer += text
        payloads: list[str] = []
        start = 0
        while True:
            match = _LINE_END.search(self._buffer, max(start, self._scan))
            if match is None:
                break
            if match.group() == "\r" and match.end() == len(self._buffer) and not last:
                break  # maybe the first half of a CRLF
            payload = self._line(self._buffer[start : match.start()])
            if payload is not None:
                payloads.append(payload)
            start = match.end()
            self._scan = start
        self._buffer = self._buffer[start:]
        self._scan = max(0, len(self._buffer) - 1)
        if last:
            if self._buffer:
                self._line(self._buffer)
                self._buffer = ""
            payload = self._dispatch()
            if payload is not None:
                payloads.append(payload)
        return payloads

    def _line(self, line: str) -> Optional[str]:
        if not line:
            return self._dispatch()
        if line.startswith(":"):
            return None
        name, colon, value = line.partition(":")
        if colon and value.startswith(" "):
            value = value[1:]
        if name == "data":
            self._data.append(value)
        return None

    def _dispatch(self) -> Optional[str]:
        data, self._data = "\n".join(self._data), []
        return data if data.strip() else None


def _payload_messages(payload: str) -> list[Any]:
    try:
        parsed = json.loads(payload)
    except ValueError as exc:
        raise TransportError(
            "Cinema 4D's MCP server sent an answer that is not JSON", "bad_response"
        ) from exc
    return parsed if isinstance(parsed, list) else [parsed]


def _json_messages(raw: bytes) -> list[Any]:
    text = raw.decode("utf-8", "replace")
    if not text.strip():
        return []
    return _payload_messages(text)


# ---------------------------------------------------------------------------
# The scene, through Cinema 4D's own tools
# ---------------------------------------------------------------------------

#: Tools an import needs; a tool group switched off in Cinema 4D removes some.
REQUIRED_TOOLS = (
    "ping",
    "list_documents",
    "get_document_settings",
    "set_document_settings",
    "merge_scene_file",
    "list_entities",
    "remove_entity",
)
#: Left of an import's time after the merge, for the settings check and the follow-up.
FOLLOW_UP_SECS = 15.0
#: Less than this left after the merge: what it added cannot be checked.
MIN_FOLLOW_UP_SECS = 3.0
#: Less than this left: no further call is started.
MIN_CALL_SECS = 0.5
#: How long the follow-up through ``exec_python`` may run at most.
EXEC_TIMEOUT_SECS = 60.0
#: How much longer than Cinema 4D's own ``exec_python`` limit its answer is awaited.
EXEC_GRACE_SECS = 3.0
#: A refused ``exec_python`` is asked again after this long, or at once when Cinema 4D's
#: tool list changes. Its server keeps no session and its ``ping`` names Cinema 4D's own
#: process, so a restart of the server or a changed preference shows nowhere else.
EXEC_RETRY_SECS = 60.0
#: ``get_scene`` after its health check (two calls of at most ``HEALTH_TIMEOUT_SECS``);
#: its tool declares 60 seconds in all.
INSPECT_BUDGET_SECS = 40.0
#: Objects whose hierarchy is read one by one when ``exec_python`` is off.
MAX_CHECKED_OBJECTS = 50
NULL_TYPE = "5140"
PLUGIN_SOURCE = Path(__file__).resolve().parents[1] / "c4d_plugin" / "meshy_dcc_c4d.pyp"
#: The plugin's scene functions end where this section begins.
_SCENE_END = "# Bridge: loopback listener"
EXEC_MARK = "MESHY_DCC_C4D_RESULT:"
EXEC_OFF_PROMPT = (
    "Turn on Allow exec_python Command in Cinema 4D's Preferences > MCP > Security (it is on "
    "by default; the connector tries it again a minute after a refusal), or install the Meshy "
    "DCC plugin (meshy-dcc-c4d install --gui)."
)
#: ``follow_merge`` refused these before it changed anything.
_FOLLOW_UP_UNTOUCHED = ("invalid_path", "no_document", "not_found", "too_many")


@functools.lru_cache(maxsize=1)
def scene_source() -> str:
    """The plugin's scene functions: everything before its bridge section.

    The same code the plugin runs on Cinema 4D's main thread, standard
    library and ``c4d`` only; it registers nothing.
    """
    text = PLUGIN_SOURCE.read_text(encoding="utf-8")
    end = text.find(_SCENE_END)
    rule = text.rfind("\n# ---", 0, end)
    if end < 0 or rule < 0:
        raise RuntimeError("the plugin's scene functions were not found in %s" % PLUGIN_SOURCE.name)
    return text[: rule + 1]


#: The plugin's scene functions the connector runs through ``exec_python``.
EXEC_FUNCTIONS = ("health", "inspect_scene", "follow_merge")


def exec_code(function: str, params: Mapping[str, Any]) -> str:
    """Python for ``exec_python`` that runs the plugin's *function* with *params*.

    The plugin's scene functions come first, as they are in the plugin file;
    then one call, which prints one line: ``EXEC_MARK`` and a JSON answer,
    ``{"ok": true, "result": ...}`` or, for the plugin's ``BridgeFailure``,
    ``{"ok": false, "code", "message", "data"}``. Nothing a caller sends
    becomes code: *function* is one of ``EXEC_FUNCTIONS`` and *params* is
    read with ``json.loads``. Cinema 4D's call log keeps the code, so it
    carries only the persisted file's path and the ids of what the merge added.
    """
    if function not in EXEC_FUNCTIONS:
        raise ValueError("not a scene function: %r" % function)
    return "\n".join(
        [
            scene_source(),
            "import json as _meshy_json",
            "try:",
            "    _meshy_answer = {'ok': True, 'result': %s(_meshy_json.loads(%r))}"
            % (function, json.dumps(dict(params), separators=(",", ":"))),
            "except BridgeFailure as _meshy_error:",
            "    _meshy_answer = {'ok': False, 'code': _meshy_error.code, "
            "'message': _meshy_error.message, 'data': _meshy_error.data}",
            "print(%r + _meshy_json.dumps(_meshy_answer))" % EXEC_MARK,
        ]
    )


def _exec_answer(result: Any) -> Any:
    stdout = str(result.get("stdout") or "") if isinstance(result, Mapping) else ""
    for line in reversed(stdout.splitlines()):
        if line.startswith(EXEC_MARK):
            try:
                answer = json.loads(line[len(EXEC_MARK) :])
            except ValueError:
                break
            if not isinstance(answer, dict):
                break
            if answer.get("ok") is True:
                return answer.get("result")
            data = answer.get("data")
            raise TransportError(
                str(answer.get("message") or "Cinema 4D refused the request"),
                str(answer.get("code") or "host_error"),
                data if isinstance(data, dict) else None,
            )
    raise TransportError("Cinema 4D ran the scene code but sent no answer", "bad_response")


def _object(value: Any, tool: str) -> dict[str, Any]:
    """*value* when it is a JSON object; else the answer of *tool* is not understood."""
    if not isinstance(value, Mapping):
        raise TransportError(
            "Cinema 4D's %s sent an answer that is not an object" % tool, "bad_response"
        )
    return dict(value)


def _handles(value: Any) -> list[dict[str, Any]]:
    return [
        dict(item)
        for item in value or []
        if isinstance(item, Mapping) and isinstance(item.get("id"), str)
    ]


def _name_of(handle: Mapping[str, Any]) -> str:
    """An object's name from its handle: the last part of its path."""
    return str(handle.get("name") or str(handle.get("path") or "").rsplit("/", 1)[-1])


def _document_from_listing(entry: Mapping[str, Any]) -> dict[str, Any]:
    """A listed document: Cinema 4D 2027.1 names a saved one by its folder, others by a file."""
    path = str(entry.get("path") or "")
    folder = path
    if path and not os.path.isdir(path) and (
        os.path.isfile(path)
        or posixpath.splitext(path.replace("\\", "/"))[1].lower() == ".c4d"
    ):
        folder = os.path.dirname(path)
    return {"name": str(entry.get("name") or ""), "folder": folder, "changed": None}


def _warning(code: str, message: str, detail: Optional[str] = None) -> dict[str, Any]:
    warning = {"code": code, "message": message}
    if detail:
        warning["detail"] = detail
    return warning


def _fingerprint(tools: Mapping[str, Any]) -> str:
    """What changes when Cinema 4D serves other tools, or describes them otherwise."""
    listed = sorted(
        (str(name), str(tool.get("description") or ""), tool.get("inputSchema"))
        for name, tool in tools.items()
        if isinstance(tool, Mapping)
    )
    return hashlib.sha256(json.dumps(listed, sort_keys=True, default=str).encode()).hexdigest()


class MaxonMcpTransport(SceneTransport):
    """Cinema 4D's own MCP server as the way into the open scene.

    The merge is always Cinema 4D's ``merge_scene_file`` tool, which names the
    new top-level objects and materials. The document's frame rate and range
    are compared around it and put back with ``set_document_settings``. When
    Cinema 4D's Allow exec_python Command preference lets it, the plugin's own
    scene code (``follow_merge``) then finds what the merge added by id,
    deletes an empty merge, points textures at the kept copies and reports
    them. Otherwise Cinema 4D's listing tools stand in, and the result's
    ``warnings`` say what was not done.

    Whether ``exec_python`` runs is asked with a one-line script before the
    scene code is first sent. A refusal is remembered: the server is asked
    again after ``EXEC_RETRY_SECS``, or at once when its tool list changes,
    never on every call.

    Everything after a merge that succeeded either completes or fails with
    ``outcome_unknown``: the file is in the scene, or may be.
    """

    kind = "maxon_mcp"
    supports_safe_stop = False

    def __init__(
        self, client: MaxonMcpClient, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.client = client
        self._clock = clock
        self._tools: Optional[frozenset[str]] = None
        self._tools_mark = ""
        # None: not asked yet; True: it ran; False: Cinema 4D's preference refused it.
        self._exec: Optional[bool] = None
        # When it was refused, and the tool list it was refused with.
        self._exec_refusal: Optional[tuple[float, str]] = None
        self._exec_lock = threading.Lock()

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "MaxonMcpTransport":
        config = MaxonMcpConfig.from_env(environ)
        if config is None:
            raise TransportError(
                "%s and %s are not set" % (ENV_URL, ENV_TOKEN), "invalid_config"
            )
        return cls(MaxonMcpClient(config))

    @property
    def endpoint(self) -> str:
        return self.client.config.endpoint

    @property
    def exec_python(self) -> Optional[bool]:
        """Whether ``exec_python`` ran (True), is refused (False) or was not asked (None)."""
        return self._exec

    def describe(self) -> dict[str, Any]:
        state = {None: "not_tried", True: "allowed", False: "off"}[self._exec]
        if self._tools is not None and "exec_python" not in self._tools:
            state = "not_served"
        return {"transport": self.kind, "mcp_server": self.endpoint, "exec_python": state}

    def close(self) -> None:
        """Send nothing more to Cinema 4D's server."""
        self.client.close()

    # -- probing -----------------------------------------------------------

    def tools(self, refresh: bool = False, *, deadline: Optional[float] = None) -> frozenset[str]:
        if self._tools is None or refresh:
            listed = self.client.list_tools(deadline=_soon(deadline, HEALTH_TIMEOUT_SECS))
            self._tools_mark = _fingerprint(listed)
            self._tools = frozenset(listed)
        return self._tools

    def probe(self) -> dict[str, Any]:
        """Check that the server answers, takes the token and serves what an import needs.

        Returns ``ping``'s answer. Raises ``TransportError``:
        ``tool_unavailable`` names the tools a switched-off tool group took away.
        """
        self.client.initialize(timeout=HEALTH_TIMEOUT_SECS)
        tools = self.tools(refresh=True)
        missing = [name for name in REQUIRED_TOOLS if name not in tools]
        if missing:
            raise TransportError(
                "Cinema 4D's MCP server at %s does not serve %s; switch their tool groups on in "
                "Preferences > MCP" % (self.endpoint, ", ".join(missing)),
                "tool_unavailable",
                {"missing": missing},
            )
        return self._ping(None)

    def plugin_loaded(self, name: str) -> Optional[bool]:
        """Whether Cinema 4D loaded a plugin named *name*; None when it cannot say."""
        if "list_plugins" not in self.tools():
            return None
        try:
            found = self._call(
                "list_plugins", {"filter": name}, deadline=_soon(None, HEALTH_TIMEOUT_SECS)
            )
        except TransportError as exc:
            logger.debug("list_plugins failed: %s", exc)
            return None
        plugins = found.get("plugins") if isinstance(found, Mapping) else None
        if not isinstance(plugins, list):
            return None
        return any(
            isinstance(item, Mapping) and str(item.get("name") or "") == name for item in plugins
        )

    # -- SceneTransport ------------------------------------------------------

    def health(self, deadline: Optional[float] = None) -> dict[str, Any]:
        ping = self._ping(deadline)
        listed = _object(
            self._call("list_documents", deadline=_soon(deadline, HEALTH_TIMEOUT_SECS)),
            "list_documents",
        )
        entries = listed.get("documents")
        documents = [
            item
            for item in (entries if isinstance(entries, list) else [])
            if isinstance(item, Mapping)
        ]
        document: Optional[dict[str, Any]] = None
        if len(documents) == 1:
            document = _document_from_listing(documents[0])
        elif documents:
            # The server lists the open documents but not which one is active.
            document = {"name": "", "folder": "", "changed": None, "active_unknown": True}
        return {
            "cinema4d_version": ping.get("c4d_version"),
            "python_version": ping.get("python"),
            "mcp_adapter_version": ping.get("plugin_version"),
            "document": document,
            "open_documents": len(documents),
        }

    def import_document(
        self, health: Mapping[str, Any], deadline: Optional[float] = None
    ) -> Optional[Mapping[str, Any]]:
        document = health.get("document")
        if not isinstance(document, Mapping) or not document.get("active_unknown"):
            return document
        try:
            self.tools(deadline=deadline)
            if not self._exec_usable():
                return document
            active = self._exec_scene(
                "health", {}, deadline=_soon(deadline, HEALTH_TIMEOUT_SECS + EXEC_GRACE_SECS)
            )
        except TransportError as exc:
            if exc.code in _FATAL:
                raise
            logger.info("the active document is unknown: %s", exc)
            return document
        found = active.get("document") if isinstance(active, Mapping) else None
        return found if isinstance(found, Mapping) else document

    def inspect_scene(self) -> dict[str, Any]:
        deadline = time.monotonic() + INSPECT_BUDGET_SECS
        self.tools(refresh=True, deadline=deadline)
        failure = ""
        if self._exec_usable():
            try:
                scene = self._exec_scene("inspect_scene", {}, deadline=deadline)
                if isinstance(scene, dict):
                    return scene
                failure = "bad_response"
            except TransportError as exc:
                if exc.code in _FATAL:
                    raise
                if exc.code not in ("exec_python_disabled", "tool_unavailable"):
                    failure = exc.code
                logger.info("scene read through Cinema 4D's tools: %s", exc)
        health = self.health(deadline)
        objects = self._entities("object", deadline=deadline)
        top = [item for item in objects if item.get("handle", {}).get("path") == item.get("name")]
        materials = self._entities("material", deadline=deadline)
        layers: list[str] = []
        if "list_layers" in self.tools():
            try:
                listed = _object(self._call("list_layers", deadline=deadline), "list_layers")
                entries = listed.get("layers")
                layers = [
                    str(item.get("name") or "")
                    for item in (entries if isinstance(entries, list) else [])
                    if isinstance(item, Mapping)
                ]
            except TransportError as exc:
                logger.debug("list_layers failed: %s", exc)
        return {
            "document": health.get("document"),
            "objects": [
                {
                    "name": str(item.get("name") or ""),
                    "type": str(item.get("type_name") or ""),
                    "id": item["handle"].get("id"),
                }
                for item in top
            ],
            "object_count": len(top),
            "materials": [str(item.get("name") or "") for item in materials],
            "layers": layers,
            "textures": [],
            "missing_textures": [],
            "textures_read": False,
            "note": "%s, so textures were not read. %s"
            % (self._exec_reason(failure), EXEC_OFF_PROMPT),
        }

    def import_file(
        self, path: str, *, materials: bool = True, timeout: Optional[float] = None
    ) -> dict[str, Any]:
        limit = IMPORT_TIMEOUT_SECS if timeout is None else min(timeout, IMPORT_TIMEOUT_SECS)
        # Every request of this import shares this deadline.
        deadline = time.monotonic() + limit
        name = os.path.basename(path)
        warnings: list[dict[str, Any]] = []
        # A tool group or preference the user switched on or off since the last call.
        tools = self.tools(refresh=True, deadline=deadline)
        missing = [tool for tool in REQUIRED_TOOLS if tool not in tools]
        if missing:
            raise TransportError(
                "Cinema 4D's MCP server does not serve %s; switch their tool groups on in "
                "Preferences > MCP" % ", ".join(missing),
                "tool_unavailable",
                {"missing": missing},
            )
        before = self._settings(deadline)
        started = time.monotonic()
        left = deadline - started
        try:
            merged = self._call(
                "merge_scene_file",
                {"path": path},
                # Most of the time is the merge's; the follow-up keeps a share of it.
                deadline=deadline - min(FOLLOW_UP_SECS, left / 3.0),
                changes_scene=True,
            )
        except TransportError as exc:
            if exc.code == "tool_error" and "failed to import scene" in str(exc):
                raise TransportError(
                    "Cinema 4D could not merge %s; its importer may be missing or the file "
                    "unreadable" % name,
                    "merge_failed",
                ) from exc
            if exc.code == "tool_error":
                # Cinema 4D answered with an error we do not know; the merge may have run.
                exc.outcome_unknown = True
            raise
        duration = time.monotonic() - started
        listed = merged.get("imported") if isinstance(merged, Mapping) else None
        listed_materials = merged.get("materials", []) if isinstance(merged, Mapping) else None
        objects = _handles(listed)
        new_materials = _handles(listed_materials)
        if (
            not isinstance(listed, list)
            or not isinstance(listed_materials, list)
            or len(objects) != len(listed)
            or len(new_materials) != len(listed_materials)
        ):
            raise TransportError(
                "Cinema 4D merged %s but its answer does not say what it added" % name,
                "bad_response",
                outcome_unknown=True,
            )
        # The file is in the scene now: from here on, a failure leaves the outcome unknown.
        try:
            result = self._after_merge(
                path, objects, new_materials, materials, before, deadline, warnings
            )
        except TransportError as exc:
            if exc.data.get("after_merge") or (
                exc.code == "nothing_imported" and not exc.outcome_unknown
            ):
                raise
            raise _merged_but(name, objects, str(exc), exc.code, exc.data) from exc
        except Exception as exc:  # noqa: BLE001 - the file was merged; say so
            logger.exception("reading back the merge of %s failed", name)
            raise _merged_but(
                name, objects, "an unexpected %s" % type(exc).__name__, "import_failed", {}
            ) from exc
        result.update(
            {
                "merged": True,
                "layers": [],
                # merge_scene_file is one undo step, and redoing it keeps the relinked
                # textures (seen on Cinema 4D 2027.1); deleting materials is a second one.
                "undo_step": not result.get("removed_materials"),
                "merge_secs": round(duration, 3),
                "warnings": warnings,
            }
        )
        return result

    def request_quit(self, discard_unsaved: bool) -> dict[str, Any]:
        raise TransportError(
            "Cinema 4D's own MCP server cannot quit Cinema 4D; quit it from its window",
            "not_supported",
        )

    # -- helpers -----------------------------------------------------------

    def _call(
        self,
        name: str,
        arguments: Optional[Mapping[str, Any]] = None,
        *,
        deadline: float,
        changes_scene: bool = False,
    ) -> Any:
        return self.client.call_tool(
            name, arguments, deadline=deadline, changes_scene=changes_scene
        )

    def _ping(self, deadline: Optional[float]) -> dict[str, Any]:
        return _object(
            self._call("ping", deadline=_soon(deadline, HEALTH_TIMEOUT_SECS)), "ping"
        )

    # exec_python ---------------------------------------------------------

    def _exec_usable(self) -> bool:
        """Whether ``exec_python`` is worth a try: served, and not refused lately."""
        if "exec_python" not in (self._tools or frozenset()):
            return False
        return self._exec is not False or self._exec_retry_due()

    def _exec_retry_due(self) -> bool:
        with self._exec_lock:
            refusal = self._exec_refusal
        if refusal is None:
            return True
        at, mark = refusal
        return self._clock() - at >= EXEC_RETRY_SECS or mark != self._tools_mark

    def _mark_exec_refused(self) -> None:
        with self._exec_lock:
            self._exec = False
            self._exec_refusal = (self._clock(), self._tools_mark)

    def _mark_exec_allowed(self) -> None:
        with self._exec_lock:
            self._exec = True
            self._exec_refusal = None

    def _exec_reason(self, failure: str = "") -> str:
        if self._tools is not None and "exec_python" not in self._tools:
            return "Cinema 4D's MCP server does not serve exec_python"
        if failure:
            return "The scene code sent through exec_python failed (%s)" % failure
        if self._exec is False:
            return "Allow exec_python Command is off in Cinema 4D's preferences"
        return "exec_python was not used"

    def _exec_ready(self, deadline: float) -> None:
        """Return once Cinema 4D runs ``exec_python``; ask with one line when that is not known.

        Raises ``exec_python_disabled`` without asking while a refusal stands.
        """
        if "exec_python" not in (self._tools or frozenset()):
            raise TransportError(
                "Cinema 4D's MCP server does not serve exec_python", "tool_unavailable"
            )
        if self._exec is True:
            return
        if self._exec is False and not self._exec_retry_due():
            raise TransportError(
                "Allow exec_python Command is off in Cinema 4D's preferences",
                "exec_python_disabled",
            )
        try:
            self._call(
                "exec_python",
                {"code": "pass", "timeout_seconds": 5},
                deadline=_soon(deadline, HEALTH_TIMEOUT_SECS),
            )
        except TransportError as exc:
            if exc.code == "exec_python_disabled":
                self._mark_exec_refused()
            raise
        self._mark_exec_allowed()

    def _exec_scene(self, function: str, params: Mapping[str, Any], *, deadline: float) -> Any:
        """Run the plugin's *function* in Cinema 4D through ``exec_python``."""
        self._exec_ready(deadline)
        seconds = int(min(EXEC_TIMEOUT_SECS, deadline - time.monotonic() - EXEC_GRACE_SECS))
        if seconds < 1:
            raise TransportError(
                "Too little time was left to run the scene code in Cinema 4D", "timeout"
            )
        try:
            answer = self._call(
                "exec_python",
                {"code": exec_code(function, params), "timeout_seconds": seconds},
                # Cinema 4D's own limit answers first.
                deadline=min(deadline, time.monotonic() + seconds + EXEC_GRACE_SECS),
                changes_scene=function == "follow_merge",
            )
        except TransportError as exc:
            if exc.code == "exec_python_disabled":
                self._mark_exec_refused()
            raise
        return _exec_answer(answer)

    # scene ---------------------------------------------------------------

    def _entities(
        self, kind: str, parent: Optional[Mapping[str, Any]] = None, *, deadline: float
    ) -> list[dict[str, Any]]:
        arguments: dict[str, Any] = {"kind": kind}
        if parent is not None:
            arguments["parent"] = dict(parent)
        listed = _object(
            self._call("list_entities", arguments, deadline=deadline), "list_entities"
        )
        entries = listed.get("entities")
        return [
            dict(item)
            for item in (entries if isinstance(entries, list) else [])
            if isinstance(item, Mapping) and isinstance(item.get("handle"), Mapping)
        ]

    def _settings(self, deadline: float) -> Optional[dict[str, Any]]:
        try:
            settings = self._call(
                "get_document_settings", deadline=_soon(deadline, CALL_TIMEOUT_SECS)
            )
        except TransportError as exc:
            if exc.code in _FATAL:
                raise
            logger.warning("document settings unreadable: %s", exc)
            return None
        return dict(settings) if isinstance(settings, Mapping) else None

    def _restore_settings(
        self,
        before: Optional[Mapping[str, Any]],
        objects: list[dict[str, Any]],
        deadline: float,
        warnings: list,
    ) -> list[dict[str, Any]]:
        """Put back the frame rate, range and current frame the merge changed.

        Cinema 4D's tools act on the active document and name none, so the
        settings are written only to a document that holds what the merge added.
        """
        keys = [key for key in ("fps", "frame_range", "current_frame") if key in (before or {})]
        after = self._settings(deadline) if before is not None else None
        if before is None or after is None:
            warnings.append(
                _warning(
                    "unsupported_feature",
                    "The document's frame rate and range could not be compared around the "
                    "merge; check them in Cinema 4D",
                    "settings_unchecked",
                )
            )
            return []
        changed = [key for key in keys if before.get(key) != after.get(key)]
        if not changed:
            return []
        if not self._holds(objects, deadline):
            warnings.append(
                _warning(
                    "unsupported_feature",
                    "The active document's %s differ from before the merge, but it may not be "
                    "the document the file was merged into, so they were left as they are; "
                    "check them in Cinema 4D" % ", ".join(changed),
                    "settings_not_restored",
                )
            )
            return []
        restored = [
            {"setting": key, "importer_set": after.get(key), "kept": before[key]}
            for key in changed
        ]
        # Setting the frame rate rescales the frame range and current frame, so they
        # are written back after it, as they were.
        steps = []
        if "fps" in changed:
            steps.append({"fps": before["fps"]})
        rest = {key: before[key] for key in keys if key != "fps"}
        if rest:
            steps.append(rest)
        try:
            for step in steps:
                self._call(
                    "set_document_settings", step, deadline=_soon(deadline, CALL_TIMEOUT_SECS)
                )
            check = self._settings(deadline)
        except TransportError as exc:
            if exc.code in _FATAL:
                raise
            warnings.append(
                _warning(
                    "unsupported_feature",
                    "The importer changed the document's %s and it could not be set back (%s)"
                    % (", ".join(changed), exc),
                    "settings_not_restored",
                )
            )
            return []
        differ = [key for key in keys if check is None or check.get(key) != before.get(key)]
        if differ:
            warnings.append(
                _warning(
                    "unsupported_feature",
                    "The document's %s may not be what it was before the merge; check it in "
                    "Cinema 4D" % ", ".join(differ),
                    "settings_not_restored",
                )
            )
        return [item for item in restored if item["setting"] not in differ]

    def _holds(self, objects: list[dict[str, Any]], deadline: float) -> bool:
        """Whether the active document has every object the merge added."""
        if not objects:
            return False
        try:
            listing = self._entities("object", deadline=_soon(deadline, CALL_TIMEOUT_SECS))
        except TransportError as exc:
            if exc.code in _FATAL:
                raise
            logger.warning("the merged objects could not be looked up: %s", exc)
            return False
        ids = {item["handle"].get("id") for item in listing}
        return all(item["id"] in ids for item in objects)

    def _after_merge(
        self,
        path: str,
        objects: list[dict[str, Any]],
        new_materials: list[dict[str, Any]],
        keep_materials: bool,
        before: Optional[Mapping[str, Any]],
        deadline: float,
        warnings: list,
    ) -> dict[str, Any]:
        restored = self._restore_settings(before, objects, deadline, warnings)
        if deadline - time.monotonic() < MIN_FOLLOW_UP_SECS:
            raise TransportError(
                "no time was left to read back what it added", "timeout",
                {"restored_settings": restored},
            )
        result: Optional[dict[str, Any]] = None
        failure = ""
        if self._exec_usable():
            result, failure = self._follow_up_in_python(
                path, objects, new_materials, keep_materials, restored, deadline, warnings
            )
        if result is None:
            result = self._follow_up_with_tools(
                path, objects, new_materials, keep_materials, restored, deadline, warnings,
                failure,
            )
        result["restored_settings"] = restored
        return result

    def _follow_up_in_python(
        self,
        path: str,
        objects: list[dict[str, Any]],
        new_materials: list[dict[str, Any]],
        keep_materials: bool,
        restored: list[dict[str, Any]],
        deadline: float,
        warnings: list,
    ) -> tuple[Optional[dict[str, Any]], str]:
        """The plugin's ``follow_merge`` through ``exec_python``.

        Returns ``(None, why)`` when it never ran or changed nothing, so Cinema
        4D's own tools stand in. Raises when it ran, or may still run, and did
        not answer: what it changed is unknown.
        """
        try:
            self._exec_ready(deadline)
        except TransportError as exc:
            if exc.code in _FATAL:
                raise
            logger.info("exec_python not used after the merge: %s", exc)
            quiet = exc.code in ("exec_python_disabled", "tool_unavailable")
            return None, "" if quiet else exc.code
        params = {
            "path": path,
            "object_ids": [item["id"] for item in objects],
            "material_ids": [item["id"] for item in new_materials],
            "keep_materials": keep_materials,
        }
        try:
            result = self._exec_scene("follow_merge", params, deadline=deadline)
        except TransportError as exc:
            if exc.code == "nothing_imported":
                raise TransportError(
                    str(exc), "nothing_imported", dict(exc.data, restored_settings=restored)
                ) from exc
            never_ran = exc.code in ("exec_python_disabled", "tool_unavailable", "timeout")
            if (never_ran and not exc.outcome_unknown) or exc.code in _FOLLOW_UP_UNTOUCHED:
                logger.info("the follow-up did not change the scene: %s", exc)
                return None, "" if exc.code == "exec_python_disabled" else exc.code
            raise
        if not isinstance(result, dict):
            raise TransportError("the follow-up through exec_python sent no result", "bad_response")
        clashes = result.pop("name_clashes", None) or []
        if clashes:
            warnings.append(_clash_warning(clashes))
        if result.get("removed_materials"):
            warnings.append(_materials_removed_warning(result["removed_materials"]))
        return result, ""

    def _follow_up_with_tools(
        self,
        path: str,
        objects: list[dict[str, Any]],
        new_materials: list[dict[str, Any]],
        keep_materials: bool,
        restored: list[dict[str, Any]],
        deadline: float,
        warnings: list,
        failure: str = "",
    ) -> dict[str, Any]:
        name = os.path.basename(path)
        listing = self._entities("object", deadline=deadline)
        by_id = {item["handle"].get("id"): item for item in listing}
        top_names = [
            str(item.get("name") or "")
            for item in listing
            if item["handle"].get("path") == item.get("name")
        ]
        infos = []
        empty = True
        unchecked = 0
        for index, handle in enumerate(objects):
            entity = by_id.get(handle["id"], {})
            info: dict[str, Any] = {
                "name": str(entity.get("name") or _name_of(handle)),
                "type": str(entity.get("type_name") or ""),
                "id": handle["id"],
            }
            infos.append(info)
            if index >= MAX_CHECKED_OBJECTS:
                empty = False
                unchecked += 1
                continue
            if deadline - time.monotonic() < MIN_CALL_SECS:
                if empty:
                    raise TransportError(
                        "no time was left to check whether it added anything", "timeout"
                    )
                unchecked += 1
                continue
            below = self._entities("object", handle, deadline=deadline)
            info["descendants"] = len(below)
            if empty:
                empty = self._only_nulls([entity] + below, deadline)
        if empty:
            self._delete_empty_merge(name, objects + new_materials, restored, deadline)
        if unchecked:
            warnings.append(
                _warning(
                    "unknown",
                    "The hierarchy of %d new object(s) was not read (too many objects, or no "
                    "time left); their descendants are not counted" % unchecked,
                    "descendants_unchecked",
                )
            )
        names = [item["name"] for item in infos]
        clashes = sorted({name for name in names if top_names.count(name) > 1})
        if clashes:
            warnings.append(_clash_warning(clashes))
        kept_materials = [_name_of(item) for item in new_materials]
        if not keep_materials and new_materials:
            kept_materials = []
            for handle in new_materials:
                if deadline - time.monotonic() < MIN_CALL_SECS:
                    kept_materials.append(_name_of(handle))
                    continue
                try:
                    self._call("remove_entity", {"handle": handle}, deadline=deadline)
                except TransportError as exc:
                    if exc.code in _FATAL:
                        raise
                    logger.warning("could not delete a merged material: %s", exc)
                    kept_materials.append(_name_of(handle))
            removed = len(new_materials) - len(kept_materials)
            if removed:
                warnings.append(_materials_removed_warning(removed))
            if kept_materials:
                warnings.append(
                    _warning(
                        "material_fallback",
                        "%d material(s) the merge brought could not be deleted: %s"
                        % (len(kept_materials), ", ".join(kept_materials[:5])),
                    )
                )
        reason = self._exec_reason(failure)
        if new_materials and keep_materials and not path.lower().endswith(".glb"):
            warnings.append(
                _warning(
                    "missing_textures",
                    "%s, so the textures of the new materials were neither pointed at the kept "
                    "copies nor checked: some may be missing, or Cinema 4D may use another "
                    "picture of the same name (one a saved document's tex folder already "
                    "holds). %s" % (reason, EXEC_OFF_PROMPT),
                    "textures_unchecked",
                )
            )
        return {
            "objects": infos,
            "materials": kept_materials,
            "removed_materials": 0 if keep_materials else len(new_materials) - len(kept_materials),
            "textures": [],
            "missing_textures": [],
            "relinked_textures": 0,
            "document": None,
        }

    def _delete_empty_merge(
        self,
        name: str,
        leftovers: list[dict[str, Any]],
        restored: list[dict[str, Any]],
        deadline: float,
    ) -> None:
        """Delete what a merge that added no object left; ``nothing_imported`` only if all went."""
        removed = 0
        for handle in leftovers:
            if deadline - time.monotonic() < MIN_CALL_SECS:
                break
            try:
                self._call("remove_entity", {"handle": handle}, deadline=deadline)
                removed += 1
            except TransportError as exc:
                if exc.code in _FATAL:
                    break
                logger.warning("could not delete what an empty merge left: %s", exc)
        if removed < len(leftovers):
            raise TransportError(
                "Cinema 4D merged %s, which added no object, but could not delete %d of %d "
                "objects and materials it left; check the scene before importing again"
                % (name, len(leftovers) - removed, len(leftovers)),
                "import_failed",
                {"restored_settings": restored, "removed": removed, "after_merge": True},
                outcome_unknown=True,
            )
        raise TransportError(
            "Cinema 4D merged %s but it added no object" % name,
            "nothing_imported",
            {"restored_settings": restored, "removed": removed},
        )

    def _only_nulls(self, entities: list[Mapping[str, Any]], deadline: float) -> bool:
        """Whether *entities* are all nulls without animation: what an empty merge leaves."""
        if any(str(item.get("type") or "") != NULL_TYPE for item in entities):
            return False
        if "list_animation_tracks" not in self.tools() or len(entities) > MAX_CHECKED_OBJECTS:
            return False
        for item in entities:
            if deadline - time.monotonic() < MIN_CALL_SECS:
                raise TransportError(
                    "no time was left to check whether it added anything", "timeout"
                )
            try:
                tracks = self._call(
                    "list_animation_tracks",
                    {"handle": dict(item.get("handle") or {})},
                    deadline=_soon(deadline, CALL_TIMEOUT_SECS),
                )
            except TransportError as exc:
                if exc.code in _FATAL:
                    raise
                return False
            if not isinstance(tracks, Mapping) or tracks.get("tracks"):
                return False
        return True


def _soon(deadline: Optional[float], seconds: float) -> float:
    """*seconds* from now, or *deadline* if that comes first."""
    return deadline_for(seconds, deadline)


def _merged_but(
    name: str, objects: list[dict[str, Any]], what: str, code: str, data: Mapping[str, Any]
) -> TransportError:
    """A failure after a merge that succeeded: the file is in the scene, or may be."""
    names = ", ".join(_name_of(item) for item in objects[:5]) or "no object named"
    return TransportError(
        "Cinema 4D merged %s (%s), but the follow-up did not finish (%s); what it left is "
        "unknown, so check the scene before importing again" % (name, names, what),
        code,
        dict(data, after_merge=True),
        outcome_unknown=True,
    )


def _clash_warning(names: list[str]) -> dict[str, Any]:
    shown = ", ".join(str(name) for name in names[:5])
    return _warning(
        "names_collided",
        "Imported object(s) share their name with another object at the top of the scene: %s; "
        "extra.objects[].id tells them apart" % shown,
    )


def _materials_removed_warning(count: int) -> dict[str, Any]:
    return _warning(
        "material_fallback",
        "Cinema 4D's merge tool always brings materials; the %d it brought were deleted again, "
        "as their own undo step" % count,
    )
