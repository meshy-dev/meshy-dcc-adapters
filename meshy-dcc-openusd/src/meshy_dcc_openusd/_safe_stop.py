"""The safe stop an instance launched by ``meshy-dcc start-instance`` advertises.

Every OpenUSD tool saves the layers it changes before it returns, so the
adapter never holds unsaved work: a stop for this instance always proceeds.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Callable, Dict, Optional, Tuple

START_OPERATION_ENV = "MESHY_DCC_START_OPERATION_ID"


def handle_stop_request(
    body: Dict[str, Any], instance_id: Optional[str], stop: Callable[[], None]
) -> Tuple[int, Dict[str, Any]]:
    if not instance_id or body.get("instance_id") != instance_id:
        return 409, {"stopping": False, "reason": "instance_mismatch"}
    # Stop after the 202 is written; exiting at once can cut the reply off.
    threading.Timer(0.5, stop).start()
    return 202, {"stopping": True}


def attach_safe_stop(server: Any, stop: Callable[[], None]) -> Optional[str]:
    """Serve and advertise ``safe_stop_url`` when start-instance launched this process."""
    handle = getattr(server, "_handle", None)
    if not os.environ.get(START_OPERATION_ENV) or handle is None:
        return None
    from meshy_dcc_core.host.safe_stop import serve_safe_stop

    url = serve_safe_stop(lambda body: handle_stop_request(body, server.instance_id, stop))
    # Reaches the registry row on the next heartbeat (within about 5 s).
    handle.update_gateway_metadata({"safe_stop_url": url})
    return url
