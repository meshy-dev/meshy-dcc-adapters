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
import logging
import re
import shutil
import tempfile
import uuid
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple

from meshy_dcc_core.fbx_takes import FbxParseError, FbxTake, list_takes, split_takes

from meshy_dcc_maya._mutation import uuid_inventory

logger = logging.getLogger(__name__)

#: ``FBXImportSetTake`` indices: no animation, and the last take of the file.
_NO_TAKE = 0
_LAST_TAKE = -1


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
def fbx_import_settings(mel: Any, animation: bool) -> Iterator[None]:
    """Import with known FBX settings, and give the user's own back afterwards."""
    mel.eval("FBXPushSettings")
    try:
        mel.eval("FBXResetImport")
        mel.eval("FBXImportMode -v add")
        mel.eval("FBXImportMergeAnimationLayers -v true")
        mel.eval("FBXImportGenerateLog -v false")
        # Keep the scene's own frame rate and playback range.
        mel.eval("FBXImportSetMayaFrameRate -v false")
        mel.eval("FBXImportFillTimeline -v false")
        # Without a choice, a reset importer can leave the animation out.
        _set_take(mel, _LAST_TAKE if animation else _NO_TAKE)
        yield
    finally:
        mel.eval("FBXPopSettings")


def _set_take(mel: Any, index: int) -> None:
    mel.eval("FBXImportSetTake -takeIndex {}".format(index))


class SceneSnapshot:
    """The nodes and namespaces of the scene, to find or remove what came after.

    What is neither goes into :attr:`undo`: functions :meth:`remove_new` calls first.
    """

    def __init__(self, cmds: Any) -> None:
        self._cmds = cmds
        self._nodes = uuid_inventory(cmds)
        self._namespaces = self._list_namespaces()
        self.undo: List[Callable[[], None]] = []

    def _list_namespaces(self) -> Set[str]:
        return set(self._cmds.namespaceInfo(":", listOnlyNamespaces=True, recurse=True) or [])

    def new_nodes(self) -> List[str]:
        """UUIDs of the nodes added since."""
        return [value for value in self._cmds.ls(uuid=True) or [] if value not in self._nodes]

    def remove_new(self) -> None:
        """Take out everything added since."""
        for step in self.undo:
            _best_effort(step)
        delete_nodes(self._cmds, self.new_nodes())
        for namespace in sorted(self._list_namespaces() - self._namespaces, key=len, reverse=True):
            _best_effort(self._cmds.namespace, removeNamespace=":" + namespace, deleteNamespaceContent=True)


def _best_effort(command: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    """Run one step of a cleanup; the steps after it matter as much."""
    try:
        command(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not undo a part of the import: %s", type(exc).__name__)


def delete_nodes(cmds: Any, uuids: Sequence[str]) -> None:
    for value in uuids:
        # Deleting a node can take others along.
        for node in cmds.ls(value, long=True) or []:
            _best_effort(cmds.delete, node)


def delete_animation(cmds: Any, uuids: Sequence[str]) -> None:
    """Delete the curves among the nodes *uuids*: a rig's FBX has a placeholder take."""
    delete_nodes(cmds, _curves(cmds, uuids))


def _curves(cmds: Any, uuids: Sequence[str]) -> List[str]:
    curves = set(cmds.ls(type="animCurve", uuid=True) or [])
    return [value for value in uuids if value in curves]


def _long_name(cmds: Any, node: str) -> str:
    (name,) = cmds.ls(node, long=True)
    return name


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

    ``read_file(path, namespace=...)`` runs Maya's importer. *name* is a valid
    node name, which the Maya nodes made for this import get. On an error,
    here or later, the caller removes what is in the scene with *snapshot*.
    """
    several = animation and len(takes) > 1
    if several:
        _set_take(mel, _NO_TAKE)
    space, nodes = _read_apart(cmds, read_file, path)
    if several or not animation:
        delete_animation(cmds, nodes)
        nodes = [value for value in nodes if cmds.ls(value)]
    #: The file's own path of each node, which is the same in every copy.
    rig = {_long_name(cmds, value).replace(space + ":", ""): value for value in nodes}
    renamed = _settle(cmds, space, nodes, name, namespace)

    if not animation:
        return RigImport([], renamed)
    if not several:
        if not _curves(cmds, nodes):
            return RigImport([], renamed)
        return RigImport([takes[0].name] if takes else None, renamed)

    _set_take(mel, _LAST_TAKE)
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
        group = cmds.createNode("transform", name=name, skipSelect=True)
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
    curves = _curves(cmds, nodes)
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


def _add_clips(cmds: Any, snapshot: SceneSnapshot, name: str, sources: Sequence[Tuple[str, str]]) -> List[str]:
    """Put each (take name, animation source) on a track of its own; return the names that drive the rig.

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
    tracks = cmds.timeEditorComposition(query=True, active=True)
    first = track_count() if tracks else 0
    snapshot.undo.append(undo)
    if not tracks:
        cmds.timeEditorComposition(name, createTrack=False)
        (created,) = compositions() - existing
        cmds.timeEditorComposition(created, edit=True, active=True)
        tracks = cmds.timeEditorComposition(created, query=True, tracksNode=True)
    imported = []
    for take_name, source in sources:
        cmds.timeEditorClip(take_name, animSource=source, track="{}:-1".format(tracks), startTime=0)
        index = track_count() - 1
        cmds.timeEditorTracks(tracks, edit=True, trackIndex=index, trackName=take_name)
        # Clearing every solo flag of the composition would touch the user's tracks.
        cmds.timeEditorTracks(tracks, edit=True, trackIndex=index, trackSolo=False)
        cmds.timeEditorTracks(tracks, edit=True, trackIndex=index, trackMuted=index != first)
        (clip,) = cmds.timeEditorTracks(tracks, trackIndex=index, query=True, allClips=True)
        if cmds.timeEditorClip(clip, query=True, name=True) != take_name:
            cmds.timeEditorClip(edit=True, clipId=clip, name=take_name)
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
    # Maya replaces what a node name cannot have.
    private.update([re.sub(r"\W", "_", name) for name in private])
    longest_first = sorted(private, key=len, reverse=True)
    return re.sub("|".join(map(re.escape, longest_first)), "<animation>", message) if private else message
