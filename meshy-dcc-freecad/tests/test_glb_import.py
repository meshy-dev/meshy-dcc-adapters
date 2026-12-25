"""GLB import: the bridge gate everywhere, the host read-back on a real FreeCAD."""

import base64
import json
import math
import os
import struct
import sys
import types
from pathlib import Path

import pytest

from meshy_dcc_freecad import freecad_driver, glb
from meshy_dcc_freecad.bridge import BridgeError, FreecadBridge


def write_glb(path: Path, edit=lambda document: None) -> Path:
    """A tetrahedron with 1 m edges along the axes, as a Meshy GLB stores it (metres).

    ``edit`` changes the glTF document before it is written.
    """
    positions = b"".join(
        struct.pack("<3f", *p) for p in [(0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1)]
    )
    indices = struct.pack("<12H", 0, 2, 1, 0, 1, 3, 0, 3, 2, 1, 2, 3)
    binary = positions + indices
    document = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
        "buffers": [{"byteLength": len(binary)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(positions)},
            {"buffer": 0, "byteOffset": len(positions), "byteLength": len(indices)},
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": 4,
                "type": "VEC3",
                "min": [0, 0, 0],
                "max": [1, 1, 1],
            },
            {"bufferView": 1, "componentType": 5123, "count": 12, "type": "SCALAR"},
        ],
    }
    edit(document)
    text = json.dumps(document).encode()
    text += b" " * (-len(text) % 4)
    body = struct.pack("<II", len(text), 0x4E4F534A) + text
    body += struct.pack("<II", len(binary), 0x004E4942) + binary
    path.write_bytes(struct.pack("<III", 0x46546C67, 2, 12 + len(body)) + body)
    return path


def test_the_gate_takes_glb_and_refuses_gltf(tmp_path, monkeypatch):
    bridge = FreecadBridge(allowed_roots=[tmp_path])
    calls = []
    monkeypatch.setattr(bridge, "_mutate_document", lambda *args: calls.append(args) or {})
    document = tmp_path / "scene.FCStd"
    document.write_bytes(b"x")
    bridge.import_geometry(str(document), str(write_glb(tmp_path / "model.glb")), "Model")
    assert calls[0][0] == "model.import_geometry"

    (tmp_path / "model.gltf").write_text("{}")
    with pytest.raises(BridgeError, match="Unsupported input extension"):
        bridge.import_geometry(str(document), str(tmp_path / "model.gltf"), "Other")


def _primitive(**values):
    return lambda document: document["meshes"][0]["primitives"][0].update(values)


def _node(**values):
    return lambda document: document["nodes"][0].update(values)


def _accessor(index, **values):
    return lambda document: document["accessors"][index].update(values)


def _sparse_skin(document):
    document["accessors"].append({"componentType": 5126, "sparse": {"count": 1}})
    document["skins"] = [{"joints": [0], "inverseBindMatrices": 2}]
    document["nodes"][0]["skin"] = 0


def _lines_in_a_second_mesh(document):
    document["meshes"].append({"primitives": [{"attributes": {"POSITION": 0}, "mode": 1}]})


def _lines_in_a_child_node(document):
    _lines_in_a_second_mesh(document)
    document["nodes"] = [{"mesh": 0, "children": [1]}, {"mesh": 1}]


