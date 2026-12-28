"""Keep the animations of one skeleton apart in 3ds Max: one animation layer each.

3ds Max holds one animation per scene, and its FBX importer reads one take per
file. So the model comes in without animation, every take is imported on its
own from a temporary copy of the file, and the controllers of that temporary
skeleton go into a layer of the model's bones. One layer is on at a time.

As measured in 3ds Max 2027:

- A layer belongs to the scene: its name, weight and on/off switch are shared by
  every node that has a layer of that name. So a new layer needs a free name.
- The first layer of every node is called "Base Layer". It is never switched
  off, since that would switch it off for the user's nodes too. It holds a
  neutral pose instead: positions add up over the layers, rotations multiply.
- ``addLayer`` works its way down from the nodes it is given. A bone gets the
  layer once for every ancestor in the list as well, so only the topmost nodes
  are passed, and the result is counted on every bone.
- A layer with an empty name breaks the controllers that have it.
- ``deleteLayerNodes`` breaks the layers of some bones when it takes off the
  first layer above the base while others follow, and so does Delete in the
  toolbar, also for layers made without this plugin. Those bones no longer react
  to switches. One undo repairs them, nothing else does. The last layer comes
  off without harm.
- The importer leaves out the animation of a take without a name.

This file needs only 3ds Max and the standard library, so that a plugin without
the rest of this package can take it along. Animation names are chosen by
users: no error raised here holds one.
"""

from __future__ import annotations

import base64
import bisect
import contextlib
import json
import math
import mmap
import os
import re
import struct
import uuid
import zlib
from collections import Counter, defaultdict
from typing import Any, Callable, Dict, Iterable, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple

BASE_LAYER = "Base Layer"
#: Longer names do not fit the layer list of 3ds Max.
_MAX_NAME = 64
#: User property that remembers which layers came with a model. It is saved with the scene.
_LAYERS_PROP = "meshy_dcc_animations"
#: Share of the model's size, or of an axis, that a bone may be off.
_TOLERANCE = 0.002
_TRACKS = 3  # Position, rotation and scale.

#: pymxs does not reach the controllers of a node, so this part runs in MAXScript.
_SCRIPT = r"""
global MeshyLayers_ctl, MeshyLayers_find, MeshyLayers_names, MeshyLayers_playing, MeshyLayers_zero, MeshyLayers_write
global MeshyLayers_pose
fn MeshyLayers_ctl n t = (
    case t of (
        1: n.position.controller
        2: n.rotation.controller
        default: n.scale.controller
    )
)
fn MeshyLayers_find nodes wanted = (
    local ss = stringStream ""
    for n in nodes do for t = 1 to 3 do (
        local c = MeshyLayers_ctl n t
        local k = 0
        local copies = 0
        local place = 0
        try (k = c.count) catch ()
        if k == undefined do k = 0
        for i = 1 to k do (
            local found = ""
            try (found = c.getLayerName i) catch ()
            if found == wanted do (
                copies += 1
                if place == 0 do place = i
            )
        )
        format "% % " copies place to:ss
    )
    ss as string
)
fn MeshyLayers_names nodes = (
    local names = #()
    for n in nodes do (
        local c = MeshyLayers_ctl n 1
        local k = 0
        try (k = c.count) catch ()
        if k == undefined do k = 0
        for i = 1 to k do try (appendIfUnique names (c.getLayerName i)) catch ()
    )
    local ss = stringStream ""
    for name in names do format "%\n" name to:ss
    ss as string
)
fn MeshyLayers_playing nodes wanted = (
    local good = 0
    for n in nodes do for t = 1 to 3 do (
        local c = MeshyLayers_ctl n t
        local k = 0
        local copies = 0
        local sounding = 0
        try (k = c.count) catch ()
        if k == undefined do k = 0
        for i = 1 to k do try (
            if (c.getLayerName i) == wanted do (
                copies += 1
                if not (c.getLayerMute i) do sounding += 1
            )
        ) catch ()
        if copies == 1 and sounding == 1 do good += 1
    )
    good
)
fn MeshyLayers_zero nodes index = (
    for n in nodes do for t = 1 to 3 do (
        local d = (MeshyLayers_ctl n t).getSubCtrl index
        try (deleteKeys d #allKeys) catch ()
        with animate off (
            if t == 1 do d.value = [0, 0, 0]
            if t == 2 do d.value = (quat 0 0 0 1)
            if t == 3 do d.value = [1, 1, 1]
        )
    )
)
fn MeshyLayers_write nodes sources index = (
    for i = 1 to nodes.count do for t = 1 to 3 do (
        local d = MeshyLayers_ctl nodes[i] t
        d[index].controller = copy (MeshyLayers_ctl sources[i] t)
    )
)
fn MeshyLayers_pose nodes f = (
    local ss = stringStream ""
    at time f (
        for n in nodes do (
            local m = n.transform
            for r in #(m.row1, m.row2, m.row3, m.row4) do format "% % % " r.x r.y r.z to:ss
        )
    )
    ss as string
)
"""


