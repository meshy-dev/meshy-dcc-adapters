"""Sidecar process regressions over real loopback sockets.

The sidecar serves MCP over HTTP and forwards each tool call to the bridge
inside ZBrush, which runs the SDK call on the ZBrush main thread. Tools declare
``affinity: main`` (some with ``enforce_thread_affinity: true``); the sidecar
must run them instead of failing with ``THREAD_AFFINITY_UNAVAILABLE``. While a
main-affinity call waits on a blocked ZBrush, the ``affinity: any`` dialog tools
must still run. The sidecar must also exit promptly when the watched ZBrush
exits or on a signal.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
import yaml

from tests.conftest import isolated_environment

_ROOT = Path(__file__).resolve().parents[1]
_SKILLS = _ROOT / "src" / "meshy_dcc_zbrush" / "skills"
_TOKEN = "loopback-test-token"
_STARTUP_TIMEOUT_SEC = 60.0
_EXIT_TIMEOUT_SEC = 15.0


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _is_listening(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
    except OSError:
        return False
    return True


class _FakeBridge:
    """Line-delimited JSON-RPC server standing in for the bridge inside ZBrush."""

    def __init__(self, results: Dict[str, Any]) -> None:
        self.results = results
        self.requests: List[Dict[str, Any]] = []
        self._listener = socket.socket()
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(16)
        self._listener.settimeout(0.2)
        self.port = int(self._listener.getsockname()[1])
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def methods(self) -> List[str]:
        return [str(request.get("method")) for request in self.requests]

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                conn.settimeout(5.0)
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                if not data:
                    continue
                request = json.loads(data.split(b"\n", 1)[0])
                self.requests.append(request)
                method = str(request.get("method"))
                if method in self.results:
                    reply = {"jsonrpc": "2.0", "id": request.get("id"), "result": self.results[method]}
                else:
                    reply = {
                        "jsonrpc": "2.0",
                        "id": request.get("id"),
                        "error": {"code": -32601, "message": f"unknown method {method}"},
                    }
                conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))

    def close(self) -> None:
        self._stop.set()
        self._listener.close()
        self._thread.join(timeout=5)


def _sidecar_env(tmp_path: Path) -> Dict[str, str]:
    # Pass the isolated home, data, log and registry folders explicitly: the
    # sidecar writes its log and jobs database there.
    env = {name: value for name, value in os.environ.items() if not name.startswith("MESHY_DCC_")}
    env.update(isolated_environment(tmp_path / "sidecar"))
    (tmp_path / "sidecar" / "home").mkdir(parents=True, exist_ok=True)
    env["MESHY_DCC_ZBRUSH_BRIDGE_TOKEN"] = _TOKEN
    return env


def _start_sidecar(
    tmp_path: Path, *, socket_port: int, watch_pid: Optional[int] = None, boot: Optional[str] = None
) -> Tuple[subprocess.Popen, int, Path]:
    mcp_port = _free_port()
    entry = ["-c", boot] if boot is not None else ["-m", "meshy_dcc_zbrush"]
    command = [
        sys.executable,
        *entry,
        "serve",
        "--mode",
        "sidecar",
        "--socket-port",
        str(socket_port),
        "--gateway-port",
        "0",
        "--port",
        str(mcp_port),
    ]
    if watch_pid is not None:
        command.extend(["--watch-pid", str(watch_pid)])
    log_path = tmp_path / f"sidecar-{mcp_port}.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(command, env=_sidecar_env(tmp_path), stdout=log, stderr=subprocess.STDOUT)
    deadline = time.monotonic() + _STARTUP_TIMEOUT_SEC
    while time.monotonic() < deadline:
        if _is_listening(mcp_port):
            return process, mcp_port, log_path
        if process.poll() is not None:
            break
        time.sleep(0.2)
    process.kill()
    process.wait(timeout=10)
    pytest.fail(f"sidecar did not serve /mcp: {log_path.read_text(errors='replace')[-3000:]}")


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.kill()
        process.wait(timeout=10)


@pytest.fixture
def host_process() -> Iterator[subprocess.Popen]:
    """A stand-in ZBrush process for ``--watch-pid``."""
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    yield process
    _stop(process)


class _McpClient:
    def __init__(self, port: int) -> None:
        self._url = f"http://127.0.0.1:{port}/mcp"
        self._session_id: Optional[str] = None
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._next_id = 0

    def _post(self, body: Dict[str, Any]) -> str:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        request = urllib.request.Request(
            self._url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST"
        )
        with self._opener.open(request, timeout=60) as response:
            self._session_id = response.headers.get("Mcp-Session-Id") or self._session_id
            return response.read().decode("utf-8", "replace")

    def request(self, method: str, params: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
        self._next_id += 1
        text = self._post({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params})
        for candidate in [text.strip()] + [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]:
            if candidate.startswith("{"):
                return json.loads(candidate), text
        raise AssertionError(f"no JSON-RPC message in response: {text[:500]}")

    def initialize(self) -> None:
        message, text = self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "meshy-dcc-zbrush-tests", "version": "1"},
            },
        )
        assert "result" in message, text[:1000]
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
        message, text = self.request("tools/call", {"name": name, "arguments": arguments})
        assert "result" in message, text[:1000]
        return message["result"], text


def _tool_spec(skill: str, tool: str) -> Dict[str, Any]:
    tools = yaml.safe_load((_SKILLS / skill / "tools.yaml").read_text(encoding="utf-8"))["tools"]
    return next(item for item in tools if item["name"] == tool)


def test_sidecar_http_tools_call_runs_main_affinity_tools_through_the_bridge(tmp_path: Path) -> None:
    # The enforced tool is the strict case: core refuses it outright when the
    # server has no lane it treats as the main thread.
    assert _tool_spec("zbrush-scene", "get_scene_info")["affinity"] == "main"
    enforced = _tool_spec("zbrush-viewport", "capture_turntable")
    assert enforced["affinity"] == "main"
    assert enforced["enforce_thread_affinity"] is True

    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    bridge = _FakeBridge(
        {
            "ping": {"ok": True, "busy": False, "active_method": None},
            "get_scene_info": {
                "active_tool_path": "HTTP_REGRESSION_CUBE",
                "subtool_count": 2,
                "active_subtool_index": 0,
            },
            "capture_turntable": {
                "output_dir": str(frames_dir),
                "frames": [{"angle": 0.0, "path": str(frames_dir / "zbrush-turntable_000.psd")}],
            },
        }
    )
    process, mcp_port, log_path = _start_sidecar(tmp_path, socket_port=bridge.port)
    try:
        client = _McpClient(mcp_port)
        client.initialize()

        scene, scene_text = client.call_tool("zbrush_scene__get_scene_info", {})
        assert not scene.get("isError"), scene_text[:2000]
        assert "THREAD_AFFINITY_UNAVAILABLE" not in scene_text
        assert "HTTP_REGRESSION_CUBE" in scene_text

        loaded, loaded_text = client.call_tool("load_skill", {"skill_name": "zbrush-viewport"})
        assert not loaded.get("isError"), loaded_text[:2000]
        assert "zbrush_viewport__capture_turntable" in loaded_text

        capture, capture_text = client.call_tool(
            "zbrush_viewport__capture_turntable", {"output_dir": str(frames_dir), "angles": [0]}
        )
        assert "THREAD_AFFINITY_UNAVAILABLE" not in capture_text, log_path.read_text(errors="replace")[-3000:]
        assert not capture.get("isError"), capture_text[:2000]
        assert "zbrush-turntable_000.psd" in capture_text

        assert bridge.methods.count("get_scene_info") == 1
        assert bridge.methods.count("capture_turntable") == 1
        assert all(request.get("token") == _TOKEN for request in bridge.requests)
    finally:
        _stop(process)
        bridge.close()


class _StuckBridge:
    """A bridge whose ZBrush gets stuck in a note on the first SDK call.

    It answers ``ping`` until a real method arrives, holds that request without
    replying, and from then on reads every request but answers none: the GIL is
    held by the note, so the bridge cannot even reply to ``ping``.
    """

    def __init__(self) -> None:
        self.methods: List[str] = []
        self.stuck = threading.Event()
        self._held: List[socket.socket] = []
        self._listener = socket.socket()
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(16)
        self._listener.settimeout(0.2)
        self.port = int(self._listener.getsockname()[1])
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.settimeout(5.0)
            data = b""
            while b"\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            if not data:
                conn.close()
                continue
            request = json.loads(data.split(b"\n", 1)[0])
            method = str(request.get("method"))
            self.methods.append(method)
            if method == "ping" and not self.stuck.is_set():
                reply = {"jsonrpc": "2.0", "id": request.get("id"), "result": {"ok": True, "busy": False}}
                conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
                conn.close()
                continue
            self._held.append(conn)
            self.stuck.set()

    def close(self) -> None:
        self._stop.set()
        self._listener.close()
        self._thread.join(timeout=5)
        for conn in self._held:
            conn.close()


# Starts the real sidecar CLI with the macOS dialog backend replaced, so nothing
# on the test machine is captured or clicked.
_SCRIPTED_DIALOG_SIDECAR = r"""
import sys
from pathlib import Path

