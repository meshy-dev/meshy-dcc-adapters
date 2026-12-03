import json
import socket
import threading

import pytest

from meshy_dcc_sketchup.bridge import BridgeConfig, BridgeError, SketchupBridge


def _serve_once(response_factory):
    received = {}
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve():
        try:
            connection, _ = listener.accept()
            with connection:
                request = json.loads(connection.makefile("r", encoding="utf-8").readline())
                received["request"] = request
                response = response_factory(request)
                connection.sendall(json.dumps(response).encode("utf-8") + b"\n")
        finally:
            listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return listener.getsockname()[1], received, thread


def test_bridge_sends_authenticated_request_with_deadline():
    port, received, thread = _serve_once(
        lambda request: {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {"ready": True},
        }
    )
    adapter = SketchupBridge(BridgeConfig("127.0.0.1", port, "test-token", 2.0))

    assert adapter.call("model.inspect") == {"ready": True}
    thread.join(timeout=2)
    request = received["request"]
    assert request["token"] == "test-token"
    assert request["method"] == "model.inspect"
    assert request["params"]["_meshy_dcc_deadline_unix_ms"] > 0
    assert isinstance(request["id"], str) and request["id"]


def test_bridge_rejects_response_id_mismatch():
    port, _, _ = _serve_once(lambda _request: {"jsonrpc": "2.0", "id": "wrong-id", "result": {}})
    adapter = SketchupBridge(BridgeConfig("127.0.0.1", port, "test-token", 2.0))

    with pytest.raises(
        BridgeError,
        match=r"response id does not match.*expected [0-9a-f]{32}, received wrong-id",
    ):
        adapter.call("model.inspect")


def test_bridge_surfaces_structured_host_error():
    port, _, _ = _serve_once(
        lambda request: {
            "jsonrpc": "2.0",
            "id": request["id"],
            "error": {"code": "invalid_request", "message": "bad input"},
        }
    )
    adapter = SketchupBridge(BridgeConfig("127.0.0.1", port, "test-token", 2.0))

    with pytest.raises(BridgeError, match="invalid_request: bad input") as raised:
        adapter.call("model.inspect")
    assert raised.value.data == {}


LAST_STOP = {
    "outcome": "windows_left_open",
    "reason": "focus_unchanged",
    "windows_closed": 0,
    "at": "2026-12-03T00:00:00Z",
}


def _no_model(request):
    return {
        "jsonrpc": "2.0",
        "id": request["id"],
        "error": {
            "code": "host_error",
            "message": "No active SketchUp model",
            "data": {"last_stop": LAST_STOP},
        },
    }


def test_host_error_data_reaches_the_caller():
    port, _, _ = _serve_once(_no_model)
    adapter = SketchupBridge(BridgeConfig("127.0.0.1", port, "test-token", 2.0))

    with pytest.raises(BridgeError, match="host_error: No active SketchUp model") as raised:
        adapter.call("bridge.health")
    assert raised.value.code == "host_error"
    assert raised.value.data == {"last_stop": LAST_STOP}


def test_status_without_a_model_still_reports_the_last_stop():
    port, _, _ = _serve_once(_no_model)
    adapter = SketchupBridge(BridgeConfig("127.0.0.1", port, "test-token", 2.0))

    status = adapter.status()

    assert status["ready"] is False
    assert status["error"] == "host_error: No active SketchUp model"
    assert status["last_stop"] == LAST_STOP


def test_host_error_data_cannot_mark_the_bridge_ready():
    def answer(request):
        envelope = _no_model(request)
        envelope["error"]["data"].update(
            ready=True, error="none", bridge="elsewhere:1", mode="other", sketchup_version="9999.0"
        )
        return envelope

    port, _, _ = _serve_once(answer)
    adapter = SketchupBridge(BridgeConfig("127.0.0.1", port, "test-token", 2.0))

    status = adapter.status()

    assert status["ready"] is False
    assert status["error"] == "host_error: No active SketchUp model"
    assert status["bridge"] == f"127.0.0.1:{port}"
    assert "external Meshy DCC sidecar" in status["mode"]
    assert status["last_stop"] == LAST_STOP
    # Only known host keys pass: an error must not look like a live health answer.
    assert "sketchup_version" not in status


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"host": "0.0.0.0", "port": 1234, "token": "x"}, "loopback"),
        # Only the literal IPv4 loopback address: no IPv6 spelling, no name to resolve.
        ({"host": "::1", "port": 1234, "token": "x"}, "loopback"),
        ({"host": "sketchup-bridge.invalid", "port": 1234, "token": "x"}, "loopback"),
        ({"host": "127.0.0.1", "port": 0, "token": "x"}, "between 1 and 65535"),
        ({"host": "127.0.0.1", "port": 1234, "token": ""}, "TOKEN is required"),
    ],
)
def test_bridge_config_rejects_unsafe_values(kwargs, message):
    with pytest.raises(BridgeError, match=message):
        BridgeConfig(**kwargs)


def test_status_reports_live_bridge():
    port, _, _ = _serve_once(
        lambda request: {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": {"status": "ok", "sketchup_version": "2026.0"},
        }
    )
    adapter = SketchupBridge(BridgeConfig("127.0.0.1", port, "test-token", 2.0))

    status = adapter.status()

    assert status["ready"] is True
    assert status["sketchup_version"] == "2026.0"
    assert "external Meshy DCC sidecar" in status["mode"]


def test_bridge_rejects_invalid_jsonrpc_response_version():
    port, _, _ = _serve_once(lambda request: {"jsonrpc": "1.0", "id": request["id"], "result": {}})
    adapter = SketchupBridge(BridgeConfig("127.0.0.1", port, "test-token", 2.0))

    with pytest.raises(BridgeError, match="JSON-RPC version"):
        adapter.call("model.inspect")
