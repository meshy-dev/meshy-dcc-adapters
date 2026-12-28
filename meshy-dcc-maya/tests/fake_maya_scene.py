"""A stand-in for ``maya.cmds`` and ``maya.mel`` that keeps a scene.

It has the parts of Maya an FBX import touches: nodes with UUIDs, parents and
namespaces, connections, the FBX plug-in's settings stack, and the Time
Editor. A command it does not know raises ``AttributeError``.

Seen in Maya 2027 and copied here: ``ls(uuid=True)`` without objects gives
names, asking for the active composition of a scene without one is an error,
a clip refuses a name a node cannot have, a track drops what comes before a
colon or a bar and leading digits, and names in use get a number. The FBX
plug-in starts without a take and has "No Animation" after a reset,
``FBXPopSettings`` does not bring an empty take back, and the setting takes
no name that the last file does not have.
"""

from __future__ import annotations

import copy
import itertools
import re
import struct
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from meshy_dcc_core.fbx_takes import FbxParseError, FbxTake, list_takes

FACTORY = {"mode": "merge", "take": "No Animation", "frame_rate": True, "fill": True}

#: (path in the file, type) of every node of the rig in a test FBX file.
RIG = (
    ("|Rig", "transform"),
    ("|Rig|root", "joint"),
    ("|Rig|root|hips", "joint"),
    ("|Rig|root|hips|mixamorig:Spine", "joint"),
    ("|Body", "transform"),
    ("|Body|BodyShape", "mesh"),
    ("skinCluster1", "skinCluster"),
    ("skin_mat", "phong"),
)
#: What each take moves. ``root`` has no curves.
CURVES = (("|Rig|root|hips", "translateY", "animCurveTL"), ("|Rig|root|hips|mixamorig:Spine", "rotateX", "animCurveTA"))


def write_fbx(path: Path, takes: Sequence[Tuple[str, float]]) -> str:
    """A binary FBX file with only what names its takes: (name, seconds)."""

    def string(value: bytes) -> bytes:
        return b"S" + struct.pack("<I", len(value)) + value

    def number(value: int) -> bytes:
        return b"L" + struct.pack("<q", value)

    out = bytearray(b"Kaydara FBX Binary  \x00\x1a\x00" + struct.pack("<I", 7400))

    def node(name: bytes, props: Sequence[bytes] = (), children: Sequence[Any] = ()) -> None:
        start, data = len(out), b"".join(props)
        out.extend(bytes(13) + name + data)
        for child in children:
            node(*child)
        if children:
            out.extend(bytes(13))
        out[start : start + 13] = struct.pack("<IIIB", len(out), len(props), len(data), len(name))

    def times(stop: float) -> Any:
        ticks = number(round(stop * 46186158000))
        blank = [string(b"KTime"), string(b"Time"), string(b"")]
        return (b"Properties70", (), [(b"P", [string(b"LocalStop"), *blank, ticks], ())])

    objects, connections = [], []
    for index, (name, stop) in enumerate(takes):
        stack, layer = 100 + index, 200 + index
        title = name.encode("utf-8") + b"\x00\x01AnimStack"
        objects.append((b"AnimationStack", [number(stack), string(title), string(b"")], [times(stop)]))
        objects.append((b"AnimationLayer", [number(layer), string(b"L\x00\x01AnimLayer"), string(b"")], ()))
        connections.append((b"C", [string(b"OO"), number(layer), number(stack)], ()))
    node(b"Objects", (), objects or [(b"Model", [number(1)], ())])
    node(b"Connections", (), connections or [(b"C", [string(b"OO"), number(1), number(0)], ())])
    path.write_bytes(bytes(out) + bytes(13) + bytes(16))
    return str(path)


