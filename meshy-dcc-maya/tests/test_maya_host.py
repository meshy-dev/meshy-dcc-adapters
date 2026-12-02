"""Tests for the MayaHost core HostAdapter implementation."""

# Import future modules
from __future__ import annotations

# Import built-in modules
import importlib.util
import sys
import threading
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

# Import third-party modules
import pytest

_SRC = Path(__file__).parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


def _install_maya(cmds):
    maya = MagicMock()
    maya.cmds = cmds
    return patch.dict(sys.modules, {"maya": maya, "maya.cmds": cmds})


class _Dispatcher:
    def __init__(self):
        self.shutdown_called = False

    def tick(self, _max_jobs):
        return MagicMock(more_pending=False)

    def is_shutdown(self):
        return self.shutdown_called

    def shutdown(self):
        self.shutdown_called = True


def test_is_background_uses_maya_batch_flag():
    from meshy_dcc_maya.host import MayaHost

    cmds = MagicMock()
    cmds.about.return_value = False
    with _install_maya(cmds):
        assert MayaHost(_Dispatcher()).is_background() is False
    cmds.about.assert_called_once_with(batch=True)


class _FakeTimer:
    """Stand-in for QTimer: records start() intervals; fire() delivers timeout."""

    def __init__(self, parent=None):
        self.parent = parent
        self.started = []
        self.stopped = False
        self.deleted = False
        self.single_shot = None
        self._slots = []
        self.timeout = self

    def connect(self, slot):
        self._slots.append(slot)

    def setSingleShot(self, value):
        self.single_shot = value

    def start(self, msec):
        self.started.append(msec)

    def stop(self):
        self.stopped = True

    def deleteLater(self):
        self.deleted = True

    def fire(self):
        for slot in self._slots:
            slot()


class _FakeBinding:
    """One importable Qt binding, with or without a running application."""

    def __init__(self, name, app):
        self.app = app
        self.timers = []
        binding = self

        class QCoreApplication:
            @staticmethod
            def instance():
                return app

        class QTimer(_FakeTimer):
            def __init__(self, parent=None):
                super().__init__(parent)
                binding.timers.append(self)

        self.qtcore = types.ModuleType(name + ".QtCore")
        self.qtcore.QCoreApplication = QCoreApplication
        self.qtcore.QTimer = QTimer
        self.package = types.ModuleType(name)
        self.package.QtCore = self.qtcore


@pytest.fixture
def qt(monkeypatch):
    """Install fake PySide6 / PySide2 modules; each test picks the running app."""

    def install(pyside6_app=None, pyside2_app=None, pyside6=True, pyside2=True):
        bindings = {}
        for name, present, app in (
            ("PySide6", pyside6, pyside6_app),
            ("PySide2", pyside2, pyside2_app),
        ):
            if present:
                fake = _FakeBinding(name, app)
                bindings[name] = fake
                monkeypatch.setitem(sys.modules, name, fake.package)
                monkeypatch.setitem(sys.modules, name + ".QtCore", fake.qtcore)
            else:
                # ``None`` in sys.modules makes the import raise ImportError.
                monkeypatch.setitem(sys.modules, name, None)
                monkeypatch.setitem(sys.modules, name + ".QtCore", None)
        return bindings

    return install


@pytest.fixture
def pyside6_timers(qt):
    """Interactive Maya 2025+: only PySide6 is installed and its app is running."""
    return qt(pyside6_app=object(), pyside2=False)["PySide6"].timers


def test_attach_tick_runs_the_tick_at_the_interval_it_returns(pyside6_timers):
    # An idleEvent scriptJob ran the tick on every idle pass instead: Maya 2027
    # kept a core busy and never ran lowest-priority deferred work.
    from meshy_dcc_maya.host import MayaHost

    host = MayaHost(_Dispatcher())
    tick = MagicMock(side_effect=[0.0, 0.5, None])
    host.attach_tick(tick)
    host.attach_tick(tick)  # already attached: no second timer
    assert len(pyside6_timers) == 1
    timer = pyside6_timers[0]
    for _ in range(3):
        timer.fire()

    assert timer.single_shot is True
    assert timer.started == [0, 0, 500]  # first run, then each returned interval
    assert tick.call_count == 3
    # None stops the timer and releases it.
    assert host._timer is None
    assert timer.stopped is True
    assert timer.deleted is True


def test_detach_tick_stops_and_releases_the_timer_and_is_idempotent(pyside6_timers):
    from meshy_dcc_maya.host import MayaHost

    host = MayaHost(_Dispatcher())
    tick = MagicMock(return_value=0.5)
    host.attach_tick(tick)
    host.detach_tick()
    host.detach_tick()
    timer = pyside6_timers[0]
    timer.fire()  # a timeout already queued at detach does nothing

    assert timer.stopped is True
    assert timer.deleted is True
    tick.assert_not_called()
    assert host._timer is None


