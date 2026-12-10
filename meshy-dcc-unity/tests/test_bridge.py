import pytest
from meshy_dcc_core.bridge import BridgeConnectionError

from meshy_dcc_unity import bridge


class FakeBridge:
    def call(self, method, **params):
        return {"method": method, "params": params}


def test_call_host_forwards_typed_method_and_parameters(monkeypatch):
    monkeypatch.setattr(bridge, "get_bridge", lambda: FakeBridge())
    monkeypatch.setattr(bridge.time, "time", lambda: 1_000.0)
    assert bridge.call_host("scene.inspect", {"depth": 4}) == {
        "method": "scene.inspect",
        "params": {"depth": 4, "_meshy_dcc_deadline_unix_ms": 1_055_000},
    }


def test_bridge_timeout_rejects_stale_mutation_window(monkeypatch):
    monkeypatch.setenv("MESHY_DCC_UNITY_BRIDGE_TIMEOUT", "30")
    with pytest.raises(ValueError, match="at least 60 seconds"):
        bridge._bridge_timeout()


def test_call_host_fails_fast_with_actionable_modal_recovery(monkeypatch):
    class ConnectedBridge:
        def is_connected(self):
            return True

        def call(self, *_args, **_kwargs):
            raise AssertionError("blocked host call must not reach the transport")

    monkeypatch.setattr(bridge, "get_bridge", lambda: ConnectedBridge())
    bridge.set_host_dispatch_ready(False)

    with pytest.raises(BridgeConnectionError, match="native modal dialog") as raised:
        bridge.call_host("project.inspect")

    assert "ui-control" in str(raised.value)
    assert "exact Unity PID/HWND" in str(raised.value)
    assert raised.value.outcome == "not_dispatched"