@pytest.mark.parametrize(
    ("edit", "reason"),
    [
        (_primitive(mode=0), "holds points"),
        (_primitive(mode=1), "holds lines"),
        (_primitive(mode=2), "holds a line loop"),
        (_primitive(mode=3), "holds a line strip"),
        (_primitive(mode=5), "holds a triangle strip"),
        (_primitive(mode=6), "holds a triangle fan"),
        (_lines_in_a_child_node, "holds lines"),
        (
            _primitive(extensions={"KHR_draco_mesh_compression": {}}),
            "KHR_draco_mesh_compression",
        ),
        (
            lambda document: document["nodes"][0].update(
                extensions={"EXT_mesh_gpu_instancing": {}}
            ),
            "EXT_mesh_gpu_instancing",
        ),
        (
            lambda document: document.update(extensionsRequired=["EXT_meshopt_compression"]),
            "EXT_meshopt_compression",
        ),
        (_accessor(0, componentType=5122), "quantized"),
        (_accessor(0, sparse={"count": 1}), "sparse"),
        (_accessor(1, sparse={"count": 1}), "sparse"),
        (_sparse_skin, "sparse"),
        (_node(scale=[1, 0, 1]), "scaled to zero"),
        (lambda document: document["buffers"][0].update(uri="other.bin"), "another file"),
        (lambda document: document.pop("accessors"), "Cannot read"),
    ],
)
def test_a_glb_freecad_would_import_only_in_part_is_refused(tmp_path, monkeypatch, edit, reason):
    bridge = FreecadBridge(allowed_roots=[tmp_path])
    monkeypatch.setattr(bridge, "_mutate_document", lambda *args: pytest.fail("FreeCAD was called"))
    model = write_glb(tmp_path / "model.glb", edit)

    with pytest.raises(BridgeError, match=reason):
        bridge.import_geometry(str(tmp_path / "scene.FCStd"), str(model), "Model")


@pytest.mark.parametrize("content", [b"not a model", b"glTF", b"glTF" + bytes(12) + b"JSON{"])
def test_a_file_that_is_not_a_glb_is_refused(tmp_path, content):
    (tmp_path / "model.glb").write_bytes(content)
    with pytest.raises(BridgeError, match="Cannot read"):
        FreecadBridge(allowed_roots=[tmp_path]).import_geometry(
            str(tmp_path / "scene.FCStd"), str(tmp_path / "model.glb"), "Model"
        )


@pytest.mark.parametrize("edit", [_primitive(mode=4), _lines_in_a_second_mesh])
def test_a_glb_whose_scene_holds_only_triangles_is_accepted(tmp_path, monkeypatch, edit):
    bridge = FreecadBridge(allowed_roots=[tmp_path])
    monkeypatch.setattr(bridge, "_mutate_document", lambda *args: {"object": "Model"})
    model = write_glb(tmp_path / "model.glb", edit)
    assert bridge.import_geometry(str(tmp_path / "scene.FCStd"), str(model), "Model")


class _Mesh(list):
    def __init__(self, triangles):
        super().__init__([tuple(p) for p in t] for t in triangles)
        self.Facets = [types.SimpleNamespace(Area=glb.area([t])) for t in self]


class _FakeFreeCAD:
    """FreeCAD's glTF import as far as node placement goes.

    Like the real one, it fits every node into a rigid placement with one scale factor, and
    refuses to move a shape by it unless that factor is exactly 1. ``lost`` triangles are left out.
    """

    def __init__(self, monkeypatch, lost=0):
        self.imports, self.lost = 0, lost
        for name, attributes in {
            "Import": {"insert": self.insert},
            "Mesh": {"Mesh": _Mesh},
            "Part": {"getShape": lambda obj: obj, "makeCompound": self.compound},
        }.items():
            monkeypatch.setitem(sys.modules, name, types.SimpleNamespace(**attributes))

    def newDocument(self, *args, **kwargs):
        self.scratch = types.SimpleNamespace(Name="Scratch", Objects=[])
        return self.scratch

    def closeDocument(self, name):
        pass

    def insert(self, path, document):
        self.imports += 1
        content = Path(path).read_bytes()
        gltf = json.loads(content[20 : 20 + struct.unpack_from("<I", content, 12)[0]])
        for node in gltf["nodes"]:
            x, y, z = node.get("scale", (1, 1, 1))
            if max(abs(x - 1), abs(y - 1), abs(z - 1)) <= 1e-7:
                x = y = z = 1  # treated as unscaled
            if "matrix" in node:
                m = node["matrix"]
                x, y, z = (math.hypot(*m[i : i + 3]) for i in (0, 4, 8))
            factor = math.copysign(abs(x * y * z) ** (1 / 3), x * y * z)
            if abs(factor - 1) > 1e-14:
                raise RuntimeError("Moving with scaling transformation is forbidden")
        triangles = glb.read_surface(path)[0]
        faces = [types.SimpleNamespace(corners=t) for t in triangles[: len(triangles) - self.lost]]
        self.scratch.Objects = [
            types.SimpleNamespace(
                TypeId="Part::Feature", getParentGeoFeatureGroup=lambda: None, Faces=faces
            )
        ]

    def compound(self, faces):
        points = [p for face in faces for p in face.corners]
        indices = [(i, i + 1, i + 2) for i in range(0, len(points), 3)]
        return types.SimpleNamespace(tessellate=lambda deflection: (points, indices))