def test_timer_is_parented_to_the_running_application(qt):
    from meshy_dcc_maya.host import MayaHost

    app = object()
    timers = qt(pyside6_app=app, pyside2=False)["PySide6"].timers
    host = MayaHost(_Dispatcher())
    host.attach_tick(MagicMock(return_value=0.5))

    assert timers[0].parent is app
    host.detach_tick()


def test_importable_pyside6_without_an_app_uses_the_running_pyside2(qt):
    # Maya 2023/2024 run PySide2; a stray PySide6 wheel must not win.
    from meshy_dcc_maya.host import MayaHost

    app = object()
    bindings = qt(pyside6_app=None, pyside2_app=app)
    host = MayaHost(_Dispatcher())
    tick = MagicMock(return_value=0.5)
    host.attach_tick(tick)

    assert bindings["PySide6"].timers == []
    assert len(bindings["PySide2"].timers) == 1
    timer = bindings["PySide2"].timers[0]
    assert timer.parent is app
    timer.fire()
    tick.assert_called_once_with()
    host.detach_tick()


def test_an_already_imported_binding_is_tried_before_importing_another(qt, monkeypatch):
    # Importing PySide6 into a Maya running PySide2 loads a second Qt.
    from meshy_dcc_maya.host import MayaHost

    app = object()
    bindings = qt(pyside2_app=app, pyside6=False)
    imported = []

    class _RecordPySide6Imports:
        def find_spec(self, name, path=None, target=None):
            if name.split(".")[0] == "PySide6":
                imported.append(name)
            return None

    monkeypatch.delitem(sys.modules, "PySide6")
    monkeypatch.delitem(sys.modules, "PySide6.QtCore")
    monkeypatch.setattr(sys, "meta_path", [_RecordPySide6Imports()] + sys.meta_path)
    host = MayaHost(_Dispatcher())
    host.attach_tick(MagicMock(return_value=0.5))

    assert imported == []
    assert bindings["PySide2"].timers[0].parent is app
    host.detach_tick()


class _ServeBindings:
    """Import hook for bindings that are installed but not imported yet."""

    def __init__(self, bindings):
        self.bindings = bindings
        self.imported = []

    def find_spec(self, name, path=None, target=None):
        top = name.split(".")[0]
        if top not in self.bindings:
            return None
        self.imported.append(name)
        fake = self.bindings[top]
        return importlib.util.spec_from_loader(
            name, _ExistingModule(fake.package if name == top else fake.qtcore), is_package=name == top
        )


class _ExistingModule:
    def __init__(self, module):
        self.module = module

    def create_module(self, spec):
        return self.module

    def exec_module(self, module):
        pass


@pytest.fixture
def importable_qt(monkeypatch):
    """Both bindings installed, neither imported; Maya reports *api_version*."""

    def install(api_version, running):
        for name in ("PySide6", "PySide6.QtCore", "PySide2", "PySide2.QtCore"):
            # Recorded so teardown removes whatever the test imports.
            monkeypatch.setitem(sys.modules, name, None)
            del sys.modules[name]
        apps = {name: (object() if name == running else None) for name in ("PySide6", "PySide2")}
        bindings = {name: _FakeBinding(name, app) for name, app in apps.items()}
        hook = _ServeBindings(bindings)
        monkeypatch.setattr(sys, "meta_path", [hook] + sys.meta_path)
        cmds = MagicMock()
        cmds.about.side_effect = lambda **kwargs: api_version if kwargs.get("apiVersion") else None
        maya = MagicMock()
        maya.cmds = cmds
        monkeypatch.setitem(sys.modules, "maya", maya)
        monkeypatch.setitem(sys.modules, "maya.cmds", cmds)
        return bindings, hook.imported

    return install


def test_maya_2024_uses_pyside2_without_importing_pyside6(importable_qt):
    # A stray PySide6 wheel next to Maya 2024 must not load a second Qt.
    from meshy_dcc_maya.host import MayaHost

    bindings, imported = importable_qt(api_version=20240300, running="PySide2")
    host = MayaHost(_Dispatcher())
    host.attach_tick(MagicMock(return_value=0.5))

    assert not any(name.startswith("PySide6") for name in imported), imported
    assert bindings["PySide2"].timers[0].parent is bindings["PySide2"].app
    host.detach_tick()


def test_a_bare_pyside6_package_import_does_not_count_as_loaded_qt(importable_qt, monkeypatch):
    # ``import PySide6`` alone loads no Qt; only an imported QtCore does.
    from meshy_dcc_maya.host import MayaHost

    bindings, imported = importable_qt(api_version=20240300, running="PySide2")
    package = bindings["PySide6"].package
    package.__path__ = []  # an imported package, so QtCore would load through the hook
    monkeypatch.setitem(sys.modules, "PySide6", package)
    host = MayaHost(_Dispatcher())
    host.attach_tick(MagicMock(return_value=0.5))

    assert "PySide6.QtCore" not in imported, imported
    assert bindings["PySide2"].timers[0].parent is bindings["PySide2"].app
    host.detach_tick()


