"""Safe stop for a SketchUp launched by ``meshy-dcc start-instance``.

SketchUp knows whether its model is modified, so the Ruby side refuses a quit
with unsaved changes unless the request carries ``discard_unsaved``.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

import pytest

from meshy_dcc_sketchup import _safe_stop
from meshy_dcc_sketchup.bridge import BridgeError


class Recorder:
    def __init__(self, error=None, result=None):
        self.calls = []
        self.error = error
        self.result = result if result is not None else {"quitting": True, "modified": False}

    def __call__(self, discard):
        self.calls.append(discard)
        if self.error is not None:
            raise self.error
        return self.result


def test_a_stop_for_another_instance_is_refused():
    quit_host = Recorder()

    status, reply = _safe_stop.handle_stop_request({"instance_id": "other"}, "mine", quit_host)

    assert (status, reply["reason"]) == (409, "instance_mismatch")
    assert quit_host.calls == []


def test_unsaved_changes_refuse_the_stop():
    quit_host = Recorder(error=BridgeError("unsaved_changes: save first", code="unsaved_changes"))

    status, reply = _safe_stop.handle_stop_request({"instance_id": "mine"}, "mine", quit_host)

    assert status == 409
    assert reply["stopping"] is False
    assert reply["reason"] == "unsaved_changes"
    assert "--discard-unsaved" in reply["detail"]
    assert quit_host.calls == [False]


def test_a_clean_stop_where_other_windows_can_be_open_warns_of_save_prompts():
    """macOS: the focused model is clean; another window may still prompt."""
    quit_host = Recorder(
        result={
            "quitting": True,
            "modified": False,
            "discard_unsaved": False,
            "other_windows_unchecked": True,
        }
    )

    status, reply = _safe_stop.handle_stop_request({"instance_id": "mine"}, "mine", quit_host)

    assert (status, reply["stopping"], reply["discarded_unsaved"]) == (202, True, False)
    assert reply["save_prompt_possible"] is True
    assert "all_windows_close_requested" not in reply
    assert "save prompt" in reply["detail"]
    assert "afterwards" in reply["detail"]
    assert quit_host.calls == [False]


def test_a_clean_stop_with_one_model_needs_no_warning():
    """Windows: one model, nothing else can prompt."""
    quit_host = Recorder(
        result={
            "quitting": True,
            "modified": False,
            "discard_unsaved": False,
            "other_windows_unchecked": False,
        }
    )

    status, reply = _safe_stop.handle_stop_request({"instance_id": "mine"}, "mine", quit_host)

    assert (status, reply) == (202, {"stopping": True, "discarded_unsaved": False})


def test_unsaved_state_unknown_is_no_longer_a_refusal():
    assert set(_safe_stop.REFUSALS) == {"unsaved_changes", "manual_close_required"}


def test_an_old_host_discard_refusal_explains_itself():
    quit_host = Recorder(
        error=BridgeError("manual_close_required: windows", code="manual_close_required")
    )

    status, reply = _safe_stop.handle_stop_request(
        {"instance_id": "mine", "discard_unsaved": True}, "mine", quit_host
    )

    assert (status, reply["stopping"], reply["reason"]) == (409, False, "manual_close_required")
    assert "window" in reply["detail"]


def test_discard_on_a_multi_window_host_says_what_was_requested_not_what_happened():
    quit_host = Recorder(
        result={
            "quitting": True,
            "modified": False,
            "discard_unsaved": True,
            "other_windows_unchecked": True,
        }
    )

    status, reply = _safe_stop.handle_stop_request(
        {"instance_id": "mine", "discard_unsaved": True}, "mine", quit_host
    )

    assert status == 202
    assert reply["stopping"] is True
    # Only requested: SketchUp has not quit yet when this reply leaves.
    assert reply["all_windows_close_requested"] is True
    assert "other_windows_closed_without_saving" not in reply
    assert "save_prompt_possible" not in reply
    assert "afterwards" in reply["detail"]


def test_discard_unsaved_is_passed_to_the_host_and_stops():
    quit_host = Recorder(result={"quitting": True, "modified": True, "discard_unsaved": True})

    status, reply = _safe_stop.handle_stop_request(
        {"instance_id": "mine", "discard_unsaved": True}, "mine", quit_host
    )

    assert (status, reply) == (202, {"stopping": True, "discarded_unsaved": True})
    assert quit_host.calls == [True]


@pytest.mark.parametrize("value", ["true", 1, None])
def test_only_a_literal_true_discards(value):
    quit_host = Recorder()

    _safe_stop.handle_stop_request(
        {"instance_id": "mine", "discard_unsaved": value}, "mine", quit_host
    )

    assert quit_host.calls == [False]


def test_an_unreachable_host_is_reported_not_claimed():
    quit_host = Recorder(error=BridgeError("SketchUp bridge unavailable at 127.0.0.1:1"))

    status, reply = _safe_stop.handle_stop_request({"instance_id": "mine"}, "mine", quit_host)

    assert (status, reply["stopping"], reply["reason"]) == (409, False, "host_refused")


def test_quit_goes_through_the_bridge_with_the_discard_flag(monkeypatch):
    calls = []

    class Bridge:
        def call(self, method, **params):
            calls.append((method, params))
            return {"quitting": True}

    monkeypatch.setattr(_safe_stop, "get_bridge", lambda: Bridge())

    assert _safe_stop.quit_through_bridge(True) == {"quitting": True}
    assert calls == [
        ("session.quit", {"discard_unsaved": True, "timeout": _safe_stop.QUIT_TIMEOUT_SECS})
    ]


class FakeHandle:
    def __init__(self):
        self.metadata = {}

    def update_gateway_metadata(self, values):
        self.metadata.update(values)


class FakeServer:
    instance_id = "sketchup-2026-4242"

    def __init__(self):
        self._handle = FakeHandle()


def test_only_a_start_instance_launch_advertises_the_endpoint(monkeypatch):
    monkeypatch.delenv(_safe_stop.START_OPERATION_ENV, raising=False)

    assert _safe_stop.attach_safe_stop(FakeServer(), Recorder()) is None


def test_endpoint_answers_over_http(monkeypatch):
    monkeypatch.setenv(_safe_stop.START_OPERATION_ENV, "op-1")
    server = FakeServer()
    quit_host = Recorder(error=BridgeError("unsaved_changes: save first", code="unsaved_changes"))

    url = _safe_stop.attach_safe_stop(server, quit_host)

    assert server._handle.metadata == {"safe_stop_url": url}

    def post(body):
        request = urllib.request.Request(
            url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    assert post({"instance_id": "other"})[0] == 409
    status, reply = post({"instance_id": server.instance_id})
    assert (status, reply["reason"]) == (409, "unsaved_changes")
    quit_host.error = None
    status, reply = post({"instance_id": server.instance_id, "discard_unsaved": True})
    assert (status, reply["stopping"]) == (202, True)
    assert quit_host.calls == [False, True]


def test_server_start_attaches_the_safe_stop(monkeypatch):
    from meshy_dcc_sketchup import server as server_module

    attached = []
    monkeypatch.setattr(server_module, "attach_safe_stop", lambda server: attached.append(server))
    monkeypatch.setattr(server_module.DccServerBase, "start", lambda self, **kwargs: "handle")
    instance = server_module.SketchupMcpServer(host_pid=4242)
    monkeypatch.setattr(instance, "_start_readiness_monitor", lambda: None)
    try:
        assert instance.start() == "handle"
    finally:
        instance._host_driver.stop()

    assert attached == [instance]


def test_the_quit_request_carries_a_deadline_sketchup_enforces(monkeypatch):
    import socket
    import threading
    import time

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    seen = {}

    def serve():
        connection, _ = listener.accept()
        with connection:
            request = json.loads(connection.makefile("r", encoding="utf-8").readline())
            seen.update(request)
            reply = {"jsonrpc": "2.0", "id": request["id"], "result": {"quitting": True}}
            connection.sendall(json.dumps(reply).encode("utf-8") + b"\n")
        listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    monkeypatch.setenv("MESHY_DCC_SKETCHUP_BRIDGE_PORT", str(listener.getsockname()[1]))
    monkeypatch.setenv("MESHY_DCC_SKETCHUP_BRIDGE_TOKEN", "test-token")
    before = time.time()

    assert _safe_stop.quit_through_bridge(False) == {"quitting": True}

    thread.join(timeout=5)
    assert seen["method"] == "session.quit"
    assert seen["params"]["discard_unsaved"] is False
    deadline = seen["params"]["_meshy_dcc_deadline_unix_ms"] / 1000
    assert (
        before + _safe_stop.QUIT_TIMEOUT_SECS - 1
        <= deadline
        <= time.time() + _safe_stop.QUIT_TIMEOUT_SECS
    )