_NOT_FOLLOWED = (
    "some bones do not follow the animation layer that was asked for; 3ds Max mixes up the layers of the bones when "
    "the first animation layer is deleted. Undo that deletion (Ctrl+Z), or import the model again if it cannot be undone"
)


class LayerError(RuntimeError):
    """3ds Max did not do what one of the steps needs."""


class AnimationLayer(NamedTuple):
    #: What 3ds Max calls the layer, and what the file calls the animation.
    layer: str
    animation: str
    seconds: float


# ── nodes ──────────────────────────────────────────────────────────────────


def top_nodes(nodes: Sequence[Any]) -> List[Any]:
    """The nodes whose parent is not among *nodes*."""
    inside = {int(node.handle) for node in nodes}
    return [node for node in nodes if node.parent is None or int(node.parent.handle) not in inside]


def bones_of(runtime: Any, nodes: Sequence[Any]) -> List[Any]:
    """*nodes* without skinned meshes: the bones move those, whatever the transform of the mesh is."""
    parents = {int(node.parent.handle) for node in nodes if node.parent is not None}
    return [
        node
        for node in nodes
        if int(node.handle) in parents  # It carries others along, skinned or not.
        or not any(
            str(runtime.classOf(modifier)).lstrip("#") == "Skin" for modifier in getattr(node, "modifiers", None) or ()
        )
    ]


def pose(runtime: Any, nodes: Sequence[Any], frame: float) -> List[float]:
    """World transforms at *frame*, twelve numbers per node: its three axes, then its position."""
    if getattr(runtime, "MeshyLayers_pose", None) is None:
        _load_script(runtime)
    return [float(number) for number in str(runtime.MeshyLayers_pose(_array(runtime, nodes), frame)).split()]


def sample_frames(end: int, moments: Iterable[float] = (), rate: float = 1.0) -> List[float]:
    """Frames that show whether the nodes move: a few from 0 to *end*, and *moments*, in seconds at *rate*.

    The few are unevenly spread so that a repeating movement shows.
    """
    frames: Set[float] = {0, end} | {int(round(end * share)) for share in (0.13, 0.37, 0.5, 0.71)}
    # Between two frames a hair late rather than early, since a key may hold its value from there on.
    return sorted(frames | {math.ceil(moment * rate * 100 - 1e-4) / 100 for moment in moments})


def _pairs(runtime: Any, nodes: Sequence[Any], model: Sequence[Any], temporary: Sequence[Any]) -> List[Any]:
    """For each of *nodes*, the bones of *model*, the one in *temporary* that came from the same node of the file."""
    bones = bones_of(runtime, temporary)
    # 3ds Max may add three digits to a name that the scene already has.
    for plain in (str, lambda name: re.sub(r"\d{3}$", "", str(name))):
        found = _by_place(bones, temporary, plain)
        places = _by_place(nodes, model, plain)
        if set(places) <= set(found):
            order = {int(node.handle): place for place, node in places.items()}
            return [found[order[int(node.handle)]] for node in nodes]
    raise LayerError("the animation has other bones than the model")


def _by_place(nodes: Sequence[Any], model: Sequence[Any], plain: Callable[[Any], str]) -> Dict[Tuple[Any, ...], Any]:
    """*nodes* by their names from the top of *model* down, with a number for those that share all of it."""
    inside = {int(node.handle) for node in model}
    seen: Counter = Counter()
    places = {}
    for node in nodes:
        path, at = [], node
        while at is not None and int(at.handle) in inside:
            path.append(plain(at.name))
            at = at.parent
        seen[tuple(path)] += 1
        places[(tuple(path), seen[tuple(path)])] = node
    return places


def _array(runtime: Any, items: Iterable[Any]) -> Any:
    return runtime.Array(*items)


def _load_script(runtime: Any) -> None:
    runtime.execute(_SCRIPT)


# ── layers ─────────────────────────────────────────────────────────────────


def scene_layers(runtime: Any) -> List[str]:
    """The names of the scene's animation layers; the place in the list is the layer's index, less one."""
    manager = runtime.AnimLayerManager
    return [str(manager.getLayerName(index)) for index in range(1, int(manager.getLayerCount()) + 1)]