from meshy_dcc_zbrush import _dialogs


def _line(text, x, y, w, h):
    return {"text": text, "confidence": 1.0, "x": x / 260, "y": 1 - (y + h) / 143, "w": w / 260, "h": h / 143}


class _ScriptedBackend:
    window = {"window_id": 9, "process_id": 4321, "x": 734.0, "y": 234.0, "width": 260.0, "height": 143.0}

    def find_window(self, process_id=None):
        return dict(self.window, kind="dialog_window")

    def capture(self, window, output_path):
        Path(output_path).write_bytes(b"png")

    def recognize_text(self, image_path):
        message = _line("Delete SubTool. This cannot be undone.", 20, 40, 220, 12)
        return {"lines": [message, _line("OK", 40, 100, 60, 14), _line("Cancel", 150, 100, 60, 14)]}

    def click(self, window, x, y):
        raise AssertionError("a refused destructive answer reached click")


_dialogs.default_backend = _ScriptedBackend

from meshy_dcc_zbrush.cli import main

sys.exit(main(sys.argv[1:]))
"""


def test_dialog_tools_run_while_a_main_affinity_call_waits_on_a_blocked_zbrush(tmp_path: Path) -> None:
    assert _tool_spec("zbrush-scene", "get_scene_info")["affinity"] == "main"
    assert _tool_spec("zbrush-dialog", "get_active_dialog")["affinity"] == "any"
    assert _tool_spec("zbrush-dialog", "click_dialog_button")["affinity"] == "any"

    shots = tmp_path / "shots"
    shots.mkdir()
    bridge = _StuckBridge()
    process, mcp_port, log_path = _start_sidecar(tmp_path, socket_port=bridge.port, boot=_SCRIPTED_DIALOG_SIDECAR)
    pending: Dict[str, Any] = {}
    try:
        stuck_client = _McpClient(mcp_port)
        stuck_client.initialize()
        loaded, loaded_text = stuck_client.call_tool("load_skill", {"skill_name": "zbrush-dialog"})
        assert not loaded.get("isError"), loaded_text[:2000]

        def call_main_affinity_tool() -> None:
            try:
                pending["text"] = stuck_client.call_tool("zbrush_scene__get_scene_info", {})[1]
            except Exception as exc:  # noqa: BLE001 - torn down with the sidecar
                pending["error"] = repr(exc)

        stuck_call = threading.Thread(target=call_main_affinity_tool, daemon=True)
        stuck_call.start()
        assert bridge.stuck.wait(30), log_path.read_text(errors="replace")[-3000:]

        # Another session, as a second agent call would use, and the same session.
        other_session = _McpClient(mcp_port)
        other_session.initialize()
        same_session = _McpClient(mcp_port)
        same_session._session_id = stuck_client._session_id

        started = time.monotonic()
        read, read_text = other_session.call_tool(
            "zbrush_dialog__get_active_dialog", {"output_dir": str(shots), "probe_timeout_secs": 1}
        )
        read_seconds = time.monotonic() - started
        assert not read.get("isError"), read_text[:2000]
        context = read["structuredContent"]["context"]
        assert (context["zbrush_blocked"], context["dialog_open"]) == (True, True), read_text[:2000]
        assert context["bridge_state"] == "blocked"
        assert context["dialog_kind"] == "destructive_confirmation"
        assert context["button_candidates"] == ["OK", "Cancel"]
        assert read_seconds < 15
        assert stuck_call.is_alive() and not pending

        started = time.monotonic()
        refused, refused_text = same_session.call_tool(
            "zbrush_dialog__click_dialog_button",
            {"button_name": "OK", "output_dir": str(shots), "probe_timeout_secs": 1},
        )
        assert time.monotonic() - started < 15
        assert refused["structuredContent"]["error"] == "DESTRUCTIVE_CONFIRMATION", refused_text[:2000]
        assert stuck_call.is_alive() and not pending

        # The dialog tools only pinged; they never queued work behind the note.
        assert bridge.methods[:2] == ["ping", "get_scene_info"]
        assert set(bridge.methods[2:]) == {"ping"}
    finally:
        _stop(process)
        bridge.close()


def test_sidecar_exits_promptly_when_the_watched_host_exits(tmp_path: Path, host_process: subprocess.Popen) -> None:
    bridge = _FakeBridge({"ping": {"ok": True, "busy": False, "active_method": None}})
    process, mcp_port, log_path = _start_sidecar(tmp_path, socket_port=bridge.port, watch_pid=host_process.pid)
    try:
        assert process.poll() is None
        host_process.kill()
        host_process.wait(timeout=10)  # reap it so the PID is really gone

        try:
            returncode = process.wait(timeout=_EXIT_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            pytest.fail(f"sidecar outlived its host: {log_path.read_text(errors='replace')[-3000:]}")
        assert returncode == 0
        assert not _is_listening(mcp_port)
    finally:
        _stop(process)
        bridge.close()


# Starts the real sidecar CLI with a close that ends only after the watched
# process is gone, as Windows reports it while it is still tearing ZBrush down.
_SLOW_STOP_SIDECAR = r"""
import os
import sys
import time
from pathlib import Path

