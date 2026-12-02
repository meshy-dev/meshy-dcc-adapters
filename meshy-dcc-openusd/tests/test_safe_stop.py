"""The safe stop an instance launched by ``meshy-dcc start-instance`` advertises."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

from meshy_dcc_openusd import _safe_stop


class _Server:
    instance_id = "instance-1"

    def __init__(self):
        self._handle = self
        self.metadata = {}

    def update_gateway_metadata(self, metadata):
        self.metadata.update(metadata)


def test_no_safe_stop_without_a_start_operation(monkeypatch):
    monkeypatch.delenv(_safe_stop.START_OPERATION_ENV, raising=False)
    fake = _Server()

    assert _safe_stop.attach_safe_stop(fake, lambda: None) is None
    assert fake.metadata == {}


def test_safe_stop_stops_this_instance_only(monkeypatch):
    monkeypatch.setenv(_safe_stop.START_OPERATION_ENV, "op-1")
    fake, stopped = _Server(), threading.Event()

    url = _safe_stop.attach_safe_stop(fake, stopped.set)

    assert fake.metadata == {"safe_stop_url": url}
    assert url.startswith("http://127.0.0.1:")

    def post(body):
        request = urllib.request.Request(
            url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    assert post({"instance_id": "someone-else"}) == (409, {"stopping": False, "reason": "instance_mismatch"})
    assert not stopped.is_set()
    assert post({"instance_id": "instance-1"}) == (202, {"stopping": True})
    assert stopped.wait(5)


def test_an_instance_without_an_id_never_stops():
    stopped = []
    status, body = _safe_stop.handle_stop_request({"instance_id": None}, None, lambda: stopped.append(1))

    assert (status, body["reason"], stopped) == (409, "instance_mismatch", [])