def free_layer_name(wanted: str, taken: Iterable[str]) -> str:
    """*wanted* as a layer name that no layer has yet: with ``_2``, ``_3``... when it is taken."""
    # Upper and lower case count as the same name in MAXScript.
    used = {name.casefold() for name in taken} | {BASE_LAYER.casefold()}
    plain = "".join(letter if letter.isprintable() else " " for letter in wanted)
    plain = plain.strip()[:_MAX_NAME].strip() or "Action"
    name, number = plain, 2
    while name.casefold() in used:
        end = "_{}".format(number)
        name, number = plain[: _MAX_NAME - len(end)] + end, number + 1
    return name


class LayeredRig:
    """The bones of one model, and the layers that hold its animations."""

    def __init__(self, runtime: Any, model: Sequence[Any], layers: Sequence[AnimationLayer] = ()) -> None:
        #: Every node of the model, and those that get layers.
        self.model, self.nodes = list(model), bones_of(runtime, model)
        self.runtime, self.layers = runtime, list(layers)
        #: How many of the animations change more than a layer holds.
        self.partial = 0
        _load_script(runtime)

    def prepare(self) -> None:
        """Give every bone animation layers, with nothing in the first one."""
        if not self.nodes:
            raise LayerError("the model has no bones")
        nodes = _array(self.runtime, self.nodes)
        self.runtime.AnimLayerManager.enableLayers(nodes, pos=True, rot=True, scale=True)
        if any(found != (1, 1) for found in self._find(BASE_LAYER)):
            raise LayerError("3ds Max did not add animation layers to every bone")
        self.runtime.MeshyLayers_zero(nodes, 1)

    def add(self, animation: str, seconds: float, temporary: Sequence[Any], moments: Sequence[float]) -> None:
        """Copy the animation of the *temporary* skeleton into a layer of its own, and leave only that one on.

        *moments* are those of :func:`movement`, none when nothing moves.
        Raises when the bones do not move like the temporary ones afterwards,
        and then leaves no layer behind.
        """
        sources = _pairs(self.runtime, self.nodes, self.model, temporary)
        frames = sample_frames(self._frames(seconds), moments, float(self.runtime.frameRate))
        wanted = [pose(self.runtime, sources, frame) for frame in frames]
        if moments and all(other == wanted[0] for other in wanted[1:]):
            raise LayerError("3ds Max imported the skeleton without its animation")
        layer = free_layer_name(animation, scene_layers(self.runtime))
        try:
            index = self._add_layer(layer)
            self.runtime.MeshyLayers_write(_array(self.runtime, self.nodes), _array(self.runtime, sources), index)
            self.layers.append(AnimationLayer(layer, animation, seconds))
            self._switch(len(self.layers) - 1)
            size = _size(wanted[0])
            for frame, expected in zip(frames, wanted):
                if not _same_pose(pose(self.runtime, self.nodes, frame), expected, size):
                    raise LayerError("the bones do not follow the animation in the new layer")
        except Exception:
            self.layers = [known for known in self.layers if known.layer != layer]
            self._remove_layer(layer)
            raise

    def show(self, number: int) -> None:
        """Switch one of the model's animations on and the others off. No other layer is touched.

        Raises when some bones do not follow, whatever the scene's list of
        layers says, and leaves the animation on that was on before.
        """
        layer, in_scene = self.layers[number].layer, scene_layers(self.runtime)
        was_on = [n for n, known in enumerate(self.layers) if known.layer in in_scene and self.is_on(n)]
        if any(copies != 1 for copies, _index in self._find(layer)):
            raise LayerError(_NOT_FOLLOWED)
        try:
            self._switch(number)
            playing = int(self.runtime.MeshyLayers_playing(_array(self.runtime, self.nodes), layer))
            if playing != _TRACKS * len(self.nodes):
                raise LayerError(_NOT_FOLLOWED)
        except Exception:
            if len(was_on) == 1:
                with contextlib.suppress(Exception):  # The first error says what went wrong.
                    self._switch(was_on[0])
            raise

    def _switch(self, number: int) -> None:
        manager, names = self.runtime.AnimLayerManager, scene_layers(self.runtime)
        try:
            places = [names.index(known.layer) + 1 for known in self.layers]
        except ValueError:
            raise LayerError("an animation layer of the model is gone") from None
        for place, index in enumerate(places):
            # Only what changes.
            if bool(manager.getLayerMute(index)) != (place != number):
                manager.setLayerMute(index, place != number)
        # New keys go into the active layer.
        manager.setLayerActiveNodes(places[number], _array(self.runtime, self.nodes))
        if any(bool(manager.getLayerMute(index)) != (place != number) for place, index in enumerate(places)):
            raise LayerError("3ds Max did not switch the animation layers")

    def end_frame(self, number: int) -> int:
        return self._frames(self.layers[number].seconds)

    def is_on(self, number: int) -> bool:
        index = scene_layers(self.runtime).index(self.layers[number].layer) + 1
        return not bool(self.runtime.AnimLayerManager.getLayerMute(index))

    def remember(self, nodes: Iterable[Any]) -> None:
        """Note the layers on *nodes*, for :func:`rigs_in_scene`."""
        # The number tells this model from another whose layers got the same names after these were deleted.
        text = json.dumps([uuid.uuid4().hex, [list(known) for known in self.layers]])
        # User properties are lines of text that 3ds Max reads as numbers where it can.
        coded = "v1_" + base64.urlsafe_b64encode(text.encode("ascii")).decode("ascii").rstrip("=")
        for node in nodes:
            self.runtime.setUserProp(node, _LAYERS_PROP, coded)

    def _frames(self, seconds: float) -> int:
        return max(1, int(round(seconds * float(self.runtime.frameRate))))

    def _find(self, layer: str) -> List[Tuple[int, int]]:
        """How often each controller has *layer*, and its index there."""
        text = str(self.runtime.MeshyLayers_find(_array(self.runtime, self.nodes), layer))
        numbers = [int(number) for number in text.split()]
        if len(numbers) != 2 * _TRACKS * len(self.nodes):
            raise LayerError("the animation layers of the bones could not be read")
        return list(zip(numbers[::2], numbers[1::2]))

    def _add_layer(self, layer: str) -> int:
        """Add *layer* once to every bone and return its index there."""
        manager = self.runtime.AnimLayerManager
        manager.addLayer(layer, _array(self.runtime, top_nodes(self.nodes)), True)
        found = self._find(layer)
        if any(copies > 1 for copies, _index in found):
            # Start again, one bone at a time from the top down.
            self._remove_layer(layer)
            found = self._find(layer)
        places = {int(node.handle): place * _TRACKS for place, node in enumerate(self.nodes)}
        for node in self._from_the_top():
            place = places[int(node.handle)]
            if not all(copies for copies, _index in found[place : place + _TRACKS]):
                manager.addLayer(layer, _array(self.runtime, [node]), True)
                found = self._find(layer)
        indexes = {index for _copies, index in found}
        if any(copies != 1 for copies, _index in found) or len(indexes) != 1:
            raise LayerError("3ds Max did not add the animation layer once to every bone")
        return indexes.pop()

    def _from_the_top(self) -> List[Any]:
        children = defaultdict(list)
        for node in self.nodes:
            children[None if node.parent is None else int(node.parent.handle)].append(node)
        ordered = top_nodes(self.nodes)
        for node in ordered:  # Grows while it is read.
            ordered.extend(children[int(node.handle)])
        return ordered

    def _remove_layer(self, layer: str) -> None:
        """Take *layer* off the bones, however often they have it. Fails quietly: the callers check or give up."""
        manager, nodes = self.runtime.AnimLayerManager, _array(self.runtime, self.nodes)
        with contextlib.suppress(Exception):
            for _copy in self.nodes:
                if layer not in scene_layers(self.runtime) or not any(copies for copies, _index in self._find(layer)):
                    break
                manager.deleteLayerNodes(scene_layers(self.runtime).index(layer) + 1, nodes)
            if layer in scene_layers(self.runtime):  # No node has it any more.
                manager.deleteLayer(scene_layers(self.runtime).index(layer) + 1)


