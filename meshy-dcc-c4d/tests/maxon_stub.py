"""A local stand-in for Cinema 4D's MCP server, for contract-level tests.

It speaks MCP Streamable HTTP on 127.0.0.1: one JSON-RPC message per POST,
answered as JSON or as server-sent events. Tools are plain Python callables.
It is not Cinema 4D; nothing here is host evidence.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

TOKEN = "stub-token-0123456789abcdef0123456789"


class ToolFailure(Exception):
    """Raised by a stub tool: answered as an MCP tool error (isError)."""


class RpcFailure(Exception):
    """Raised by a stub tool: answered as a JSON-RPC error."""


class StubMcpServer:
    def __init__(
        self,
        tools: Optional[dict[str, Callable[[dict[str, Any]], Any]]] = None,
        *,
        token: str = TOKEN,
        sse: bool = False,
        session: Optional[str] = "stub-session",
        server_info: Optional[dict[str, Any]] = None,
    ) -> None:
        self.tools: dict[str, Callable[[dict[str, Any]], Any]] = dict(tools or {})
        self.schemas: dict[str, dict[str, Any]] = {}
        self.descriptions: dict[str, str] = {}
        self.token = token
        self.sse = sse
        self.session = session
        self.server_info = server_info or {"name": "Cinema 4D", "version": "1.0.0.45"}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.requests: list[dict[str, Any]] = []
        self.delay: dict[str, float] = {}
        self.status_override: Optional[int] = None
        #: Body sent with ``status_override``; gets the request's Authorization header.
        self.status_body: Callable[[str], bytes] = lambda _auth: b'{"error":"refused"}'
        #: Extra headers sent with ``status_override`` (a Location, another session id).
        self.status_headers: dict[str, str] = {}
        #: A request that names a session other than ``session`` gets 404, as after a restart.
        self.require_session = False
        #: Notifications answered with HTTP 500, one fewer each time.
        self.fail_notifications = 0
        #: The Content-Type of an event stream answer.
        self.sse_content_type = "text/event-stream"
        #: Sent before the answer's event: keep-alive comments, empty events.
        self.sse_prelude = ""
        #: Seconds an event stream stays open after the answer (no Content-Length).
        self.sse_hold = 0.0
        #: Tools per ``tools/list`` page; None lists all at once.
        self.page_size: Optional[int] = None
        #: The ``protocolVersion`` that ``initialize`` answers with.
        self.protocol_version: Any = "2025-06-18"
        #: When set, ``tools/list`` answers with this result instead of the tools.
        self.tools_result: Optional[Any] = None
        self._httpd: Optional[ThreadingHTTPServer] = None

    # -- lifecycle ---------------------------------------------------------

    def __enter__(self) -> "StubMcpServer":
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                stub._handle(self)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()

    @property
    def port(self) -> int:
        assert self._httpd is not None
        return self._httpd.server_address[1]

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d/mcp" % self.port

    def tool(self, name: str, schema: Optional[dict[str, Any]] = None):
        def register(func: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
            self.tools[name] = func
            if schema is not None:
                self.schemas[name] = schema
            return func

        return register

    # -- protocol ----------------------------------------------------------

    def _handle(self, request: BaseHTTPRequestHandler) -> None:
        length = int(request.headers.get("Content-Length") or 0)
        message = json.loads(request.rfile.read(length) or b"{}")
        self.requests.append(
            {
                "method": message.get("method"),
                "authorization": request.headers.get("Authorization"),
                "session": request.headers.get("Mcp-Session-Id"),
                "protocol": request.headers.get("MCP-Protocol-Version"),
                "name": (message.get("params") or {}).get("name"),
            }
        )
        if self.status_override is not None:
            body = self.status_body(request.headers.get("Authorization") or "")
            self._send(request, self.status_override, body, headers=self.status_headers)
            return
        if request.headers.get("Authorization") != "Bearer " + self.token:
            self._send(request, 401, b'{"error":"invalid_token"}')
            return
        method = message.get("method")
        if (
            self.require_session
            and method != "initialize"
            and request.headers.get("Mcp-Session-Id") != self.session
        ):
            self._send(request, 404, b"")
            return
        if "id" not in message:
            if self.fail_notifications:
                self.fail_notifications -= 1
                self._send(request, 500, b'{"error":"busy"}')
                return
            self._send(request, 202, b"")
            return
        if method == "initialize":
            result: Any = {
                "protocolVersion": self.protocol_version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": self.server_info,
            }
        elif method == "tools/list" and self.tools_result is not None:
            result = self.tools_result
        elif method == "tools/list":
            names = list(self.tools)
            start = int((message.get("params") or {}).get("cursor") or 0)
            end = len(names) if self.page_size is None else start + self.page_size
            result = {
                "tools": [
                    {
                        "name": name,
                        "description": self.descriptions.get(name, name),
                        "inputSchema": self.schemas.get(name, {"type": "object"}),
                    }
                    for name in names[start:end]
                ]
            }
            if end < len(names):
                result["nextCursor"] = str(end)
        elif method == "tools/call":
            params = message.get("params") or {}
            name = params.get("name")
            arguments = params.get("arguments") or {}
            self.calls.append((name, arguments))
            if name not in self.tools:
                self._reply(
                    request,
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "error": {"code": -32602, "message": "Unknown tool: %s" % name},
                    },
                )
                return
            if self.delay.get(name):
                time.sleep(self.delay[name])
            try:
                value = self.tools[name](arguments)
                result = {
                    "content": [{"type": "text", "text": json.dumps(value)}],
                    "isError": False,
                }
            except ToolFailure as exc:
                result = {"content": [{"type": "text", "text": str(exc)}], "isError": True}
            except RpcFailure as exc:
                self._reply(
                    request,
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "error": {"code": -32603, "message": str(exc)},
                    },
                )
                return
        else:
            self._reply(
                request,
                {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "no"}},
            )
            return
        self._reply(request, {"jsonrpc": "2.0", "id": message["id"], "result": result})

    def _reply(self, request: BaseHTTPRequestHandler, message: dict[str, Any]) -> None:
        payload = json.dumps(message)
        if not self.sse:
            self._send(request, 200, payload.encode("utf-8"), "application/json")
            return
        body = (self.sse_prelude + "event: message\ndata: %s\n\n" % payload).encode("utf-8")
        if not self.sse_hold:
            self._send(request, 200, body, self.sse_content_type)
            return
        # The stream stays open after the answer, as MCP allows: no Content-Length.
        try:
            request.send_response(200)
            request.send_header("Content-Type", self.sse_content_type)
            if self.session:
                request.send_header("Mcp-Session-Id", self.session)
            request.end_headers()
            request.wfile.write(body)
            request.wfile.flush()
            time.sleep(self.sse_hold)
        except OSError:
            pass

    def _send(
        self,
        request: BaseHTTPRequestHandler,
        status: int,
        body: bytes,
        content_type: str = "application/json",
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        try:
            request.send_response(status)
            request.send_header("Content-Type", content_type)
            request.send_header("Content-Length", str(len(body)))
            extra = dict(headers or {})
            if self.session and "Mcp-Session-Id" not in extra:
                request.send_header("Mcp-Session-Id", self.session)
            for key, value in extra.items():
                request.send_header(key, value)
            request.end_headers()
            request.wfile.write(body)
        except OSError:
            pass
