"""The safe stop a TouchDesigner launched by ``meshy-dcc start-instance`` advertises."""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from types import SimpleNamespace

from meshy_dcc_touchdesigner import _safe_stop


class _Server:
    instance_id = "instance-1"

    def __init__(self):
        self._handle = self
        self.metadata = {}

    def update_gateway_metadata(self, metadata):
        self.metadata.update(metadata)


class _Dispatcher:
    """Records what would run on TouchDesigner's main thread, and runs it."""

    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def dispatch_callable(self, func, *args, affinity="main", timeout_hint_secs=None, **kwargs):
        self.calls.append((func.__name__, affinity))
        if self.fail:
            raise RuntimeError("TouchDesigner main thread did not answer")
        return func(*args, **kwargs)


class _FakeTd:
    def __init__(self):
        self.quits = []
        self.runs = []
        self.project = SimpleNamespace(quit=lambda **kwargs: self.quits.append(kwargs))
        self.op = SimpleNamespace(TDResources=object())

    def run(self, script, *args, **kwargs):
        self.runs.append(kwargs)
        script(*args)


def _post(url, body):
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_stop_needs_the_matching_instance_and_consent_to_discard():
    quits = []

    def decide(body):
        return _safe_stop.handle_stop_request(body, "instance-1", lambda: quits.append(1))

    assert decide({"instance_id": "instance-2", "discard_unsaved": True}) == (
        409,
        {"stopping": False, "reason": "instance_mismatch"},
    )
    status, reply = decide({"instance_id": "instance-1"})
    assert (status, reply["stopping"], reply["reason"]) == (409, False, "unsaved_state_unknown")
    assert "--discard-unsaved" in reply["detail"]
    status, reply = decide({"instance_id": "instance-1", "discard_unsaved": "yes"})
    assert (status, reply["reason"]) == (409, "unsaved_state_unknown")
    assert quits == []
    assert decide({"instance_id": "instance-1", "discard_unsaved": True}) == (202, {"stopping": True})
    assert quits == [1]


def test_an_instance_without_an_id_never_stops():
    quits = []
    status, body = _safe_stop.handle_stop_request(
        {"instance_id": None, "discard_unsaved": True}, None, lambda: quits.append(1)
    )
    assert (status, body["reason"], quits) == (409, "instance_mismatch", [])


def test_a_main_thread_that_does_not_answer_reports_instead_of_claiming_a_stop():
    def stuck():
        raise RuntimeError("timed out")

    status, body = _safe_stop.handle_stop_request({"instance_id": "i", "discard_unsaved": True}, "i", stuck)
    assert (status, body["stopping"], body["reason"]) == (503, False, "main_thread_unavailable")


def test_the_quit_is_scheduled_on_the_main_thread_and_forced(monkeypatch):
    td = _FakeTd()
    monkeypatch.setitem(sys.modules, "td", td)

    _safe_stop.schedule_quit()

    assert td.quits == [{"force": True}]
    assert td.runs[0]["delayMilliSeconds"] == _safe_stop.QUIT_DELAY_MS
    # Counted in wall time against TDResources, so a paused project timeline cannot hold the quit back.
    assert td.runs[0]["wallTime"] is True
    assert td.runs[0]["delayRef"] is td.op.TDResources


def test_no_safe_stop_without_a_start_operation(monkeypatch):
    monkeypatch.delenv(_safe_stop.START_OPERATION_ENV, raising=False)
    server = _Server()

    assert _safe_stop.attach_safe_stop(server, _Dispatcher()) is None
    assert server.metadata == {}


def test_no_safe_stop_without_a_main_thread_dispatcher(monkeypatch):
    monkeypatch.setenv(_safe_stop.START_OPERATION_ENV, "op-1")
    server = _Server()

    assert _safe_stop.attach_safe_stop(server, None) is None
    assert server.metadata == {}


def test_safe_stop_over_http_refuses_then_quits_with_consent(monkeypatch):
    monkeypatch.setenv(_safe_stop.START_OPERATION_ENV, "op-1")
    td = _FakeTd()
    monkeypatch.setitem(sys.modules, "td", td)
    server, dispatcher = _Server(), _Dispatcher()

    url = _safe_stop.attach_safe_stop(server, dispatcher)

    assert server.metadata == {"safe_stop_url": url}
    assert url.startswith("http://127.0.0.1:")
    assert _post(url, {"instance_id": "someone-else", "discard_unsaved": True}) == (
        409,
        {"stopping": False, "reason": "instance_mismatch"},
    )
    status, reply = _post(url, {"instance_id": "instance-1"})
    assert (status, reply["reason"]) == (409, "unsaved_state_unknown")
    assert dispatcher.calls == [] and td.quits == []

    assert _post(url, {"instance_id": "instance-1", "discard_unsaved": True}) == (202, {"stopping": True})
    assert dispatcher.calls == [("schedule_quit", "main")]
    assert td.quits == [{"force": True}]


def test_the_server_advertises_the_safe_stop_when_started_by_start_instance(monkeypatch):
    from meshy_dcc_touchdesigner.host import TouchDesignerUiDispatcher
    from meshy_dcc_touchdesigner.server import TouchDesignerMcpServer

    class _Pump:
        is_installed = False

        def install(self, _tick):
            self.is_installed = True

        def uninstall(self):
            self.is_installed = False

    attached = []
    monkeypatch.setattr(
        "meshy_dcc_touchdesigner.server.attach_safe_stop",
        lambda server, dispatcher: attached.append((server, dispatcher)),
    )
    dispatcher = TouchDesignerUiDispatcher(pump=_Pump())
    server = TouchDesignerMcpServer(port=0, dispatcher=dispatcher, enable_gateway_failover=False)
    server.start()
    try:
        assert attached == [(server, dispatcher)]
    finally:
        server.stop()
