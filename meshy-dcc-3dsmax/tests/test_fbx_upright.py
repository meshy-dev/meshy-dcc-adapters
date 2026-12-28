"""FBX imports stand upright, are checked against the file, and leave the user's settings alone.

``_Max`` stands in for the 3ds Max FBX importer as measured in 3ds Max 2027:
``UpAxis`` Z turns a Y-up file upright unless the file holds several takes,
and ``UpAxis`` Y brings a Y-up file in exactly as it is stored. The importer
converts to the system unit by itself until ``ConvertUnit`` is written once;
from then on it converts to that unit, and nothing it reports tells. Loading a
preset that switches ``Automatic`` on ends that. With ``ScaleConversion`` off it
converts nothing. An import cannot be undone and empties the undo history, while
a transform set inside an undo record can.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import math
import re
import struct
import sys
import types
import zlib
from pathlib import Path

import pytest
from test_fbx_time import _double_property, _FbxWriter, _int_property, _long_property, _property_entry, _string_property

from meshy_dcc_3dsmax import _executor, _fbx_upright

SKILLS = Path(__file__).resolve().parents[1] / "src" / "meshy_dcc_3dsmax" / "skills"
SCRIPT = str(SKILLS / "3dsmax-import-to-scene" / "action_import_to_scene.py")
SECOND, NEW_SECOND = 46186158000, 141120000
IDENTITY = [(1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)]
#: Row-vector matrix that takes Y-up coordinates to Z-up ones, and its inverse.
TO_Z_UP = [(1.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, -1.0, 0.0)]
TO_Y_UP = [(1.0, 0.0, 0.0), (0.0, 0.0, -1.0), (0.0, 1.0, 0.0)]


# ── a small FBX writer ─────────────────────────────────────────────────────


class Model:
    def __init__(self, name, parent=None, kind="LimbNode", t=(0, 0, 0), r=(0, 0, 0), s=(1, 1, 1), pre=None, takes=(), take_scale=None, slope=0.0, key_flags=0x408, skinned=False, morph=()):
        self.name, self.parent, self.kind, self.pre = name, parent, kind, pre
        self.t, self.r, self.s = t, r, s
        #: One list of (frame, (rx, ry, rz)) keys per take.
        self.takes = takes
        #: The first two numbers of every key, and its mode: user-set slopes on a cubic curve unless told otherwise.
        self.slope, self.key_flags = slope, key_flags
        self.skinned = skinned  # A mesh that bones move.
        self.morph = morph  # For each take the weight of its one morph target, at frames 0 and 10.
        self.take_scale = take_scale  # A scale every take holds throughout, unlike the one at rest.


def _array(code, fmt, values):
    data = zlib.compress(struct.pack("<{}{}".format(len(values), fmt), *values))
    return code + struct.pack("<III", len(values), 1, len(data)) + data


def _write_fbx(path, models, up=1, takes=0, fps=None, names=(), version=7400, clock=None, ranges_in="AnimationStack"):
    """*clock* is the time definition in the header; every other than 127, and FBX 8 without one, counts in other units."""
    writer = _FbxWriter(wide=version >= 7500)
    second = NEW_SECOND if clock not in (None, 127) or (version >= 8000 and clock is None) else SECOND
    if clock is not None:

        def extension():
            writer.node("FBXHeaderVersion", _int_property(1004), count=1)
            writer.node("OtherFlags", children=lambda: writer.node("TCDefinition", _int_property(clock), count=1))

        writer.node("FBXHeaderExtension", children=extension)
    links, ids = [], {model.name: 100 + i for i, model in enumerate(models)}

    def vector(key, value):
        head = b"".join(_string_property(text) for text in (key, "", "", ""))
        writer.node("P", head + b"".join(_double_property(float(v)) for v in value), count=7)

    def model_node(model):
        def entries():
            vector("Lcl Translation", model.t)
            vector("Lcl Rotation", model.r)
            vector("Lcl Scaling", model.s)
            if model.pre:
                _property_entry(writer, "RotationActive", _int_property(1))
                vector("PreRotation", model.pre)

        head = _long_property(ids[model.name]) + _string_property(model.name + "\0\1Model") + _string_property(model.kind)
        writer.node("Model", head, count=3, children=lambda: writer.node("Properties70", children=entries))
        links.append(("OO", ids[model.name], ids.get(model.parent, 0), None))

    def simple(name, object_id, children=None, label="", kind=""):
        head = _long_property(object_id) + _string_property(label + "\0\1" + name) + _string_property(kind)
        writer.node(name, head, count=3, children=children)

    def span(take):
        frames = [frame for model in models if model.takes for frame, _ in model.takes[take]] or [0]
        return min(frames) * second // 30, max(frames) * second // 30

    def list_of_takes():
        for take in range(takes):
            start, stop = (_long_property(time) for time in span(take))

            def limits(both=start + stop):
                writer.node("LocalTime", both, count=2)
                writer.node("ReferenceTime", both, count=2)

            writer.node("Take", _string_property(names[take]), count=1, children=limits)

    def objects():
        for model in models:
            model_node(model)
            if model.skinned:
                shape = 500 + 10 * ids[model.name]
                simple("Geometry", shape, kind="Mesh")
                simple("Deformer", shape + 1, kind="Skin")
                links.append(("OO", shape, ids[model.name], None))
                links.append(("OO", shape + 1, shape, None))
                if model.morph:
                    simple("Deformer", shape + 2, kind="BlendShape")
                    simple("Deformer", shape + 3, kind="BlendShapeChannel")
                    links.append(("OO", shape + 2, shape, None))
                    links.append(("OO", shape + 3, shape + 2, None))
        for take in range(takes):
            start, stop = span(take)

            def limits(start=start, stop=stop):
                _property_entry(writer, "LocalStart", _long_property(start))
                _property_entry(writer, "LocalStop", _long_property(stop))

            inside = (lambda: writer.node("Properties70", children=limits)) if ranges_in == "AnimationStack" else None
            label = names[take] if names else "Take {:03d}".format(take + 1)
            simple("AnimationStack", 1000 + take, inside, label=label)
            simple("AnimationLayer", 2000 + take)
            links.append(("OO", 2000 + take, 1000 + take, None))
            for i, model in enumerate(models):
                if model.morph:
                    weights = 50000 + take * 1000 + i * 10

                    def weight(values=model.morph[take]):
                        writer.node("KeyTime", _array(b"l", "q", [0, 10 * second // 30]), count=1)
                        writer.node("KeyValueFloat", _array(b"f", "f", values), count=1)

                    simple("AnimationCurveNode", weights)
                    simple("AnimationCurve", weights + 1, weight)
                    links.append(("OO", weights, 2000 + take, None))
                    links.append(("OP", weights, 500 + 10 * ids[model.name] + 3, "DeformPercent"))
                    links.append(("OP", weights + 1, weights, "d|DeformPercent"))
                if not model.takes:
                    continue
                curves = 10000 + take * 1000 + i * 10
                simple("AnimationCurveNode", curves)
                links.append(("OO", curves, 2000 + take, None))
                links.append(("OP", curves, ids[model.name], "Lcl Rotation"))
                for axis in range(3):
                    times = [frame * second // 30 for frame, _ in model.takes[take]]
                    values = [angles[axis] for _, angles in model.takes[take]]

                    def keys(times=times, values=values, slope=model.slope, flags=model.key_flags):
                        writer.node("KeyTime", _array(b"l", "q", times), count=1)
                        writer.node("KeyValueFloat", _array(b"f", "f", values), count=1)
                        writer.node("KeyAttrFlags", _array(b"i", "i", [flags]), count=1)
                        writer.node("KeyAttrDataFloat", _array(b"f", "f", [slope, slope, 0.0, 0.0]), count=1)

                    simple("AnimationCurve", curves + 1 + axis, keys)
                    links.append(("OP", curves + 1 + axis, curves, "d|" + "XYZ"[axis]))
                if model.take_scale:
                    held = {"d|" + "XYZ"[axis]: float(v) for axis, v in enumerate(model.take_scale)}

                    def scale(held=held):
                        for key, value in held.items():
                            _property_entry(writer, key, _double_property(value))

                    simple("AnimationCurveNode", curves + 5, lambda: writer.node("Properties70", children=scale))
                    links.append(("OO", curves + 5, 2000 + take, None))
                    links.append(("OP", curves + 5, ids[model.name], "Lcl Scaling"))

    def connections():
        for kind, child, parent, prop in links:
            head = _string_property(kind) + _long_property(child) + _long_property(parent)
            writer.node("C", head + (_string_property(prop) if prop else b""), count=4 if prop else 3)

    settings = {"UpAxis": _int_property(up), "UpAxisSign": _int_property(1)}
    if fps:
        settings["TimeMode"] = _int_property({24: 11, 30: 6}[fps])
        settings.update(TimeSpanStart=_long_property(0), TimeSpanStop=_long_property(second))
    writer.node(
        "GlobalSettings",
        children=lambda: writer.node(
            "Properties70", children=lambda: [_property_entry(writer, k, v) for k, v in settings.items()]
        ),
    )
    writer.node("Objects", children=objects)
    writer.node("Connections", children=connections)
    if ranges_in == "Takes":
        writer.node("Takes", children=list_of_takes)
    writer.end_list()
    path.write_bytes(writer.bytes(version))
    return str(path)


# ── a stand-in 3ds Max (row vectors, like Matrix3) ─────────────────────────


class P3:
    def __init__(self, x, y, z):
        self.x, self.y, self.z = x, y, z


class M3:
    def __init__(self, *rows):
        self.row1, self.row2, self.row3, self.row4 = rows


def _times(a, b):
    return [tuple(sum(row[k] * b[k][c] for k in range(3)) for c in range(3)) for row in a]


def _euler(angles):
    """XYZ order: turn about X first, as row-vector matrices multiplied left to right."""
    import math

    result = IDENTITY
    for axis, angle in enumerate(angles):
        c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
        j, k = (axis + 1) % 3, (axis + 2) % 3
        turn = [list(row) for row in IDENTITY]
        turn[j][j], turn[j][k], turn[k][j], turn[k][k] = c, s, -s, c
        result = _times(result, turn)
    return result


class Node:
    def __init__(self, runtime, model, handle, parent, take, conversion):
        self.runtime, self.model, self.handle, self.parent = runtime, model, handle, parent
        self.name, self.material, self.take = model.name, None, take
        self.turn, self.origin, self.locked, self.pinned = conversion, None, False, False
        self.still = None  # The frame of the take that it stands in when it came without keys.
        #: As measured in 3ds Max 2027: every bone is a cube with a side of 1, times the scale, and shows its links only.
        self.showLinks = self.showLinksOnly = model.kind != "Mesh"
        self.boxsize = P3(1, 1, 1)

    @property
    def min(self):
        x, y, z = self.world(self.runtime.now)[3]
        return P3(x - 1, y - 1, z)

    @property
    def max(self):
        x, y, z = self.world(self.runtime.now)[3]
        return P3(x + 1, y + 1, z + 180)

    def _local(self, frame):
        model, frame = self.model, frame if self.still is None else self.still
        angles, scale = model.r, model.s
        if model.takes and self.take is not None:
            scale = model.take_scale or scale
            keys = model.takes[self.take]
            start, angles = [key for key in keys if key[0] <= max(frame, keys[0][0])][-1]
            for end, after in keys:
                if end > start and frame > start:
                    angles = [a + (b - a) * (frame - start) / (end - start) for a, b in zip(angles, after)]
                    break
        linear = _times([tuple(v * scale[i] for v in row) for i, row in enumerate(IDENTITY)], _euler(angles))
        return _times(linear, _euler(model.pre)) if model.pre else linear

    def world(self, frame):
        linear = self._local(frame)
        if self.parent is None:
            rows = linear + [self.model.t]
            return _times(rows, self.turn) if not (self.pinned and frame > 0) else rows
        parent = self.parent.world(frame)
        moved = _times([self.model.t], parent[:3])[0]
        return _times(linear, parent[:3]) + [tuple(a + b for a, b in zip(moved, parent[3]))]

    @property
    def transform(self):
        return M3(*(P3(*row) for row in self.world(self.runtime.now)))

    @transform.setter
    def transform(self, value):
        if self.locked:
            raise RuntimeError("-- Runtime error: transform is locked")
        self.runtime.writes.append((self.name, dict(self.runtime.contexts)))
        self.runtime.record(self, "turn")
        rows = [(r.x, r.y, r.z) for r in (value.row1, value.row2, value.row3)]
        size = sum(v * v for v in self.model.s) / 3.0
        local = self._local(0)
        inverse = [tuple(local[r][c] / size for r in range(3)) for c in range(3)]
        self.turn = _times(inverse, rows)


class _Range:
    """What ``animationRange`` gives: it seems to follow the scene, since writing it back later changed nothing."""

    def __init__(self, runtime):
        self._runtime = runtime

    start = property(lambda self: self._runtime._span[0])
    end = property(lambda self: self._runtime._span[1])


class _Max:
    """Just enough of ``pymxs.runtime``; the FBX settings start as another tool left them."""

    USER = {"Skin": False, "Shape": False, "Animation": False, "UpAxis": "Y", "Mode": "#merge", "ConvertUnit": "in", "ScaleConversion": True}
    UNITS = {"inches": "in", "meters": "m", "centimeters": "cm"}

    def __init__(self):
        self.objects = [types.SimpleNamespace(name="user_box", handle=1, parent=None)]
        self.selection = list(self.objects)
        self.frameRate, self.sliderTime = 30.0, 12.0
        self._span = (0, 100)
        self.units = types.SimpleNamespace(SystemType="inches", SystemScale=1.0)
        self.FBXIMP = "FBXIMP"
        self.params, self.during, self.unreadable = dict(self.USER), None, ()
        self.models, self.takes, self.up = [], 0, 1
        self.outcome, self.after_import = True, lambda nodes: None
        self.now, self.contexts, self.writes = 0, {}, []
        self.automatic, self.converted_to, self.fixed = True, None, ()
        self.save_required = False
        self.history = []
        self.last_handle = 9
        self.names, self.nameless_leaves_rest = (), False

    animationRange = property(  # noqa: N815 - pymxs naming.
        lambda self: _Range(self), lambda self, value: setattr(self, "_span", (value.start, value.end))
    )

    def Name(self, value):  # noqa: N802 - pymxs naming.
        return "#" + value

    def Interval(self, start, end):  # noqa: N802 - pymxs naming.
        return types.SimpleNamespace(start=start, end=end)

    def Point3(self, x, y, z):  # noqa: N802 - pymxs naming.
        return P3(x, y, z)

    def matrix3(self, *rows):
        return M3(*rows)

    def execute(self, code):
        name = re.fullmatch(r'FBXImporterGetParam "(\w+)"', code).group(1)
        return None if name in self.unreadable else self.params[name]

    def FBXImporterSetParam(self, name, value):  # noqa: N802 - pymxs naming.
        if name in self.fixed:
            return "unsupplied"
        if name == "LoadImportPresetFile":
            assert '<DynamicScaleConversion UIH="0" UID="0" UIG="0" UIBG="0" lbENU="Automatic" dt="Bool" v="1" />' in Path(value).read_text()
            self.automatic = True
            return True
        self.params[name] = value
        if name == "ConvertUnit":
            self.automatic = False  # For the rest of the session, and ScaleConversion still reads True.

    def setSaveRequired(self, value):  # noqa: N802 - pymxs naming.
        self.save_required = value

    def record(self, target, attribute):
        """Remember a value for undo, as 3ds Max does inside an undo record only."""
        if self.contexts.get("undo"):
            self.history.append((target, attribute, getattr(target, attribute)))

    def undo(self):
        for target, attribute, value in reversed(self.history):
            setattr(target, attribute, value)
        self.history = []

    def import_by_hand(self, unit):
        """The user imports a file from the menu; returns the unit it was converted to."""
        self.units.SystemType = unit
        self.importFile("by hand")
        return self.converted_to

    def clearSelection(self):  # noqa: N802 - pymxs naming.
        self.selection = []

    def select(self, nodes):
        self.selection = list(nodes)

    def classOf(self, thing):  # noqa: N802 - pymxs naming.
        if isinstance(thing, Node):
            return "Editable_mesh" if thing.model.kind == "Mesh" else "Dummy"
        return thing

    def superClassOf(self, thing):  # noqa: N802 - pymxs naming.
        return "GeometryClass" if self.classOf(thing) == "Editable_mesh" else "helper"

    def getClassInstances(self, _cls):  # noqa: N802 - pymxs naming.
        return []

    def importFile(self, _path, *_args, **_kwargs):  # noqa: N802 - pymxs naming.
        self.during = dict(self.params)
        stands_at = max(self.animationRange.start, 0)
        self.sliderTime, self.history = 0.0, []
        if not self.params["ScaleConversion"]:
            self.converted_to = None
        else:
            if self.automatic:
                scaled = self.units.SystemScale != 1.0
                self.params["ConvertUnit"] = "custom unit" if scaled else self.UNITS[self.units.SystemType]
            self.converted_to = self.params["ConvertUnit"]
        if isinstance(self.outcome, Exception):
            raise self.outcome
        animated = self.params["Animation"] and self.takes
        conversion = IDENTITY
        if {"Y": 1, "Z": 2}[self.params["UpAxis"]] != self.up and not (animated and self.takes > 1):
            conversion = TO_Z_UP if self.up == 1 else TO_Y_UP
        nodes = {}
        for model in self.models:
            named = [number for number in range(self.takes) if not self.names or self.names[number]]
            take = named[-1] if named else None
            if animated and self.nameless_leaves_rest and take != self.takes - 1:
                take = None
            self.last_handle += 1
            nodes[model.name] = Node(self, model, self.last_handle, nodes.get(model.parent), take, conversion)
            # As measured in 3ds Max 2027: without animation, the nodes stand as in the last take that has a name, at
            # frame 0 or at the start of the animation range when that is later; at rest when no take has a name.
            nodes[model.name].still = None if animated else stands_at
        self.objects.extend(nodes.values())
        self.selection = list(nodes.values())
        self.after_import(nodes)
        return self.outcome


@pytest.fixture
def host(monkeypatch):
    runtime = _Max()

    def context(name, attribute=None):
        @contextlib.contextmanager
        def enter(value, *_label):
            old = runtime.contexts.get(name)
            runtime.contexts[name] = value
            if attribute:
                setattr(runtime, attribute, value)
            yield
            runtime.contexts[name] = old
            if attribute:
                setattr(runtime, attribute, old or 0)

        return enter

    pymxs = types.SimpleNamespace(
        runtime=runtime, attime=context("attime", "now"), animate=context("animate"), undo=context("undo")
    )
    monkeypatch.setitem(sys.modules, "pymxs", pymxs)
    return runtime


@pytest.fixture
def load(host, tmp_path):
    def run(models, takes=0, up=1, extra=None, fps=None, names=(), **descriptor):
        host.models, host.takes, host.up, host.names = models, takes, up, names
        path = _write_fbx(tmp_path / "model.fbx", models, up=up, takes=takes, fps=fps, names=names)
        return _request(path, extra, **descriptor)

    return run


def _request(path, extra=None, **descriptor):
    descriptor.update(asset_id="Golem", variants=[{"local_path": path, "format": "fbx"}])
    return _executor.run_skill_script(SCRIPT, {"descriptor": descriptor, "extra": extra or {}})


def _orientation_warnings(result):
    return [w["message"] for w in result["data"]["warnings"] if "upright" in w["message"]]


def _imported(host):
    return host.objects[1:]


def _assert_upright(host, frame=0):
    """Every node is where the file has it, with (x, y, z) taken to (x, -z, y)."""
    for node in _imported(host):
        stored = Node(host, node.model, 0, None, node.take, IDENTITY)
        stored.parent = _stored_parent(host, node)
        expected = _times(stored.world(frame), TO_Z_UP if host.up == 1 else IDENTITY)
        for got, want in zip(node.world(frame), expected):
            assert got == pytest.approx(want, abs=1e-4 * max(1.0, max(map(abs, want)))), node.name


def _stored_parent(host, node):
    if node.parent is None:
        return None
    parent = Node(host, node.parent.model, 0, None, node.take, IDENTITY)
    parent.parent = _stored_parent(host, node.parent)
    return parent


WAVE = [(0, (20, 0, 5)), (10, (40, 10, 5))]
STEP = [(0, (-15, 30, 0)), (20, (5, 0, 60))]
STILL = [(0, (-90, 0, 0)), (1, (-90, 0, 0))]

STATIC = [Model("Tricycle", kind="Mesh", t=(1, 2, 3), r=(0, 30, 0))]
#: As Blender writes it: a node that carries its own turn and a scale of 100.
BLENDER = [Model("Tricycle", kind="Mesh", r=(-90, 0, 0), s=(100, 100, 100))]


def _rig(takes, top_keys=None, r=(-90, 0, 0)):
    top = [top_keys] * len(takes) if top_keys else ()
    return [
        Model("Armature", kind="Null", t=(0, 0.5, 0), r=r, s=(100, 100, 100), takes=top),
        Model("Body", kind="Mesh", r=r, s=(100, 100, 100)),
        Model("mixamorig:Hips", "Armature", t=(0, 0, 1), r=(90, 0, 0), pre=(0, 0, 10), takes=takes),
        Model("mixamorig:Spine", "mixamorig:Hips", t=(0, 0.1, 0), takes=takes[::-1]),
    ]


SHAPES = {
    "static": (STATIC, 0),
    "static-from-blender": (BLENDER, 0),
    "rig-only": (_rig([]), 0),
    "one-take": (_rig([WAVE], STILL), 1),
    "several-takes": (_rig([WAVE, STEP], STILL), 2),
    "several-takes-still-top": (_rig([WAVE, STEP], r=(0, 0, 0)), 2),
}


# ── upright ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("descriptor", [{}, {"up_axis": "y"}, {"up_axis": "z"}], ids=["none", "y", "z"])
@pytest.mark.parametrize("shape", SHAPES)
def test_an_fbx_stands_upright(host, load, shape, descriptor):
    models, takes = SHAPES[shape]

    result = load(models, takes, **descriptor)

    assert result["success"] is True, result
    assert _orientation_warnings(result) == []
    assert result["data"]["imported_nodes"] == [model.name for model in models]
    for frame in (0, 10, 20):
        _assert_upright(host, frame)


def test_a_z_up_file_is_left_as_it_is(host, load):
    result = load([Model("Crate", kind="Mesh", t=(1, 2, 3))], up=2)

    assert _orientation_warnings(result) == []
    assert host.writes == []
    _assert_upright(host)


def test_a_file_whose_top_node_moves_is_converted_by_3ds_max(host, load):
    # A turn cannot be added to a moving top node without redoing its keys.
    models = [Model("Hips", takes=[WAVE]), Model("Spine", "Hips", t=(0, 1, 0), takes=[STEP])]

    result = load(models, takes=1)

    assert _orientation_warnings(result) == []
    assert (host.during["UpAxis"], host.writes) == ("Z", [])
    _assert_upright(host, 10)


def test_a_rest_pose_unlike_the_take_does_not_count(host, load):
    result = load([Model("Hips", r=(90, 0, 0), takes=[[(0, (0, 0, 0)), (10, (40, 0, 0))]])], takes=1)

    assert _orientation_warnings(result) == []
    _assert_upright(host)


def test_a_moving_top_node_does_not_matter_without_animation(host, load):
    result = load([Model("Hips", takes=[WAVE, STEP])], takes=2, extra={"animation": False})

    assert _orientation_warnings(result) == []
    _assert_upright(host)


@pytest.mark.parametrize("animation", [False, True])
def test_a_rest_pose_unlike_every_take_brings_no_warning(host, load, animation):
    models = _rig([WAVE, STEP], STILL)
    for model in models[2:]:
        model.r = (75, 40, 110)

    result = load(models, takes=2, extra={"include_animation": animation})

    assert _orientation_warnings(result) == []
    _assert_upright(host)


@pytest.mark.parametrize("animation", [False, True])
def test_a_model_that_lies_in_the_pose_of_a_take_is_reported(host, load, animation):
    models = _rig([WAVE, STEP], STILL)
    for model in models[2:]:
        model.r = (75, 40, 110)
    host.after_import = lambda nodes: [setattr(node, "locked", True) for node in nodes.values()]

    (message,) = _orientation_warnings(load(models, takes=2, extra={"include_animation": animation}))

    assert "is not upright" in message


@pytest.mark.parametrize(("rest", "first"), [(0, 90), (90, 0), (90, 90)], ids=["first take", "rest", "both"])
def test_without_animation_only_the_last_take_counts(host, load, rest, first):
    model = Model("Hips", r=(rest, 0, 0), takes=[[(0, (first, 0, 0)), (9, (5, 0, 0))], [(0, (0, 0, 0)), (9, (40, 0, 0))]])

    result = load([model], takes=2, extra={"animation": False})

    assert _orientation_warnings(result) == []
    _assert_upright(host)


@pytest.mark.parametrize("timeline_mode", ["off", "union"])
@pytest.mark.parametrize("start", [-5, 5, 5.5])
def test_where_the_users_animation_range_starts_does_not_matter(host, load, start, timeline_mode):
    host.animationRange = host.Interval(start, 77)

    result = load(*SHAPES["several-takes"], extra={"animation": False, "timeline_mode": timeline_mode})

    assert [w for w in result["data"]["warnings"] if "not imported (include_animation=false)" not in w["message"]] == []
    _assert_upright(host)
    assert host.sliderTime == 12.0
    assert (host.animationRange.start, host.animationRange.end) == (start, 77)


LYING, STANDING = [(0, (-90, 0, 0)), (10, (-90, 0, 40))], [(0, (0, 0, 0)), (10, (0, 0, 40))]


@pytest.mark.parametrize(
    "takes, names",
    [([LYING], [""]), ([STANDING, LYING], ["Walk", ""]), ([LYING, STANDING, LYING], ["Run", "Walk", ""]), ([LYING] * 2, ["", ""])],
    ids=["only one", "last of two", "last of three", "none has a name"],
)
def test_without_animation_a_take_without_a_name_does_not_count(host, load, takes, names):
    # 3ds Max leaves such a take out, so the pose it starts with says nothing about the nodes.

    result = load([Model("Body", kind="Mesh", takes=takes)], len(takes), names=names, extra={"animation": False})

    assert _orientation_warnings(result) == []
    _assert_upright(host)


@pytest.mark.parametrize("at_rest", [True, False], ids=["left at rest", "left in the take before"])
@pytest.mark.parametrize("rest, walk", [(0, LYING), (-90, STANDING), (0, STANDING)], ids=["rest", "take", "alike"])
def test_a_last_take_without_a_name_leaves_no_model_lying(host, load, rest, walk, at_rest):
    # Which of the two poses the nodes are left in was never measured, so neither may be taken for granted.
    host.nameless_leaves_rest = at_rest
    still = [walk[0]]  # A top node that moves is converted by 3ds Max.

    result = load([Model("Body", kind="Mesh", r=(rest, 0, 0), takes=[still, still])], takes=2, names=["Walk", ""])

    assert _orientation_warnings(result) == []
    assert host.writes, "nothing converted the model, so it has to be turned"
    _assert_upright(host)


@pytest.mark.parametrize("at_rest", [True, False], ids=["left at rest", "left in the take before"])
def test_a_turn_that_fails_is_reported_when_the_last_take_has_no_name(host, load, at_rest):
    host.nameless_leaves_rest = at_rest
    host.after_import = lambda nodes: [setattr(node, "locked", True) for node in nodes.values()]

    (message,) = _orientation_warnings(load([Model("Body", kind="Mesh", takes=[[LYING[0]]] * 2)], takes=2, names=["Walk", ""]))

    assert "is not upright" in message


def test_without_animation_the_rest_pose_does_not_stand_in_for_an_unknown_one(host, load):
    # At frame 0, between two keys, the node stands at 90 degrees. Seen from rest that looks like an upright model.
    result = load([Model("Hips", takes=[[(-10, (45, 0, 0)), (10, (135, 0, 0))]])], takes=1, extra={"animation": False})

    (message,) = _orientation_warnings(result)
    assert "Could not confirm" in message
    assert host.writes, "nothing converted the model, so it has to be turned"


def test_a_take_that_mirrors_the_top_node_is_turned(host, load):
    result = load([Model("Crate", kind="Mesh", takes=[[(0, (0, 0, 0))]], take_scale=(1, -1, 1))], takes=1)

    assert _orientation_warnings(result) == []
    _assert_upright(host)


def test_a_pose_between_two_keys_is_no_evidence(host, load):
    # Held at 90 degrees until frame 10; blending the keys would read this lying model as upright.
    result = load([Model("Hips", takes=[WAVE, [(-10, (90, 0, 0)), (10, (-90, 0, 0))]])], takes=2)

    (message,) = _orientation_warnings(result)
    assert "Could not confirm" in message


def test_equal_keys_on_a_moving_curve_do_not_tell_the_pose_between_them(host, load):
    # The keys further out bend the curve there too, whatever shapes it.
    keys = [(frame, (angle, 0, 0)) for frame, angle in [(-30, 120), (-10, 0), (10, 0), (30, 120)]]

    (message,) = _orientation_warnings(load([Model("Hips", takes=[keys], key_flags=0x208)], takes=1))

    assert "Could not confirm" in message


def test_takes_that_disagree_about_the_direction_are_no_evidence(host, load):
    # The scene plays the second take, lying; read with the first one, the same node looks upright.
    result = load([Model("Hips", takes=[[(0, (-90, 0, 0)), (9, (0, 0, 0))], [(0, (0, 0, 0)), (9, (9, 0, 0))]])], takes=2)

    (message,) = _orientation_warnings(result)
    assert "Could not confirm" in message


def test_one_odd_bone_does_not_speak_for_the_rest_when_no_top_node_is_found(host, load):
    def rename_the_top_and_twist_a_helper(nodes):
        nodes["Armature"].name = "Group"
        nodes["Helper"].parent = None
        nodes["Helper"].turn = TO_Z_UP

    host.after_import = rename_the_top_and_twist_a_helper
    bones = [Model(name, "Armature") for name in ["Helper"] + ["Bone{}".format(chr(65 + i)) for i in range(19)]]

    assert _orientation_warnings(load([Model("Armature", kind="Null")] + bones)) == []


@pytest.mark.parametrize("up", [-1, 3, 99])
def test_an_up_axis_that_does_not_exist_makes_the_file_unreadable(tmp_path, up):
    assert _fbx_upright.read_fbx_scene(_write_fbx(tmp_path / "model.fbx", STATIC, up=up)) is None


def test_a_curve_with_too_many_keys_is_not_read():
    count = _fbx_upright._MAX_KEYS + 1

    with pytest.raises(_fbx_upright._FbxReadError):
        _fbx_upright._read_array(io.BytesIO(_array(b"f", "f", [0.0] * count)))


def test_an_unpacked_curve_of_the_wrong_length_is_refused_before_it_is_read():
    handle = io.BytesIO(b"f" + struct.pack("<III", 2, 0, 5_000_000) + b"\0" * 5_000_000)

    with pytest.raises(_fbx_upright._FbxReadError):
        _fbx_upright._read_array(handle)
    assert handle.tell() == 13


def test_a_curve_that_unpacks_to_more_than_it_declares_is_not_read(tmp_path):
    data = zlib.compress(b"\0" * 5_000_000)
    for count in (1, 2**31):
        path = tmp_path / "curve"
        path.write_bytes(b"d" + struct.pack("<III", count, 1, len(data)) + data)
        with path.open("rb") as handle, pytest.raises(_fbx_upright._FbxReadError):
            _fbx_upright._read_array(handle)


def test_a_model_that_cannot_be_turned_is_reported(host, load):
    result = load([Model("Hips", takes=[WAVE, STEP])], takes=2)

    assert result["success"] is True, result
    (message,) = _orientation_warnings(result)
    assert "is not upright" in message
    assert host.writes == []


def test_bones_left_lying_under_an_upright_top_node_are_reported(host, load):
    def convert_only_the_top(nodes):
        nodes["Spine"].parent = None
        nodes["Spine"].turn = IDENTITY

    host.after_import = convert_only_the_top
    models = [Model("Hips", takes=[WAVE]), Model("Spine", "Hips", takes=[STEP])]

    (message,) = _orientation_warnings(load(models, takes=1))

    assert "Could not confirm" in message


@pytest.mark.parametrize("fault", ["locked", "pinned"])
def test_a_turn_that_does_not_hold_is_taken_back_and_reported(host, load, fault):
    # "pinned": the host changed the first key only, so the model falls over again when it plays.
    host.after_import = lambda nodes: setattr(nodes["Body"], fault, True)
    models, takes = SHAPES["several-takes"]

    result = load(models, takes)

    (message,) = _orientation_warnings(result)
    assert "is not upright" in message
    assert all(node.turn == [pytest.approx(row) for row in IDENTITY] for node in _imported(host) if not node.parent)


def test_an_fbx_that_cannot_be_read_is_converted_by_3ds_max_and_reported(host, tmp_path):
    host.models = STATIC
    path = tmp_path / "old.fbx"
    path.write_text("; FBX 6.1.0 project file")

    result = _request(str(path))

    assert host.during["UpAxis"] == "Z"
    (message,) = _orientation_warnings(result)
    assert "Could not confirm" in message


def test_nodes_renamed_by_the_scene_are_still_checked(host, load):
    host.after_import = lambda nodes: setattr(nodes["Tricycle"], "name", "Tricycle001")

    assert _orientation_warnings(load(STATIC)) == []
    _assert_upright(host)


def test_merging_into_existing_nodes_leaves_the_conversion_to_3ds_max(host, load):
    load(STATIC, extra={"fbx_mode": "merge"})

    assert (host.during["UpAxis"], host.writes) == ("Z", [])


# ── the user's settings and scene ──────────────────────────────────────────


@pytest.mark.parametrize("outcome", [True, False, RuntimeError("unreadable file")], ids=["ok", "refused", "raised"])
def test_fbx_settings_are_ours_during_the_import_and_the_users_afterwards(host, load, outcome):
    host.outcome = outcome

    result = load(STATIC)

    assert result["success"] is (outcome is True)
    assert host.during == {
        "Skin": True,
        "Shape": True,
        "Animation": True,
        "UpAxis": "Y",
        "Mode": "#create",
        "ConvertUnit": "in",
        "ScaleConversion": True,
    }
    assert host.params == host.USER


# ── size ───────────────────────────────────────────────────────────────────


def _size_warnings(result):
    return [w["message"] for w in result["data"]["warnings"] if "size" in w["message"]]


@pytest.mark.parametrize("unit_hint", [None, "centimeter"])
def test_the_users_own_imports_keep_their_size(host, load, unit_hint):
    # Before anything was imported the setting reads cm in every scene; the importer then updates it itself.
    host.params["ConvertUnit"] = "cm"

    result = load(STATIC, **({"unit_hint": unit_hint} if unit_hint else {}))

    assert (host.converted_to, _size_warnings(result)) == ("in", [])
    assert not any("put back" in w["message"] for w in result["data"]["warnings"])
    assert [host.import_by_hand(unit) for unit in ("inches", "meters")] == ["in", "m"]


@pytest.mark.parametrize("outcome", [True, False, RuntimeError("unreadable file")], ids=["ok", "refused", "raised"])
def test_a_user_who_switched_the_conversion_off_gets_the_right_size_and_keeps_the_settings(host, load, outcome):
    host.outcome = outcome
    host.FBXImporterSetParam("ConvertUnit", "mm")
    host.params["ScaleConversion"] = False
    before = dict(host.params)

    result = load(STATIC)

    assert host.converted_to == "in"
    assert host.params == before
    if outcome is True:
        assert _size_warnings(result) == []


def test_the_settings_are_read_after_the_importer_is_loaded(host, load):
    host.params["ScaleConversion"] = False
    host.unreadable = tuple(host.params)
    host.pluginManager = types.SimpleNamespace(loadClass=lambda _plugin: setattr(host, "unreadable", ()))

    load(STATIC)

    assert (host.during["ScaleConversion"], host.params["ScaleConversion"]) == (True, False)


def test_only_switching_the_conversion_off_does_not_end_the_automatic_unit(host, load):
    host.params["ScaleConversion"] = False

    load(STATIC)
    host.params["ScaleConversion"] = True

    assert host.import_by_hand("meters") == "m"


def test_a_unit_another_tool_left_behind_is_not_used(host, load):
    host.FBXImporterSetParam("ConvertUnit", "cm")

    result = load(STATIC)

    assert (host.converted_to, _size_warnings(result)) == ("in", [])
    assert host.import_by_hand("meters") == "m"


def test_a_scene_in_a_unit_of_its_own_is_left_to_3ds_max(host, load):
    host.FBXImporterSetParam("ConvertUnit", "cm")
    host.units.SystemScale = 10.0

    result = load(STATIC)

    assert (host.converted_to, _size_warnings(result)) == ("custom unit", [])


def test_a_unit_that_cannot_be_replaced_is_reported(host, load):
    host.FBXImporterSetParam("ConvertUnit", "cm")
    host.fixed = ("LoadImportPresetFile",)

    (message,) = _size_warnings(load(STATIC))

    assert "cm" in message and "Restart 3ds Max" in message
    assert host.params["ConvertUnit"] == "cm"


@pytest.mark.parametrize("fault", ["stays-off", "no-such-unit"])
def test_a_size_that_cannot_be_ensured_is_reported(host, load, fault):
    host.params["ScaleConversion"] = False
    if fault == "stays-off":
        host.fixed = ("ScaleConversion",)
    else:
        host.units.SystemScale = 10.0

    (message,) = _size_warnings(load(STATIC))

    assert "Check its size" in message


@pytest.mark.parametrize("outcome", [True, False, RuntimeError("unreadable file")], ids=["ok", "refused", "raised"])
def test_a_unit_named_by_the_caller_counts_for_that_import_only(host, tmp_path, outcome):
    host.outcome = outcome

    result = _import_fbx(host, tmp_path, units="m")

    assert result["success"] is (outcome is True)
    assert host.converted_to == "m"
    assert not any("unit" in w for w in result["data"]["warnings"])
    host.outcome = True
    assert [host.import_by_hand(unit) for unit in ("inches", "centimeters")] == ["in", "cm"]


def test_a_unit_named_by_the_caller_that_stays_is_reported(host, tmp_path):
    host.fixed = ("LoadImportPresetFile",)

    result = _import_fbx(host, tmp_path, units="m")

    assert any("until 3ds Max is restarted" in w for w in result["data"]["warnings"])
    assert host.import_by_hand("inches") == "in"


def test_a_setting_that_cannot_be_read_is_reported_not_guessed(host, load):
    host.unreadable = ("Skin",)

    result = load(STATIC)

    assert host.params == dict(host.USER, Skin=True)
    assert any("Skin" in w["message"] and "put back" in w["message"] for w in result["data"]["warnings"])


@pytest.mark.parametrize("timeline_mode", ["off", "source", "union"])
def test_selection_and_time_slider_stay(host, load, timeline_mode):
    user_box = host.objects[0]

    load(*SHAPES["several-takes"], extra={"timeline_mode": timeline_mode})

    assert host.selection == [user_box]
    assert host.sliderTime == 12.0


def test_turning_the_model_adds_no_key(host, load):
    load(*SHAPES["several-takes"])

    assert {name for name, _ in host.writes} == {"Armature", "Body"}
    assert all(c["animate"] is False for _, c in host.writes)


@pytest.mark.parametrize("shape", ["static", "several-takes"])
def test_undo_leaves_the_model_standing(host, load, shape):
    # The importer cannot be undone, so undoing only our steps would lay the model down again.
    load(*SHAPES[shape])
    host.undo()

    _assert_upright(host)


@pytest.mark.parametrize("outcome", [True, False, RuntimeError("unreadable file")], ids=["ok", "refused", "raised"])
def test_the_scene_is_marked_as_changed_although_nothing_can_be_undone(host, load, outcome):
    # A failed import may have changed the timeline already.
    host.outcome = outcome

    load(STATIC)

    assert host.save_required is True


def test_a_missing_file_does_not_mark_the_scene_as_changed(host, tmp_path):
    assert _request(str(tmp_path / "gone.fbx"))["success"] is False
    assert host.save_required is False


def _frame_rate_warnings(result):
    return [w["message"] for w in result["data"]["warnings"] if "fps" in w["message"] or "not imported" in w["message"]]


@pytest.mark.parametrize("animation", [True, False])
@pytest.mark.parametrize("shape", ["static", "rig-only", "held-pose"])
def test_a_file_in_which_nothing_moves_brings_no_frame_rate_warning(host, load, shape, animation):
    # Exporters write a frame rate and a range into every file, and a rig often holds one key per bone.
    models, takes = dict(SHAPES, **{"held-pose": (_rig([[(1, (20, 0, 5))]]), 1)})[shape]

    result = load(models, takes, fps=24, extra={"animation": animation})

    assert _frame_rate_warnings(result) == []


def test_a_moving_file_at_another_frame_rate_still_brings_the_warning(host, load):
    (message,) = _frame_rate_warnings(load(*SHAPES["one-take"], fps=24))

    assert "30 fps but the FBX source is 24 fps" in message


def test_equal_keys_with_a_swing_between_them_are_motion(host, load):
    swing = [(-10, (0, 0, 0)), (10, (0, 0, 0))]

    result = load([Model("Hips", takes=[swing], slope=90.0)], takes=1, fps=24)

    assert len(_frame_rate_warnings(result)) == 1
    assert host.during["UpAxis"] == "Z"  # A moving top node is left to 3ds Max.
    assert "Could not confirm" in _orientation_warnings(result)[0]


@pytest.mark.parametrize("flags", [0x208, 0x4, 0x2], ids=["tension", "linear", "constant"])
def test_numbers_that_are_no_slopes_are_not_motion(host, load, flags):
    still = [(0, (0, 0, 0)), (10, (0, 0, 0))]
    models = [Model("Hips", takes=[still, still], slope=0.5, key_flags=flags), Model("Spine", "Hips", takes=[WAVE, STEP])]

    result = load(models, takes=2)

    assert host.during["UpAxis"] == "Y"
    assert _orientation_warnings(result) == []
    _assert_upright(host)


def test_the_frame_rate_does_not_matter_when_the_animation_is_left_out(host, load):
    (message,) = _frame_rate_warnings(load(*SHAPES["one-take"], fps=24, extra={"animation": False}))

    assert "not imported" in message


def _import_fbx(host, tmp_path, **options):
    spec = importlib.util.spec_from_file_location(
        "import_fbx_under_test", str(SKILLS / "3dsmax-geometry-io" / "action_import_fbx.py")
    )
    action = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(action)
    host.models = STATIC
    return action.main(_write_fbx(tmp_path / "model.fbx", STATIC), mode="create", **options)


def test_the_import_fbx_tool_brings_skinning_and_restores_the_settings(host, tmp_path):
    result = _import_fbx(host, tmp_path, up_axis="Z")

    assert result["success"] is True, result
    assert (host.during["Skin"], host.during["Shape"], host.during["UpAxis"]) == (True, True, "Z")
    assert host.params == host.USER


# ── what the viewport shows ────────────────────────────────────────────────


@pytest.mark.parametrize("shape", ["rig-only", "one-take", "several-takes"])
def test_bones_are_small_boxes_without_lines(host, load, shape):
    models, takes = SHAPES[shape]
    users = Node(host, Model("user_dummy"), 99, None, None, IDENTITY)
    host.objects.append(users)

    result = load(models, takes=takes)

    assert result["success"]
    bones = [node for node in host.objects[2:] if node.model.kind != "Mesh"]
    assert len(bones) == 3
    for bone in bones:
        assert (bone.showLinks, bone.showLinksOnly) == (False, False)
        scale = max(math.sqrt(sum(value * value for value in row)) for row in bone.world(0)[:3])
        size = bone.boxsize
        assert [side * scale for side in (size.x, size.y, size.z)] == pytest.approx([0.02 * 180] * 3)
    assert (users.showLinks, users.showLinksOnly, users.boxsize.x) == (True, True, 1)


def test_bones_without_a_mesh_are_sized_by_the_skeleton(host, load):
    load([Model("Hips", kind="LimbNode", t=(0, 1, 0)), Model("Head", "Hips", t=(0, 49, 0)), Model("Hand", "Hips", t=(9, 0, 0))])

    assert [node.boxsize.x for node in _imported(host)] == pytest.approx([0.98] * 3)
    assert not any(node.showLinksOnly for node in _imported(host))


def test_a_single_bone_keeps_its_box(host, load):
    result = load([Model("Hips", kind="LimbNode")])

    (bone,) = _imported(host)
    assert result["success"] and bone.boxsize.x == 1 and not bone.showLinksOnly


def test_a_bone_whose_display_cannot_be_changed_does_not_fail_the_import(host, load):
    host.classOf = lambda _thing: (_ for _ in ()).throw(RuntimeError("no class"))

    result = load(*SHAPES["one-take"])

    assert result["success"]
    assert "The display of the bones could not be changed (RuntimeError)" in [w["message"] for w in result["data"]["warnings"]]
