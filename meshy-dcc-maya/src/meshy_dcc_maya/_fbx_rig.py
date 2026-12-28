"""FBX import settings shared by the scene and geometry tools."""

from __future__ import annotations

import contextlib
import json
import logging
import re
from typing import Any, Iterator, Optional

logger = logging.getLogger(__name__)

#: ``FBXImportSetTake`` indices: no animation, and the last take of the file.
_NO_TAKE = 0
_LAST_TAKE = -1
#: The FBX setting that holds the choice; empty for the last take.
_TAKE = 'FBXProperty "Import|IncludeGrp|Animation|ExtraGrp|Take"'


@contextlib.contextmanager
def fbx_import_settings(
    mel: Any, animation: bool, *, take_index: Optional[int] = None, generate_log: bool = False
) -> Iterator[None]:
    """Import with known FBX settings, and give the user's own back afterwards."""
    take = mel.eval(_TAKE + " -q")
    mel.eval("FBXPushSettings")
    try:
        mel.eval("FBXResetImport")
        mel.eval("FBXImportMode -v add")
        mel.eval("FBXImportMergeAnimationLayers -v true")
        mel.eval("FBXImportGenerateLog -v {}".format("true" if generate_log else "false"))
        # Keep the scene's own frame rate and playback range.
        mel.eval("FBXImportSetMayaFrameRate -v false")
        mel.eval("FBXImportFillTimeline -v false")
        # Without a choice, a reset importer can leave the animation out.
        if take_index is None:
            take_index = _LAST_TAKE if animation else _NO_TAKE
        _set_take(mel, int(take_index))
        yield
    finally:
        try:
            mel.eval("FBXPopSettings")
        finally:
            try:
                _restore_take(mel, take)
            except Exception as exc:
                logger.warning("Could not restore the take in the FBX import settings: %s", type(exc).__name__)


def _restore_take(mel: Any, take: str) -> None:
    """``FBXPopSettings`` does not bring back an empty take, with which the plug-in starts.

    "No Animation" would stay, and the user's next import would have none.
    """
    if mel.eval(_TAKE + " -q") == take:
        return
    if take:
        mel.eval("{} -v {}".format(_TAKE, json.dumps(take, ensure_ascii=False)))
    else:
        # The property cannot be set to nothing. This does it.
        _set_take(mel, _LAST_TAKE)
    if mel.eval(_TAKE + " -q") != take:
        logger.warning("Could not restore the take that the FBX import settings had")


def _set_take(mel: Any, index: int) -> None:
    mel.eval("FBXImportSetTake -takeIndex {}".format(index))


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
