"""The scene-import capability this adapter declares in the gateway registry.

A caller reads ``extras.capabilities.scene_import`` from an instance's registry
entry to learn which tool imports a local file into the open scene and which
formats it takes. The GUI instance (Cinema 4D with the Meshy DCC plugin)
declares it; the headless ``c4dpy`` service declares ``false``, so it is never
offered as an import target next to a running Cinema 4D.
"""

from __future__ import annotations

import copy
import logging
from typing import Any, Mapping, Optional

from .gui.scene_import import FORMATS, MAX_FILE_SIZE_MB

logger = logging.getLogger(__name__)

SCENE_IMPORT_CAPABILITY: dict[str, Any] = {
    "version": 1,
    "skill": "cinema4d-scene",
    "tool": "cinema4d_scene__import_model",
    "formats": list(FORMATS),
    # Cinema 4D 2027.1 kept the tracks of animated glTF and FBX files.
    "accepts_animation": True,
    # Several animations in one file were not checked.
    "accepts_multiple_animations": False,
    "max_file_size_mb": MAX_FILE_SIZE_MB,
    "supports_project_open_options": False,
}


def publish_scene_import(
    handle: Any,
    capabilities: Optional[Mapping[str, Any]] = None,
    *,
    supported: bool = True,
) -> dict[str, Any]:
    """Write ``capabilities.scene_import`` through the server handle and return the mapping.

    ``update_gateway_extras`` replaces the whole ``capabilities`` value, so the
    other keys of *capabilities* are written with it. The registry picks the
    value up on the next heartbeat. Never raises: an instance without the
    declaration still serves its tools.
    """
    merged = dict(capabilities or {})
    merged["scene_import"] = copy.deepcopy(SCENE_IMPORT_CAPABILITY) if supported else False
    update = getattr(handle, "update_gateway_extras", None)
    if not callable(update):
        logger.warning("The server handle cannot publish extras; scene import is not declared")
        return merged
    try:
        update({"capabilities": merged})
    except Exception as exc:  # noqa: BLE001 - declaring must never stop the server
        logger.warning("Could not declare scene import: %s", exc)
    return merged