def add_animations(
    rig: LayeredRig,
    takes: Iterable[Tuple[Any, str]],
    load: Callable[[str], List[Any]],
    failed: Callable[[Exception], None],
) -> None:
    """Add a layer to *rig* for every take that can be brought in, and switch the first one on.

    *takes* gives each take (``name``, ``start``, ``stop``) with a file that
    holds only it. *load* imports such a file and returns the new nodes.
    *failed* hears of each try that did not work; ``rig.layers`` holds what
    did, and ``rig.partial`` counts those that change more than nodes, such as
    the shape of a face: that part is not in the layer.
    """
    for take, path in takes:
        for bones_only in (True, False):
            # Without the meshes a take loads faster. The file as it is remains the second try.
            loaded: List[Any] = []
            copy: Optional[str] = None
            try:
                copy = animation_copy(path, bones_only=bones_only, start=take.start)
                if copy is None:
                    continue
                moments, more = movement(copy).moments, movement(path).more
                if more and not moments:
                    raise LayerError("the animation moves no nodes, and a layer holds nothing else")
                loaded = load(copy)
                rig.add(take.name, take.stop - take.start, loaded, moments)
                rig.partial += more
                break
            except Exception as exc:  # noqa: BLE001 - pymxs raises host-specific errors
                failed(exc)
            finally:
                delete_nodes(rig.runtime, loaded)
                if copy not in (None, path):
                    with contextlib.suppress(OSError):  # It goes with its folder.
                        os.unlink(copy)
    if rig.layers:
        rig.show(0)


