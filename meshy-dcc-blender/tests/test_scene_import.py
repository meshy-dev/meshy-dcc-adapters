"""Scene import contract: standard request, readback, scene settings and the capability declaration."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import jsonschema
import pytest
import yaml

from tests.conftest import load_and_call
from tests.test_skills_interchange_export import _bpy_with_scene, _TaggableObject

SKILL_DIR = Path(__file__).parent.parent / "src" / "meshy_dcc_blender" / "skills" / "blender-import-to-scene"
SCRIPT = "blender-import-to-scene/scripts/import_to_scene.py"


def _standard_request(local_path: str, fmt: str) -> dict:
    """An ImportToSceneRequest as a caller builds it from a downloaded file."""
    return {
        "descriptor": {
            "asset_id": "Stone Golem",
            "variants": [{"local_path": local_path, "format": fmt, "preferred": True}],
            "extra": {"display_name": "Stone Golem", "textures": {"base_color": local_path}},
        },
        "material_mode": "as_authored",
        "extra": {"animation": True},
    }


def _scene_with_import(tmp_path, suffix, operator_path, new_objects, on_import=None):
    source = tmp_path / f"model{suffix}"
    source.write_bytes(b"model")
    bpy = _bpy_with_scene([])
    bpy.context.scene.render.fps = 24
    bpy.context.scene.render.fps_base = 1.0

    def importer(filepath, **_kwargs):
        if on_import is not None:
            on_import(bpy.context.scene)
        bpy.data.objects.extend(new_objects)
        return {"FINISHED"}

    operator = bpy.ops
    for part in operator_path:
        operator = getattr(operator, part)
    operator.side_effect = importer
    return bpy, source


def test_tool_schema_accepts_the_standard_request():
    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]

    jsonschema.validate(_standard_request("/tmp/a.glb", "glb"), tool["input_schema"])


def test_standard_request_imports_and_reports_nodes(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".glb", ("import_scene", "gltf"), [_TaggableObject("Golem")])

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "glb"))

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["Golem"]


def test_an_import_that_adds_nothing_is_a_failure(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".glb", ("import_scene", "gltf"), [])

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "glb"))

    assert result["success"] is False
    # The context is a failed ImportToSceneResult, so callers can show error_message.
    assert result["context"]["success"] is False
    assert result["context"]["imported_nodes"] == []
    assert "added no objects" in result["context"]["error_message"]


def test_an_invalid_descriptor_fails_with_an_error_message():
    result = load_and_call(
        SCRIPT, _bpy_with_scene([]), func_name="import_to_scene", descriptor={"asset_id": "", "variants": []}
    )

    assert result["success"] is False
    assert result["context"]["error_message"].startswith("Invalid AssetDescriptor")


def _fbx_sets_30_fps(scene):
    # Blender's own FBX importer writes the file's frame rate into the scene.
    scene.render.fps = 30
    scene.render.fps_base = 1.001
    scene.frame_end = 90


def test_import_keeps_the_scene_frame_rate_and_range(tmp_path):
    bpy, source = _scene_with_import(
        tmp_path, ".fbx", ("import_scene", "fbx"), [_TaggableObject("Rig")], on_import=_fbx_sets_30_fps
    )

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "fbx"))

    assert result["success"] is True, result
    scene = bpy.context.scene
    assert (scene.render.fps, scene.render.fps_base, scene.frame_start, scene.frame_end) == (24, 1.0, 1, 24)
    assert any("frame rate" in w["message"] for w in result["context"]["warnings"])


def test_scene_settings_are_restored_when_the_import_fails(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".fbx", ("import_scene", "fbx"), [], on_import=_fbx_sets_30_fps)

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "fbx"))

    assert result["success"] is False
    assert (bpy.context.scene.render.fps, bpy.context.scene.frame_end) == (24, 24)


def test_an_untouched_scene_gets_no_settings_warning(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".glb", ("import_scene", "gltf"), [_TaggableObject("Golem")])

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "glb"))

    assert result["context"]["warnings"] == []


def test_skip_existing_reports_the_nodes_already_in_the_scene(tmp_path):
    existing = _TaggableObject("Golem")
    existing.get = MagicMock(return_value="Stone Golem")
    bpy = _bpy_with_scene([existing])
    request = _standard_request(str(tmp_path / "model.glb"), "glb")

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", skip_existing=True, **request)

    assert result["success"] is True
    assert result["context"]["imported_nodes"] == ["Golem"]
    assert result["context"]["extra"]["skipped"] is True


def test_skip_existing_ignores_objects_that_only_share_the_name(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".glb", ("import_scene", "gltf"), [_TaggableObject("Golem")])
    lookalike = _TaggableObject("Stone Golem (old)")
    lookalike.get = MagicMock(return_value=None)
    bpy.data.objects.append(lookalike)

    result = load_and_call(
        SCRIPT, bpy, func_name="import_to_scene", skip_existing=True, **_standard_request(str(source), "glb")
    )

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["Golem"]
    assert "skipped" not in result["context"].get("extra", {})
    bpy.ops.import_scene.gltf.assert_called_once()


def test_usdz_files_route_to_the_usd_importer(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".usdz", ("wm", "usd_import"), [_TaggableObject("Golem")])

    result = load_and_call("blender-interchange/scripts/import_file.py", bpy, path=str(source))

    assert result["success"] is True, result
    bpy.ops.wm.usd_import.assert_called_once()


# ── capability declaration ─────────────────────────────────────────────────


def test_scene_import_declaration():
    from meshy_dcc_blender._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCENE_IMPORT_CAPABILITY == {
        "version": 1,
        "skill": "blender-import-to-scene",
        "tool": "blender_import_to_scene__import_to_scene",
        "formats": ["glb", "fbx", "obj", "usdz"],
        "accepts_animation": True,
        "max_file_size_mb": 1024,
        "supports_project_open_options": False,
    }


def test_declared_tool_is_the_skill_tool():
    from meshy_dcc_blender._scene_import_capability import SCENE_IMPORT_CAPABILITY

    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]["name"]
    assert SKILL_DIR.name == SCENE_IMPORT_CAPABILITY["skill"]
    assert SCENE_IMPORT_CAPABILITY["tool"] == "{}__{}".format(SKILL_DIR.name.replace("-", "_"), tool)


def test_publishing_keeps_other_capabilities():
    from meshy_dcc_blender._scene_import_capability import SCENE_IMPORT_CAPABILITY, publish_scene_import

    handle = MagicMock()
    published = publish_scene_import(handle, {"timeline": {"version": 1}})

    handle.update_gateway_extras.assert_called_once_with(
        {"capabilities": {"timeline": {"version": 1}, "scene_import": SCENE_IMPORT_CAPABILITY}}
    )
    assert published == {"timeline": {"version": 1}, "scene_import": SCENE_IMPORT_CAPABILITY}


@pytest.mark.parametrize("handle", [object(), MagicMock(**{"update_gateway_extras.side_effect": RuntimeError("x")})])
def test_publishing_never_raises(handle):
    from meshy_dcc_blender._scene_import_capability import publish_scene_import

    assert "scene_import" in publish_scene_import(handle, None)


def test_server_start_declares_scene_import_right_away(monkeypatch):
    from meshy_dcc_core.server_base import DccServerBase

    from meshy_dcc_blender import _safe_stop
    from meshy_dcc_blender.server import BlenderMcpServer

    handle = MagicMock()
    monkeypatch.setattr(DccServerBase, "start", lambda self, **_kw: handle)
    monkeypatch.setattr(_safe_stop, "attach_safe_stop", lambda server: None)
    monkeypatch.setattr(BlenderMcpServer, "publish_scene", lambda self: True)
    server = BlenderMcpServer(port=0)
    server._scene_handlers = [object()]
    server._gateway_capabilities = {"timeline": {"version": 1}}

    server.start()

    (extras,), _ = handle.update_gateway_extras.call_args
    assert extras["capabilities"]["timeline"] == {"version": 1}
    assert extras["capabilities"]["scene_import"]["tool"] == "blender_import_to_scene__import_to_scene"
