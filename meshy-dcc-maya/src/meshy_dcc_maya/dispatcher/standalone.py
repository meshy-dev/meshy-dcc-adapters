"""Cooperative main-thread dispatcher for ``mayapy`` / batch Maya.

Maya's API must be entered from the thread that initialized Maya, even
without a UI event loop.  ``mayapy`` has no idle callbacks to drain a queue,
so the script that owns Maya pumps it itself.
"""

# Import future modules
from __future__ import annotations

# Import built-in modules
import threading
from typing import Any, Callable, Dict, Optional, Tuple

# Import local modules
from meshy_dcc_maya.dispatcher.ui import MayaUiDispatcher


class MayaStandaloneDispatcher(MayaUiDispatcher):
    """Queue Maya calls for the thread that initialized Maya.

    Used for ``mayapy`` scripts, ``Render.exe`` and ``maya -batch``.  There
    is no idle event loop, so the script's main loop must call
    ``drain_queue(budget_ms)`` while it serves requests; blocking that thread
    on ``Event.wait()`` alone leaves scene calls waiting.  For a long-lived
    service prefer :func:`meshy_dcc_maya.headless.serve_headless`, which owns
    the pump.

    - ``"main"`` affinity work from another thread is queued until the main
      thread pumps it.  Work submitted on the main thread runs inline, so the
      owner never waits on its own queue.
    - ``"any"`` affinity work (pure Python or filesystem) runs inline on the
      calling thread.

    Core's :class:`~meshy_dcc_core.HostUiDispatcherBase` owns the queue, HTTP
    routing, cancellation, timeouts and shutdown.
    """

    def poke_host_pump(self) -> None:
        # Batch Maya has no event loop to poke, and its executeDeferred runs
        # the callable immediately on the calling (worker) thread.  The owner
        # of the main thread pumps instead.
        pass

    def submit_callable(
        self,
        request_id: str,
        task: Callable[[], Any],
        affinity: str = "main",
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        if affinity == "main" and threading.current_thread() is threading.main_thread():
            result = super().submit_callable(request_id, task, "any", timeout_ms)
            result["affinity"] = "main"
            return result
        return super().submit_callable(request_id, task, affinity, timeout_ms)

    def drain_queue(self, budget_ms: float = 8) -> Tuple[int, int]:
        """Run queued Maya work; only the main thread may pump."""
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("Maya standalone must be pumped on the main thread")
        return super().drain_queue(budget_ms)
