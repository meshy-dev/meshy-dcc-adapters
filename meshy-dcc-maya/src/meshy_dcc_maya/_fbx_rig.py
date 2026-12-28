"""FBX import settings shared by the scene and geometry tools."""

from __future__ import annotations

import contextlib
import json
import logging
import re
from typing import Any, Iterator, Optional, Set

logger = logging.getLogger(__name__)

#: ``FBXImportSetTake`` indices: no animation, and the last take of the file.
_NO_TAKE = 0
_LAST_TAKE = -1
#: The FBX setting that holds the choice; empty for the last take.
_TAKE = 'FBXProperty "Import|IncludeGrp|Animation|ExtraGrp|Take"'
_DEFORMATION = 'FBXProperty "Import|IncludeGrp|Animation|Deformation"'
_AUTO_UNITS = 'FBXProperty "Import|AdvOptGrp|UnitsGrp|DynamicScaleConversion"'
_UNIT = 'FBXProperty "Import|AdvOptGrp|UnitsGrp|UnitsSelector"'


class TakeSelectionError(RuntimeError):
    """Maya did not clear the take selected in the import dialog."""


@contextlib.contextmanager
def fbx_import_settings(
    mel: Any, animation: bool, *, take_index: Optional[int] = None, generate_log: bool = False
) -> Iterator[None]:
    """Import with known FBX settings, and give the user's own back afterwards."""
    if take_index is None:
        take_index = _LAST_TAKE
    take_index = int(take_index)
    # Maya has just one FBXPushSettings slot. Another tool may already own it.
    options = {
        "FBXImportMode": "add",
        # Index zero alone can still leave animation enabled.
        'FBXProperty "Import|IncludeGrp|Animation"': animation and take_index != _NO_TAKE,
        # The parent switch overrides both Skins and Shapes, even when they are on.
        _DEFORMATION: True,
        "FBXImportSkins": True,
        "FBXImportShapes": True,
        # Maya's defaults for the bones and normals of a file.
        "FBXImportConvertDeformingNullsToJoint": True,
        "FBXImportMergeBackNullPivots": True,
        "FBXImportUnlockNormals": False,
        "FBXImportHardEdges": False,
        "FBXImportMergeAnimationLayers": True,
        "FBXImportGenerateLog": generate_log,
        "FBXImportSetMayaFrameRate": False,
        "FBXImportFillTimeline": False,
        _AUTO_UNITS: True,
    }
    saved = {name: mel.eval(name + " -q") for name in options}
    if not saved[_AUTO_UNITS]:
        # The manual target is editable only after restoring the automatic switch.
        saved[_UNIT] = mel.eval(_UNIT + " -q")
    # Restore both children while the parent is still enabled.
    saved[_DEFORMATION] = saved.pop(_DEFORMATION)
    take = mel.eval(_TAKE + " -q")
    try:
        for name, value in options.items():
            _set_option(mel, name, value)
        if take_index == _LAST_TAKE:
            _select_last_take(mel)
        else:
            _set_take(mel, take_index)
        yield
    finally:
        # A rejected setting must not prevent restoring the others or hide an import error.
        for name, value in saved.items():
            try:
                if name == _UNIT and mel.eval(name + " -q") == value:
                    continue
                _set_option(mel, name, value)
                if mel.eval(name + " -q") != value:
                    logger.warning("Could not restore %s", name)
            except Exception as exc:
                logger.warning("Could not restore %s: %s", name, type(exc).__name__)
        try:
            _restore_take(mel, take)
        except Exception as exc:
            logger.warning("Could not restore the take in the FBX import settings: %s", type(exc).__name__)


def _set_option(mel: Any, name: str, value: Any) -> None:
    if name == _UNIT:
        value = json.dumps(value, ensure_ascii=False)
    elif name != "FBXImportMode":
        value = "true" if value else "false"
    mel.eval("{} -v {}".format(name, value))


def _restore_take(mel: Any, take: str) -> None:
    """Maya starts with an empty take, which the property cannot accept directly."""
    if take:
        if mel.eval(_TAKE + " -q") == take:
            return
        try:
            mel.eval("{} -v {}".format(_TAKE, json.dumps(take, ensure_ascii=False)))
            if mel.eval(_TAKE + " -q") == take:
                return
        except RuntimeError:
            # Some versions reject a name from another file, others silently ignore it.
            pass
        if take == "No Animation":
            logger.warning("Could not restore the No Animation setting")
            return
        logger.warning("The take in the FBX import settings is of another file, so the last one is chosen")
    # Both index 0 and -1 can read as empty. Explicitly select the last take.
    _set_take(mel, _LAST_TAKE)
    if mel.eval(_TAKE + " -q") != "":
        logger.warning("Could not restore the take that the FBX import settings had")


def _select_last_take(mel: Any) -> None:
    # A stale dialog selection can prevent Maya from reading a different file.
    # Retry just the setting, before any nodes have been added to the scene.
    try:
        for _ in range(2):
            _set_take(mel, _LAST_TAKE)
            if mel.eval(_TAKE + " -q") == "":
                return
    except RuntimeError as exc:
        raise TakeSelectionError("Maya could not select the last FBX take.") from exc
    raise TakeSelectionError("Maya could not clear the previous FBX take. Check Take in the FBX import dialog.")


def _set_take(mel: Any, index: int) -> None:
    mel.eval("FBXImportSetTake -takeIndex {}".format(index))


def animation_curve_uuids() -> Set[str]:
    """Maya can return names for ls(uuid=True) without explicit objects."""
    from maya.api import OpenMaya as om  # noqa: PLC0415

    values = set()
    nodes = om.MItDependencyNodes(om.MFn.kAnimCurve)
    while not nodes.isDone():
        values.add(om.MFnDependencyNode(nodes.thisNode()).uuid().asString())
        nodes.next()
    return values


# A nonempty array of key times in binary or ASCII FBX. A take alone can be
# a placeholder on a static rig. Only check the file if Maya returned no curves.
_KEY_TIMES = re.compile(rb"\x07KeyTimel(?!\x00{4}).{4}|KeyTime:\s{0,32}\*[1-9]", re.DOTALL)


def has_animation_keys(path: str) -> bool:
    """Look for keys without loading a second copy of the model into Maya."""
    try:
        with open(path, "rb") as source:
            tail = b""
            for block in iter(lambda: source.read(1024 * 1024), b""):
                data = tail + block
                if _KEY_TIMES.search(data):
                    return True
                # Keep enough of a split array header for the next block.
                tail = data[-64:]
    except OSError:
        logger.warning("Could not check the FBX file for animation keys")
    return False
