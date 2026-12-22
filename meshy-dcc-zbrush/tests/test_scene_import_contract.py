"""Scene import contract: standard request, flat legacy shape, readback, scene settings, declaration."""

from __future__ import annotations

import importlib.util
import struct
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import jsonschema
import pytest
import yaml

SKILL_DIR = Path(__file__).parent.parent / "src" / "meshy_dcc_zbrush" / "skills" / "zbrush-import-to-scene"

#: The only buttons an import may press; nothing that changes ZBrush-wide settings.
IMPORT_BUTTONS = {
    "Tool:SubTool:Duplicate",
    "Tool:Geometry:Lower Res",
    "Tool:Geometry:Del Higher",
    "Tool:Import",
}


def _load_script():
    path = SKILL_DIR / "scripts" / "import_to_scene.py"
    spec = importlib.util.spec_from_file_location("skill_import_to_scene_contract", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _zbc(active_path: str = "/ZBrush/Golem.ZTL") -> MagicMock:
    zbc = MagicMock()
    zbc.get_active_tool_path.return_value = active_path
    zbc.exists.return_value = True
    zbc.is_enabled.side_effect = lambda path: path == "Tool:SubTool:Duplicate"
    zbc.get_subtool_count.side_effect = [1, 2, 2]
    return zbc


def _obj(tmp_path: Path) -> str:
    path = tmp_path / "Golem.obj"
    path.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
    return str(path)


def _standard_request(local_path: str) -> dict:
    """An ImportToSceneRequest as a caller builds it from a downloaded file."""
    return {
        "descriptor": {
            "asset_id": "Stone Golem",
            "variants": [{"local_path": local_path, "format": "obj", "preferred": True}],
            "extra": {"display_name": "Stone Golem"},
        },
        "material_mode": "as_authored",
        "extra": {},
    }


def _run(zbc: MagicMock, **kwargs):
    module = _load_script()
    with patch("meshy_dcc_zbrush._skill_host.run_in_zbrush", lambda embedded, *_a, **_k: embedded(zbc)):
        return module.main(**kwargs)


def test_unavailable_host_never_exposes_the_exception_representation_as_a_code(tmp_path):
    from meshy_dcc_zbrush.api import ZBrushNotAvailableError

    error = ZBrushNotAvailableError("/Users/alice/private.obj")
    with patch("meshy_dcc_zbrush._skill_host.run_in_zbrush", side_effect=error):
        result = _load_script().main(**_standard_request(_obj(tmp_path)))

    assert result["error"] == "host_unavailable"
    assert result["_meta"] == {"dcc.error": {"type": "ZBrushNotAvailableError"}}


def test_blocked_host_keeps_the_dialog_warning(tmp_path):
    from meshy_dcc_zbrush.bridge import ZBrushBlockedError

    error = ZBrushBlockedError("busy", detail={"message": "dialog"})
    with patch("meshy_dcc_zbrush._skill_host.run_in_zbrush", side_effect=error):
        result = _load_script().main(**_standard_request(_obj(tmp_path)))

    assert result["error"] == "zbrush_blocked"
    assert result["_meta"] == {"dcc.error": {"type": "ZBrushBlockedError"}}
    assert result["context"]["blocked"]["message"] == "dialog"
    assert "Do not retry automatically" in result["prompt"]


def test_bridge_timeout_preserves_the_unknown_outcome_and_recovery_prompt(tmp_path):
    from meshy_dcc_zbrush.bridge import ZBrushBridgeError

    error = ZBrushBridgeError("/Users/alice/private.obj", code=-32002, data={"retryable": False})
    with patch("meshy_dcc_zbrush._skill_host.run_in_zbrush", side_effect=error):
        result = _load_script().main(**_standard_request(_obj(tmp_path)))

    assert result["error"] == "zbrush_timeout_still_running"
    assert result["_meta"] == {"dcc.error": {"type": "ZBrushBridgeError"}}
    assert result["context"]["retryable"] is False
    assert "Inspect ZBrush before retrying" in result["prompt"]


def test_bridge_text_is_never_used_as_an_import_code(tmp_path):
    payload = {"success": False, "error": "/Users/alice/private.obj"}
    with patch("meshy_dcc_zbrush._skill_host.run_in_zbrush", return_value=payload):
        result = _load_script().main(**_standard_request(_obj(tmp_path)))

    assert result["error"] == "import_failed"


@pytest.mark.parametrize(
    ("error", "name"),
    [(ValueError("/Users/alice/private.obj"), "ValueError"), (struct.error("cut short"), "StructError")],
)
def test_import_error_reports_only_the_exception_class(tmp_path, error, name):
    zbc = _zbc()
    zbc.press.side_effect = error

    result = _run(zbc, **_standard_request(_obj(tmp_path)))

    assert result["error"] == "import_failed"
    assert result["_meta"] == {"dcc.error": {"type": name}}


def test_tool_schema_accepts_the_standard_request():
    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]

    jsonschema.validate(_standard_request("/tmp/a.obj"), tool["input_schema"])


