"""GLB import: the bridge gate everywhere, the host read-back on a real FreeCAD."""

import base64
import json
import math
import os
import struct
from pathlib import Path

import pytest

from meshy_dcc_freecad import glb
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


def _required(*names):
    return lambda document: document.update(extensionsRequired=list(names))


def _sparse_skin(document):
    document["accessors"].append({"componentType": 5126, "sparse": {"count": 1}})
    document["skins"] = [{"joints": [0], "inverseBindMatrices": 2}]
    document["nodes"][0]["skin"] = 0


def _sparse_weights(document):
    document["accessors"].append({"componentType": 5126, "count": 4, "sparse": {"count": 1}})
    document["meshes"][0]["primitives"][0]["attributes"].update(JOINTS_0=2, WEIGHTS_0=2)


def _sparse_weights_in_use(document):
    _sparse_weights(document)
    document["skins"] = [{"joints": [0]}]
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
        (_required("EXT_meshopt_compression"), "EXT_meshopt_compression"),
        (_accessor(0, componentType=5122), "quantized"),
        (_accessor(0, sparse={"count": 1}), "sparse"),
        (_accessor(1, sparse={"count": 1}), "sparse"),
        (_sparse_weights_in_use, "sparse geometry"),
        (_sparse_skin, "sparse"),
        (_node(scale=[1, 0, 1]), "scaled to zero"),
        (lambda document: document["buffers"][0].update(uri="other.bin"), "another file"),
        (_required("KHR_draco_mesh_compression"), "KHR_draco_mesh_compression"),
        (_required("VENDOR_new_shapes"), "VENDOR_new_shapes"),
        (lambda document: document.pop("accessors"), "damaged"),
    ],
)
def test_a_glb_that_cannot_be_read_as_meant_is_refused(tmp_path, monkeypatch, edit, reason):
    bridge = FreecadBridge(allowed_roots=[tmp_path])
    monkeypatch.setattr(bridge, "_mutate_document", lambda *args: pytest.fail("FreeCAD was called"))
    model = write_glb(tmp_path / "model.glb", edit)

    with pytest.raises(BridgeError, match=reason):
        bridge.import_geometry(str(tmp_path / "scene.FCStd"), str(model), "Model")


@pytest.mark.parametrize("content", [b"not a model", b"glTF", b"glTF" + bytes(12) + b"JSON{"])
def test_a_file_that_is_not_a_glb_is_refused(tmp_path, content):
    (tmp_path / "model.glb").write_bytes(content)
    with pytest.raises(BridgeError, match="damaged"):
        FreecadBridge(allowed_roots=[tmp_path]).import_geometry(
            str(tmp_path / "scene.FCStd"), str(tmp_path / "model.glb"), "Model"
        )


@pytest.mark.parametrize(
    "edit",
    [
        _primitive(mode=4),
        _lines_in_a_second_mesh,
        _sparse_weights,  # nothing follows a skeleton, so they place nothing
        _required("KHR_mesh_quantization", "EXT_texture_webp", "KHR_materials_unlit"),
        _required("KHR_animation_pointer", "KHR_lights_punctual", "KHR_xmp_json_ld"),
    ],
)
def test_a_glb_whose_scene_holds_only_triangles_is_accepted(tmp_path, monkeypatch, edit):
    bridge = FreecadBridge(allowed_roots=[tmp_path])
    monkeypatch.setattr(bridge, "_mutate_document", lambda *args: {"object": "Model"})
    model = write_glb(tmp_path / "model.glb", edit)
    assert bridge.import_geometry(str(tmp_path / "scene.FCStd"), str(model), "Model")


def _box(triangles):
    corners = list(zip(*(p for t in triangles for p in t)))
    return [round(min(c), 3) + 0 for c in corners], [round(max(c), 3) + 0 for c in corners]


