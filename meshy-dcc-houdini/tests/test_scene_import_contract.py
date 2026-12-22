"""Scene import contract: standard request, readback, scene settings and the capability declaration."""

from __future__ import annotations

import json
import struct
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Optional
from unittest.mock import MagicMock

import jsonschema
import pytest
import yaml
from test_import_to_scene import (
    _NODE_PARMS,
    FakeHipFile,
    FakeHou,
    FakeNode,
    _load_script,
    write_glb,
    write_obj_with_mtl,
)

SKILL_DIR = Path(__file__).parent.parent / "src" / "meshy_dcc_houdini" / "skills" / "houdini-import-to-scene"


@pytest.fixture()
def script() -> ModuleType:
    return _load_script()


@pytest.fixture()
def hou(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeHou:
    import sys

    fake = FakeHou(tmp_path / "houdini_home")
    # Scene-wide settings an import must leave alone.
    fake.setFps = MagicMock()
    fake.playbar = MagicMock()
    fake.setUnitLength = MagicMock()
    monkeypatch.setitem(sys.modules, "hou", fake)
    return fake


def _standard_request(local_path: str, fmt: str) -> dict:
    """An ImportToSceneRequest as a caller builds it from a downloaded file."""
    return {
        "descriptor": {
            "asset_id": "Stone Golem",
            "variants": [{"local_path": local_path, "format": fmt, "preferred": True}],
            "extra": {"display_name": "Stone Golem"},
        },
        "material_mode": "as_authored",
        "extra": {"animation": False},
    }


def _glb(tmp_path: Path) -> str:
    return str(write_glb(tmp_path / "golem.glb", [{"name": "stone"}]))


def test_tool_schema_accepts_the_standard_request():
    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]

    jsonschema.validate(_standard_request("/tmp/a.glb", "glb"), tool["input_schema"])


def test_standard_request_imports_and_reports_nodes(script: ModuleType, hou: FakeHou, tmp_path: Path):
    result = script.import_to_scene(**_standard_request(_glb(tmp_path), "glb"))

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"][0] == "/obj/Stone_Golem"


