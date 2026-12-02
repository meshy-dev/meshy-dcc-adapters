"""Standalone HTTP tool calls must reach Maya on the main thread only."""

# Import future modules
from __future__ import annotations

# Import built-in modules
import json
import sys
import threading
import time
import types
import urllib.request

# Import third-party modules
import pytest


def _call_tool(url, name, arguments=None):
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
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


def _fake_maya(monkeypatch, calls):
    """Install a ``maya`` stand-in whose ``cmds`` records the calling thread."""

    class _Cmds(types.ModuleType):
        def __dir__(self):
            calls.append(("dir", threading.get_ident()))
            return ["polyCube", "polySphere"]

        def help(self, cmd=None):
            calls.append(("help", threading.get_ident()))
            return "Synopsis: {} [flags]\nFlags:\n  -w -width Linear\n".format(cmd)

        def about(self, **_kwargs):
            calls.append(("about", threading.get_ident()))
            return "2026"

    cmds = _Cmds("maya.cmds")
    maya = types.ModuleType("maya")
    maya.__path__ = []
    maya.cmds = cmds
    monkeypatch.setitem(sys.modules, "maya", maya)
    monkeypatch.setitem(sys.modules, "maya.cmds", cmds)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("maya_scripting__introspect_signature", {"name": "maya.cmds.polyCube"}),
        ("maya_scripting__introspect_list_module", {"module": "maya.cmds"}),
        ("maya_scripting__introspect_search", {"module": "maya.cmds", "query": "poly"}),
    ],
)
def test_standalone_introspect_tools_wait_for_the_main_thread(monkeypatch, tmp_path, tool, arguments):
    # These tools call maya.cmds; they must not run on the HTTP worker thread.
    monkeypatch.setenv("MESHY_DCC_REGISTRY_DIR", str(tmp_path / "registry"))
    monkeypatch.setenv("MESHY_DCC_LOG_DIR", str(tmp_path / "logs"))
    calls = []
    _fake_maya(monkeypatch, calls)

    from meshy_dcc_maya.dispatcher import MayaStandaloneDispatcher
    from meshy_dcc_maya.server import MayaMcpServer

    dispatcher = MayaStandaloneDispatcher()
    server = MayaMcpServer(port=0, gateway_port=0, enable_gateway_failover=False, host_dispatcher=dispatcher)
    outcomes = []
    errors = []
    worker = None
    try:
        server.register_builtin_actions(minimal=True)
        handle = server.start()
        dispatcher.drain_queue(50)  # readiness
        del calls[:]

        def client():
            try:
                outcomes.append(_call_tool(handle.mcp_url(), tool, arguments))
            except Exception as exc:  # noqa: BLE001 - surfaced by the assertions below
                errors.append(exc)

        worker = threading.Thread(target=client, daemon=True)
        worker.start()
        # Without a pump the call must sit in the main-thread queue.
        deadline = time.monotonic() + 5
        while not dispatcher.pending_count() and worker.is_alive() and time.monotonic() < deadline:
            time.sleep(0.001)
        assert dispatcher.pending_count() >= 1, (tool, calls)
        assert worker.is_alive(), "the HTTP call finished without the main thread"
        assert calls == []

        deadline = time.monotonic() + 10
        while worker.is_alive() and time.monotonic() < deadline:
            dispatcher.drain_queue(8)
            time.sleep(0.001)

        assert not worker.is_alive()
        assert not errors
        assert outcomes[0]["result"].get("isError", False) is False, outcomes
        assert calls, "the tool never reached maya.cmds"
        assert {ident for _name, ident in calls} == {threading.main_thread().ident}
    finally:
        server.stop()
        if worker is not None:
            worker.join(timeout=10)
