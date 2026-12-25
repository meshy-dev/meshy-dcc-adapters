"""``dcc_diagnostics__screenshot`` refuses at once inside TouchDesigner.

Core's own handler looks the window up while holding the GIL, which freezes
TouchDesigner for good. These run against a real server from the installed
``meshy_dcc_core`` and call it over HTTP, as a client does.
"""

from __future__ import annotations

import json
import urllib.request

import meshy_dcc_core
import pytest

TOOL = "dcc_diagnostics__screenshot"
REPLACEMENT = "touchdesigner_scripting__capture_top"


def _rpc(url: str, method: str, params: dict) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=headers), timeout=10) as response:
        text = response.read().decode()
    if not text.startswith("{"):
        text = [line[5:] for line in text.splitlines() if line.startswith("data:")][-1]
    return json.loads(text)["result"]


def _call(url: str, name: str, arguments: dict | None = None) -> dict:
    return _rpc(url, "tools/call", {"name": name, "arguments": arguments or {}})


def _screenshot_entries(url: str) -> list[dict]:
    entries, cursor = [], None
    while True:
        page = _rpc(url, "tools/list", {"cursor": cursor} if cursor else {})
        entries += [tool for tool in page["tools"] if "screenshot" in tool["name"]]
        cursor = page.get("nextCursor")
        if not cursor:
            return entries


def _assert_refused(url: str, arguments: dict | None = None) -> None:
    result = _call(url, TOOL, arguments)
    assert result["isError"] is True
    payload = result["structuredContent"]
    assert payload["success"] is False
    assert payload["error_kind"] == "unsupported_on_host"
    assert REPLACEMENT in payload["message"]
    assert payload["context"]["use_tool"] == REPLACEMENT


@pytest.fixture
def window_access(monkeypatch) -> list[str]:
    """Record, and fail, any attempt to look a window up or capture one."""
    reached: list[str] = []

    def _recorder(name):
        class _Recorder:
            def __init__(self, *args, **kwargs):
                self._touch()

            @staticmethod
            def _touch():
                reached.append(name)
                raise RuntimeError(f"{name} must not be used in TouchDesigner")

            @classmethod
            def new_auto(cls):
                cls._touch()

            @classmethod
            def new_window_auto(cls):
                cls._touch()

        return _Recorder

    for name in ("WindowFinder", "Capturer"):
        monkeypatch.setattr(meshy_dcc_core, name, _recorder(name), raising=False)
    return reached


@pytest.fixture
def server():
    from meshy_dcc_touchdesigner.server import TouchDesignerMcpServer

    # Never ticked: anything that waits for the main thread cannot answer.
    instance = TouchDesignerMcpServer(
        port=0,
        gateway_port=0,
        enable_gateway_failover=False,
        dispatcher=meshy_dcc_core.host.QueueDispatcher(),
    )
    instance.register_builtin_actions()
    instance.start(install_atexit_hook=False)
    try:
        yield instance
    finally:
        instance.stop()


@pytest.fixture
def url(server) -> str:
    return server.mcp_url


@pytest.mark.parametrize(
    "arguments",
    [{}, {"full_screen": True}, {"window_handle": 1}, {"process_id": 1, "window_title": "TouchDesigner"}],
)
def test_refuses_without_touching_a_window(window_access, url, arguments):
    _assert_refused(url, arguments)
    assert window_access == []


def test_one_tool_that_says_what_to_use_instead(url):
    entries = _screenshot_entries(url)

    assert [tool["name"] for tool in entries] == [TOOL]
    assert "Not supported in TouchDesigner" in entries[0]["description"]
    assert REPLACEMENT in entries[0]["description"]


def test_loading_and_unloading_the_diagnostics_skill_keeps_the_refusal(window_access, url):
    for operation in ("load_skill", "unload_skill", "load_skill", "unload_skill"):
        assert _call(url, operation, {"skill_name": "dcc-diagnostics"})["isError"] is False, operation

        assert [tool["name"] for tool in _screenshot_entries(url)] == [TOOL]
        _assert_refused(url)
    assert window_access == []


def test_reloading_skill_paths_keeps_the_refusal(window_access, server, url):
    server.load_skill("dcc-diagnostics")
    server.reload_skill_paths()
    server.unload_skill("dcc-diagnostics")

    _assert_refused(url)
    assert window_access == []
