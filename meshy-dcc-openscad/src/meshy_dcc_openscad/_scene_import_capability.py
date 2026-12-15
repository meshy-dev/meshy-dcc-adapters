"""This service processes OpenSCAD files and has no open scene for imports."""

from __future__ import annotations

import logging
from typing import Any, Dict, Mapping, Optional

logger = logging.getLogger(__name__)

SCENE_IMPORT_CAPABILITY = False


def publish_scene_import(
    handle: Any, capabilities: Optional[Mapping[str, Any]] = None
) -> Dict[str, Any]:
    """Preserve existing capabilities because the handle replaces the whole mapping."""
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
