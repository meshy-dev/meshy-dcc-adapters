"""A stand-in 3ds Max with animation layers, as measured in 3ds Max 2027.

- A layer's name, switch and weight belong to the scene and are shared by all nodes that have it.
- The first layer of every node is called "Base Layer".
- ``addLayer`` works its way down from every node it is given that lacks the layer, so passing a whole skeleton gives
  a bone as many copies as it has ancestors in the list, itself included. Passing the top nodes gives every bone one.
- ``sceneMaterials`` keeps the material of a deleted node until it is updated.
- The importer reads the last take of the file it is given, and leaves names alone that the scene already has.

- ``deleteLayerNodes`` takes the layer off each node it is given, and it is gone from the scene once no node has it.
  Deleting the nodes themselves leaves it in the scene.

- When it takes off the first layer above the base and others follow, bones are left with one of those twice and the
  last not at all; not all bones, so the others still follow it. ``deleteLayer``, which takes a layer off every node there is, does not do that.

Not measured, so a guess: ``deleteLayerNodes`` takes off one copy at a time.
"""

from __future__ import annotations

import copy
import struct
import types
import zlib

from test_fbx_upright import IDENTITY, NEW_SECOND, SECOND, Model, Node, _Max, _times

from meshy_dcc_3dsmax._animation_layers import _Fbx

BASE = "Base Layer"