def test_maya_2025_uses_pyside6_without_importing_pyside2(importable_qt):
    from meshy_dcc_maya.host import MayaHost

    bindings, imported = importable_qt(api_version=20250000, running="PySide6")
    host = MayaHost(_Dispatcher())
    host.attach_tick(MagicMock(return_value=0.5))

    assert not any(name.startswith("PySide2") for name in imported), imported
    assert bindings["PySide6"].timers[0].parent is bindings["PySide6"].app
    host.detach_tick()


def test_attach_tick_without_a_running_qt_application_raises(qt):
    from meshy_dcc_maya.host import MayaHost

    bindings = qt(pyside6_app=None, pyside2_app=None)
    host = MayaHost(_Dispatcher())
    with pytest.raises(RuntimeError, match="running Qt application"):
        host.attach_tick(MagicMock())

    assert host._timer is None
    assert bindings["PySide6"].timers == [] and bindings["PySide2"].timers == []


def test_attach_tick_without_any_qt_binding_raises(qt):
    from meshy_dcc_maya.host import MayaHost

    qt(pyside6=False, pyside2=False)
    host = MayaHost(_Dispatcher())
    with pytest.raises(RuntimeError, match="running Qt application"):
        host.attach_tick(MagicMock())
    assert host._timer is None


def test_tick_error_detaches_and_releases_the_timer(pyside6_timers):
    from meshy_dcc_maya.host import MayaHost

    host = MayaHost(_Dispatcher())
    tick = MagicMock(side_effect=RuntimeError("dispatch failed"))
    host.attach_tick(tick)
    timer = pyside6_timers[0]
    with pytest.raises(RuntimeError, match="dispatch failed"):
        timer.fire()

    assert host._timer is None
    assert timer.stopped is True
    assert timer.deleted is True
    assert timer.started == [0]  # not re-armed
    timer.fire()  # a late timeout does not tick again
    assert tick.call_count == 1


def test_detach_during_tick_does_not_rearm_the_timer(pyside6_timers):
    from meshy_dcc_maya.host import MayaHost

    host = MayaHost(_Dispatcher())
    host.attach_tick(lambda: (host.detach_tick(), 0.5)[1])
    timer = pyside6_timers[0]
    timer.fire()

    assert timer.started == [0]
    assert timer.deleted is True
    assert host._timer is None


def test_late_timeout_from_a_retired_timer_does_not_tick(pyside6_timers):
    from meshy_dcc_maya.host import MayaHost

    host = MayaHost(_Dispatcher())
    tick = MagicMock(return_value=0.5)
    host.attach_tick(tick)
    host.detach_tick()
    host.attach_tick(tick)
    old, new = pyside6_timers

    old.fire()
    tick.assert_not_called()
    new.fire()
    tick.assert_called_once_with()
    host.detach_tick()


def test_reattach_during_tick_does_not_rearm_the_retired_timer(pyside6_timers):
    from meshy_dcc_maya.host import MayaHost

    host = MayaHost(_Dispatcher())
    replacement = MagicMock(return_value=0.5)

    def replace():
        host.detach_tick()
        host.attach_tick(replacement)
        return 0.5

    host.attach_tick(replace)
    pyside6_timers[0].fire()
    old, new = pyside6_timers

    assert old.started == [0] and old.deleted is True
    assert new.started == [0]
    replacement.assert_not_called()
    new.fire()
    replacement.assert_called_once_with()
    host.detach_tick()


def test_host_tick_rejects_a_worker_thread(pyside6_timers):
    from meshy_dcc_maya.host import MayaHost

    host = MayaHost(_Dispatcher())
    tick = MagicMock(return_value=0.5)
    host.attach_tick(tick)
    errors = []

    def worker():
        try:
            pyside6_timers[0].fire()
        except RuntimeError as exc:
            errors.append(str(exc))

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(timeout=5)

    assert errors and "main thread" in errors[0]
    tick.assert_not_called()
    host.detach_tick()


def test_callable_dispatcher_forwards_core_metadata():
    from meshy_dcc_maya.host import MayaCallableDispatcher

    dispatcher = MagicMock()
    bridge = MayaCallableDispatcher(dispatcher)
    fn = MagicMock(return_value={"ok": True})

    context = object()
    result = bridge.dispatch_callable(fn, affinity="main", action_name="maya__tool", context=context)

    assert result == {"ok": True}
    fn.assert_called_once_with(affinity="main", action_name="maya__tool", context=context)
    dispatcher.post.assert_not_called()