def test_an_import_that_reads_no_geometry_is_a_failure(
    script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    empty = SimpleNamespace(intrinsicValue={"pointcount": 0, "primitivecount": 0}.get)
    monkeypatch.setattr(FakeNode, "geometry", lambda self: empty, raising=False)

    result = script.import_to_scene(**_standard_request(_glb(tmp_path), "glb"))

    assert result["error"] == "nothing_imported"
    assert result["success"] is False
    assert "/obj/Stone_Golem" not in hou.registry
    # The context is a failed ImportToSceneResult, so callers can show error_message.
    assert result["context"]["imported_nodes"] == []
    assert "read no geometry" in result["context"]["error_message"]


def test_an_import_with_geometry_is_a_success(
    script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    geometry = SimpleNamespace(intrinsicValue={"pointcount": 3, "primitivecount": 1}.get)
    monkeypatch.setattr(FakeNode, "geometry", lambda self: geometry, raising=False)

    result = script.import_to_scene(**_standard_request(_glb(tmp_path), "glb"))

    assert result["success"] is True, result


def test_import_leaves_frame_rate_and_scene_settings_alone(script: ModuleType, hou: FakeHou, tmp_path: Path):
    result = script.import_to_scene(**_standard_request(_glb(tmp_path), "glb"))

    assert result["success"] is True, result
    hou.setFps.assert_not_called()
    assert hou.playbar.method_calls == []
    hou.setUnitLength.assert_not_called()


def test_skip_existing_reports_the_node_already_in_the_scene(script: ModuleType, hou: FakeHou, tmp_path: Path):
    hou.obj.createNode("geo", "Stone_Golem")

    result = script.import_to_scene(skip_existing=True, **_standard_request(_glb(tmp_path), "glb"))

    assert result["success"] is True
    assert result["context"]["imported_nodes"] == ["/obj/Stone_Golem"]
    assert result["context"]["extra"]["skipped"] is True


def _source_folder(tmp_path: Path, fmt: str) -> Path:
    """A folder standing in for the caller's download folder, holding one *fmt* file."""
    folder = tmp_path / "download"
    folder.mkdir()
    if fmt == "glb":
        return write_glb(folder / "golem.glb", [{"name": "stone"}])
    if fmt == "obj":
        return write_obj_with_mtl(folder / "golem.obj")
    source = folder / "golem.fbx"
    source.write_bytes(b"Kaydara FBX Binary")
    return source


@pytest.mark.parametrize("fmt, reader_type", [("glb", "gltf"), ("obj", "file"), ("fbx", "file")])
def test_each_format_imports_through_a_locked_reader(
    script: ModuleType, hou: FakeHou, tmp_path: Path, fmt: str, reader_type: str
):
    # FBX is not declared, but a direct call still imports it.
    source = _source_folder(tmp_path, fmt)

    result = script.import_to_scene(**_standard_request(str(source), fmt))

    assert result["success"] is True, result
    reader = hou.registry[f"/obj/Stone_Golem/{reader_type}1"]
    # Hard-locked: the cooked geometry is saved with the scene and the file is never read again.
    assert reader.hard_locked is True
    assert result["context"]["imported_nodes"][:2] == ["/obj/Stone_Golem", reader.path()]


def test_a_glb_is_read_through_the_gltf_sop_file_parm(script: ModuleType, hou: FakeHou, tmp_path: Path):
    source = _glb(tmp_path)

    result = script.import_to_scene(**_standard_request(source, "glb"))

    assert result["success"] is True, result
    # Houdini 22 creates gltf::2.0, whose file parm is gltffile; it has no filename parm.
    assert hou.registry["/obj/Stone_Golem/gltf1"].parms["gltffile"].value == source


def test_an_older_gltf_sop_is_read_through_filename(
    script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setitem(_NODE_PARMS, "gltf", {"filename": ""})
    source = _glb(tmp_path)

    result = script.import_to_scene(**_standard_request(source, "glb"))

    assert result["success"] is True, result
    assert hou.registry["/obj/Stone_Golem/gltf1"].parms["filename"].value == source


def test_a_reader_without_a_file_parm_fails_and_leaves_no_container(
    script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setitem(_NODE_PARMS, "gltf", {})

    result = script.import_to_scene(**_standard_request(_glb(tmp_path), "glb"))

    assert result["success"] is False
    assert "/obj/Stone_Golem" not in hou.registry
    assert result["context"]["imported_nodes"] == []
    assert "file parameter" in result["context"]["error_message"]


def test_a_reader_that_cannot_be_created_fails_and_leaves_no_container(
    script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    create = FakeNode.createNode

    def _no_gltf_sop(self: FakeNode, node_type: str, node_name=None) -> FakeNode:
        if node_type == "gltf":
            raise RuntimeError("Invalid node type name")
        return create(self, node_type, node_name)

    monkeypatch.setattr(FakeNode, "createNode", _no_gltf_sop)

    result = script.import_to_scene(**_standard_request(_glb(tmp_path), "glb"))

    assert result["success"] is False
    assert "/obj/Stone_Golem" not in hou.registry
    assert "Invalid node type name" in result["context"]["error_message"]


def test_a_reader_that_returns_no_geometry_is_a_failure(
    script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(FakeNode, "geometry", lambda self: None)

    result = script.import_to_scene(**_standard_request(_glb(tmp_path), "glb"))

    assert result["success"] is False
    assert "/obj/Stone_Golem" not in hou.registry
    assert result["context"]["imported_nodes"] == []
    assert "read no geometry" in result["context"]["error_message"]


def test_reader_errors_reported_without_raising_fail_the_import(
    script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(FakeNode, "errors", lambda self: ["Unable to read file"])

    result = script.import_to_scene(**_standard_request(str(_source_folder(tmp_path, "fbx")), "fbx"))

    assert result["success"] is False
    assert "/obj/Stone_Golem" not in hou.registry
    assert "Unable to read file" in result["context"]["error_message"]


@pytest.mark.parametrize(
    ("error", "name"),
    [
        (ValueError("Error while cooking. /Users/alice/private.fbx"), "ValueError"),
        (struct.error("Error while cooking."), "StructError"),
    ],
)
def test_a_cook_that_raises_fails_with_an_import_result(
    script: ModuleType,
    hou: FakeHou,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    name: str,
):
    def _fail(self: FakeNode, force: bool = False) -> None:
        raise error

    monkeypatch.setattr(FakeNode, "cook", _fail)

    result = script.import_to_scene(**_standard_request(str(_source_folder(tmp_path, "obj")), "obj"))

    assert result["error"] == "import_failed"
    assert result["_meta"] == {"dcc.error": {"type": name}}
    assert result["success"] is False
    assert "/obj/Stone_Golem" not in hou.registry
    assert result["context"]["imported_nodes"] == []
    assert "Error while cooking" in result["context"]["error_message"]


def _textured_obj(tmp_path: Path) -> Path:
    source = write_obj_with_mtl(tmp_path / "download" / "golem.obj")
    (source.parent / "stone.png").write_bytes(b"stone texture")
    with (source.parent / "asset.mtl").open("a", encoding="utf-8") as handle:
        handle.write("map_Kd stone.png\n")
    return source


def _bound_texture(hou: FakeHou) -> Path:
    shader = hou.registry["/mat/Stone_Golem_brushed_metal"]
    return Path(shader.parm("basecolor_texture").eval())


def test_textures_outlive_the_source_folder(script: ModuleType, hou: FakeHou, tmp_path: Path):
    import shutil

    source = _textured_obj(tmp_path)

    result = script.import_to_scene(**_standard_request(str(source), "obj"))
    shutil.rmtree(source.parent)

    assert result["success"] is True, result
    assert result["context"]["warnings"] == []
    # An unsaved scene keeps them in the user's Houdini directory.
    assert _bound_texture(hou) == tmp_path / "houdini_home" / "meshy_dcc" / "tex" / "Stone_Golem" / "stone.png"
    assert _bound_texture(hou).read_bytes() == b"stone texture"


def test_a_saved_scene_keeps_textures_beside_the_hip_file(script: ModuleType, hou: FakeHou, tmp_path: Path):
    hou.hipFile = FakeHipFile(tmp_path / "shot" / "scene.hip")

    result = script.import_to_scene(**_standard_request(str(_textured_obj(tmp_path)), "obj"))

    assert result["success"] is True, result
    assert _bound_texture(hou) == tmp_path / "shot" / "tex" / "Stone_Golem" / "stone.png"


def test_a_texture_copy_never_replaces_a_different_file(script: ModuleType, hou: FakeHou, tmp_path: Path):
    kept = tmp_path / "houdini_home" / "meshy_dcc" / "tex" / "Stone_Golem" / "stone.png"
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"an earlier import")

    script.import_to_scene(**_standard_request(str(_textured_obj(tmp_path)), "obj"))

    assert kept.read_bytes() == b"an earlier import"
    assert _bound_texture(hou) == kept.with_name("stone_1.png")
    assert _bound_texture(hou).read_bytes() == b"stone texture"


def test_a_texture_that_cannot_be_copied_is_reported_not_bound(
    script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(FakeHou, "homeHoudiniDirectory", lambda self: (_ for _ in ()).throw(OSError("read-only")))

    result = script.import_to_scene(**_standard_request(str(_textured_obj(tmp_path)), "obj"))

    assert result["success"] is True, result
    assert [w["code"] for w in result["context"]["warnings"]] == ["material_fallback"]
    assert "could not be copied" in result["context"]["extra"]["unapplied_required"][0]
    assert hou.registry["/mat/Stone_Golem_brushed_metal"].parm("basecolor_texture").eval() == ""


def _channel_textures(folder: Path, *channels: str) -> dict:
    folder.mkdir(exist_ok=True)
    textures = {}
    for channel in channels:
        (folder / f"golem_{channel}.png").write_bytes(channel.encode())
        textures[channel] = str(folder / f"golem_{channel}.png")
    return textures


def test_channel_textures_become_one_shader_kept_outside_the_source_folder(
    script: ModuleType, hou: FakeHou, tmp_path: Path
):
    import shutil

    source = _source_folder(tmp_path, "fbx")
    request = _standard_request(str(source), "fbx")
    channels = ("base_color", "metallic", "roughness", "normal", "emission", "height")
    request["descriptor"]["extra"]["textures"] = _channel_textures(source.parent, *channels)

    result = script.import_to_scene(**request)
    shutil.rmtree(source.parent)

    assert result["success"] is True, result
    assert result["context"]["warnings"] == []
    assert result["context"]["extra"]["status"] == "as_authored"
    shader = hou.registry["/mat/Stone_Golem_textures"]
    kept = tmp_path / "houdini_home" / "meshy_dcc" / "tex" / "Stone_Golem"
    for channel, parm in (
        ("base_color", "basecolor_texture"),
        ("metallic", "metallic_texture"),
        ("roughness", "rough_texture"),
        ("normal", "baseNormal_texture"),
        ("emission", "emitcolor_texture"),
        ("height", "dispTex_texture"),
    ):
        assert Path(shader.parm(parm).eval()) == kept / f"golem_{channel}.png"
        assert (kept / f"golem_{channel}.png").read_bytes() == channel.encode()
    for parm in ("basecolor_useTexture", "metallic_useTexture", "rough_useTexture", "emitcolor_useTexture"):
        assert shader.parm(parm).eval() == 1
    assert shader.parm("baseBumpAndNormal_enable").eval() == 1
    assert shader.parm("baseBumpAndNormal_type").eval() == "normal"
    assert shader.parm("dispTex_enable").eval() == 1
    assert hou.registry["/obj/Stone_Golem"].parm("shop_materialpath").eval() == "/mat/Stone_Golem_textures"


def test_a_packed_metallic_roughness_texture_is_reported_not_used(script: ModuleType, hou: FakeHou, tmp_path: Path):
    source = _source_folder(tmp_path, "fbx")
    request = _standard_request(str(source), "fbx")
    request["descriptor"]["extra"]["textures"] = _channel_textures(source.parent, "base_color", "metallic_roughness")

    result = script.import_to_scene(**request)

    assert result["success"] is True, result
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "unsupported_feature"
    assert "metallic_roughness" in warning["message"]
    assert hou.registry["/mat/Stone_Golem_textures"].parm("metallic_useTexture").eval() == 0


@pytest.mark.parametrize("channel", ["metallic_roughness", "ambient_occlusion"])
def test_textures_that_cannot_be_used_keep_the_files_own_material(
    script: ModuleType, hou: FakeHou, tmp_path: Path, channel: str
):
    source = _textured_obj(tmp_path)
    request = _standard_request(str(source), "obj")
    request["descriptor"]["extra"]["textures"] = _channel_textures(source.parent, channel)

    result = script.import_to_scene(**request)

    assert result["success"] is True, result
    assert "/mat/Stone_Golem_textures" not in hou.registry
    assert _bound_texture(hou).read_bytes() == b"stone texture"
    assert [w["code"] for w in result["context"]["warnings"]] == ["unsupported_feature"]


def test_textures_that_cannot_be_copied_keep_the_files_own_material(script: ModuleType, hou: FakeHou, tmp_path: Path):
    source = _textured_obj(tmp_path)
    request = _standard_request(str(source), "obj")
    request["descriptor"]["extra"]["textures"] = {"base_color": str(tmp_path / "gone" / "golem_base_color.png")}

    result = script.import_to_scene(**request)

    assert result["success"] is True, result
    assert "/mat/Stone_Golem_textures" not in hou.registry
    assert _bound_texture(hou).read_bytes() == b"stone texture"
    assert [w["code"] for w in result["context"]["warnings"]] == ["missing_textures"]


def test_a_metallic_map_that_cannot_be_copied_leaves_the_shader_non_metallic(
    script: ModuleType, hou: FakeHou, tmp_path: Path
):
    source = _source_folder(tmp_path, "fbx")
    request = _standard_request(str(source), "fbx")
    textures = _channel_textures(source.parent, "base_color", "roughness")
    textures["metallic"] = str(tmp_path / "gone" / "golem_metallic.png")
    request["descriptor"]["extra"]["textures"] = textures

    result = script.import_to_scene(**request)

    assert result["success"] is True, result
    shader = hou.registry["/mat/Stone_Golem_textures"]
    assert shader.parm("metallic_useTexture").eval() == 0
    assert shader.parm("metallic").eval() == 0.0
    assert shader.parm("rough").eval() == 1.0
    assert [w["code"] for w in result["context"]["warnings"]] == ["missing_textures"]


@pytest.mark.parametrize("material_mode", ["default_gray", "skip"])
def test_channel_textures_are_not_used_when_materials_are_not_wanted(
    script: ModuleType, hou: FakeHou, tmp_path: Path, material_mode: str
):
    source = _source_folder(tmp_path, "fbx")
    request = dict(_standard_request(str(source), "fbx"), material_mode=material_mode)
    request["descriptor"]["extra"]["textures"] = _channel_textures(source.parent, "base_color")

    result = script.import_to_scene(**request)

    assert result["success"] is True, result
    assert "/mat/Stone_Golem_textures" not in hou.registry
    assert not (tmp_path / "houdini_home" / "meshy_dcc").exists()


def test_an_emission_texture_makes_the_shader_emit_white_times_the_texture(
    script: ModuleType, hou: FakeHou, tmp_path: Path
):
    source = _source_folder(tmp_path, "glb")
    request = _standard_request(str(source), "glb")
    request["descriptor"]["extra"]["textures"] = _channel_textures(source.parent, "base_color", "emission")

    result = script.import_to_scene(**request)

    assert result["success"] is True, result
    shader = hou.registry["/mat/Stone_Golem_textures"]
    # The shader multiplies the texture by emitcolor, so it is set rather than left to the node default.
    assert shader.parmTuple("emitcolor").eval() == [1.0, 1.0, 1.0]
    assert shader.parm("emitint").eval() == 1.0
    assert shader.parm("emitcolor_useTexture").eval() == 1


# ── textures inside a glb ──────────────────────────────────────────────────


def _textured_glb(path: Path, material: dict, images: list, textures: Optional[list] = None) -> Path:
    """A GLB with one *material* whose *images* (``(mime, bytes)`` or ``(mime, bytes, name)``) sit in its binary chunk.

    Texture *i* reads image *i* unless *textures* says otherwise.
    """
    blob = b""
    views, image_defs = [], []
    for index, image in enumerate(images):
        mime, data = image[0], image[1]
        views.append({"buffer": 0, "byteOffset": len(blob), "byteLength": len(data)})
        image_defs.append({"bufferView": index, "mimeType": mime, **({"name": image[2]} if len(image) > 2 else {})})
        blob += data + b"\0" * (-len(data) % 4)
    document = {
        "asset": {"version": "2.0"},
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "material": 0}]}],
        "materials": [material],
        "images": image_defs,
        "textures": textures if textures is not None else [{"source": i} for i in range(len(images))],
        "bufferViews": views,
        "buffers": [{"byteLength": len(blob)}],
    }
    payload = json.dumps(document).encode("utf-8")
    payload += b" " * (-len(payload) % 4)
    chunks = struct.pack("<II", len(payload), 0x4E4F534A) + payload + struct.pack("<II", len(blob), 0x004E4942) + blob
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(struct.pack("<III", 0x46546C67, 2, 12 + len(chunks)) + chunks)
    return path


# Laid out like DamagedHelmet: base colour, packed metallic-roughness, normal, occlusion and emissive images.
_HELMET = {
    "name": "helmet",
    "pbrMetallicRoughness": {"baseColorTexture": {"index": 0}, "metallicRoughnessTexture": {"index": 1}},
    "normalTexture": {"index": 2},
    "occlusionTexture": {"index": 3},
    "emissiveTexture": {"index": 4},
    "emissiveFactor": [1.0, 1.0, 1.0],
}
_HELMET_IMAGES = [
    ("image/jpeg", b"albedo pixels", "albedo"),
    ("image/png", b"metal-rough pixels"),
    ("image/png", b"normal pixels"),
    ("image/jpeg", b"occlusion pixels"),
    ("image/jpeg", b"emissive pixels"),
]


def _helmet(tmp_path: Path, material: Optional[dict] = None, images: Optional[list] = None, **kwargs) -> Path:
    return _textured_glb(tmp_path / "download" / "golem.glb", material or _HELMET, images or _HELMET_IMAGES, **kwargs)


def test_a_glbs_own_textures_are_kept_beside_the_scene_and_bound(script: ModuleType, hou: FakeHou, tmp_path: Path):
    import shutil

    source = _helmet(tmp_path)

    result = script.import_to_scene(**_standard_request(str(source), "glb"))
    shutil.rmtree(source.parent)

    assert result["success"] is True, result
    assert result["context"]["warnings"] == []
    assert result["context"]["extra"]["status"] == "as_authored"
    shader = hou.registry["/mat/Stone_Golem_helmet"]
    kept = tmp_path / "houdini_home" / "meshy_dcc" / "tex" / "Stone_Golem"
    for parm, name, data in (
        ("basecolor_texture", "albedo.jpg", b"albedo pixels"),
        ("metallic_texture", "golem_image1.png", b"metal-rough pixels"),
        ("rough_texture", "golem_image1.png", b"metal-rough pixels"),
        ("baseNormal_texture", "golem_image2.png", b"normal pixels"),
        ("occlusion_texture", "golem_image3.jpg", b"occlusion pixels"),
        ("emitcolor_texture", "golem_image4.jpg", b"emissive pixels"),
    ):
        assert Path(shader.parm(parm).eval()) == kept / name, parm
        assert (kept / name).read_bytes() == data
    for parm in ("basecolor_useTexture", "metallic_useTexture", "rough_useTexture", "occlusion_useTexture"):
        assert shader.parm(parm).eval() == 1, parm
    # glTF packs metallic in blue and roughness in green, and leaves both factors at 1 here.
    assert shader.parm("metallic_monoChannel").eval() == 3
    assert shader.parm("rough_monoChannel").eval() == 2
    assert shader.parm("metallic").eval() == 1.0
    assert shader.parm("rough").eval() == 1.0
    assert shader.parm("baseBumpAndNormal_enable").eval() == 1
    assert shader.parm("baseBumpAndNormal_type").eval() == "normal"
    # glTF occlusion is linear data.
    assert shader.parm("occlusion_textureColorSpace").eval() == "linear"
    assert shader.parm("emitcolor_useTexture").eval() == 1
    assert shader.parm("emitint").eval() == 1.0
    assert shader.parmTuple("emitcolor").eval() == [1.0, 1.0, 1.0]
    assert hou.registry["/obj/Stone_Golem"].parm("shop_materialpath").eval() == "/mat/Stone_Golem_helmet"


def test_a_saved_scene_keeps_a_glbs_textures_beside_the_hip_file(script: ModuleType, hou: FakeHou, tmp_path: Path):
    hou.hipFile = FakeHipFile(tmp_path / "shot" / "scene.hip")

    result = script.import_to_scene(**_standard_request(str(_helmet(tmp_path)), "glb"))

    assert result["success"] is True, result
    bound = Path(hou.registry["/mat/Stone_Golem_helmet"].parm("basecolor_texture").eval())
    assert bound == tmp_path / "shot" / "tex" / "Stone_Golem" / "albedo.jpg"


def test_a_glb_emission_texture_is_scaled_by_its_emissive_factor(script: ModuleType, hou: FakeHou, tmp_path: Path):
    material = dict(_HELMET, emissiveFactor=[0.5, 0.25, 1.0])

    script.import_to_scene(**_standard_request(str(_helmet(tmp_path, material)), "glb"))

    assert hou.registry["/mat/Stone_Golem_helmet"].parmTuple("emitcolor").eval() == [0.5, 0.25, 1.0]


def test_a_glb_emission_texture_with_a_black_factor_is_not_part_of_the_look(
    script: ModuleType, hou: FakeHou, tmp_path: Path
):
    material = {key: value for key, value in _HELMET.items() if key != "emissiveFactor"}

    result = script.import_to_scene(**_standard_request(str(_helmet(tmp_path, material)), "glb"))

    # glTF multiplies the emissive texture by emissiveFactor, which is black when absent.
    assert result["context"]["warnings"] == []
    assert hou.registry["/mat/Stone_Golem_helmet"].parm("emitcolor_useTexture").eval() == 0


def test_a_glb_with_channel_textures_uses_only_them(script: ModuleType, hou: FakeHou, tmp_path: Path):
    source = _helmet(tmp_path)
    request = _standard_request(str(source), "glb")
    request["descriptor"]["extra"]["textures"] = _channel_textures(source.parent, "base_color")

    result = script.import_to_scene(**request)

    assert result["success"] is True, result
    assert "/mat/Stone_Golem_helmet" not in hou.registry
    kept = tmp_path / "houdini_home" / "meshy_dcc" / "tex" / "Stone_Golem"
    assert sorted(path.name for path in kept.iterdir()) == ["golem_base_color.png"]


@pytest.mark.parametrize(
    "images, textures, reason",
    [
        ([("image/ktx2", b"basis")], None, "not PNG or JPEG"),
        ([("image/png", b"png")], [{"extensions": {"KHR_texture_basisu": {"source": 0}}}], "no PNG or JPEG image"),
        ([("image/png", b"png")], [{"source": 7}], "no PNG or JPEG image"),
    ],
)
def test_a_glb_texture_that_cannot_be_read_is_reported_not_passed_off_as_authored(
    script: ModuleType, hou: FakeHou, tmp_path: Path, images: list, textures: Optional[list], reason: str
):
    material = {"name": "helmet", "pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}

    result = script.import_to_scene(
        **_standard_request(str(_helmet(tmp_path, material, images, textures=textures)), "glb")
    )

    assert result["success"] is True, result
    extra = result["context"]["extra"]
    assert extra["status"] == "partial"
    (missing,) = extra["unapplied_required"]
    assert "base_color_texture" in missing and reason in missing
    assert [w["code"] for w in result["context"]["warnings"]] == ["material_fallback"]
    assert hou.registry["/mat/Stone_Golem_helmet"].parm("basecolor_useTexture").eval() == 0


def test_a_glb_texture_on_a_second_uv_set_is_reported(script: ModuleType, hou: FakeHou, tmp_path: Path):
    material = dict(_HELMET, normalTexture={"index": 2, "texCoord": 1})

    result = script.import_to_scene(**_standard_request(str(_helmet(tmp_path, material)), "glb"))

    (missing,) = result["context"]["extra"]["unapplied_required"]
    assert "normal_texture" in missing and "texture coordinate set 1" in missing
    assert [w["code"] for w in result["context"]["warnings"]] == ["material_fallback"]


def test_occlusion_packed_into_the_metallic_roughness_image_is_reported(
    script: ModuleType, hou: FakeHou, tmp_path: Path
):
    material = dict(_HELMET, occlusionTexture={"index": 1})

    result = script.import_to_scene(**_standard_request(str(_helmet(tmp_path, material)), "glb"))

    (missing,) = result["context"]["extra"]["unapplied_required"]
    assert "occlusion_texture" in missing
    assert [w["code"] for w in result["context"]["warnings"]] == ["material_fallback"]
    shader = hou.registry["/mat/Stone_Golem_helmet"]
    assert shader.parm("occlusion_useTexture").eval() == 0
    assert shader.parm("metallic_useTexture").eval() == 1


def test_a_glb_texture_that_cannot_be_kept_is_reported_not_bound(
    script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(FakeHou, "homeHoudiniDirectory", lambda self: (_ for _ in ()).throw(OSError("read-only")))

    result = script.import_to_scene(**_standard_request(str(_helmet(tmp_path)), "glb"))

    assert result["success"] is True, result
    assert result["context"]["extra"]["status"] == "partial"
    assert len(result["context"]["extra"]["unapplied_required"]) == 6
    assert all("could not be copied" in item for item in result["context"]["extra"]["unapplied_required"])
    assert [w["code"] for w in result["context"]["warnings"]] == ["material_fallback"]
    assert hou.registry["/mat/Stone_Golem_helmet"].parm("basecolor_texture").eval() == ""


# ── OBJ texture maps beyond map_Kd ─────────────────────────────────────────


def _obj_with_maps(tmp_path: Path, *lines: str, files: tuple = ()) -> Path:
    source = write_obj_with_mtl(tmp_path / "download" / "golem.obj")
    for name in files:
        (source.parent / name).write_bytes(name.encode())
    with (source.parent / "asset.mtl").open("a", encoding="utf-8") as handle:
        handle.write("".join(line + "\n" for line in lines))
    return source


def test_obj_emission_and_normal_maps_are_bound_and_kept(script: ModuleType, hou: FakeHou, tmp_path: Path):
    import shutil

    source = _obj_with_maps(tmp_path, "map_Ke glow.png", "norm -bm 1.0 nrm.png", files=("glow.png", "nrm.png"))

    result = script.import_to_scene(**_standard_request(str(source), "obj"))
    shutil.rmtree(source.parent)

    assert result["success"] is True, result
    assert result["context"]["warnings"] == []
    assert result["context"]["extra"]["status"] == "as_authored"
    shader = hou.registry["/mat/Stone_Golem_brushed_metal"]
    kept = tmp_path / "houdini_home" / "meshy_dcc" / "tex" / "Stone_Golem"
    assert Path(shader.parm("emitcolor_texture").eval()) == kept / "glow.png"
    assert (kept / "glow.png").read_bytes() == b"glow.png"
    assert shader.parm("emitcolor_useTexture").eval() == 1
    assert shader.parm("emitint").eval() == 1.0
    assert shader.parmTuple("emitcolor").eval() == [1.0, 1.0, 1.0]
    assert Path(shader.parm("baseNormal_texture").eval()) == kept / "nrm.png"
    assert shader.parm("baseBumpAndNormal_enable").eval() == 1
    assert shader.parm("baseBumpAndNormal_type").eval() == "normal"


@pytest.mark.parametrize("statement", ["map_Bump -bm 0.5 height.png", "bump height.png"])
def test_obj_bump_map_is_bound_as_bump(script: ModuleType, hou: FakeHou, tmp_path: Path, statement: str):
    source = _obj_with_maps(tmp_path, statement, files=("height.png",))

    result = script.import_to_scene(**_standard_request(str(source), "obj"))

    assert result["context"]["warnings"] == []
    shader = hou.registry["/mat/Stone_Golem_brushed_metal"]
    kept = tmp_path / "houdini_home" / "meshy_dcc" / "tex" / "Stone_Golem"
    assert Path(shader.parm("baseBump_bumpTexture").eval()) == kept / "height.png"
    assert shader.parm("baseBumpAndNormal_enable").eval() == 1
    assert shader.parm("baseBumpAndNormal_type").eval() == "bump"


def test_obj_with_both_normal_and_bump_maps_uses_the_normal_map_and_reports_the_bump(
    script: ModuleType, hou: FakeHou, tmp_path: Path
):
    source = _obj_with_maps(tmp_path, "norm nrm.png", "map_Bump height.png", files=("nrm.png", "height.png"))

    result = script.import_to_scene(**_standard_request(str(source), "obj"))

    shader = hou.registry["/mat/Stone_Golem_brushed_metal"]
    assert shader.parm("baseBumpAndNormal_type").eval() == "normal"
    assert shader.parm("baseBump_bumpTexture").eval() == ""
    (missing,) = result["context"]["extra"]["unapplied_required"]
    assert "bump_texture" in missing
    assert [w["code"] for w in result["context"]["warnings"]] == ["material_fallback"]


@pytest.mark.parametrize(
    "statement, reason",
    [
        ("map_Ke missing.png", "local file"),
        ("map_Ke -s 2 2 2 glow.png", "options"),
        ("norm -mm 0 1 nrm.png", "options"),
    ],
)
def test_an_obj_map_that_cannot_be_used_is_reported(
    script: ModuleType, hou: FakeHou, tmp_path: Path, statement: str, reason: str
):
    source = _obj_with_maps(tmp_path, statement, files=("glow.png", "nrm.png"))

    result = script.import_to_scene(**_standard_request(str(source), "obj"))

    assert result["success"] is True, result
    assert result["context"]["extra"]["status"] == "partial"
    (missing,) = result["context"]["extra"]["unapplied_required"]
    assert reason in missing
    assert [w["code"] for w in result["context"]["warnings"]] == ["material_fallback"]


def test_an_invalid_placement_fails_with_an_import_result(script: ModuleType, hou: FakeHou, tmp_path: Path):
    result = script.import_to_scene(placement={"translate": 5}, **_standard_request(_glb(tmp_path), "glb"))

    assert result["success"] is False
    assert result["context"]["success"] is False
    assert result["context"]["error_message"].startswith("Invalid placement")
    assert "/obj/Stone_Golem" not in hou.registry


def test_running_outside_houdini_fails_with_an_import_result(script: ModuleType, monkeypatch: pytest.MonkeyPatch):
    import sys

    monkeypatch.setitem(sys.modules, "hou", None)

    result = script.import_to_scene(**_standard_request("/tmp/a.glb", "glb"))

    assert result["success"] is False
    assert result["context"]["imported_nodes"] == []
    assert result["context"]["error_message"] == "Houdini not available"


# ── capability declaration ─────────────────────────────────────────────────


def test_scene_import_declaration():
    from meshy_dcc_houdini._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCENE_IMPORT_CAPABILITY == {
        "version": 1,
        "skill": "houdini-import-to-scene",
        "tool": "houdini_import_to_scene__import_to_scene",
        # Only the formats it imports reliably: FBX comes in without unit conversion or materials.
        "formats": ["glb", "obj"],
        "accepts_animation": False,
        "max_file_size_mb": 1024,
        "supports_project_open_options": False,
    }


def test_declared_tool_is_the_skill_tool():
    from meshy_dcc_houdini._scene_import_capability import SCENE_IMPORT_CAPABILITY

    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]["name"]
    assert SKILL_DIR.name == SCENE_IMPORT_CAPABILITY["skill"]
    assert SCENE_IMPORT_CAPABILITY["tool"] == "{}__{}".format(SKILL_DIR.name.replace("-", "_"), tool)


def test_publishing_keeps_other_capabilities():
    from meshy_dcc_houdini._scene_import_capability import SCENE_IMPORT_CAPABILITY, publish_scene_import

    handle = MagicMock()
    published = publish_scene_import(handle, {"timeline": {"version": 1}})

    expected = {"timeline": {"version": 1}, "scene_import": SCENE_IMPORT_CAPABILITY}
    handle.update_gateway_extras.assert_called_once_with({"capabilities": expected})
    assert published == expected


@pytest.mark.parametrize("handle", [object(), MagicMock(**{"update_gateway_extras.side_effect": RuntimeError("x")})])
def test_publishing_never_raises(handle):
    from meshy_dcc_houdini._scene_import_capability import publish_scene_import

    assert "scene_import" in publish_scene_import(handle, None)


def test_server_start_declares_scene_import_right_away(monkeypatch):
    from meshy_dcc_core.server_base import DccServerBase

    from meshy_dcc_houdini import _safe_stop
    from meshy_dcc_houdini.server import HoudiniMcpServer

    handle = MagicMock()
    monkeypatch.setattr(DccServerBase, "start", lambda self, **_kw: handle)
    monkeypatch.setattr(_safe_stop, "attach_safe_stop", lambda server: None)
    server = HoudiniMcpServer(port=0, gateway_port=0, enable_gateway_failover=False, job_storage_path="")
    server._gateway_capabilities = {"timeline": {"version": 1}}

    server.start()

    (extras,), _ = handle.update_gateway_extras.call_args
    assert extras["capabilities"]["timeline"] == {"version": 1}
    assert extras["capabilities"]["scene_import"]["tool"] == "houdini_import_to_scene__import_to_scene"
