import json

import pytest
from meshy_dcc_core.bridge import BridgeRpcError, BridgeTimeoutError

from meshy_dcc_godot import capability_dispatch


@pytest.mark.parametrize(
    ("action", "code", "message", "error"),
    [
        (
            "get_game_scene_tree",
            -32001,
            "No running Godot game debugger session",
            "godot_runtime_unavailable",
        ),
        (
            "get_game_node_properties",
            -32002,
            "Running game node was not found",
            "godot_runtime_error",
        ),
        ("get_scene_tree", -32000, "Could not read scene", "godot_editor_error"),
    ],
    ids=["debugger-unavailable", "runtime-error", "editor-error"],
)
def test_expected_rpc_errors_return_structured_skill_errors(
    monkeypatch, action, code, message, error
):
    def fail(*_args):
        raise BridgeRpcError(code, message)

    monkeypatch.setattr(capability_dispatch, "call_host", fail)

    result = capability_dispatch.dispatch(action, {})

    assert result["success"] is False
    assert result["message"] == message
    assert result["error"] == error
    assert result["context"]["code"] == code
    assert "traceback" not in json.dumps(result)


def test_bridge_timeout_keeps_its_structured_error_type(monkeypatch):
    def time_out(*_args):
        raise BridgeTimeoutError("Godot did not answer")

    monkeypatch.setattr(capability_dispatch, "call_host", time_out)

    result = capability_dispatch.dispatch("get_game_scene_tree", {})

    assert result["success"] is False
    assert result["error"] == "BridgeTimeoutError"
    assert result["_meta"]["dcc.error"] == {
        "type": "BridgeTimeoutError",
        "message": "Godot did not answer",
    }
    assert "traceback" not in json.dumps(result)