def _size(numbers: Sequence[float]) -> float:
    """The longest side of the box around the bones."""
    return max(max(numbers[axis::12]) - min(numbers[axis::12]) for axis in (9, 10, 11)) or 1.0


def _same_pose(got: Sequence[float], wanted: Sequence[float], size: float) -> bool:
    if len(got) != len(wanted) or not all(map(math.isfinite, got)):
        return False
    for start in range(0, len(wanted), 12):
        axes = max(max(map(abs, wanted[start : start + 9])), 1e-6)
        for place in range(start, start + 12):
            if abs(got[place] - wanted[place]) > _TOLERANCE * (axes if place < start + 9 else size):
                return False
    return True


# ── models already in the scene ────────────────────────────────────────────


def rigs_in_scene(runtime: Any) -> List[LayeredRig]:
    """The models in the scene that came with several animations, without the layers a user has since deleted."""
    models: Dict[str, List[Any]] = defaultdict(list)
    for node in runtime.objects:
        coded = str(runtime.getUserProp(node, _LAYERS_PROP) or "")
        if coded.startswith("v1_"):
            models[coded].append(node)
    in_scene, rigs = set(scene_layers(runtime)), []
    for coded, nodes in models.items():
        with contextlib.suppress(ValueError, TypeError):  # Someone edited the property.
            text = base64.urlsafe_b64decode(coded[3:] + "=" * (-len(coded[3:]) % 4))
            _number, entries = json.loads(text)
            layers = [AnimationLayer(*entry) for entry in entries]
            rig = LayeredRig(runtime, nodes, layers)
            # Once a layer is gone, another model may have one of that name.
            own = in_scene.intersection(str(runtime.MeshyLayers_names(_array(runtime, rig.nodes))).split("\n"))
            rig.layers = [known for known in layers if known.layer in own]
            if rig.nodes and rig.layers:
                rigs.append(rig)
    return rigs


# ── cleaning up ────────────────────────────────────────────────────────────


def delete_nodes(runtime: Any, nodes: Iterable[Any]) -> None:
    for node in list(nodes):
        for _try in range(2):
            with contextlib.suppress(Exception):
                if runtime.isValidNode(node):  # Deleting one node may take others along.
                    runtime.delete(node)
                break


def remove_new_layers(runtime: Any, before: Sequence[str], nodes: Sequence[Any]) -> None:
    """Take the layers off *nodes* that the scene did not have *before*. Call it before deleting the nodes."""
    rig = LayeredRig(runtime, nodes)
    for layer in reversed(scene_layers(runtime)):
        if layer not in before and layer != BASE_LAYER:
            rig._remove_layer(layer)


# ── a copy of the file with less in it ─────────────────────────────────────

_MAGIC = b"Kaydara FBX Binary  \x00\x1a\x00"
_FOOTER_END = b"\xf8\x5a\x8c\x6a\xde\xf5\xd9\x7e\xec\xe9\x0c\xe3\x75\x8f\x29\x0b"
#: What a skeleton does without.
_MESH_PARTS = {
    b"Geometry",
    b"Material",
    b"Texture",
    b"Video",
    b"Deformer",
    b"Pose",
    b"LayeredTexture",
    b"Implementation",
}


class _Record(NamedTuple):
    name: bytes
    count: int
    #: Offsets of the properties, the nodes below, and the end.
    props: int
    children: int
    end: int


#: A take called "Take".
_TAKE_NAME = b"Take\x00\x01AnimStack"

#: A change to one record: ``None`` leaves it out, otherwise its properties and how to change each record below.
_Change = Callable[["_Record"], Optional[Tuple[bytes, Optional[Callable]]]]


def animation_copy(source: str, *, bones_only: bool, start: float) -> Optional[str]:
    """Write a copy of the FBX file *source*, which holds one take, with that take starting at time zero.

    *start* is when it starts in *source*, in seconds. The file itself may not
    say, since some say it only in the list of takes, which a copy may lack.

    With *bones_only* the copy has no meshes, skins, materials or textures;
    ``None`` when that would lose a movement, since a mesh that is not skinned
    moves by itself, and one with something below it carries that along. A take
    without a name gets one, since 3ds Max would leave out its animation.
    Returns the path of the copy, or *source* when nothing has to change.
    """
    with open(source, "rb") as handle, contextlib.closing(
        mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
    ) as data:
        fbx = _Fbx(data)
        dropped, by = fbx.mesh_objects() if bones_only else set(), round(start * fbx.second)
        if dropped is None:
            return None
        if not dropped and not by and not any(map(fbx.is_nameless_take, fbx.objects)):
            return source
        target = source + (".bones.fbx" if bones_only else ".zero.fbx")
        with open(target, "wb") as out:
            fbx.write(out, dropped, by)
    return target