def _read(monkeypatch, path, **options):
    app = _FakeFreeCAD(monkeypatch, **options)
    mesh, area = freecad_driver._read_glb_mesh(app, str(path))
    return app, mesh, area


def _box(mesh):
    corners = list(zip(*(p for t in mesh for p in t)))
    return [round(min(c), 3) + 0 for c in corners], [round(max(c), 3) + 0 for c in corners]


def _volume(mesh):
    """Positive when the triangles face outwards."""
    return (
        sum(
            a[0] * (b[1] * c[2] - b[2] * c[1])
            - a[1] * (b[0] * c[2] - b[2] * c[0])
            + a[2] * (b[0] * c[1] - b[1] * c[0])
            for a, b, c in mesh
        )
        / 6
    )


def _append(path, data):
    """Add bytes to a GLB's binary chunk (the last one)."""
    content = path.read_bytes() + data
    size = struct.unpack_from("<I", content, 12)[0]
    binary = len(content) - 28 - size
    path.write_bytes(
        content[:8] + struct.pack("<I", len(content)) + content[12 : 20 + size]
        + struct.pack("<I", binary) + content[24 + size :]
    )  # fmt: skip
    return path


def _attach(document, *arrays):
    """Describe arrays that follow the tetrahedron's 72 bytes; return their first accessor."""
    start, first = 72, len(document["accessors"])
    for component, kind, count, size in arrays:
        document["bufferViews"].append({"buffer": 0, "byteOffset": start, "byteLength": size})
        document["accessors"].append(
            {
                "bufferView": len(document["bufferViews"]) - 1,
                "componentType": component,
                "type": kind,
                "count": count,
            }
        )
        start += size
    document["buffers"][0]["byteLength"] = start
    return first


def _nested(document):
    """A parent turned 90 degrees about X and stretched, over a child that is moved and doubled."""
    half = math.sqrt(0.5)
    document["nodes"] = [
        {"children": [1], "rotation": [half, 0, 0, half], "scale": [1, 1, 3]},
        {"mesh": 0, "translation": [1, 0, 0], "scale": [2, 2, 2]},
    ]


@pytest.mark.parametrize(
    ("edit", "low", "high", "volume"),
    [
        (_node(scale=[2, 2, 2]), [0, -2000, 0], [2000, 0, 2000], 8),
        (_node(scale=[2, 0.5, 3]), [0, -3000, 0], [2000, 0, 500], 3),
        # Its volume stays 1, so FreeCAD drops the stretching without an error.
        (_node(scale=[2, 0.5, 1]), [0, -1000, 0], [2000, 0, 500], 1),
        (_node(scale=[-1, 1, 1]), [-1000, -1000, 0], [0, 0, 1000], 1),
        (_node(scale=[-2, -2, -2]), [-2000, 0, -2000], [0, 2000, 0], 8),
        (
            _node(matrix=[2, 0, 0, 0, 0, 2, 0, 0, 0, 0, 2, 0, 5, 0, 0, 1]),
            [5000, -2000, 0],
            [7000, 0, 2000],
            8,
        ),
        (
            _node(matrix=[0, 0.9999999, 0, 0, -0.9999999, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]),
            [-1000, -1000, 0],
            [0, 0, 1000],
            1,
        ),
        (_node(scale=[1.0000002] * 3), [0, -1000, 0], [1000, 0, 1000], 1),
        (_nested, [1000, -2000, -6000], [3000, 0, 0], 24),
    ],
)
def test_a_scaled_node_lands_where_the_file_puts_it(tmp_path, monkeypatch, edit, low, high, volume):
    app, mesh, area = _read(monkeypatch, write_glb(tmp_path / "model.glb", edit))

    assert len(mesh) == 4
    assert _box(mesh) == (low, high)
    assert _volume(mesh) == pytest.approx(volume * 1e9 / 6, rel=1e-5)
    assert area == pytest.approx(glb.area(mesh))
    assert app.imports == 0