def read_models(path, animated=True):
    """The model records of a file with the keys the take that 3ds Max reads has for them: name, kind, skinned, keys."""
    with open(path, "rb") as handle:
        fbx = _Fbx(handle.read())
    values = {fbx._values(record, 1)[0]: record for record in fbx.objects}
    said = fbx.data[:300].partition(b"TCDefinition")[2][:2]
    new_clock = said != b"I\x7f" if said else fbx.data[24] >= 0x1F  # From FBX 8000 on.
    second = NEW_SECOND if new_clock else SECOND
    links = [fbx._values(record) for root in fbx._root(b"Connections") for record in fbx._below(root)]
    stacks = [object_id for object_id, record in values.items() if record.name == b"AnimationStack"]
    # A take without a name comes in without its animation. Without animation, the last one with a name gives the pose.
    named = [stack for stack in stacks if fbx._values(values[stack], 2)[1].split(b"\0")[0].strip()]
    if animated:
        named = [stack for stack in named if stack == stacks[-1]]

    def below(parent, name, prop=None):
        found = [link[1] for link in links if link[2] == parent and (prop is None or link[3:] == [prop])]
        return [child for child in found if child in values and values[child].name == name]

    def array(record):
        count, _encoding, size = struct.unpack_from("<III", fbx.data, record.props + 1)
        data = zlib.decompress(fbx.data[record.props + 13 : record.props + 13 + size])
        return struct.unpack("<{}{}".format(count, {"l": "q"}.get(chr(fbx.data[record.props]), chr(fbx.data[record.props]))), data)

    models = {}
    for object_id, record in values.items():
        if record.name != b"Model":
            continue
        _id, name, kind = fbx._values(record, 3)
        shapes = below(object_id, b"Geometry")
        keys = []
        for layer in below(named[-1], b"AnimationLayer") if named else ():
            for node in set(below(layer, b"AnimationCurveNode")) & set(below(object_id, b"AnimationCurveNode", b"Lcl Rotation")):
                tracks = []
                for axis in (b"d|X", b"d|Y", b"d|Z"):
                    curve = {r.name: array(r) for r in fbx._below(values[below(node, b"AnimationCurve", axis)[0]]) if r.name.startswith(b"KeyT") or r.name == b"KeyValueFloat"}
                    tracks.append(curve[b"KeyValueFloat"])
                keys = list(zip([time * 30 // second for time in curve[b"KeyTime"]], zip(*tracks)))
        name = name.split(b"\0")[0].decode()
        models[name] = dict(kind=kind.decode(), skinned=any(below(shape, b"Deformer") for shape in shapes), keys=keys)
    return models, len(stacks)


class Controller:
    """What a node does with one track: position (a vector), rotation (a matrix) or scale (a vector)."""

    def __init__(self, at):
        self.at = at


NEUTRAL = [(0.0, 0.0, 0.0), IDENTITY, (1.0, 1.0, 1.0)]


class LayerNode(Node):
    """A node with either its own controllers, or a list of (layer, controller) for each track."""

    def __init__(self, *args):
        super().__init__(*args)
        self.layers, self.modifiers, self.user, self.moved = None, [], {}, None

    def own(self, track):
        node = copy.copy(self)
        node.layers = None

        def at(frame):
            if track == 2:
                return node.model.s
            if track == 0:
                place = node.moved or node.model.t
                return _times([place], node.turn)[0] if node.parent is None and not node.moved else place
            still = copy.copy(node.model)
            still.s, still.take_scale = (1, 1, 1), None
            plain = copy.copy(node)
            plain.model = still
            rows = Node._local(plain, frame)
            return _times(rows, node.turn) if node.parent is None or node.moved else rows

        return Controller(at)

    def track(self, track, frame):
        if self.layers is None:
            return self.own(track).at(frame)
        total = NEUTRAL[track]
        for name, controller in self.layers[track]:
            if self.runtime.AnimLayerManager.muted.get(name):
                continue
            value = controller.at(frame) if controller else NEUTRAL[track]
            if track == 0:
                total = tuple(a + b for a, b in zip(total, value))
            elif track == 1:
                total = _times(total, value)
            else:
                total = tuple(a * b for a, b in zip(total, value))
        return total

    def world(self, frame):
        position, rotation, scale = (self.track(track, frame) for track in range(3))
        linear = [tuple(v * scale[i] for v in row) for i, row in enumerate(rotation)]
        if self.parent is None or not hasattr(self.parent, "world"):
            return linear + [position]
        parent = self.parent.world(frame)
        moved = _times([position], parent[:3])[0]
        return _times(linear, parent[:3]) + [tuple(a + b for a, b in zip(moved, parent[3]))]

    @property
    def pos(self):
        return self.track(0, self.runtime.now)

    @pos.setter
    def pos(self, value):
        assert self.layers is None, "this would write into the active layer"
        self.moved = (value.x, value.y, value.z)


class Manager:
    def __init__(self, runtime):
        self.runtime, self.order, self.muted, self.active = runtime, [], {}, {}
        self.weird = lambda *_: False  # Another way for addLayer to behave: does the whole call when it returns true.

    def names(self):
        return list(self.order)

    def getLayerCount(self):  # noqa: N802 - pymxs naming.
        return len(self.names())

    def getLayerName(self, index):  # noqa: N802 - pymxs naming.
        return self._name(index)

    def _name(self, index):
        assert index >= 1
        return self.names()[index - 1]

    def enableLayers(self, nodes, pos, rot, scale):  # noqa: N802 - pymxs naming.
        assert pos and rot and scale
        for node in nodes:
            if node.layers is None:
                own = [node.own(track) for track in range(3)]
                node.layers = [[(BASE, controller)] for controller in own]
        self._know(BASE)

    def _used(self, name):
        return any(name == known for node in self.runtime.objects for known, _ in (getattr(node, "layers", None) or [[]])[0])

    def _know(self, name):
        if name not in self.order:
            self.order.append(name)
            self.muted.pop(name, None)

    def give(self, node, name):
        for track in node.layers:
            track.append((name, None))

    def addLayer(self, name, nodes, _same_type):  # noqa: N802 - pymxs naming.
        assert name
        if self.weird(self, name, nodes):
            if self._used(name):
                self._know(name)
            return
        self._know(name)
        lacking = [node for node in nodes if all(known != name for known, _ in node.layers[0])]
        for node in lacking:
            for other in self.runtime.objects:
                at = other
                while at is not None and at is not node:
                    at = getattr(at, "parent", None)
                if at is node and getattr(other, "layers", None):
                    self.give(other, name)
        for node in nodes:
            self.active[node.handle] = name

    def deleteLayerNodes(self, index, nodes):  # noqa: N802 - pymxs naming.
        name = self._name(index)
        assert name != BASE
        for node in nodes:
            for track in node.layers or ():
                place = next((i for i, (known, _) in enumerate(track) if known == name), None)
                if place is not None:
                    del track[place]
                    if place == 1 and len(track) > 2 and node.parent is not None:
                        track[-1] = (track[1][0], None)
        if not self._used(name):
            self.order.remove(name)

    def deleteLayer(self, index):  # noqa: N802 - pymxs naming.
        name = self._name(index)
        assert name != BASE
        for node in self.runtime.objects:
            for track in getattr(node, "layers", None) or ():
                track[:] = [entry for entry in track if entry[0] != name]
        self.order.remove(name)

    def setLayerMute(self, index, muted):  # noqa: N802 - pymxs naming.
        assert self._name(index) != BASE, "that would switch it off for the user's nodes too"
        self.muted[self._name(index)] = muted

    def getLayerMute(self, index):  # noqa: N802 - pymxs naming.
        return self.muted.get(self._name(index), False)

    def setLayerActiveNodes(self, index, nodes):  # noqa: N802 - pymxs naming.
        for node in nodes:
            self.active[node.handle] = self._name(index)


class Collections:
    """``LayerManager``: scene layers, which have nothing to do with animation."""

    def __init__(self):
        self.known = {}

    def getLayerFromName(self, name):  # noqa: N802 - pymxs naming.
        return self.known.get(name)

    def newLayerFromName(self, name):  # noqa: N802 - pymxs naming.
        self.known[name] = types.SimpleNamespace(name=name, nodes=[], addNode=lambda node: self.known[name].nodes.append(node))
        return self.known[name]

    def deleteLayerByName(self, name):  # noqa: N802 - pymxs naming.
        return self.known.pop(name, None) is not None


class LayerMax(_Max):
    """Counts what is asked of it, and fails at the call number ``fail_at``."""

    def __init__(self):
        super().__init__()
        self.AnimLayerManager, self.LayerManager = Manager(self), Collections()
        self.known, self.imported, self.calls, self.fail_at = {}, [], [], None
        self.sceneMaterials = ["the user's"]
        self.quietly_static = lambda path: False  # Whether the importer drops the animation of this file.
        for target, names in (
            (self, ("execute", "importFile", "delete", "setUserProp", "select", "classOf")),
            (self.AnimLayerManager, ("enableLayers", "addLayer", "setLayerMute", "setLayerActiveNodes", "getLayerCount")),
        ):
            for name in names:
                setattr(target, name, self.counted(name, getattr(target, name)))
        self.user_box()

    def counted(self, name, function):
        def call(*args, **kwargs):
            self.calls.append(name)
            if len(self.calls) == self.fail_at:
                raise RuntimeError("-- Runtime error in {} while importing Walk".format(name))
            return function(*args, **kwargs)

        return call

    def user_box(self):
        """The user's box is animated in two layers, and one is switched off."""
        box = LayerNode(self, Model("user_box", kind="Mesh", t=(5, 6, 7)), 1, None, None, IDENTITY)
        self.objects, self.selection = [box], [box]
        manager = self.AnimLayerManager
        box.layers = [[(BASE, box.own(track)), ("Walk", None), ("Off", None)] for track in range(3)]
        manager.order, manager.muted, manager.active = [BASE, "Walk", "Off"], {"Off": True}, {1: "Walk"}
        return box

    def state(self):
        """Everything of the user's that an import must leave alone."""
        manager = self.AnimLayerManager
        box = self.objects[0]
        return dict(
            nodes=[node.name for node in self.objects],
            box=box.world(0) + box.world(9),
            box_layers=[[name for name, _ in track] for track in box.layers],
            layers=manager.names(),
            muted={name: manager.muted.get(name, False) for name in manager.names()},
            active={1: manager.active[1]},
            selection=[node.name for node in self.selection],
            settings={key: value for key, value in self.params.items() if key != "ConvertUnit"},
            automatic=self.automatic,
            time=(self.sliderTime, self.frameRate, self.animationRange.start, self.animationRange.end),
            collections=list(self.LayerManager.known),
            materials=list(self.sceneMaterials),
        )

    # ── what pymxs offers ──

    def Array(self, *items):  # noqa: N802 - pymxs naming.
        return list(items)

    def getDir(self, _which):  # noqa: N802 - pymxs naming.
        return self.images

    def setUserProp(self, node, key, value):  # noqa: N802 - pymxs naming.
        assert "\n" not in value and "=" not in value
        node.user[key] = value

    def getUserProp(self, node, key):  # noqa: N802 - pymxs naming.
        return node.user.get(key)

    def getNodeByName(self, name):  # noqa: N802 - pymxs naming.
        return next((node for node in self.objects if node.name == name), None)

    def isValidNode(self, node):  # noqa: N802 - pymxs naming.
        return node in self.objects

    def updateSceneMaterialLib(self):  # noqa: N802 - pymxs naming.
        used = [node.material for node in self.objects]
        self.sceneMaterials = [known for known in self.sceneMaterials if known == "the user's" or known in used]

    def delete(self, node):
        self.objects.remove(node)
        for other in self.objects:
            if other.parent is node:
                other.parent = None
        self.selection = [other for other in self.selection if other is not node]

    def execute(self, code):
        if "fn MeshyLayers_find" in code:
            for name in ("find", "names", "playing", "zero", "write", "pose"):
                setattr(self, "MeshyLayers_" + name, self.counted(name, getattr(self, "_" + name)))
            return None
        return super().execute(code)

    def _find(self, nodes, wanted):
        numbers = []
        for node in nodes:
            for track in node.layers or [[]] * 3:
                places = [i for i, (name, _) in enumerate(track, 1) if name.casefold() == wanted.casefold()]
                numbers += [len(places), (places or [0])[0]]
        return " ".join(map(str, numbers)) + " "

    def _names(self, nodes):
        return "".join(name + "\n" for name in dict.fromkeys(name for node in nodes for name, _ in (node.layers or [[]])[0]))

    def _playing(self, nodes, wanted):
        muted = self.AnimLayerManager.muted
        tracks = [[name for name, _ in track] for node in nodes for track in node.layers or [[]] * 3]
        return sum(track.count(wanted) == 1 and not muted.get(wanted) for track in tracks)

    def _zero(self, nodes, index):
        for node in nodes:
            for track in node.layers:
                track[index - 1] = (track[index - 1][0], None)

    def _write(self, nodes, sources, index):
        assert len(nodes) == len(sources)
        for node, source in zip(nodes, sources):
            for number, track in enumerate(node.layers):
                track[index - 1] = (track[index - 1][0], source.own(number))

    def _pose(self, nodes, frame):
        return " ".join("{:.7g}".format(round(number, 6) + 0.0) for node in nodes for row in node.world(frame) for number in row)

    def importFile(self, path, *args, **kwargs):  # noqa: N802 - pymxs naming.
        found, self.takes = read_models(path, self.params["Animation"])
        self.imported.append((path, sorted(found), dict(self.params)))
        models = []
        for model in self.known["models"]:
            if model.name in found:
                model = copy.copy(model)
                keys = found[model.name]["keys"]
                model.takes = [keys] * self.takes if keys and not self.quietly_static(path) else ()
                models.append(model)
        self.models = models
        first = len(self.objects)
        result = super().importFile(path, *args, **kwargs)
        for place in range(first, len(self.objects)):
            plain = self.objects[place]
            node = LayerNode(self, plain.model, plain.handle, plain.parent, plain.take, plain.turn)
            node.still = plain.still
            if found[node.name]["kind"] == "Mesh":
                node.material = "{} of {}".format(node.name, path)
                self.sceneMaterials.append(node.material)
            node.modifiers = ["Skin"] if found[node.name]["skinned"] and self.params["Skin"] else []
            for other in self.objects[place + 1 :]:
                if other.parent is plain:
                    other.parent = node
            self.objects[place] = node
        self.selection = self.objects[first:]
        return result