def test_tool_schema_still_accepts_the_flat_shape():
    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]

    jsonschema.validate({"asset_id": "a", "variants": [{"local_path": "/tmp/a.obj"}]}, tool["input_schema"])


def test_standard_request_imports_and_reports_nodes(tmp_path):
    result = _run(_zbc(), **_standard_request(_obj(tmp_path)))

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["Golem.ZTL"]
    assert result["context"]["extra"]["asset_id"] == "Stone Golem"


def test_the_flat_shape_still_imports(tmp_path):
    result = _run(_zbc(), asset_id="arch/golem", variants=[{"local_path": _obj(tmp_path), "format": "obj"}])

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["Golem.ZTL"]


def test_an_import_that_names_no_subtool_is_a_failure(tmp_path):
    result = _run(_zbc(active_path=""), **_standard_request(_obj(tmp_path)))

    assert result["success"] is False
    assert result["error"] == "nothing_imported"


def test_import_only_presses_import_buttons(tmp_path):
    zbc = _zbc()

    _run(zbc, **_standard_request(_obj(tmp_path)))

    assert {c.args[0] for c in zbc.press.call_args_list} <= IMPORT_BUTTONS
    zbc.set.assert_not_called()


def test_mixing_request_shapes_is_refused(tmp_path):
    path = _obj(tmp_path)

    result = _run(_zbc(), asset_id="x", **_standard_request(path))

    assert result["success"] is False


def test_a_request_without_descriptor_is_refused():
    result = _run(_zbc())

    assert result["success"] is False


def test_a_format_zbrush_cannot_import_fails_with_an_error_message(tmp_path):
    fbx = tmp_path / "Golem.fbx"
    fbx.write_bytes(b"fbx")
    request = _standard_request(str(fbx))
    request["descriptor"]["variants"][0]["format"] = "fbx"

    result = _run(_zbc(), **request)

    assert result["success"] is False
    assert result["error"] == "unsupported_format"
    assert result["context"]["imported_nodes"] == []
    assert result["context"]["error_message"].startswith("Only OBJ files")


def test_hints_zbrush_cannot_apply_are_reported(tmp_path):
    request = dict(_standard_request(_obj(tmp_path)), placement={"translate": [1, 2, 3]}, target_collection="Props")

    result = _run(_zbc(), **request)

    assert result["success"] is True, result
    codes = [w["code"] for w in result["context"]["warnings"]]
    assert codes == ["unsupported_feature", "unsupported_feature"]


def test_ignored_hints_do_not_claim_an_import_on_failure(tmp_path):
    request = dict(_standard_request(_obj(tmp_path)), placement={"translate": [1, 2, 3]}, skip_existing=True)

    result = _run(_zbc(active_path=""), **request)

    assert result["success"] is False
    messages = [w["message"] for w in result["context"]["warnings"]]
    assert messages and all("ignored" in m and "imported" not in m for m in messages)


def test_an_obj_without_faces_is_refused_before_anything_is_pressed(tmp_path):
    empty = tmp_path / "Golem.obj"
    empty.write_text("# exported with no geometry\n")
    zbc = _zbc()

    result = _run(zbc, **_standard_request(str(empty)))

    assert result["success"] is False
    assert result["error"] == "nothing_imported"
    assert result["context"]["imported_nodes"] == []
    zbc.press.assert_not_called()


def test_an_obj_zbrush_cannot_read_does_not_report_the_old_subtool(tmp_path):
    zbc = _zbc()
    # The copy of the active subtool keeps its 5000 faces: Tool:Import read nothing.
    zbc.query_mesh3d.return_value = [5000.0]

    result = _run(zbc, **_standard_request(_obj(tmp_path)))

    assert result["success"] is False
    assert result["error"] == "nothing_imported"
    assert result["context"]["imported_nodes"] == []
    assert "did not read" in result["context"]["error_message"]
    # The copy made as the import target is not removed (that would open a blocking Note); the message says so.
    assert "still in the tool (/ZBrush/Golem.ZTL)" in result["context"]["error_message"]


_QUADS_AND_A_DEGENERATE_FACE = "v 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\nf 1 2 3 4\nf 1 3 4 2\nf 1 2\n"


@pytest.mark.parametrize("zbrush_faces", [2.0, 3.0, 4.0])
def test_reimporting_an_obj_over_its_own_copy_succeeds(tmp_path, zbrush_faces):
    """The copy already has the file's faces; ZBrush may drop the 2-vertex record and split quads."""
    path = tmp_path / "Golem.obj"
    path.write_text(_QUADS_AND_A_DEGENERATE_FACE)
    zbc = _zbc()
    zbc.query_mesh3d.return_value = [zbrush_faces]

    result = _run(zbc, **_standard_request(str(path)))

    assert result["success"] is True, result


