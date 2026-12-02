"""Standalone HTTP tool calls must reach Maya on the main thread only."""

# Import future modules
from __future__ import annotations

# Import built-in modules
import json
import threading
import time
import urllib.request


def _call_tool(url, name):
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": {}},
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read())


def test_standalone_http_scene_call_runs_on_main_thread(monkeypatch, tmp_path):
    monkeypatch.setenv("MESHY_DCC_REGISTRY_DIR", str(tmp_path / "registry"))
    monkeypatch.setenv("MESHY_DCC_LOG_DIR", str(tmp_path / "logs"))

    from meshy_dcc_maya import _executor
    from meshy_dcc_maya.dispatcher import MayaStandaloneDispatcher
    from meshy_dcc_maya.server import MayaMcpServer

    executed = []

    def scene_query(script_path, params):
        executed.append(threading.get_ident())
        return {"success": True, "message": "scene", "context": {"scene": "<unsaved>"}}

    monkeypatch.setattr(_executor, "run_skill_script", scene_query)
    dispatcher = MayaStandaloneDispatcher()
    server = MayaMcpServer(port=0, gateway_port=0, enable_gateway_failover=False, host_dispatcher=dispatcher)
    outcomes = []
    errors = []
    worker = None
    try:
        server.register_builtin_actions(minimal=True)
        handle = server.start()
        assert server.readiness_report()["dcc"] is False
        dispatcher.drain_queue(50)
        assert server.readiness_report()["dcc"] is True

        def client():
            try:
                outcomes.append(_call_tool(handle.mcp_url(), "maya_scene__get_session_info"))
            except Exception as exc:  # noqa: BLE001 - surfaced by the assertions below
                errors.append(exc)

        worker = threading.Thread(target=client, daemon=True)
        worker.start()
        # The HTTP worker must wait for this pump instead of entering Maya itself.
        deadline = time.monotonic() + 10
        while worker.is_alive() and time.monotonic() < deadline:
            dispatcher.drain_queue(8)
            time.sleep(0.001)

        assert not worker.is_alive()
        assert not errors
        assert executed == [threading.main_thread().ident]
        result = outcomes[0]["result"]
        assert result.get("isError", False) is False
        assert result["structuredContent"]["success"] is True
    finally:
        server.stop()
        if worker is not None:
            worker.join(timeout=10)