from meshy_dcc_core.host import safe_stop as core_safe_stop
from meshy_dcc_zbrush import _safe_stop

scratch = Path({scratch!r})
os.environ[_safe_stop.START_OPERATION_ENV] = "op-1"
serve, handle = core_safe_stop.serve_safe_stop, _safe_stop.handle_stop_request


def record_url(handler):
    url = serve(handler)
    (scratch / "url.tmp").write_text(url)
    (scratch / "url.tmp").replace(scratch / "url")
    return url


def slow_close(pid):
    (scratch / "closing").touch()
    time.sleep(3)
    return True


core_safe_stop.serve_safe_stop = record_url
# Without a gateway the sidecar is not registered and has no instance ID.
_safe_stop.handle_stop_request = lambda body, _instance_id, pid: handle(body, "abc", pid, slow_close)

from meshy_dcc_zbrush.cli import main

sys.exit(main(sys.argv[1:]))
"""


def _wait_for(path: Path) -> None:
    deadline = time.monotonic() + 15
    while not path.exists():
        assert time.monotonic() < deadline, f"{path.name} did not appear"
        time.sleep(0.05)


def test_sidecar_answers_a_running_stop_before_it_follows_its_host(
    tmp_path: Path, host_process: subprocess.Popen
) -> None:
    bridge = _FakeBridge({"ping": {"ok": True, "busy": False, "active_method": None}})
    boot = _SLOW_STOP_SIDECAR.format(scratch=str(tmp_path))
    process, _mcp_port, log_path = _start_sidecar(
        tmp_path, socket_port=bridge.port, watch_pid=host_process.pid, boot=boot
    )
    answer: Dict[str, Any] = {}
    try:
        _wait_for(tmp_path / "url")
        body = json.dumps({"instance_id": "abc", "discard_unsaved": True}).encode("utf-8")
        request = urllib.request.Request(
            (tmp_path / "url").read_text(), data=body, headers={"Content-Type": "application/json"}
        )

        def stop() -> None:
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=30) as reply:
                    answer["reply"] = (reply.status, json.loads(reply.read()))
            except Exception as exc:  # noqa: BLE001 - reported by the assertion below
                answer["reply"] = repr(exc)

        stopping = threading.Thread(target=stop, daemon=True)
        stopping.start()
        _wait_for(tmp_path / "closing")
        host_process.kill()
        host_process.wait(timeout=10)
        stopping.join(timeout=30)

        assert answer.get("reply") == (202, {"stopping": True}), log_path.read_text(errors="replace")[-3000:]
        assert process.wait(timeout=_EXIT_TIMEOUT_SEC) == 0
    finally:
        _stop(process)
        bridge.close()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal delivery")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM], ids=["SIGINT", "SIGTERM"])
def test_sidecar_exits_promptly_on_a_stop_signal(tmp_path: Path, host_process: subprocess.Popen, signum: int) -> None:
    bridge = _FakeBridge({"ping": {"ok": True, "busy": False, "active_method": None}})
    process, mcp_port, log_path = _start_sidecar(tmp_path, socket_port=bridge.port, watch_pid=host_process.pid)
    try:
        process.send_signal(signum)

        try:
            returncode = process.wait(timeout=_EXIT_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            pytest.fail(f"sidecar ignored {signum}: {log_path.read_text(errors='replace')[-3000:]}")
        assert returncode == 0
        assert not _is_listening(mcp_port)
        assert host_process.poll() is None  # stopping the sidecar never touches ZBrush
    finally:
        _stop(process)
        bridge.close()
