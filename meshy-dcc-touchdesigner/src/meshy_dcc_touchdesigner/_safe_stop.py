"""Safe stop for a TouchDesigner launched by ``meshy-dcc start-instance``.

TouchDesigner has no dirty flag this adapter can read, so a stop cannot tell
whether the project holds unsaved work. The stop is refused with
``unsaved_state_unknown`` unless the request carries ``discard_unsaved``,
which the CLI sends only after the user agreed to lose unsaved changes. The
quit then runs on TouchDesigner's main thread as ``project.quit(force=True)``.
Only a start-instance launch advertises ``safe_stop_url``; a TouchDesigner the
user opened themselves is never stopped this way.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

START_OPERATION_ENV = "MESHY_DCC_START_OPERATION_ID"
# Let the stop reply leave before TouchDesigner starts closing.
QUIT_DELAY_MS = 300


def schedule_quit() -> None:
    """On TouchDesigner's main thread: quit without a save prompt shortly after returning."""
    import td  # noqa: PLC0415 - only importable inside TouchDesigner

    kwargs = {"delayMilliSeconds": QUIT_DELAY_MS, "wallTime": True}
    # TDResources keeps its own time, so a paused project timeline cannot hold the quit back.
    delay_ref = getattr(getattr(td, "op", None), "TDResources", None)
    if delay_ref is not None:
        kwargs["delayRef"] = delay_ref
    td.run(lambda: td.project.quit(force=True), **kwargs)


def handle_stop_request(body: dict, instance_id: Any, quit_on_main: Callable[[], None]) -> tuple:
    """Decide one stop request; ``quit_on_main`` schedules the quit on the main thread."""
    if not instance_id or body.get("instance_id") != instance_id:
        return 409, {"stopping": False, "reason": "instance_mismatch"}
    if body.get("discard_unsaved") is not True:
        return 409, {
            "stopping": False,
            "reason": "unsaved_state_unknown",
            "detail": "TouchDesigner cannot tell whether the project has unsaved work. Save what should be "
            "kept, then stop with --discard-unsaved once the user agrees to lose the rest.",
        }
    try:
        quit_on_main()
    except Exception as exc:  # noqa: BLE001 - reported to the caller instead of claiming a stop
        logger.warning("safe stop could not reach the main thread: %s", exc)
        return 503, {"stopping": False, "reason": "main_thread_unavailable", "detail": str(exc)}
    return 202, {"stopping": True}


def attach_safe_stop(server: Any, dispatcher: Any) -> Optional[str]:
    """Serve and advertise ``safe_stop_url`` when start-instance launched this TouchDesigner."""
    if not os.environ.get(START_OPERATION_ENV) or dispatcher is None:
        return None
    handle = getattr(server, "_handle", None)
    if handle is None:
        return None
    from meshy_dcc_core.host.safe_stop import serve_safe_stop  # noqa: PLC0415

    def quit_on_main() -> None:
        dispatcher.dispatch_callable(schedule_quit, affinity="main", timeout_hint_secs=10)

    url = serve_safe_stop(lambda body: handle_stop_request(body, server.instance_id, quit_on_main))
    # Reaches the registry row on the next heartbeat (within about 5 s).
    handle.update_gateway_metadata({"safe_stop_url": url})
    return url
