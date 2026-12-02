"""Maya host adapter for meshy-dcc-core host dispatchers."""

# Import future modules
from __future__ import annotations

# Import built-in modules
import sys
from typing import Any, Callable, Optional, Tuple

# Import third-party modules
from meshy_dcc_core.host import HostAdapter

from meshy_dcc_maya.api import require_main_thread


class MayaCallableDispatcher:
    """Callable bridge used after native core dispatcher attachment.

    ``McpHttpServer.attach_dispatcher`` owns the native dispatcher hop.
    This bridge lets ``HostExecutionBridge`` share that same route for
    in-process skill execution; the callable is already running on the
    host-dispatched thread when it reaches this point.
    """

    def __init__(self, dispatcher: Any) -> None:
        self._dispatcher = dispatcher

    def dispatch_callable(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    def shutdown(self, reason: str = "Interrupted") -> Any:
        _ = reason
        return self._dispatcher.shutdown()


def _running_qt() -> Tuple[Any, Any]:
    """Return ``(application, QTimer)`` from the binding Maya is running.

    Maya 2025+ runs PySide6 and Maya 2023/2024 run PySide2.  Either binding
    may also be importable without being the one in use (a stray PySide6
    wheel next to Maya 2024), so pick the binding whose application exists.
    Importing the wrong one loads a second Qt into Maya, so a binding that is
    already imported is tried first, then the one this Maya ships, and the
    search stops at the first running application.
    """
    shipped = ("PySide6", "PySide2")
    try:
        import maya.cmds as cmds  # noqa: PLC0415

        if int(cmds.about(apiVersion=True)) < 20250000:
            shipped = ("PySide2", "PySide6")
    except Exception:  # noqa: BLE001 - not in Maya: keep the default order
        pass
    bindings = sorted(shipped, key=lambda name: name not in sys.modules and name + ".QtCore" not in sys.modules)
    for binding in bindings:
        try:
            if binding == "PySide6":
                from PySide6.QtCore import QCoreApplication, QTimer  # noqa: PLC0415
            else:
                from PySide2.QtCore import QCoreApplication, QTimer  # noqa: PLC0415
        except ImportError:
            continue
        app = QCoreApplication.instance()
        if app is not None:
            return app, QTimer
    raise RuntimeError("MayaHost requires a running Qt application")


class MayaHost(HostAdapter):
    """Drive a core host dispatcher from a Qt timer on Maya's main thread.

    The timer honours the interval each tick returns (0 s with work queued,
    the idle interval otherwise). An ``idleEvent`` scriptJob fired on every
    idle pass instead: one core stayed busy for as long as Maya ran, and Maya
    never went idle, so ``evalDeferred(..., lowestPriority=True)`` work, safe
    stop's quit among it, never ran (Maya 2027).

    The timer belongs to the running Qt application and is released
    (``deleteLater``) whenever the tick stops: on detach, when the tick
    returns ``None``, or when it raises.
    """

    def __init__(self, dispatcher: Any, **kwargs: Any) -> None:
        kwargs.setdefault("name", "maya-host")
        super().__init__(dispatcher, **kwargs)
        self._timer: Any = None

    @require_main_thread
    def is_background(self) -> bool:
        try:
            import maya.cmds as cmds  # noqa: PLC0415

            return bool(cmds.about(batch=True))
        except ImportError:
            return True

    @require_main_thread
    def attach_tick(self, tick_fn: Callable[[], Optional[float]]) -> None:
        if self._timer is not None:
            return
        app, timer_class = _running_qt()
        timer = timer_class(app)
        timer.setSingleShot(True)

        @require_main_thread
        def _fire() -> None:
            # A timeout already queued by a retired timer must not tick.
            if self._timer is not timer:
                return
            try:
                interval = tick_fn()
            except Exception:
                if self._timer is timer:
                    self.detach_tick()
                raise
            if self._timer is not timer:
                return  # the tick detached or replaced this timer
            if interval is None:
                self.detach_tick()
                return
            timer.start(max(0, int(interval * 1000)))

        timer.timeout.connect(_fire)
        self._timer = timer
        timer.start(0)

    @require_main_thread
    def detach_tick(self) -> None:
        timer, self._timer = self._timer, None
        if timer is not None:
            try:
                timer.stop()
            finally:
                timer.deleteLater()
