"""The scene-import capability this adapter declares in the gateway registry.

A caller reads ``extras.capabilities.scene_import`` from the instance's
registry entry to learn whether it can send a model into the instance. This
adapter is a headless service that works on FreeCAD documents on disk and has
no open scene to import into, so it declares ``False``: scene import is not
supported.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Mapping, Optional

logger = logging.getLogger(__name__)

SCENE_IMPORT_CAPABILITY = False


def publish_scene_import(
    handle: Any, capabilities: Optional[Mapping[str, Any]] = None
) -> Dict[str, Any]:
    """Declare ``capabilities.scene_import`` through the server handle and return the full mapping.

    ``update_gateway_extras`` replaces the whole ``capabilities`` value, so the
    other capabilities in *capabilities* are written along with it. The
    registry picks the value up on the next heartbeat. Never raises.
    """
    merged = dict(capabilities or {})
    merged["scene_import"] = SCENE_IMPORT_CAPABILITY
    update = getattr(handle, "update_gateway_extras", None)
    if not callable(update):
        logger.warning(
            "The server handle cannot publish extras; scene import support is not declared"
        )
        return merged
    try:
        update({"capabilities": merged})
    except Exception as exc:  # noqa: BLE001 - declaring must never stop the server.
        logger.warning("Could not declare scene import support: %s", exc)
    return merged