class FakeMel:
    """The FBX plug-in's MEL commands, with a user's own settings in place."""

    def __init__(self) -> None:
        self.settings: Dict[str, Any] = {"mode": "exmerge", "take": "No Animation", "frame_rate": True, "fill": True}
        self.stack: List[Dict[str, Any]] = []
        #: The takes of the file that was read last, the only ones one can choose by name.
        self.takes: List[str] = []
        #: The command that raises.
        self.fail = ""

    def eval(self, command: str) -> Optional[str]:
        name, *arguments = command.split()
        take = re.fullmatch(r'FBXProperty "Import\|IncludeGrp\|Animation\|ExtraGrp\|Take" (?:-q|-v "(.*)")', command)
        if take:
            if take.group(1) is None:
                return self.settings["take"]
            if take.group(1) not in ["No Animation", *self.takes]:
                raise RuntimeError("bad value")
            self.settings["take"] = take.group(1)
            return None
        if name == self.fail:
            raise RuntimeError("Maya said no")
        value = arguments[-1] if arguments else None
        if name == "FBXPushSettings":
            self.stack.append(dict(self.settings))
        elif name == "FBXPopSettings":
            now, self.settings = self.settings, self.stack.pop()
            self.settings["take"] = self.settings["take"] or now["take"]
        elif name == "FBXResetImport":
            self.settings = dict(FACTORY)
        elif name == "FBXImportMode":
            self.settings["mode"] = value
        elif name == "FBXImportSetTake":
            self.settings["take"] = {-1: "", 0: "No Animation"}[int(value)]
        elif name == "FBXImportSetMayaFrameRate":
            self.settings["frame_rate"] = value == "true"
        elif name == "FBXImportFillTimeline":
            self.settings["fill"] = value == "true"
        elif name not in ("FBXImportMergeAnimationLayers", "FBXImportGenerateLog"):
            raise RuntimeError("Cannot find procedure " + name)
        return None


def open_maya(uuids: Callable[[], List[str]]) -> Any:
    """``maya.api.OpenMaya`` with what it takes to list the UUIDs of all nodes."""

    class Iterator:
        def __init__(self) -> None:
            self._left = uuids()

        def isDone(self) -> bool:
            return not self._left

        def thisNode(self) -> str:
            return self._left[0]

        def next(self) -> None:
            self._left.pop(0)

    return SimpleNamespace(
        MItDependencyNodes=Iterator,
        MFnDependencyNode=lambda node: SimpleNamespace(uuid=lambda: SimpleNamespace(asString=lambda: node)),
    )


