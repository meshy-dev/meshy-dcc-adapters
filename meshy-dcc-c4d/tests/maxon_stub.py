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
            }
        )
        if self.status_override is not None:
            body = self.status_body(request.headers.get("Authorization") or "")
            self._send(request, self.status_override, body)
            return
        if request.headers.get("Authorization") != "Bearer " + self.token:
            self._send(request, 401, b'{"error":"invalid_token"}')
            return
        method = message.get("method")
        if "id" not in message:
            self._send(request, 202, b"")
            return
        if method == "initialize":
            result: Any = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": self.server_info,
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": name,
                        "description": name,
                        "inputSchema": self.schemas.get(name, {"type": "object"}),
                    }
                    for name in self.tools
                ]
            }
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
        if self.sse:
            body = ("event: message\ndata: %s\n\n" % payload).encode("utf-8")
            self._send(request, 200, body, "text/event-stream")
        else:
            self._send(request, 200, payload.encode("utf-8"), "application/json")

    def _send(
        self,
        request: BaseHTTPRequestHandler,
        status: int,
        body: bytes,
        content_type: str = "application/json",
    ) -> None:
        try:
            request.send_response(status)
            request.send_header("Content-Type", content_type)
            request.send_header("Content-Length", str(len(body)))
            if self.session:
                request.send_header("Mcp-Session-Id", self.session)
            request.end_headers()
            request.wfile.write(body)
        except OSError:
            pass