@pytest.mark.parametrize(
    "edit",
    [
        lambda document: None,
        _node(translation=[1, 2, 3], rotation=[0, math.sqrt(0.5), 0, math.sqrt(0.5)]),
        _node(scale=[1, 1.00000001, 1]),
        _node(matrix=[1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 5, 0, 0, 1]),
    ],
)
def test_a_glb_without_scaling_still_goes_through_freecads_import(tmp_path, monkeypatch, edit):
    app, mesh, area = _read(monkeypatch, write_glb(tmp_path / "model.glb", edit))
    assert app.imports == 1
    assert len(mesh) == 4


@pytest.mark.parametrize("scale", [0.01, 1])
def test_a_rigged_model_follows_its_skeleton_and_not_its_own_node(tmp_path, monkeypatch, scale):
    """A skeleton scaled to 0.01, which the joints undo, is the usual rigged download."""
    unit = 1 / scale

    def edit(document):
        first = _attach(
            document, (5126, "MAT4", 3, 192), (5121, "VEC4", 4, 16), (5126, "VEC4", 4, 64)
        )
        document["nodes"] = [
            {"children": [1, 2], "scale": [scale] * 3},
            {"mesh": 0, "skin": 0},
            {"children": [3, 4]},
            {"translation": [0, unit, 0]},
            {"scale": [-1, 1, 1]},  # mirrored, but holds no part of the mesh
        ]
        document["skins"] = [{"joints": [2, 3, 4], "inverseBindMatrices": first}]
        document["meshes"][0]["primitives"][0]["attributes"].update(
            JOINTS_0=first + 1, WEIGHTS_0=first + 2
        )

    # Every joint binds at the origin; the second one sits 1 m up, so it lifts its corner.
    data = struct.pack("<16f", unit, 0, 0, 0, 0, unit, 0, 0, 0, 0, unit, 0, 0, 0, 0, 1) * 3
    data += struct.pack("<16B", 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0)
    data += struct.pack("<16f", 1, 0, 0, 0, 1, 0, 0, 0, 0.5, 0.5, 0, 0, 1, 0, 0, 0)
    path = _append(write_glb(tmp_path / "model.glb", edit), data)

    app, mesh, area = _read(monkeypatch, path)

    assert app.imports == 0
    # The top corner is held half by each joint: 1 m, plus half of the 1 m lift.
    assert _box(mesh) == ([0, -1000, 0], [1000, 0, 1500])
    assert _volume(mesh) == pytest.approx(1.5e9 / 6, rel=1e-5)


def test_a_morph_target_in_use_shapes_the_model(tmp_path, monkeypatch):
    def edit(document):
        first = _attach(document, (5126, "VEC3", 4, 48))
        document["meshes"][0]["primitives"][0]["targets"] = [{"POSITION": first}]
        document["meshes"][0]["weights"] = [0.5]

    offsets = struct.pack("<12f", 0, 0, 0, 4, 0, 0, 0, 0, 0, 0, 0, 0)
    path = _append(write_glb(tmp_path / "model.glb", edit), offsets)
    app, mesh, area = _read(monkeypatch, path)
    assert _box(mesh) == ([0, -1000, 0], [3000, 0, 1000])


def test_a_buffer_inside_the_document_is_read(tmp_path, monkeypatch):
    path = write_glb(tmp_path / "plain.glb")
    content = path.read_bytes()
    data = content[28 + struct.unpack_from("<I", content, 12)[0] :]
    uri = "data:application/octet-stream;base64," + base64.b64encode(data).decode()
    path = write_glb(
        tmp_path / "model.glb", lambda document: document["buffers"][0].update(uri=uri)
    )
    glb.check(path)
    app, mesh, area = _read(monkeypatch, path)
    assert _box(mesh) == ([0, -1000, 0], [1000, 0, 1000])