class FakeScene:
    """``maya.cmds`` over a scene. ``fail`` maps a command to the call that raises, counted from 1."""

    def __init__(self, project: Path) -> None:
        self.mel = FakeMel()
        self.project = project
        self.nodes: Dict[str, Dict[str, Any]] = {}
        self.wires: List[Tuple[str, str, str, str]] = []
        self.namespaces: set = set()
        self.time = {"time": "film", "linear": "cm"}
        self.playback = {"minTime": 1.0, "maxTime": 120.0, "animationStartTime": 1.0, "animationEndTime": 200.0}
        self.compositions: Dict[str, Dict[str, Any]] = {}
        self.active: Optional[str] = None
        self.clips: Dict[int, Dict[str, Any]] = {}
        self.fail: Dict[str, int] = {}
        self.error = "Maya said no"
        self.calls: List[str] = []
        #: How many names each ``ls`` got.
        self.asked: List[int] = []
        self.read: List[Tuple[str, Dict[str, Any]]] = []
        #: Takes without a single curve, and whether the importer ignores "no animation".
        self.empty_takes: set = set()
        self.keeps_placeholder = False
        #: What an ASCII file holds, which only the importer can read.
        self.ascii_takes: List[FbxTake] = []
        self._ids = itertools.count(1)
        self._add("persp", "transform")

    def __getattribute__(self, name: str) -> Any:
        value = object.__getattribute__(self, name)
        if name.startswith("_") or not callable(value) or name in ("state", "mel", "animated", "path"):
            return value

        def command(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            if self.fail.get(name) == self.calls.count(name):
                raise RuntimeError(self.error)
            return value(*args, **kwargs)

        return command

    # -- the scene -----------------------------------------------------------

    def _add(self, name: str, kind: str, parent: Optional[str] = None, **data: Any) -> str:
        if re.match(r"\d", name.rpartition(":")[2]):
            raise RuntimeError("New name has no legal characters.")
        uid = "UUID-{:05}".format(next(self._ids))
        space = name.rpartition(":")[0]
        while space:
            self.namespaces.add(space)
            space = space.rpartition(":")[0]
        self.nodes[uid] = dict(data, type=kind, parent=parent, name="")
        self.nodes[uid]["name"] = self._free(uid, name)
        return uid

    def _is_dag(self, uid: str) -> bool:
        return self.nodes[uid]["type"] in ("transform", "joint", "mesh")

    def _free(self, uid: str, name: str) -> str:
        """Siblings differ in name. So do the top level, all nodes outside the hierarchy, and compositions."""
        parent = self.nodes[uid]["parent"]
        taken = {node["name"] for other, node in self.nodes.items() if other != uid and node["parent"] == parent}
        return self._numbered(name, taken if parent else taken.union(self.compositions))

    @staticmethod
    def _numbered(name: str, taken: Any) -> str:
        stem, digits = re.fullmatch(r"(.*?)(\d*)", name).groups()
        for number in itertools.count(int(digits or 0) + 1):
            if name not in taken:
                break
            name = stem + str(number).zfill(len(digits))
        return name

    def path(self, uid: str) -> str:
        node = self.nodes[uid]
        if not self._is_dag(uid):
            return node["name"]
        return (self.path(node["parent"]) if node["parent"] else "") + "|" + node["name"]

    def _short(self, uid: str) -> str:
        """The shortest path no other node has, which is what most commands return."""
        parts = self.path(uid).split("|")
        for count in range(1, len(parts)):
            name = "|".join(parts[-count:])
            if sum(self._matches(other, name) for other in self.nodes) == 1:
                return name
        return self.path(uid)

    def _uid(self, name: str) -> str:
        found = [uid for uid in self.nodes if name in (uid, self.path(uid))]
        if not found:
            found = [uid for uid in self.nodes if self.path(uid).endswith("|" + name)]
        if len(found) != 1:
            raise ValueError("{} object matches name".format("No" if not found else "More than one"))
        return found[0]

    def _remove(self, uid: str) -> None:
        for child in [other for other, node in self.nodes.items() if node["parent"] == uid]:
            if child in self.nodes:
                self._remove(child)
        feeding = {wire[0] for wire in self.wires if wire[2] == uid}
        self.wires = [wire for wire in self.wires if uid not in (wire[0], wire[2])]
        self.nodes.pop(uid, None)
        # Maya deletes a curve with the last node it drives.
        for curve in feeding:
            if curve in self.nodes and not any(wire[0] == curve for wire in self.wires):
                self._remove(curve)

    def animated(self) -> Dict[str, str]:
        """The curve on each plug, for the animation that is directly on nodes."""
        return {
            "{}.{}".format(self.path(target), attribute): self.nodes[source]["take"]
            for source, _, target, attribute in self.wires
            if self.nodes[target]["type"] != "timeEditorAnimSource"
        }

    def state(self) -> Dict[str, Any]:
        """Everything a failed import has to leave as it was."""
        keys = ("nodes", "wires", "namespaces", "time", "playback", "compositions", "active", "clips")
        state = {key: copy.deepcopy(object.__getattribute__(self, key)) for key in keys}
        state["fbx"] = (dict(self.mel.settings), len(self.mel.stack))
        return state

    # -- maya.cmds -----------------------------------------------------------

    def pluginInfo(self, *_args: Any, **_kwargs: Any) -> bool:
        return True

    def upAxis(self, **_kwargs: Any) -> str:
        return "y"

    def warning(self, *_args: Any) -> None:
        pass

    def currentUnit(self, query: bool = False, updateAnimation: bool = True, **kwargs: Any) -> Any:
        if query:
            return self.time[next(iter(kwargs))]
        self.time.update(kwargs)

    def playbackOptions(self, query: bool = False, **kwargs: Any) -> Any:
        if query:
            return self.playback[next(iter(kwargs))]
        self.playback.update(kwargs)

    def workspace(self, **kwargs: Any) -> str:
        return str(self.project) + "/" if kwargs.get("rootDirectory") else "sourceimages"

    def ls(self, *names: Any, long: bool = False, uuid: bool = False, type: Optional[str] = None, **_kw: Any) -> Any:
        wanted = list(names[0]) if names and isinstance(names[0], (list, tuple)) else list(names)
        uuid = uuid and bool(names)
        self.asked.append(len(wanted))
        found = []
        for uid in list(self.nodes):
            if names and uid not in wanted and not any(self._matches(uid, name) for name in wanted):
                continue
            if self.nodes[uid]["type"] == "unlisted" or type and not self.nodes[uid]["type"].startswith(type):
                continue
            found.append(uid if uuid else self.path(uid) if long else self._short(uid))
        return found

    def _matches(self, uid: str, name: str) -> bool:
        return self.path(uid) == name or self.path(uid).endswith("|" + name)

    def objExists(self, name: str) -> bool:
        return any(self._matches(uid, name) for uid in self.nodes)

    def objectType(self, name: str) -> str:
        return self.nodes[self._uid(name)]["type"]

    def createNode(self, kind: str, name: str, skipSelect: bool = False) -> str:
        return self._short(self._add(name, kind))

    def parent(self, nodes: Any, parent: str, relative: bool = False) -> List[str]:
        moved = [self._uid(node) for node in ([nodes] if isinstance(nodes, str) else nodes)]
        target = self._uid(parent)
        for uid in moved:
            self.nodes[uid]["parent"] = target
            self.nodes[uid]["name"] = self._free(uid, self.nodes[uid]["name"])
        return [self._short(uid) for uid in moved]

    def rename(self, node: str, name: str, ignoreShape: bool = False) -> str:
        assert ignoreShape, "Maya renames the shapes too"
        assert name.startswith(":"), "a name without a leading colon goes into the current namespace"
        uid = self._uid(node)
        space = name[1:].rpartition(":")[0]
        if space:
            self.namespaces.add(space)
        self.nodes[uid]["name"] = self._free(uid, name[1:])
        return self._short(uid)

    def delete(self, node: str) -> None:
        self._remove(self._uid(node))

    def namespaceInfo(self, _root: str, **_kwargs: Any) -> Optional[List[str]]:
        return sorted(self.namespaces) or None

    def namespace(self, exists: str = "", removeNamespace: str = "", deleteNamespaceContent: bool = False) -> Any:
        if exists:
            return exists.lstrip(":") in self.namespaces
        gone = removeNamespace.lstrip(":")
        inside = [uid for uid, node in self.nodes.items() if node["name"].startswith(gone + ":")]
        assert deleteNamespaceContent or not inside
        for uid in inside:
            if uid in self.nodes:
                self._remove(uid)
        self.namespaces = {space for space in self.namespaces if space != gone and not space.startswith(gone + ":")}

    def listConnections(self, plug: str, **_kwargs: Any) -> Optional[List[str]]:
        uid = self._uid(plug.rpartition(".")[0])
        return [
            "{}.{}".format(self._short(target), attribute)
            for source, _, target, attribute in self.wires
            if source == uid
        ] or None

    def connectAttr(self, source: str, target: str, force: bool = False) -> None:
        name, _, attribute = target.rpartition(".")
        self._wire(self._uid(source.rpartition(".")[0]), self._uid(name), attribute)

    def _wire(self, source: str, target: str, attribute: str) -> None:
        self.wires = [wire for wire in self.wires if wire[2:] != (target, attribute)]
        self.wires.append((source, "output", target, attribute))

    def getAttr(self, plug: str) -> Any:
        name, _, attribute = plug.rpartition(".")
        return self.nodes[self._uid(name)].get(attribute)

    def setAttr(self, plug: str, value: Any, **_kwargs: Any) -> None:
        name, _, attribute = plug.rpartition(".")
        self.nodes[self._uid(name)][attribute] = value

    def attributeQuery(self, attribute: str, node: str, exists: bool) -> bool:
        return attribute in self.nodes[self._uid(node)]

    def addAttr(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    # -- the importer --------------------------------------------------------

    def file(self, path: str, namespace: str = "", **kwargs: Any) -> None:
        settings = self.mel.settings
        try:
            takes = list_takes(path) or self.ascii_takes
        except FbxParseError:
            takes = self.ascii_takes
        self.mel.takes = [take.name for take in takes]
        self.read.append((path, dict(settings, namespace=namespace)))
        if settings["mode"] != "add":
            raise AssertionError("anything but add changes nodes that are already there")
        prefix = namespace + ":" if namespace else ""
        made: Dict[str, str] = {}
        for name, kind in RIG:
            parent, _, short = name.rpartition("|")
            made[name] = self._add(prefix + short, kind, made.get(parent))
        self.time["time"] = "ntsc"
        self.playback["maxTime"] = 48.0
        take = takes[-1] if takes and not settings["take"] else None
        if takes and settings["take"] and self.keeps_placeholder:
            take = takes[-1]
        for target, attribute, kind in CURVES if take and take.name not in self.empty_takes else ():
            curve = self._add(
                prefix + target.rpartition("|")[2].rpartition(":")[2] + "_" + attribute, kind, take=take.name
            )
            self.nodes[curve]["seconds"] = take.stop
            self._wire(curve, made[target], attribute)
        if self.fail.get("after file") == self.calls.count("file"):
            raise RuntimeError(self.error)

    # -- the Time Editor -----------------------------------------------------

    def timeEditorAnimSource(self, name: str, addObjects: str, removeSceneAnimation: bool) -> str:
        assert removeSceneAnimation
        source = self._add(name + "_AnimSource", "timeEditorAnimSource", targets=[])
        for path in addObjects.split(";"):
            uid = self._uid(path)
            for curve, _, target, attribute in list(self.wires):
                if target == uid:
                    self.wires.remove((curve, "output", target, attribute))
                    self.wires.append((curve, "output", source, "{}.{}".format(uid, attribute)))
                    self.nodes[source]["targets"].append(uid)
        return self.nodes[source]["name"]

    def timeEditorComposition(self, name: str = "", query: bool = False, edit: bool = False, **kwargs: Any) -> Any:
        if query and kwargs.get("active"):
            if not self.active:
                raise RuntimeError("No active composition")
            return self.compositions[self.active]["node"]
        if query and kwargs.get("allCompositions"):
            return list(self.compositions) or None
        if query and kwargs.get("tracksNode"):
            return self.compositions[name]["node"]
        if edit and kwargs.get("active"):
            self.active = name
        elif edit and kwargs.get("delete"):
            del self.compositions[name]
            self.active = None if self.active == name else self.active
        elif not query and not edit:
            assert kwargs == {"createTrack": False}
            top = {node["name"] for node in self.nodes.values() if not node["parent"]}
            name = self._numbered(name, top.union(self.compositions))
            self.compositions[name] = {"node": name + "_Tracks", "tracks": []}
        return None

    def _tracks(self, node: str) -> List[Dict[str, Any]]:
        (found,) = [composition["tracks"] for composition in self.compositions.values() if composition["node"] == node]
        return found

    def timeEditorTracks(self, node: str, query: bool = False, edit: bool = False, **kwargs: Any) -> Any:
        tracks = self._tracks(node)
        index = kwargs.pop("trackIndex", None)
        if query:
            if kwargs.get("allTracks"):
                return ["{}:{}".format(node, i) for i in range(len(tracks))] or None
            assert kwargs.get("allClips")
            return list(tracks[index]["clips"]) or None
        assert edit
        if "removeTrack" in kwargs:
            for clip in tracks.pop(kwargs["removeTrack"])["clips"]:
                del self.clips[clip]
        else:
            (key,) = kwargs
            value = self._track_name(tracks[index], kwargs[key]) if key == "trackName" else kwargs[key]
            tracks[index][{"trackName": "name", "trackSolo": "solo", "trackMuted": "muted"}[key]] = value

    def _track_name(self, track: Dict[str, Any], name: str) -> str:
        name = re.sub(r"[^A-Za-z0-9_]", "_", re.sub(r"^[^A-Za-z_]+", "", re.split(r"[:|]", name)[-1]))
        others = {
            other["name"] for value in self.compositions.values() for other in value["tracks"] if other is not track
        }
        return next(
            free for free in itertools.chain([name], (name + str(i) for i in itertools.count(1))) if free not in others
        )

    def _clip_name(self, uid: str, name: str) -> str:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise RuntimeError("New name contains invalid characters.")
        self.nodes[uid]["name"] = self._free(uid, name)
        return self.nodes[uid]["name"]

    def timeEditorClip(self, target: Any = None, query: bool = False, edit: bool = False, **kwargs: Any) -> Any:
        if query and kwargs.get("name"):
            return self.clips[target]["name"]
        if query and kwargs.get("drivenObjects"):
            source = self._uid(self.clips[target]["source"])
            return [self._short(uid) for uid in self.nodes[source]["targets"]] or None
        if edit:
            clip = self.clips[kwargs["clipId"]]
            clip["name"] = self._clip_name(clip["node"], kwargs["name"])
            return None
        node, _, index = kwargs["track"].rpartition(":")
        assert index == "-1"
        uid = self._add("clip", "timeEditorClip")
        clip = next(self._ids)
        self.clips[clip] = {
            "name": self._clip_name(uid, target),
            "source": kwargs["animSource"],
            "start": kwargs["startTime"],
            "node": uid,
        }
        self._tracks(node).append({"name": "Track", "solo": False, "muted": False, "clips": [clip]})
        return clip
