"""Verify that oversized bridge calls fail without dropping the WebSocket."""

import asyncio
import json

import pytest
import websockets
from meshy_dcc_core.bridge import BridgeRpcError

from meshy_dcc_godot import bridge, capability_dispatch


@pytest.mark.parametrize(
    ("advertised", "limit"),
    [(None, 65_535), (True, 65_535), (32_768, 32_768), (2 * 1024**2, 1024**2)],
)
def test_capacity_negotiates_per_connection_and_rejects_large_requests(advertised, limit):
    rpc = bridge.GodotDccBridge(host="127.0.0.1", port=0, timeout=2)
    rpc.connect(wait_for_dcc=False)

    async def exchange():
        port = rpc._ws_server.sockets[0].getsockname()[1]
        async with websockets.connect(f"ws://127.0.0.1:{port}") as peer:
            hello = {"type": "hello", "client": "godot-test"}
            if advertised is not None:
                hello["transport"] = {"max_message_bytes": advertised}
            await peer.send(json.dumps(hello))
            ack = json.loads(await asyncio.wait_for(peer.recv(), 2))
            assert ack["type"] == "hello_ack"
            assert ack["transport"]["max_message_bytes"] == 1024**2
            for _ in range(100):
                if rpc.is_connected():
                    break
                await asyncio.sleep(0.01)
            with pytest.raises(BridgeRpcError) as refused:
                await asyncio.to_thread(rpc.call, "example", value="x" * limit)
            assert refused.value.code == -32005
            assert refused.value.data["max_bytes"] == limit
            assert refused.value.data["actual_bytes"] > limit
            assert refused.value.data["outcome"] == "not_dispatched"

            call = asyncio.create_task(asyncio.to_thread(rpc.call, "follow_up"))
            request = json.loads(await asyncio.wait_for(peer.recv(), 2))
            assert request["method"] == "follow_up"
            payload = "x" * (80 * 1024 if limit > 80 * 1024 else 1)
            await peer.send(
                json.dumps({"type": "response", "id": request["id"], "result": payload})
            )
            assert await call == payload

    try:
        asyncio.run(exchange())
    finally:
        rpc.disconnect()


def test_capacity_error_is_a_structured_skill_result(monkeypatch):
    def refuse(*args):
        raise BridgeRpcError(
            -32005,
            "Godot bridge response exceeds the message byte limit",
            {"direction": "response", "max_bytes": 65535, "outcome": "unknown"},
        )

    monkeypatch.setattr(capability_dispatch, "call_host", refuse)
    result = capability_dispatch.dispatch("get_scene_tree", {})
    assert result["success"] is False
    assert result["error"] == "bridge_message_too_large"
    assert result["context"]["code"] == -32005
    assert result["context"]["outcome"] == "unknown"
