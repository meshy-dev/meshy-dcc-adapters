"""Scene import contract: standard request, readback, scene settings and the capability declaration."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType, SimpleNamespace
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


@pytest.mark.parametrize("fmt, reader_type", [("glb", "gltf"), ("fbx", "file"), ("obj", "file")])
def test_each_declared_format_imports_through_a_locked_reader(
    script: ModuleType, hou: FakeHou, tmp_path: Path, fmt: str, reader_type: str
):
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


def test_a_cook_that_raises_fails_with_an_import_result(
    script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def _fail(self: FakeNode, force: bool = False) -> None:
        raise RuntimeError("Error while cooking.")

    monkeypatch.setattr(FakeNode, "cook", _fail)

    result = script.import_to_scene(**_standard_request(str(_source_folder(tmp_path, "obj")), "obj"))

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
        "formats": ["glb", "fbx", "obj"],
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
