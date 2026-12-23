"""GLB import: the bridge gate everywhere, the host read-back on a real FreeCAD."""

import json
import os
import struct
import sys
import types
from pathlib import Path

import pytest

from meshy_dcc_freecad import freecad_driver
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


def _accessor(index, **values):
    return lambda document: document["accessors"][index].update(values)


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


def test_a_face_joined_from_coplanar_triangles_is_triangulated_again(monkeypatch):
    """FreeCAD hands two triangles of one plane over as a single four-cornered face."""
    corners = [(0, 0, 0), (1000, 0, 0), (1000, 2000, 0), (0, 2000, 0)]
    face = types.SimpleNamespace(Vertexes=corners, Area=2e6)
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

    mesh, area = freecad_driver._read_glb_mesh(app, "model.glb")

    assert mesh == [[corners[0], corners[1], corners[2]], [corners[0], corners[2], corners[3]]]
    assert area == 2e6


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
