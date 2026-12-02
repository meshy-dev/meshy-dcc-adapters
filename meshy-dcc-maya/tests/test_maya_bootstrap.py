"""Tests for the mayapy bootstrap entry point (``meshy_dcc_maya.maya_bootstrap``)."""

# Import future modules
from __future__ import annotations

# Import built-in modules
import signal
import threading

# Import third-party modules
import pytest


@pytest.fixture
def bootstrap(monkeypatch):
    from meshy_dcc_maya import maya_bootstrap

    maya_bootstrap._STOP.clear()
    stopped = []
    handlers = {}
    monkeypatch.setattr(maya_bootstrap, "_maya_is_background", lambda: True)
    monkeypatch.setattr(maya_bootstrap, "start_server", lambda **_kwargs: "handle")
    monkeypatch.setattr(maya_bootstrap, "stop_server", lambda: stopped.append(True))
    # Record the handlers instead of installing them in the test process.
    monkeypatch.setattr(maya_bootstrap.signal, "signal", lambda signum, handler: handlers.update({signum: handler}))
    yield maya_bootstrap, stopped, handlers
    maya_bootstrap._STOP.clear()


def test_batch_python_fallback_pumps_main_thread_work_until_stopped(bootstrap, monkeypatch):
    # Without a core host there is no driver thread: main() itself must pump.
    from meshy_dcc_maya._plugin_dispatcher import PluginHostStartup
    from meshy_dcc_maya.dispatcher import MayaStandaloneDispatcher

    maya_bootstrap, stopped, _handlers = bootstrap
    dispatcher = MayaStandaloneDispatcher()
    monkeypatch.setattr(
        maya_bootstrap,
        "resolve_plugin_host_startup",
        lambda _is_background: PluginHostStartup(dispatcher=dispatcher, backend="python-fallback"),
    )
    results = []

    def client():
        try:
            results.append(dispatcher.submit_callable("scene", threading.get_ident, affinity="main", timeout_ms=2000))
        finally:
            maya_bootstrap._STOP.set()

    worker = threading.Thread(target=client, daemon=True)
    worker.start()
    try:
        assert maya_bootstrap.main() == "handle"
    finally:
        maya_bootstrap._STOP.set()
        worker.join(timeout=5)
        dispatcher.shutdown()

    assert results[0]["success"] is True, results
    assert results[0]["output"] == threading.main_thread().ident
    assert stopped == [True]


@pytest.mark.parametrize(("stop_server_now", "expected_stops"), [(False, []), (True, [True])])
def test_background_signal_handler_leaves_stopping_to_the_main_loop(bootstrap, stop_server_now, expected_stops):
    # The handler runs on the main thread, possibly inside drain_queue() with
    # the dispatcher lock held: stopping the server there would deadlock.
    maya_bootstrap, stopped, handlers = bootstrap
    maya_bootstrap._install_signal_handlers(stop_server_now=stop_server_now)
    handlers[signal.SIGTERM](signal.SIGTERM, None)

    assert maya_bootstrap._STOP.is_set()
    assert stopped == expected_stops
