"""Cinema 4D's own MCP server (Cinema 4D 2026.4 and later) as a way into the open scene.

Used only when the Meshy DCC plugin is not loaded: ``meshy-dcc-c4d serve --mode
maxon-mcp`` (``gui/server.py``) connects to the server the user allowed in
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

import functools
import http.client
import ipaddress
import itertools
import json
import logging
import os
import posixpath
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

from .transport import (
    HEALTH_TIMEOUT_SECS,
    IMPORT_TIMEOUT_SECS,
    INSPECT_TIMEOUT_SECS,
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
CLIENT_INFO = {"name": "meshy-dcc-c4d", "version": "0"}
_LOOPBACK = (ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1"))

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

    Only an ``http`` URL on 127.0.0.1 or ::1 is accepted: the server has no
    TLS, and the token must not travel beyond this machine.
    """

    url: str
    token: str = field(repr=False)
    host: str = field(init=False, repr=False)
    port: int = field(init=False, repr=False)
    path: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        try:
            parts = urlsplit(self.url)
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
        if parts.query or parts.fragment:
            raise TransportError(
                "%s must not carry a query or fragment" % ENV_URL, "invalid_config"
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
        if port is None:
            raise TransportError(
                "%s must name the port, for example :5556" % ENV_URL, "invalid_config"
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


class MaxonMcpClient:
    """A minimal MCP Streamable HTTP client for one Cinema 4D MCP server.

    ``call_tool`` returns the tool's structured result (or its JSON text
    content). Every failure is a ``TransportError`` whose message never holds
    the token: ``unreachable`` (nothing listens), ``unauthorized`` (401),
    ``forbidden`` (403), ``timeout`` (no answer in time; ``timeout_running``
    once the request was sent), ``tool_unavailable`` (the tool is not served,
    for example its tool group is switched off), ``tool_error`` (the tool
    refused; ``exec_python_disabled`` when the preference blocks it) and
    ``bad_response``.
    """

    def __init__(self, config: MaxonMcpConfig) -> None:
        self.config = config
        self._session: Optional[str] = None
        self._protocol: Optional[str] = None
        self._server: dict[str, Any] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    # -- public ------------------------------------------------------------

    @property
    def server_info(self) -> dict[str, Any]:
        return dict(self._server)

    def initialize(self, timeout: float = CALL_TIMEOUT_SECS) -> dict[str, Any]:
        with self._lock:
            return self._initialize(timeout)

    def _initialize(self, timeout: float) -> dict[str, Any]:
        self._session = None
        self._protocol = None
        result = self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": dict(CLIENT_INFO),
            },
            timeout,
        )
        if not isinstance(result, dict):
            raise TransportError("Cinema 4D's MCP server sent no initialize result", "bad_response")
        self._protocol = str(result.get("protocolVersion") or PROTOCOL_VERSION)
        info = result.get("serverInfo")
        self._server = dict(info) if isinstance(info, dict) else {}
        self._notify("notifications/initialized", timeout)
        return result

    def list_tools(self, timeout: float = CALL_TIMEOUT_SECS) -> dict[str, dict[str, Any]]:
        self._ensure(timeout)
        tools: dict[str, dict[str, Any]] = {}
        cursor = None
        for _ in range(20):
            params: dict[str, Any] = {"cursor": cursor} if cursor else {}
            result = self._request("tools/list", params, timeout)
            if not isinstance(result, dict):
                raise TransportError("Cinema 4D's MCP server sent no tool list", "bad_response")
            for tool in result.get("tools") or []:
                if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                    tools[tool["name"]] = tool
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(
        self,
        name: str,
        arguments: Optional[Mapping[str, Any]] = None,
        *,
        timeout: float = CALL_TIMEOUT_SECS,
        changes_scene: bool = False,
    ) -> Any:
        """Run one tool and return its result.

        *changes_scene*: once such a call is sent, anything short of an answer
        is ``outcome_unknown`` (the tool may have run in Cinema 4D). A server
        that forgot the session (it restarted) is asked once more in a new one;
        it never ran the call it did not know the session of.
        """
        params = {"name": name, "arguments": dict(arguments or {})}
        for attempt in (1, 2):
            self._ensure(timeout)
            try:
                result = self._request("tools/call", params, timeout)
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

    def _ensure(self, timeout: float) -> None:
        with self._lock:
            if self._protocol is None:
                self._initialize(timeout)

    def _redact(self, text: Any) -> str:
        value = str(text)
        token = self.config.token
        if token and token in value:
            value = value.replace(token, "<token>")
        return value

    def _notify(self, method: str, timeout: float) -> None:
        self._post({"jsonrpc": "2.0", "method": method}, timeout)

    def _request(self, method: str, params: Mapping[str, Any], timeout: float) -> Any:
        request_id = next(self._ids)
        messages = self._post(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)},
            timeout,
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
            return message.get("result")
        raise TransportError(
            "Cinema 4D's MCP server sent no answer to %s" % method, "bad_response"
        )

    def _post(self, message: Mapping[str, Any], timeout: float) -> list[Any]:
        """POST one message; return the JSON-RPC messages of the answer."""
        config = self.config
        body = json.dumps(message, separators=(",", ":"), allow_nan=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + config.token,
        }
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        if self._protocol:
            headers["MCP-Protocol-Version"] = self._protocol
        deadline = time.monotonic() + max(timeout, 0.1)
        connection = http.client.HTTPConnection(
            config.host, config.port, timeout=min(CONNECT_TIMEOUT_SECS, max(timeout, 0.1))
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
                status = response.status
                content_type = response.getheader("content-type") or ""
                session = response.getheader("mcp-session-id")
                sock.settimeout(_remaining(deadline))
                raw = response.read(MAX_RESPONSE_BYTES + 1) if status != 202 else b""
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
        if session:
            self._session = session
        if status == 401:
            raise TransportError(
                "Cinema 4D's MCP server at %s refused the token (401). %s"
                % (config.endpoint, TOKEN_PROMPT),
                "unauthorized",
            )
        if status == 403:
            raise TransportError(
                "Cinema 4D's MCP server at %s refused this client (403)" % config.endpoint,
                "forbidden",
            )
        if status == 404 and self._session and message.get("method") != "initialize":
            # The server forgot the session (Cinema 4D or its server restarted).
            self._session = None
            self._protocol = None
            raise TransportError(
                "Cinema 4D's MCP server ended the session; it restarted", "session_lost"
            )
        if status >= 400:
            detail = self._redact(raw[:200].decode("utf-8", "replace").strip())
            raise TransportError(
                "Cinema 4D's MCP server answered HTTP %d%s"
                % (status, ": " + detail if detail else ""),
                "host_error",
            )
        if len(raw) > MAX_RESPONSE_BYTES:
            raise TransportError("Cinema 4D's MCP server answer is too large", "bad_response")
        return _messages(content_type, raw.decode("utf-8", "replace"))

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


def _exec_refused(text: str) -> bool:
    """Whether *text* is the refusal of ``exec_python`` while its preference is off."""
    lowered = text.lower()
    return "execpythondisabled" in lowered or "exec_python is disabled" in lowered


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise socket.timeout("deadline passed")
    return left


def _messages(content_type: str, body: str) -> list[Any]:
    """The JSON-RPC messages of one answer: a JSON body or server-sent events."""
    if not body.strip():
        return []
    if "text/event-stream" not in content_type:
        payloads = [body]
    else:
        payloads = []
        current: list[str] = []
        # SSE lines end with CR, LF or CRLF only; str.splitlines() would also
        # split on separators JSON may leave raw inside strings.
        for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            if not line:
                if current:
                    payloads.append("\n".join(current))
                    current = []
                continue
            if line.startswith("data:"):
                current.append(line[5:].lstrip())
        if current:
            payloads.append("\n".join(current))
    messages: list[Any] = []
    for payload in payloads:
        try:
            parsed = json.loads(payload)
        except ValueError as exc:
            raise TransportError(
                "Cinema 4D's MCP server sent an answer that is not JSON", "bad_response"
            ) from exc
        messages.extend(parsed if isinstance(parsed, list) else [parsed])
    return messages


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
#: How long the follow-up through ``exec_python`` may run at most.
EXEC_TIMEOUT_SECS = 60.0
#: Objects whose hierarchy is read one by one when ``exec_python`` is off.
MAX_CHECKED_OBJECTS = 50
NULL_TYPE = "5140"
PLUGIN_SOURCE = Path(__file__).resolve().parents[1] / "c4d_plugin" / "meshy_dcc_c4d.pyp"
#: The plugin's scene functions end where this section begins.
_SCENE_END = "# Bridge: loopback listener"
EXEC_MARK = "MESHY_DCC_C4D_RESULT:"
EXEC_OFF_PROMPT = (
    "Allow exec_python in Cinema 4D's Preferences > MCP > Security, or install the Meshy DCC "
    "plugin (meshy-dcc-c4d install --gui)."
)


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
    path = str(entry.get("path") or "")
    folder = path
    if path and posixpath.splitext(path.replace("\\", "/"))[1].lower() == ".c4d":
        folder = os.path.dirname(path)
    return {"name": str(entry.get("name") or ""), "folder": folder, "changed": None}


def _warning(code: str, message: str, detail: Optional[str] = None) -> dict[str, Any]:
    warning = {"code": code, "message": message}
    if detail:
        warning["detail"] = detail
    return warning


class MaxonMcpTransport(SceneTransport):
    """Cinema 4D's own MCP server as the way into the open scene.

    The merge is always Cinema 4D's ``merge_scene_file`` tool, which names the
    new top-level objects and materials. The document's frame rate and range
    are compared around it and put back with ``set_document_settings``. When
    the user allows ``exec_python``, the plugin's own scene code
    (``follow_merge``) then finds what the merge added by id, deletes an empty
    merge, points textures at the kept copies and reports them. Without it,
    Cinema 4D's listing tools stand in, and the result's ``warnings`` say what
    was not done.
    """

    kind = "maxon_mcp"

    def __init__(self, client: MaxonMcpClient) -> None:
        self.client = client
        self._tools: Optional[frozenset[str]] = None
        # None: not tried yet; True: it ran; False: Cinema 4D's preference refused it last
        # time (asked again with a one-line script, since the user may allow it any time).
        self._exec: Optional[bool] = None
        self._exec_failure = ""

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
        """Whether ``exec_python`` ran (True), is refused (False) or was not tried (None)."""
        return self._exec

    def describe(self) -> dict[str, Any]:
        state = {None: "not_tried", True: "allowed", False: "off"}[self._exec]
        if self._tools is not None and "exec_python" not in self._tools:
            state = "not_served"
        return {"transport": self.kind, "mcp_server": self.endpoint, "exec_python": state}

    # -- probing -----------------------------------------------------------

    def tools(self, refresh: bool = False) -> frozenset[str]:
        if self._tools is None or refresh:
            self._tools = frozenset(self.client.list_tools(timeout=HEALTH_TIMEOUT_SECS))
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
        ping = self._call("ping", timeout=HEALTH_TIMEOUT_SECS)
        return ping if isinstance(ping, dict) else {}

    def plugin_loaded(self, name: str) -> Optional[bool]:
        """Whether Cinema 4D loaded a plugin named *name*; None when it cannot say."""
        if "list_plugins" not in self.tools():
            return None
        try:
            found = self._call(
                "list_plugins", {"filter": name}, timeout=HEALTH_TIMEOUT_SECS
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

    def health(self) -> dict[str, Any]:
        ping = _object(self._call("ping", timeout=HEALTH_TIMEOUT_SECS), "ping")
        listed = _object(
            self._call("list_documents", timeout=HEALTH_TIMEOUT_SECS), "list_documents"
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

    def import_document(self, health: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
        document = health.get("document")
        if not isinstance(document, Mapping) or not document.get("active_unknown"):
            return document
        try:
            active = self._exec_scene("health", {}, timeout=HEALTH_TIMEOUT_SECS)
        except TransportError as exc:
            logger.info("the active document is unknown: %s", exc)
            return document
        found = active.get("document") if isinstance(active, Mapping) else None
        return found if isinstance(found, Mapping) else document

    def inspect_scene(self) -> dict[str, Any]:
        self.tools(refresh=True)
        if self._exec_usable():
            try:
                scene = self._exec_scene("inspect_scene", {}, timeout=INSPECT_TIMEOUT_SECS)
                if isinstance(scene, dict):
                    return scene
            except TransportError as exc:
                if exc.code not in ("exec_python_disabled", "tool_error", "bad_response"):
                    raise
                logger.info("scene read through Cinema 4D's tools: %s", exc)
        health = self.health()
        objects = self._entities("object", timeout=INSPECT_TIMEOUT_SECS)
        top = [item for item in objects if item.get("handle", {}).get("path") == item.get("name")]
        materials = self._entities("material", timeout=INSPECT_TIMEOUT_SECS)
        layers: list[str] = []
        if "list_layers" in self.tools():
            try:
                listed = _object(
                    self._call("list_layers", timeout=INSPECT_TIMEOUT_SECS), "list_layers"
                )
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
            "note": "%s, so textures were not read. %s" % (self._exec_reason(), EXEC_OFF_PROMPT),
        }

    def import_file(
        self, path: str, *, materials: bool = True, timeout: Optional[float] = None
    ) -> dict[str, Any]:
        limit = IMPORT_TIMEOUT_SECS if timeout is None else min(timeout, IMPORT_TIMEOUT_SECS)
        deadline = time.monotonic() + limit
        name = os.path.basename(path)
        warnings: list[dict[str, Any]] = []
        # A tool group or exec_python the user switched on or off since the last call.
        missing = [tool for tool in REQUIRED_TOOLS if tool not in self.tools(refresh=True)]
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
                timeout=max(1.0, left - min(FOLLOW_UP_SECS, left / 3.0)),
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
        restored = self._restore_settings(before, deadline, warnings)
        result: Optional[dict[str, Any]] = None
        if deadline - time.monotonic() < 3.0:
            warnings.append(
                _warning(
                    "unknown",
                    "The merge used up the import's time: the new objects were not read back "
                    "and their textures not checked",
                    "follow_up_skipped",
                )
            )
            result = self._listed_result(objects, new_materials)
        elif self._exec_usable():
            result = self._follow_up_in_python(
                path, objects, new_materials, materials, restored, deadline, warnings
            )
        if result is None:
            result = self._follow_up_with_tools(
                path, objects, new_materials, materials, restored, deadline, warnings
            )
        result.update(
            {
                "merged": True,
                "layers": [],
                # merge_scene_file is one undo step, and redoing it keeps the relinked
                # textures (seen on Cinema 4D 2027.1); deleting materials is a second one.
                "undo_step": not result.get("removed_materials"),
                "restored_settings": restored,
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
        timeout: float,
        changes_scene: bool = False,
    ) -> Any:
        return self.client.call_tool(
            name, arguments, timeout=timeout, changes_scene=changes_scene
        )

    def _exec_usable(self) -> bool:
        return "exec_python" in self.tools()

    def _exec_reason(self) -> str:
        if self._tools is not None and "exec_python" not in self._tools:
            return "Cinema 4D's MCP server does not serve exec_python"
        if self._exec is False:
            return "Cinema 4D's exec_python is off"
        if self._exec_failure:
            return "The scene code sent through exec_python failed (%s)" % self._exec_failure
        return "exec_python was not used"

    def _exec_scene(self, function: str, params: Mapping[str, Any], *, timeout: float) -> Any:
        """Run the plugin's *function* in Cinema 4D through ``exec_python``."""
        if not self._exec_usable():
            raise TransportError(
                "Cinema 4D's MCP server does not serve exec_python", "tool_unavailable"
            )
        seconds = max(1.0, min(timeout, EXEC_TIMEOUT_SECS))
        try:
            if self._exec is False:
                # Refused last time: ask with one line before sending the scene code again.
                self._call(
                    "exec_python",
                    {"code": "pass", "timeout_seconds": 5},
                    timeout=min(HEALTH_TIMEOUT_SECS, seconds),
                )
            answer = self._call(
                "exec_python",
                {"code": exec_code(function, params), "timeout_seconds": seconds},
                # Cinema 4D's own limit answers first.
                timeout=seconds + 5.0,
                changes_scene=function == "follow_merge",
            )
        except TransportError as exc:
            if exc.code == "exec_python_disabled":
                self._exec = False
            else:
                self._exec_failure = exc.code
            raise
        self._exec = True
        try:
            return _exec_answer(answer)
        except TransportError as exc:
            self._exec_failure = exc.code
            raise

    def _entities(
        self, kind: str, parent: Optional[Mapping[str, Any]] = None, *, timeout: float
    ) -> list[dict[str, Any]]:
        arguments: dict[str, Any] = {"kind": kind}
        if parent is not None:
            arguments["parent"] = dict(parent)
        listed = _object(self._call("list_entities", arguments, timeout=timeout), "list_entities")
        entries = listed.get("entities")
        return [
            dict(item)
            for item in (entries if isinstance(entries, list) else [])
            if isinstance(item, Mapping) and isinstance(item.get("handle"), Mapping)
        ]

    def _settings(self, deadline: float) -> Optional[dict[str, Any]]:
        try:
            settings = self._call(
                "get_document_settings", timeout=min(CALL_TIMEOUT_SECS, _left(deadline))
            )
        except TransportError as exc:
            if exc.code in ("unreachable", "unauthorized", "forbidden"):
                raise
            logger.warning("document settings unreadable: %s", exc)
            return None
        return dict(settings) if isinstance(settings, Mapping) else None

    def _restore_settings(
        self, before: Optional[Mapping[str, Any]], deadline: float, warnings: list
    ) -> list[dict[str, Any]]:
        """Put back the frame rate, range and current frame the merge changed."""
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
        changes: dict[str, Any] = {}
        restored = []
        for key in ("fps", "frame_range", "current_frame"):
            if key in before and before.get(key) != after.get(key):
                changes[key] = before[key]
                restored.append(
                    {"setting": key, "importer_set": after.get(key), "kept": before[key]}
                )
        if not changes:
            return []
        try:
            self._call(
                "set_document_settings", changes, timeout=min(CALL_TIMEOUT_SECS, _left(deadline))
            )
        except TransportError as exc:
            warnings.append(
                _warning(
                    "unsupported_feature",
                    "The importer changed the document's %s and it could not be set back (%s)"
                    % (", ".join(changes), exc),
                    "settings_not_restored",
                )
            )
            return []
        return restored

    def _follow_up_in_python(
        self,
        path: str,
        objects: list[dict[str, Any]],
        new_materials: list[dict[str, Any]],
        keep_materials: bool,
        restored: list[dict[str, Any]],
        deadline: float,
        warnings: list,
    ) -> Optional[dict[str, Any]]:
        params = {
            "path": path,
            "object_ids": [item["id"] for item in objects],
            "material_ids": [item["id"] for item in new_materials],
            "keep_materials": keep_materials,
        }
        try:
            result = self._exec_scene("follow_merge", params, timeout=_left(deadline) - 2.0)
        except TransportError as exc:
            if exc.code == "nothing_imported":
                raise TransportError(
                    str(exc), "nothing_imported", dict(exc.data, restored_settings=restored)
                ) from exc
            if exc.code in ("unreachable", "unauthorized", "forbidden"):
                raise
            if exc.code in ("exec_python_disabled", "tool_unavailable", "timeout"):
                # It never ran: Cinema 4D's own tools stand in.
                return None
            warnings.append(
                _warning(
                    "unknown",
                    "Cinema 4D merged the file, but the follow-up through exec_python failed "
                    "(%s); the new objects were not read back and their textures not checked"
                    % exc,
                    "follow_up_failed",
                )
            )
            # It ran, or may still run, and may have changed the scene: change nothing more.
            return self._listed_result(objects, new_materials)
        if not isinstance(result, dict):
            warnings.append(
                _warning(
                    "unknown",
                    "Cinema 4D's follow-up after the merge sent no result; the new objects were "
                    "not read back",
                    "follow_up_failed",
                )
            )
            return self._listed_result(objects, new_materials)
        clashes = result.pop("name_clashes", None) or []
        if clashes:
            warnings.append(_clash_warning(clashes))
        if result.get("removed_materials"):
            warnings.append(_materials_removed_warning(result["removed_materials"]))
        return result

    def _follow_up_with_tools(
        self,
        path: str,
        objects: list[dict[str, Any]],
        new_materials: list[dict[str, Any]],
        keep_materials: bool,
        restored: list[dict[str, Any]],
        deadline: float,
        warnings: list,
    ) -> dict[str, Any]:
        timeout = min(CALL_TIMEOUT_SECS, _left(deadline))
        listing = self._entities("object", timeout=timeout)
        by_id = {item["handle"].get("id"): item for item in listing}
        top_names = [
            str(item.get("name") or "")
            for item in listing
            if item["handle"].get("path") == item.get("name")
        ]
        infos = []
        empty = True
        for index, handle in enumerate(objects):
            entity = by_id.get(handle["id"], {})
            info: dict[str, Any] = {
                "name": str(entity.get("name") or _name_of(handle)),
                "type": str(entity.get("type_name") or ""),
                "id": handle["id"],
            }
            if index < MAX_CHECKED_OBJECTS:
                below = self._entities("object", handle, timeout=min(timeout, _left(deadline)))
                info["descendants"] = len(below)
                if empty:
                    empty = self._only_nulls([entity] + below, deadline)
            else:
                empty = False
            infos.append(info)
        if empty:
            removed = 0
            for handle in objects + new_materials:
                try:
                    self._call("remove_entity", {"handle": handle}, timeout=_left(deadline))
                    removed += 1
                except TransportError as exc:
                    logger.warning("could not delete what an empty merge left: %s", exc)
            raise TransportError(
                "Cinema 4D merged %s but it added no object" % os.path.basename(path),
                "nothing_imported",
                {"restored_settings": restored, "removed": removed},
            )
        names = [item["name"] for item in infos]
        clashes = sorted({name for name in names if top_names.count(name) > 1})
        if clashes:
            warnings.append(_clash_warning(clashes))
        kept_materials = [_name_of(item) for item in new_materials]
        if not keep_materials and new_materials:
            kept_materials = []
            for handle in new_materials:
                try:
                    self._call("remove_entity", {"handle": handle}, timeout=_left(deadline))
                except TransportError as exc:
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
        reason = self._exec_reason()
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

    def _listed_result(
        self, objects: list[dict[str, Any]], new_materials: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return {
            "objects": [{"name": _name_of(item), "id": item["id"]} for item in objects],
            "materials": [_name_of(item) for item in new_materials],
            "textures": [],
            "missing_textures": [],
            "relinked_textures": 0,
            "document": None,
        }

    def _only_nulls(self, entities: list[Mapping[str, Any]], deadline: float) -> bool:
        """Whether *entities* are all nulls without animation: what an empty merge leaves."""
        if any(str(item.get("type") or "") != NULL_TYPE for item in entities):
            return False
        if "list_animation_tracks" not in self.tools() or len(entities) > MAX_CHECKED_OBJECTS:
            return False
        for item in entities:
            try:
                tracks = self._call(
                    "list_animation_tracks",
                    {"handle": dict(item.get("handle") or {})},
                    timeout=min(CALL_TIMEOUT_SECS, _left(deadline)),
                )
            except TransportError:
                return False
            if not isinstance(tracks, Mapping) or tracks.get("tracks"):
                return False
        return True


def _left(deadline: float) -> float:
    return max(0.5, deadline - time.monotonic())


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