class Movement(NamedTuple):
    #: Seconds at which the nodes that move are somewhere else than at the first of them; empty when none moves.
    moments: List[float]
    #: Whether something else changes, such as the weight of a morph target.
    more: bool


def movement(source: str) -> Movement:
    """What the animation curves of the FBX file *source* change."""
    with open(source, "rb") as handle, contextlib.closing(
        mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
    ) as data:
        return _Fbx(data).movement()


#: A pose is read at no more moments than this for each animation.
_MAX_MOMENTS = 16
#: Bits in the mode of a key: a cubic curve starts here, and its slopes come from the tension instead of the file.
_CUBIC, _TENSION = 0x8, 0x200


class _Curve:
    """The keys of one animation curve, and how far each is from the first."""

    def __init__(self, arrays: Dict[bytes, Sequence[Any]], turns: bool) -> None:
        self.times, values = arrays.get(b"KeyTime", ()), arrays.get(b"KeyValueFloat", ())
        #: A moment at which the curve is away from its first value, if there is one.
        self.moment: Optional[float] = None
        if not self.times or len(self.times) != len(values):
            return  # A curve without keys changes nothing.
        first = values[0]
        # Whole turns end where they began.
        self.off = [abs((v - first + 180) % 360 - 180) if turns else abs(v - first) for v in values]
        least = max(1e-4 * max(1.0, *map(abs, values)), 0.01 if turns else 0.0)
        #: Whether that is between two keys, because the keys themselves show nothing.
        self.between = False
        self.most = max(self.off)
        if self.most > least:
            self.moment = self.times[self.off.index(self.most)]
            return
        steps = [abs(b - a) for a, b in zip(values, values[1:])]
        place = steps.index(max(steps)) if steps and max(steps) > least else self._swing(arrays)
        if place is not None:
            start, end = self.times[place], self.times[place + 1]
            # Not where one, two or three turns are whole again.
            self.moment = start + (end - start) * 0.37
            self.between = True

    def _swing(self, arrays: Dict[bytes, Sequence[Any]]) -> Optional[int]:
        """The key after which the curve leaves the value that it has at that key and the next."""
        numbers, modes = arrays.get(b"KeyAttrDataFloat", ()), arrays.get(b"KeyAttrFlags", ())
        repeats = arrays.get(b"KeyAttrRefCount", ()) or (1,) * len(modes)
        key = 0
        for place, (mode, times) in enumerate(zip(modes, repeats)):
            slopes = numbers[4 * place : 4 * place + 2]
            if mode & _CUBIC and not mode & _TENSION and any(abs(slope) > 1e-4 for slope in slopes):
                return key if key + 1 < len(self.times) else None
            key += times
        return None

    def shows_at(self, moment: float) -> bool:
        """Whether the curve is surely well away from its first value at *moment*."""
        if self.between:
            return self.moment == moment
        after = bisect.bisect_left(self.times, moment)
        if after == len(self.times):
            return self.off[-1] * 2 >= self.most
        around = self.off[after : after + 1] if self.times[after] == moment else self.off[max(after - 1, 0) : after + 1]
        return min(around) * 2 >= self.most


