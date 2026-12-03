"""Safe stop for a SketchUp launched by ``meshy-dcc start-instance``.

SketchUp knows whether its model has unsaved changes, so the Ruby side decides:
``session.quit`` refuses with ``unsaved_changes`` unless the request carries
``discard_unsaved``, which the CLI sends only after the user agreed to lose
unsaved work. With it, SketchUp closes the model without saving and quits.
Where several model windows can be open (macOS), the Ruby API shows only the
focused one. Without ``discard_unsaved`` a clean focused model is quit anyway:
another window with unsaved changes makes SketchUp show its save prompt, which
holds it up until the user answers but loses nothing, and the 202 says so.
With it, SketchUp is asked to close every window without saving. Before
SketchUp 2024.0 closing a window may leave none focused, so there the discard
is refused with ``manual_close_required``. A SketchUp that is still up after
the stop shows why in ``get_status``'s ``context.last_stop``.
Only a start-instance launch advertises ``safe_stop_url``; a SketchUp the user
opened themselves is never stopped this way.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable, Optional

from .bridge import BridgeError, get_bridge

logger = logging.getLogger(__name__)

START_OPERATION_ENV = "MESHY_DCC_START_OPERATION_ID"
# The bridge stamps this as the request deadline. A quit that waited behind a
# long command and reaches SketchUp later is rejected there as expired, so a
# stop reported as failed never quits SketchUp afterwards.
QUIT_TIMEOUT_SECS = 15.0
UNSAVED_DETAIL = (
    "SketchUp has unsaved changes. Save what should be kept, then stop with "
    "--discard-unsaved once the user agrees to lose the rest."
)
MANUAL_DETAIL = (
    "This SketchUp is older than 2024.0: closing a model may leave no window focused while "
    "others stay open, so the other model windows cannot be closed unattended. Close the "
    "other model windows by hand, saving what should be kept, then quit SketchUp."
)
QUIT_REQUESTED_DETAIL = (
    "SketchUp was asked to quit. If another model window has unsaved changes, SketchUp "
    "shows its save prompt and stays up until the user answers it; whether it quit shows "
    "in the instance's state afterwards."
)
REQUESTED_DETAIL = (
    "SketchUp was asked to close every model window without saving, then quit. The reply "
    "leaves before that happens; whether it did shows in the instance's state afterwards."
)
REFUSALS = {
    "unsaved_changes": UNSAVED_DETAIL,
    "manual_close_required": MANUAL_DETAIL,
}


def quit_through_bridge(discard: bool) -> dict:
    """Ask the SketchUp extension to quit; it answers before it starts closing."""
    return get_bridge().call("session.quit", discard_unsaved=discard, timeout=QUIT_TIMEOUT_SECS)


def handle_stop_request(body: dict, instance_id: Any, quit_host: Callable[[bool], dict]) -> tuple:
    """Decide one stop request; ``quit_host(discard)`` asks SketchUp to quit."""
    if not instance_id or body.get("instance_id") != instance_id:
        return 409, {"stopping": False, "reason": "instance_mismatch"}
    discard = body.get("discard_unsaved") is True
    try:
        result = quit_host(discard)
    except BridgeError as exc:
        if exc.code in REFUSALS:
            return 409, {"stopping": False, "reason": exc.code, "detail": REFUSALS[exc.code]}
        logger.warning("safe stop could not reach SketchUp: %s", exc)
        return 409, {"stopping": False, "reason": "host_refused", "detail": str(exc)}
    result = result if isinstance(result, dict) else {}
    reply = {"stopping": True, "discarded_unsaved": bool(result.get("modified")) and discard}
    if result.get("other_windows_unchecked") is True:
        # Requested, not done: SketchUp acts after this reply leaves.
        if discard:
            reply["all_windows_close_requested"] = True
            reply["detail"] = REQUESTED_DETAIL
        else:
            reply["save_prompt_possible"] = True
            reply["detail"] = QUIT_REQUESTED_DETAIL
    return 202, reply


def attach_safe_stop(
    server: Any, quit_host: Callable[[bool], dict] = quit_through_bridge
) -> Optional[str]:
    """Serve and advertise ``safe_stop_url`` when start-instance launched this SketchUp."""
    if not os.environ.get(START_OPERATION_ENV):
        return None
    handle = getattr(server, "_handle", None)
    if handle is None:
        return None
    from meshy_dcc_core.host.safe_stop import serve_safe_stop

    url = serve_safe_stop(lambda body: handle_stop_request(body, server.instance_id, quit_host))
    # Reaches the registry row on the next heartbeat (within about 5 s).
    handle.update_gateway_metadata({"safe_stop_url": url})
    return url
