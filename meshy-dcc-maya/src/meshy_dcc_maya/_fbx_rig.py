"""Import a rigged FBX beside whatever the scene already holds.

Maya's importer brings in one take of an FBX file at most, and on import it
matches nodes by name. So a rig is read into a namespace of its own first and
gets the file's names back afterwards, and a file with several takes is read
once per take: the skeleton and meshes come from the file, the curves of each
take from a copy that holds only that take. Each take becomes a Time Editor
clip on a track of its own, all muted but the first.

Take names are chosen by users: they go into the scene and the result, never
into a log or an error message.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import shutil
import tempfile
import uuid
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple

from meshy_dcc_core.fbx_takes import FbxParseError, FbxTake, list_takes, split_takes

from meshy_dcc_maya._long_path import check_temporary_folder
from meshy_dcc_maya._mutation import all_node_uuids, node_uuid

logger = logging.getLogger(__name__)

#: ``FBXImportSetTake`` indices: no animation, and the last take of the file.
_NO_TAKE = 0
_LAST_TAKE = -1
#: The FBX setting that holds the choice; empty for the last take.
_TAKE = 'FBXProperty "Import|IncludeGrp|Animation|ExtraGrp|Take"'
_ANIMATION = 'FBXProperty "Import|IncludeGrp|Animation"'
_DEFORMATION = 'FBXProperty "Import|IncludeGrp|Animation|Deformation"'
_AUTO_UNITS = 'FBXProperty "Import|AdvOptGrp|UnitsGrp|DynamicScaleConversion"'
_UNIT = 'FBXProperty "Import|AdvOptGrp|UnitsGrp|UnitsSelector"'


class TakeSelectionError(RuntimeError):
    """Maya did not clear the take selected in the import dialog."""


class RigImport(NamedTuple):
    """What :func:`import_rig` left in the scene."""

    #: The file's names of the takes that are in the scene. ``None`` when there
    #: is animation from a file whose take names could not be read.
    animations: Optional[List[str]]
    #: How many bones could not keep the file's name.
    renamed_bones: int


def file_takes(path: str) -> List[FbxTake]:
    """The takes of the FBX file at *path*; none when it is a kind only Maya can read."""
    try:
        return list_takes(path) or []
    except FbxParseError as exc:
        logger.warning("Could not list the animations of the FBX file: %s", exc.reason)
        return []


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
        _ANIMATION: animation and take_index != _NO_TAKE,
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
    saved[_ANIMATION] = saved.pop(_ANIMATION)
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


class SceneSnapshot:
    """The nodes and namespaces of the scene, to find or remove what came after.

    What is neither goes into :attr:`undo`: functions :meth:`remove_new` calls first.
    """

    def __init__(self, cmds: Any) -> None:
        self._cmds = cmds
        self._nodes = set(all_node_uuids())
        self._namespaces = self._list_namespaces()
        self.undo: List[Callable[[], None]] = []

    def _list_namespaces(self) -> Set[str]:
        return set(self._cmds.namespaceInfo(":", listOnlyNamespaces=True, recurse=True) or [])

    def new_nodes(self) -> List[str]:
        """UUIDs of the nodes added since."""
        # Maya has nodes that its commands do not show; those are its own.
        return [value for value in all_node_uuids() if value not in self._nodes and self._cmds.ls(value)]

    def new_files(self, imported: Sequence[str]) -> Optional[List[str]]:
        """A renamed existing file node can appear in the name difference."""
        try:
            candidates = self._cmds.ls(list(imported), type="file") or []
        except RuntimeError:
            logger.warning("Could not list the imported file nodes")
            return None
        files = []
        for node in candidates:
            try:
                if node_uuid(self._cmds, node) not in self._nodes:
                    files.append(node)
            except RuntimeError:
                logger.warning("Could not identify an imported texture")
        return files

    def remove_new(self) -> None:
        """Take out everything added since."""
        for step in self.undo:
            _best_effort(step)
        _best_effort(lambda: delete_nodes(self._cmds, self.new_nodes()))
        for namespace in sorted(self._list_namespaces() - self._namespaces, key=len, reverse=True):
            _best_effort(self._cmds.namespace, removeNamespace=":" + namespace, deleteNamespaceContent=True)


def set_data_texture_spaces(cmds: Any, files: Sequence[str]) -> None:
    """Read data maps without applying the input colour transform."""
    for node in files:
        try:
            if _is_data_texture(cmds, node):
                cmds.setAttr(node + ".colorSpace", "Raw", type="string")
                cmds.setAttr(node + ".ignoreColorSpaceFileRules", 1)
        except RuntimeError as exc:
            logger.warning("Could not set a data texture to Raw: %s", type(exc).__name__)


def _is_data_texture(cmds: Any, node: str) -> bool:
    """Use shader connections, not filenames. Leave mixed colour/data maps alone."""
    data = False
    for plug in cmds.listConnections(node, source=False, destination=True, plugs=True) or []:
        target, _, attr = plug.rpartition(".")
        if attr in {"color", "baseColor", "diffuseColor", "emissionColor", "incandescence"}:
            return False
        if attr in {"normalCamera", "metalness", "metallic", "roughness", "specularRoughness"}:
            data = True
        elif attr == "bumpValue" and cmds.objectType(target) in {"bump2d", "bump3d"}:
            data = True
        elif attr == "input" and cmds.objectType(target) == "aiNormalMap":
            data = True
    return data


def _best_effort(command: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    """Run one step of a cleanup; what comes after it matters as much."""
    try:
        command(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not undo a part of the import: %s", type(exc).__name__)


def delete_nodes(cmds: Any, uuids: Sequence[str]) -> None:
    nodes = cmds.ls(list(uuids), long=True) if uuids else []
    if not nodes:
        return
    try:
        cmds.delete(nodes)
    except Exception:  # noqa: BLE001
        # One that cannot go must not keep the others.
        for value in uuids:
            # Deleting a node can take others along.
            for node in cmds.ls(value, long=True) or []:
                _best_effort(cmds.delete, node)


def delete_animation(cmds: Any, uuids: Sequence[str]) -> bool:
    """Delete the curves among the nodes *uuids*.

    Maya can import motion whatever its settings are when the FBX lists no takes.
    """
    curves = _curves(uuids)
    if not curves:
        return True
    delete_nodes(cmds, curves)
    # A batch delete can also silently skip unlocked curves beside a locked one.
    remaining = _curves(curves)
    for value in remaining:
        for node in cmds.ls(value, long=True) or []:
            _best_effort(cmds.delete, node)
    return not remaining or not _curves(remaining)


def _curves(uuids: Sequence[str]) -> List[str]:
    curves = set(all_node_uuids(curves=True))
    return [value for value in uuids if value in curves]


def _long_name(cmds: Any, node: str) -> str:
    (name,) = cmds.ls(node, long=True)
    return name


def _free_name(cmds: Any, name: str) -> str:
    """*name*, followed by ``_2`` and so on when the scene has it.

    Maya would count up the digits *name* ends in, which then reads as another name.
    """
    free, number = name, 1
    while cmds.objExists(free):
        number += 1
        free = "{}_{}".format(name, number)
    return free


def import_rig(  # noqa: PLR0913
    cmds: Any,
    mel: Any,
    path: str,
    read_file: Callable[..., None],
    *,
    snapshot: SceneSnapshot,
    animation: bool,
    takes: Sequence[FbxTake],
    name: str,
    namespace: str = "",
) -> RigImport:
    """Import the rig in the FBX file *path*, with its animation unless *animation* is false.

    Several *takes* become clips. Otherwise the importer brings in the last one.

    Call it within :func:`fbx_import_settings`.
    ``read_file(path, namespace=...)`` runs Maya's importer. *name* is a valid
    node name, which the Maya nodes made for this import get. On an error,
    here or later, the caller removes what is in the scene with *snapshot*.
    """
    several = animation and len(takes) > 1
    if several:
        # What split_takes calls the copies, before Maya has read anything.
        check_temporary_folder("meshy_dcc_takes_12345678", "take_001_12345678.fbx")
    # The skeleton comes without animation first, and the takes go onto it afterwards.
    with fbx_import_settings(mel, False) if several else contextlib.nullcontext():
        space, nodes = _read_apart(cmds, read_file, path)
    if several:
        delete_animation(cmds, nodes)
        nodes = [value for value in nodes if cmds.ls(value)]
    #: The file's own path of each node, which is the same in every copy.
    rig = {_long_name(cmds, value).replace(space + ":", ""): value for value in nodes}
    renamed = _settle(cmds, space, nodes, name, namespace)

    if not animation:
        return RigImport([], renamed)
    if not several:
        if not _curves(nodes):
            return RigImport([], renamed)
        return RigImport([takes[0].name] if takes else None, renamed)

    sources = []
    folder = tempfile.mkdtemp(prefix="meshy_dcc_takes_")
    try:
        # Maya 2027 reads the one take of a copy that does not list it.
        with split_takes(path, folder, fill_takes=False) as copies:
            for take, copy in copies:
                driven = _move_curves(cmds, read_file, copy.replace("\\", "/"), rig, namespace)
                if driven:
                    source = cmds.timeEditorAnimSource(
                        "{}_take{}".format(name, take.index + 1),
                        addObjects=";".join(driven),
                        removeSceneAnimation=True,
                    )
                    sources.append((take.name, source))
    finally:
        # The importer may have unpacked textures next to a copy.
        shutil.rmtree(folder, ignore_errors=True)
    return RigImport(_add_clips(cmds, snapshot, name, sources), renamed)


def _read_apart(cmds: Any, read_file: Callable[..., None], path: str) -> Tuple[str, List[str]]:
    """Import *path* into a namespace of its own; return that and the UUIDs of the new nodes."""
    snapshot = SceneSnapshot(cmds)
    space = "meshy_import_{}".format(uuid.uuid4().hex[:8])
    read_file(path, namespace=space, mergeNamespacesOnClash=False)
    return space, snapshot.new_nodes()


def _settle(cmds: Any, space: str, nodes: Sequence[str], name: str, namespace: str) -> int:
    """Move *nodes* from *space* to where they belong, under the names the file has.

    Maya lets two nodes share a name when their parents differ, so when the
    scene's top level already has one of the names, the import gets a parent.
    Return how many bones could not keep their name.
    """
    names = [_long_name(cmds, value) for value in nodes]
    top = [node for node in names if node.count("|") == 1]
    prefix = namespace + ":" if namespace else ""
    if any(cmds.objExists("|" + prefix + node[1:].replace(space + ":", "")) for node in top):
        group = cmds.createNode("transform", name=_free_name(cmds, name), skipSelect=True)
        # The group is at the origin, so local transforms stay right.
        cmds.parent(top, group, relative=True)
    return _leave_namespace(cmds, space, nodes, prefix)


def _leave_namespace(cmds: Any, space: str, nodes: Sequence[str], prefix: str) -> int:
    renamed_bones = 0
    for value in nodes:
        node = _long_name(cmds, value)
        wanted = prefix + node.rsplit("|", 1)[-1].replace(space + ":", "")
        cmds.rename(node, ":" + wanted, ignoreShape=True)
        now = _long_name(cmds, value)
        if now.rsplit("|", 1)[-1] != wanted and cmds.objectType(now) == "joint":
            renamed_bones += 1
    if cmds.namespace(exists=":" + space):
        cmds.namespace(removeNamespace=":" + space, deleteNamespaceContent=True)
    return renamed_bones


def _move_curves(
    cmds: Any, read_file: Callable[..., None], copy: str, rig: Dict[str, str], namespace: str
) -> List[str]:
    """Import the one take in *copy* and put its curves on *rig*; return the nodes they drive."""
    space, nodes = _read_apart(cmds, read_file, copy)
    curves = _curves(nodes)
    driven: List[str] = []
    for curve in cmds.ls(curves, long=True) if curves else []:
        output = curve + ".output"
        plugs = cmds.listConnections(output, source=False, destination=True, plugs=True, skipConversionNodes=True)
        for plug in plugs or []:
            node, attribute = plug.split(".", 1)
            value = rig.get(_long_name(cmds, node).replace(space + ":", ""))
            if value is None:
                raise RuntimeError("An animation moves a node that the imported rig does not have")
            target = _long_name(cmds, value)
            cmds.connectAttr(output, "{}.{}".format(target, attribute), force=True)
            if target not in driven:
                driven.append(target)
    kept = set(curves)
    delete_nodes(cmds, [value for value in nodes if value not in kept])
    _leave_namespace(cmds, space, curves, namespace + ":" if namespace else "")
    return driven


def _clip_name(take: str) -> str:
    """The name of a take with only what Maya allows in the name of a clip."""
    name = re.sub(r"[^A-Za-z0-9_]", "_", take)
    if not name.strip("_"):
        return "Action"
    return "_" + name if name[0].isdigit() else name


def _name_clip(cmds: Any, tracks: str, index: int, clip: int, wanted: str) -> None:
    """Call a track and its clip *wanted*, followed by ``_2`` and so on when that is in use.

    Maya gives another name to what it cannot call as asked, so read it back.
    """
    for number in range(1, 1000):
        name = wanted if number == 1 else "{}_{}".format(wanted, number)
        if cmds.timeEditorTracks(tracks, query=True, trackIndex=index, trackName=True) != name:
            cmds.timeEditorTracks(tracks, edit=True, trackIndex=index, trackName=name)
        if cmds.timeEditorClip(clip, query=True, name=True) != name:
            cmds.timeEditorClip(edit=True, clipId=clip, name=name)
        found = cmds.timeEditorTracks(tracks, query=True, trackIndex=index, trackName=True)
        if found == name == cmds.timeEditorClip(clip, query=True, name=True):
            return


def _active_tracks(cmds: Any) -> str:
    """The tracks node of the active composition, or nothing without one."""
    try:
        return cmds.timeEditorComposition(query=True, active=True) or ""
    except RuntimeError:
        # Maya's answer when no composition is active.
        return ""


def _add_clips(cmds: Any, snapshot: SceneSnapshot, name: str, sources: Sequence[Tuple[str, str]]) -> List[str]:
    """Put each (take name, animation source) on a track of its own; return the takes that drive the rig.

    Maya evaluates one composition at a time. Tracks therefore go into the
    active one, so that what already plays there keeps playing.
    """
    if not sources:
        return []

    def compositions() -> Set[str]:
        return set(cmds.timeEditorComposition(query=True, allCompositions=True) or [])

    def track_count() -> int:
        return len(cmds.timeEditorTracks(tracks, query=True, allTracks=True) or [])

    def undo() -> None:
        for index in range(track_count() - 1, first - 1, -1) if tracks else ():
            _best_effort(cmds.timeEditorTracks, tracks, edit=True, removeTrack=index)
        for created in compositions() - existing:
            _best_effort(cmds.timeEditorComposition, created, edit=True, delete=True)

    existing = compositions()
    tracks = _active_tracks(cmds)
    first = track_count() if tracks else 0
    snapshot.undo.append(undo)
    if not tracks:
        cmds.timeEditorComposition(_free_name(cmds, name), createTrack=False)
        (created,) = compositions() - existing
        cmds.timeEditorComposition(created, edit=True, active=True)
        tracks = cmds.timeEditorComposition(created, query=True, tracksNode=True)
    imported = []
    for take_name, source in sources:
        cmds.timeEditorClip(_clip_name(take_name), animSource=source, track="{}:-1".format(tracks), startTime=0)
        index = track_count() - 1
        # Clearing every solo flag of the composition would touch the user's tracks.
        cmds.timeEditorTracks(tracks, edit=True, trackIndex=index, trackSolo=False)
        cmds.timeEditorTracks(tracks, edit=True, trackIndex=index, trackMuted=index != first)
        (clip,) = cmds.timeEditorTracks(tracks, trackIndex=index, query=True, allClips=True)
        _name_clip(cmds, tracks, index, clip, _clip_name(take_name))
        if cmds.timeEditorClip(clip, query=True, drivenObjects=True):
            imported.append(take_name)
    return imported


def without_animation_names(message: str, path: str, names: Sequence[str]) -> str:
    """Maya's *message* about the FBX file at *path*, without the names of animations.

    *names* are those the caller gave. When the file's own cannot be read, any
    word of the message could be one.
    """
    try:
        takes = list_takes(path)
    except (FbxParseError, OSError):
        takes = None
    if takes is None:
        return "Maya's message is left out: it may name an animation, and the names in this file cannot be read"
    private = {name for name in [*names, *(take.name for take in takes)] if name}
    # Maya replaces what a node name cannot have, and so does this module.
    for pattern in (r"\W", r"[^A-Za-z0-9_]"):
        private.update([name for name in [re.sub(pattern, "_", name) for name in private] if name.strip("_")])
    longest_first = sorted(private, key=len, reverse=True)
    return re.sub("|".join(map(re.escape, longest_first)), "<animation>", message) if private else message