class _Fbx:
    """A binary FBX file. Records name the offset they end at, so a change moves everything after it."""

    def __init__(self, data: Any) -> None:
        if data[: len(_MAGIC)] != _MAGIC:
            raise LayerError("the file is not a binary FBX")
        self.data = data
        version = struct.unpack_from("<I", data, len(_MAGIC))[0]
        self.header = struct.Struct("<QQQB" if version >= 7500 else "<IIIB")
        self.roots = list(self.records(len(_MAGIC) + 4, len(data)))
        self.second = self._second(version)
        self.objects = [record for root in self._root(b"Objects") for record in self._below(root)]
        self.links = [self._values(record)[1:3] for root in self._root(b"Connections") for record in self._below(root)]

    def records(self, start: int, end: int) -> Iterator[_Record]:
        while start < end:
            stop, count, length, name_length = self.header.unpack_from(self.data, start)
            if not stop:
                return
            props = start + self.header.size + name_length
            if not props + length <= stop <= end:
                raise LayerError("the FBX file is damaged")
            yield _Record(self.data[props - name_length : props], count, props, props + length, stop)
            start = stop

    def _root(self, name: bytes) -> List[_Record]:
        return [root for root in self.roots if root.name == name]

    def _below(self, record: _Record) -> Iterator[_Record]:
        return self.records(record.children, record.end)

    def _values(self, record: _Record, most: int = 5) -> List[Any]:
        """The first properties: numbers and byte strings, up to the first array."""
        values: List[Any] = []
        at = record.props
        while at < record.children and len(values) < most:
            kind, at = chr(self.data[at]), at + 1
            if kind in "SR":
                length = struct.unpack_from("<I", self.data, at)[0]
                values.append(self.data[at + 4 : at + 4 + length])
                at += 4 + length
            elif kind in "YCIFDL":
                layout = {"Y": "<h", "C": "<b", "I": "<i", "F": "<f", "D": "<d", "L": "<q"}[kind]
                values.append(struct.unpack_from(layout, self.data, at)[0])
                at += struct.calcsize(layout)
            else:
                break
        return values

    def is_nameless_take(self, record: _Record) -> bool:
        return record.name == b"AnimationStack" and not self._values(record, 2)[1].partition(b"\0")[0].strip()

    def mesh_objects(self) -> Optional[Set[int]]:
        """The objects a skeleton does without, or ``None`` when a mesh matters to the movement."""
        kinds, meshes, attributes = {}, set(), set()
        for record in self.objects:
            object_id, _name, kind = (self._values(record, 3) + [b"", b""])[:3]
            kinds[object_id] = (record.name, kind)
            if record.name == b"Model" and kind == b"Mesh":
                meshes.add(object_id)
            elif record.name == b"NodeAttribute":
                attributes.add(object_id)
        skins = {child_id for child_id, (name, kind) in kinds.items() if name == b"Deformer" and kind == b"Skin"}
        skinned = {parent for child, parent in self.links if child in skins}
        for mesh in meshes:
            shapes = {
                child for child, parent in self.links if parent == mesh and kinds.get(child, (b"",))[0] == b"Geometry"
            }
            children = any(parent == mesh and kinds.get(child, (b"",))[0] == b"Model" for child, parent in self.links)
            if children or not shapes or not shapes <= skinned:
                return None
        parts = {object_id for object_id, (name, _kind) in kinds.items() if name in _MESH_PARTS}
        return parts | meshes | {child for child, parent in self.links if child in attributes and parent in meshes}

    def _second(self, version: int) -> int:
        """Units of time in a second."""
        revision, definition = 0, None
        for root in self._root(b"FBXHeaderExtension"):
            for record in self._below(root):
                if record.name == b"FBXHeaderVersion":
                    revision = (self._values(record) or [0])[0]
                elif record.name == b"OtherFlags":
                    definition = next(
                        (self._values(flag) for flag in self._below(record) if flag.name == b"TCDefinition"), definition
                    )
        # Headers before revision 1004 do not have the definition.
        old = definition == [127] if definition is not None and revision >= 1004 else version < 8000
        return 46186158000 if old else 141120000

    def movement(self) -> Movement:
        kinds = {self._values(record, 1)[0]: record for record in self.objects}
        targets, curves = defaultdict(list), []
        for root in self._root(b"Connections"):
            for record in self._below(root):
                values = self._values(record)
                if len(values) == 4 and values[1] in kinds and values[2] in kinds:
                    child, parent = kinds[values[1]], kinds[values[2]]
                    if child.name == b"AnimationCurveNode":
                        targets[values[1]].append(values[3] if parent.name == b"Model" else b"")
                    elif child.name == b"AnimationCurve":
                        curves.append((child, values[2]))
        moving, more = [], False
        for record, curve_node in curves:
            for prop in targets[curve_node]:
                arrays = {
                    below.name: _numbers(self.data[below.props : below.children])
                    for below in self._below(record)
                    if below.name.startswith(b"Key") and self.data[below.props : below.props + 1] in _ARRAYS
                }
                curve = _Curve(arrays, prop == b"Lcl Rotation")
                if curve.moment is None:
                    continue
                if prop in (b"Lcl Translation", b"Lcl Rotation", b"Lcl Scaling"):
                    moving.append(curve)
                else:
                    more = True
        moments: List[float] = []
        for curve in moving:
            if len(moments) < _MAX_MOMENTS and not any(map(curve.shows_at, moments)):
                moments.append(curve.moment)
        if moving:
            moments.append(min(curve.times[0] for curve in moving))
        return Movement(sorted({moment / self.second for moment in moments}), more)

    def write(self, out: Any, dropped: Set[int], start: int) -> None:
        gone = Counter(record.name for record in self.objects if self._values(record, 1)[0] in dropped)

        def as_it_is(record: _Record) -> Tuple[bytes, Any]:
            return self.data[record.props : record.children], as_it_is

        def an_object(record: _Record) -> Optional[Tuple[bytes, Any]]:
            if self._values(record, 1)[0] in dropped:
                return None
            shift = {b"AnimationCurve": keys, b"AnimationStack": times}.get(record.name) if start else None
            props = as_it_is(record)[0]
            if self.is_nameless_take(record):
                # The number of the object, its name, and its kind.
                old = 9 + 5 + struct.unpack_from("<I", props, 10)[0]
                props = props[:9] + b"S" + struct.pack("<I", len(_TAKE_NAME)) + _TAKE_NAME + props[old:]
            return props, shift or as_it_is

        def keys(record: _Record) -> Tuple[bytes, Any]:
            props = as_it_is(record)[0]
            return (_earlier(props, start) if record.name == b"KeyTime" else props), as_it_is

        def times(record: _Record) -> Tuple[bytes, Any]:
            props, values = as_it_is(record)[0], self._values(record)
            if record.name == b"P" and len(values) == 5 and isinstance(values[4], int):
                props = props[:-8] + struct.pack("<q", values[4] - start)
            return props, times

        def a_link(record: _Record) -> Optional[Tuple[bytes, Any]]:
            return None if dropped.intersection(self._values(record)[1:3]) else as_it_is(record)

        def definition(record: _Record) -> Tuple[bytes, Any]:
            if record.name == b"ObjectType":
                fewer = gone[self._values(record, 1)[0]]
                return as_it_is(record)[0], lambda below: count(below, fewer)
            return count(record, sum(gone.values()))

        def count(record: _Record, fewer: int) -> Tuple[bytes, Any]:
            if record.name == b"Count" and fewer:
                return b"I" + struct.pack("<i", max(self._values(record)[0] - fewer, 0)), as_it_is
            return as_it_is(record)

        def settings(record: _Record) -> Tuple[bytes, Any]:
            props, values = as_it_is(record)[0], self._values(record)
            if record.name == b"P" and values[0] in (b"TimeSpanStart", b"TimeSpanStop") and isinstance(values[-1], int):
                props = props[:-8] + struct.pack("<q", values[-1] - start)
            return props, settings

        changes = {
            b"Objects": an_object,
            b"Connections": a_link,
            b"Definitions": definition,
            b"GlobalSettings": settings,
        }
        out.write(self.data[: len(_MAGIC) + 4])
        for root in self.roots:
            # A list of takes would still have the old times.
            below = (lambda _record: None) if root.name == b"Takes" else changes.get(root.name, as_it_is)
            self._emit(out, root, self.data[root.props : root.children], below)
        out.write(bytes(self.header.size))
        self._footer(out)

    def _emit(self, out: Any, record: _Record, props: bytes, change: _Change) -> None:
        start = out.tell()
        out.write(bytes(self.header.size) + record.name + props)
        for below in self._below(record):
            changed = change(below)
            if changed is not None:
                self._emit(out, below, *changed)
        if record.children < record.end:
            out.write(bytes(self.header.size))
        end = out.tell()
        out.seek(start)
        out.write(self.header.pack(end, record.count, len(props), len(record.name)))
        out.seek(end)

    def _footer(self, out: Any) -> None:
        """The zeros in the footer keep the version after them at the same place in a block of 16 bytes."""
        begin = (self.roots[-1].end if self.roots else len(_MAGIC) + 4) + self.header.size
        footer, tail = self.data[begin:], 4 + 120 + len(_FOOTER_END)
        if footer.endswith(_FOOTER_END) and len(footer) >= 16 + tail:
            out.write(footer[:16])
            out.write(bytes((len(self.data) - tail - out.tell()) % 16) + footer[-tail:])
        else:
            out.write(footer)


#: The kinds of number array, and how struct calls them.
_ARRAYS = {b"l": "q", b"i": "i", b"f": "f", b"d": "d"}


def _numbers(props: bytes) -> Tuple[Any, ...]:
    """The numbers of a property that holds an array."""
    if props[:1] not in _ARRAYS or len(props) < 13:
        raise LayerError("the FBX file is damaged")
    count, encoding, size = struct.unpack_from("<III", props, 1)
    layout = "<{}{}".format(count, _ARRAYS[props[:1]])
    data = props[13 : 13 + size]
    if encoding:
        data = zlib.decompressobj().decompress(data, struct.calcsize(layout) + 1)
    if len(data) != struct.calcsize(layout):
        raise LayerError("the FBX file is damaged")
    return struct.unpack(layout, data)


def _earlier(props: bytes, by: int) -> bytes:
    """A property that holds an array of times, with *by* taken off each."""
    times = _numbers(props)
    data = zlib.compress(struct.pack("<{}q".format(len(times)), *(time - by for time in times)))
    return b"l" + struct.pack("<III", len(times), 1, len(data)) + data