def test_triangles_freecad_leaves_out_come_from_the_file(tmp_path, monkeypatch):
    app, mesh, area = _read(monkeypatch, write_glb(tmp_path / "model.glb"), lost=1)
    assert app.imports == 1
    assert len(mesh) == 4
    assert area == pytest.approx(glb.area(mesh))


def test_a_face_joined_from_coplanar_triangles_is_triangulated_again(monkeypatch):
    """FreeCAD hands two triangles of one plane over as a single four-cornered face."""
    corners = [(0, 0, 0), (1000, 0, 0), (1000, 2000, 0), (0, 2000, 0)]
    face = types.SimpleNamespace(Vertexes=corners)
    shape = types.SimpleNamespace(
        Faces=[face], tessellate=lambda deflection: (corners, [(0, 1, 2), (0, 2, 3)])
    )
    node = types.SimpleNamespace(TypeId="Part::Feature", getParentGeoFeatureGroup=lambda: None)
    scratch = types.SimpleNamespace(Name="Scratch", Objects=[node])
    app = types.SimpleNamespace(
        newDocument=lambda *args, **kwargs: scratch, closeDocument=lambda name: None
    )
    for name, attributes in {
        "Import": {"insert": lambda path, document: None},
        "Mesh": {"Mesh": lambda triangles: triangles},
        "Part": {"getShape": lambda obj: shape, "makeCompound": lambda faces: shape},
    }.items():
        monkeypatch.setitem(sys.modules, name, types.SimpleNamespace(**attributes))

    mesh = freecad_driver._import_glb_mesh(app, "model.glb")

    assert mesh == [[corners[0], corners[1], corners[2]], [corners[0], corners[2], corners[3]]]


@pytest.mark.freecad
@pytest.mark.skipif(
    not os.environ.get("FREECAD_TEST_EXECUTABLE"), reason="FREECAD_TEST_EXECUTABLE is not set"
)
def test_real_glb_lands_as_a_mesh_in_millimetres(tmp_path):
    bridge = FreecadBridge(os.environ["FREECAD_TEST_EXECUTABLE"], allowed_roots=[tmp_path])
    document = tmp_path / "meshy.FCStd"
    bridge.create_document(str(document))

    result = bridge.import_geometry(str(document), str(write_glb(tmp_path / "tetra.glb")), "Tetra")

    assert "source.area" in result["verified"]
    inspected = bridge.inspect_document(str(document))
    (tetra,) = [item for item in inspected["objects"] if item["name"] == "Tetra"]
    assert tetra["type_id"] == "Mesh::Feature"
    assert tetra["mesh"]["facets"] == 4
    # Metres become millimetres, and glTF's Y-up becomes FreeCAD's Z-up: +Y goes to +Z.
    box = tetra["mesh"]["bounding_box"]
    assert box["min"] == pytest.approx([0.0, -1000.0, 0.0])
    assert box["max"] == pytest.approx([1000.0, 0.0, 1000.0])


@pytest.mark.freecad
@pytest.mark.skipif(
    not os.environ.get("FREECAD_TEST_EXECUTABLE"), reason="FREECAD_TEST_EXECUTABLE is not set"
)
def test_real_scaled_nodes_land_where_the_file_puts_them(tmp_path):
    bridge = FreecadBridge(os.environ["FREECAD_TEST_EXECUTABLE"], allowed_roots=[tmp_path])
    document = tmp_path / "meshy.FCStd"
    bridge.create_document(str(document))

    result = bridge.import_geometry(
        str(document), str(write_glb(tmp_path / "tetra.glb", _nested)), "Tetra"
    )

    mesh = result["object"]["mesh"]
    assert mesh["facets"] == 4
    assert mesh["volume"] == pytest.approx(24e9 / 6, rel=1e-5)
    assert mesh["bounding_box"]["min"] == pytest.approx([1000, -2000, -6000], abs=0.01)
    assert mesh["bounding_box"]["max"] == pytest.approx([3000, 0, 0], abs=0.01)