def test_an_import_whose_faces_match_the_file_succeeds(tmp_path):
    zbc = _zbc()
    zbc.query_mesh3d.side_effect = [[5000.0], [1.0]]

    result = _run(zbc, **_standard_request(_obj(tmp_path)))

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["Golem.ZTL"]


@pytest.mark.parametrize("flat", [{"variants": [{"local_path": "/tmp/a.obj"}]}, {"asset_id": "", "variants": []}])
def test_the_flat_shape_needs_both_asset_id_and_variants(tmp_path, flat):
    result = _run(_zbc(), **flat)

    assert result["success"] is False
    assert result["error"] == "invalid_descriptor"
    assert result["context"]["error_message"]


def test_a_descriptor_that_is_not_an_object_is_refused():
    result = _run(_zbc(), descriptor="Golem.obj")

    assert result["success"] is False
    assert result["error"] == "invalid_descriptor"
    assert result["context"]["error_message"].startswith("Invalid AssetDescriptor")


def test_textures_zbrush_cannot_use_are_reported(tmp_path):
    request = _standard_request(_obj(tmp_path))
    request["descriptor"]["extra"]["textures"] = {"base_color": str(tmp_path / "golem_base_color.png")}

    result = _run(_zbc(), **request)

    assert result["success"] is True, result
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "unsupported_feature"
    assert warning["message"].startswith("descriptor.extra.textures was ignored")


# ── capability declaration ─────────────────────────────────────────────────


def test_scene_import_declaration():
    from meshy_dcc_zbrush._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCENE_IMPORT_CAPABILITY == {
        "version": 1,
        "skill": "zbrush-import-to-scene",
        "tool": "zbrush_import_to_scene__import_to_scene",
        "formats": ["obj"],
        "accepts_animation": False,
        "max_file_size_mb": 256,
        "supports_project_open_options": False,
    }


def test_declared_size_limit_is_the_one_the_obj_preflight_enforces():
    from meshy_dcc_zbrush._obj_preflight import DEFAULT_MAX_BYTES
    from meshy_dcc_zbrush._scene_import_capability import SCENE_IMPORT_CAPABILITY

    bridge = (Path(__file__).parent.parent / "bridge" / "plugin" / "mcp_socket_bridge.py").read_text(encoding="utf-8")
    assert SCENE_IMPORT_CAPABILITY["max_file_size_mb"] * 1024 * 1024 == DEFAULT_MAX_BYTES
    assert "_PREFLIGHT_MAX_BYTES = 256 * 1024 * 1024" in bridge


def test_declared_tool_is_the_skill_tool():
    from meshy_dcc_zbrush._scene_import_capability import SCENE_IMPORT_CAPABILITY

    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]["name"]
    assert SKILL_DIR.name == SCENE_IMPORT_CAPABILITY["skill"]
    assert SCENE_IMPORT_CAPABILITY["tool"] == "{}__{}".format(SKILL_DIR.name.replace("-", "_"), tool)


def test_publishing_keeps_other_capabilities():
    from meshy_dcc_zbrush._scene_import_capability import SCENE_IMPORT_CAPABILITY, publish_scene_import

    handle = MagicMock()
    published = publish_scene_import(handle, {"timeline": {"version": 1}})

    expected = {"timeline": {"version": 1}, "scene_import": SCENE_IMPORT_CAPABILITY}
    handle.update_gateway_extras.assert_called_once_with({"capabilities": expected})
    assert published == expected


@pytest.mark.parametrize("handle", [object(), MagicMock(**{"update_gateway_extras.side_effect": RuntimeError("x")})])
def test_publishing_never_raises(handle):
    from meshy_dcc_zbrush._scene_import_capability import publish_scene_import

    assert "scene_import" in publish_scene_import(handle, None)


def test_server_start_declares_scene_import_right_away(monkeypatch):
    from meshy_dcc_core.server_base import DccServerBase

    from meshy_dcc_zbrush import _safe_stop
    from meshy_dcc_zbrush.server import ZBrushMcpServer

    handle = MagicMock()
    monkeypatch.setattr(DccServerBase, "start", lambda self, **_kw: handle)
    monkeypatch.setattr(_safe_stop, "attach_safe_stop", lambda server: None)
    monkeypatch.setattr(ZBrushMcpServer, "_init_sidecar_bridge", lambda self: None)
    server = ZBrushMcpServer(port=0, mode="sidecar", socket_port=19959, gateway_port=0)
    server._gateway_capabilities = {"timeline": {"version": 1}}

    server.start()

    (extras,), _ = handle.update_gateway_extras.call_args
    assert extras["capabilities"]["timeline"] == {"version": 1}
    assert extras["capabilities"]["scene_import"]["tool"] == "zbrush_import_to_scene__import_to_scene"
