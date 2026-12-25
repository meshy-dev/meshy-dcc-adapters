"""The scene-import capability this adapter declares in the gateway registry.

A caller reads ``extras.capabilities.scene_import`` from the instance's
registry entry to learn which tool imports a local file into the open project
and which formats it takes, before it downloads anything.
"""

from __future__ import annotations

import copy
import logging
from typing import Any, Dict, Mapping, Optional

logger = logging.getLogger(__name__)

SCENE_IMPORT_CAPABILITY: Dict[str, Any] = {
    "version": 1,
    "skill": "unity-scene",
    "tool": "unity_scene__import_model",
    # In order of preference. Unity has no built-in glTF importer, so glb is
    # not declared. The FBX importer brings in skeletons and animation clips.
    "formats": ["fbx", "obj"],
    "accepts_animation": True,
    "accepts_multiple_animations": True,
    # Unity imports the model on its main thread within one bridge call,
    # which the bridge ends after 60 s.
    "max_file_size_mb": 256,
    "supports_project_open_options": False,
}


def publish_scene_import(
    handle: Any, capabilities: Optional[Mapping[str, Any]] = None
) -> Dict[str, Any]:
    """Declare ``capabilities.scene_import`` through the server handle and return the full mapping.

    ``update_gateway_extras`` replaces the whole ``capabilities`` value, so the
    other capabilities in *capabilities* are written along with it. The
    registry picks the value up on the next heartbeat. Never raises: an
    instance without the declaration is still usable, just not as an import
    target.
    """
    merged = dict(capabilities or {})
    merged["scene_import"] = copy.deepcopy(SCENE_IMPORT_CAPABILITY)
    update = getattr(handle, "update_gateway_extras", None)
    if not callable(update):
        logger.warning("The server handle cannot publish extras; scene import is not declared")
        return merged
    try:
        update({"capabilities": merged})
    except Exception as exc:  # noqa: BLE001 - declaring must never stop the server.
        logger.warning("Could not declare scene import: %s", exc)
    return merged