def _volume(triangles):
    """Positive when the triangles face outwards."""
    return (
        sum(
            a[0] * (b[1] * c[2] - b[2] * c[1])
            - a[1] * (b[0] * c[2] - b[2] * c[0])
            + a[2] * (b[0] * c[1] - b[1] * c[0])
            for a, b, c in triangles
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
        (lambda document: None, [0, -1000, 0], [1000, 0, 1000], 1),
        (_node(translation=[1, 2, 3]), [1000, -4000, 2000], [2000, -3000, 3000], 1),
        (_node(scale=[2, 2, 2]), [0, -2000, 0], [2000, 0, 2000], 8),
        (_node(scale=[2, 0.5, 3]), [0, -3000, 0], [2000, 0, 500], 3),
        # Its volume stays 1: FreeCAD's importer drops this stretching without an error.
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
def test_a_part_lands_where_the_file_puts_it(tmp_path, edit, low, high, volume):
    triangles = glb.read_triangles(write_glb(tmp_path / "model.glb", edit))

    assert len(triangles) == 4
    assert _box(triangles) == (low, high)
    assert _volume(triangles) == pytest.approx(volume * 1e9 / 6, rel=1e-5)


@pytest.mark.parametrize("scale", [0.01, 1])
def test_a_rigged_model_follows_its_skeleton_and_not_its_own_node(tmp_path, scale):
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

    triangles = glb.read_triangles(path)

    # The top corner is held half by each joint: 1 m, plus half of the 1 m lift.
    assert _box(triangles) == ([0, -1000, 0], [1000, 0, 1500])
    assert _volume(triangles) == pytest.approx(1.5e9 / 6, rel=1e-5)


def test_the_corner_a_rigged_face_starts_with_does_not_turn_it_over(tmp_path):
    """One corner follows a mirrored joint and two do not, whichever comes first."""

    def edit(document):
        first = _attach(
            document, (5121, "VEC4", 4, 16), (5121, "VEC4", 4, 16), (5121, "SCALAR", 3, 3)
        )
        document["nodes"] = [
            {"children": [1, 2, 3]},
            {"mesh": 0, "skin": 0},
            {},
            {"scale": [-1, 1, 1]},
        ]
        document["skins"] = [{"joints": [2, 3]}]
        primitive = document["meshes"][0]["primitives"][0]
        primitive["attributes"].update(JOINTS_0=first, WEIGHTS_0=first + 1)
        primitive["indices"] = first + 2

    faces = set()
    for order in ((1, 2, 3), (2, 3, 1), (3, 1, 2)):
        joints = bytes([0] * 4 + [1, 0, 0, 0] + [0] * 8)
        data = joints + bytes([255, 0, 0, 0] * 4) + bytes(order)
        (face,) = glb.read_triangles(_append(write_glb(tmp_path / "model.glb", edit), data))
        start = face.index(min(face))
        faces.add(face[start:] + face[:start])
    assert len(faces) == 1


def test_a_morph_target_in_use_shapes_the_model(tmp_path):
    def edit(document):
        first = _attach(document, (5126, "VEC3", 4, 48))
        document["meshes"][0]["primitives"][0]["targets"] = [{"POSITION": first}]
        document["meshes"][0]["weights"] = [0.5]

    offsets = struct.pack("<12f", 0, 0, 0, 4, 0, 0, 0, 0, 0, 0, 0, 0)
    path = _append(write_glb(tmp_path / "model.glb", edit), offsets)
    triangles = glb.read_triangles(path)
    assert _box(triangles) == ([0, -1000, 0], [3000, 0, 1000])


def test_a_buffer_inside_the_document_is_read(tmp_path):
    path = write_glb(tmp_path / "plain.glb")
    content = path.read_bytes()
    data = content[28 + struct.unpack_from("<I", content, 12)[0] :]
    uri = "data:application/octet-stream;base64," + base64.b64encode(data).decode()
    path = write_glb(
        tmp_path / "model.glb", lambda document: document["buffers"][0].update(uri=uri)
    )
    glb.check(path)
    triangles = glb.read_triangles(path)
    assert _box(triangles) == ([0, -1000, 0], [1000, 0, 1000])


@pytest.mark.parametrize(("component", "layout"), [(5121, "B"), (5123, "H"), (5125, "I")])
def test_every_index_width_is_read(tmp_path, component, layout):
    def edit(document):
        document["accessors"][1].update(bufferView=2, componentType=component)
        document["bufferViews"].append(
            {"buffer": 0, "byteOffset": 72, "byteLength": struct.calcsize("12" + layout)}
        )

    data = struct.pack("<12" + layout, 0, 2, 1, 0, 1, 3, 0, 3, 2, 1, 2, 3)
    path = _append(write_glb(tmp_path / "model.glb", edit), data)
    assert glb.read_triangles(path) == glb.read_triangles(write_glb(tmp_path / "plain.glb"))


def test_vertices_without_indices_and_interleaved_with_normals_are_read(tmp_path):
    def edit(document):
        document["bufferViews"][0].update(byteOffset=72, byteLength=12 * 24, byteStride=24)
        document["accessors"][0].update(count=12, byteOffset=12)
        del document["meshes"][0]["primitives"][0]["indices"]

    corners = [(0, 0, 0), (1, 0, 0), (0, 1, 0), (0, 0, 1)]
    order = [0, 2, 1, 0, 1, 3, 0, 3, 2, 1, 2, 3]
    data = b"".join(struct.pack("<6f", 9, 9, 9, *corners[n]) for n in order)
    path = _append(write_glb(tmp_path / "model.glb", edit), data)
    assert glb.read_triangles(path) == glb.read_triangles(write_glb(tmp_path / "plain.glb"))


def test_a_file_without_geometry_is_empty_and_not_damaged(tmp_path):
    def edit(document):
        for name in ("buffers", "bufferViews", "accessors", "meshes"):
            del document[name]
        document["nodes"] = [{}]

    path = write_glb(tmp_path / "model.glb", edit)
    glb.check(path)
    assert glb.read_triangles(path) == []


def test_only_the_scene_the_file_opens_with_is_read(tmp_path):
    def edit(document):
        document["nodes"].append({"mesh": 0, "translation": [5, 0, 0]})
        document["scenes"].append({"nodes": [1]})
        document["scene"] = 1

    triangles = glb.read_triangles(write_glb(tmp_path / "model.glb", edit))
    assert len(triangles) == 4
    assert _box(triangles) == ([5000, -1000, 0], [6000, 0, 1000])


def test_a_triangle_without_surface_is_left_out_and_a_thin_one_is_not(tmp_path):
    """FreeCAD drops a triangle with two corners at one point and keeps one drawn as a line."""

    def edit(document):
        document["accessors"][0].update(bufferView=2, count=9)
        document["bufferViews"].append({"buffer": 0, "byteOffset": 72, "byteLength": 108})
        del document["meshes"][0]["primitives"][0]["indices"]

    whole = (0, 0, 0, 1, 0, 0, 0, 1, 0)
    double = (0, 0, 0, 0, 0, 0, 0, 1, 0)
    line = (0, 0, 0, 1, 0, 0, 2, 0, 0)
    path = _append(
        write_glb(tmp_path / "model.glb", edit), struct.pack("<27f", *whole, *double, *line)
    )
    assert [glb.area([t]) for t in glb.read_triangles(path)] == [5e5, 0]


def _short_morph(document):
    document["accessors"].append({**document["accessors"][0], "count": 3})
    document["meshes"][0]["primitives"][0]["targets"] = [{"POSITION": 2}]
    document["meshes"][0]["weights"] = [1]


def _short_weights(document):
    _sparse_weights_in_use(document)
    document["accessors"][2] = {
        "bufferView": 0,
        "componentType": 5121,
        "count": 3,
        "type": "VEC4",
    }


def _part_used_twice(document):
    document["nodes"].append({"translation": [5, 0, 0], "children": [0]})
    document["scenes"][0]["nodes"] = [0, 1]


def _patched(offset, layout, value):
    """Overwrite one value in the binary chunk."""

    def damage(path):
        content = bytearray(path.read_bytes())
        start = 28 + struct.unpack_from("<I", content, 12)[0]
        struct.pack_into(layout, content, start + offset, value)
        path.write_bytes(content)

    return damage


def _shortened(path):
    path.write_bytes(path.read_bytes()[:-10])


@pytest.mark.parametrize(
    ("edit", "damage", "reason"),
    [
        (None, _patched(48, "<H", 4), "vertex 5 of 4"),
        (None, _patched(0, "<f", math.nan), "not a finite number"),
        (None, _patched(0, "<f", math.inf), "not a finite number"),
        (None, _patched(0, "<f", 1e36), "not a finite number"),  # too large in millimetres
        (None, _shortened, "bytes are there"),
        (_accessor(0, count=5), None, "buffer"),  # runs into the next array
        (_accessor(1, count=11), None, "whole triangles"),
        (_accessor(1, count=9999), None, "buffer"),
        (_accessor(0, type="VEC2"), None, "VEC2 instead of VEC3"),
        (_short_morph, None, "3 values for 4 vertices"),
        (_short_weights, None, "3 values for 4 vertices"),
    ],
)
def test_damaged_data_is_an_error_that_says_so(tmp_path, edit, damage, reason):
    path = write_glb(tmp_path / "model.glb", edit or (lambda document: None))
    if damage:
        damage(path)
    glb.check(path)  # the document itself is fine
    with pytest.raises(ValueError, match="is damaged .*" + reason):
        glb.read_triangles(path)


@pytest.mark.parametrize(
    ("edit", "reason"),
    [
        (_node(rotation=[0, 0, 0, 0]), "a rotation without a direction"),
        (_part_used_twice, "node 0 is in the scene twice"),
    ],
)
def test_a_damaged_scene_is_refused_before_freecad_starts(tmp_path, edit, reason):
    with pytest.raises(ValueError, match="is damaged .*" + reason):
        glb.check(write_glb(tmp_path / "model.glb", edit))


@pytest.mark.freecad
@pytest.mark.skipif(
    not os.environ.get("FREECAD_TEST_EXECUTABLE"), reason="FREECAD_TEST_EXECUTABLE is not set"
)
def test_real_glb_lands_as_a_mesh_in_millimetres(tmp_path):
    bridge = FreecadBridge(os.environ["FREECAD_TEST_EXECUTABLE"], allowed_roots=[tmp_path])
    document = tmp_path / "meshy.FCStd"
    bridge.create_document(str(document))

    result = bridge.import_geometry(str(document), str(write_glb(tmp_path / "tetra.glb")), "Tetra")

    assert {"source.triangles", "source.area"} <= set(result["verified"])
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
