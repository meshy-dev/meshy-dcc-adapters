"""Scene import contract: standard request, flat legacy shape, readback, scene settings, declaration."""

from __future__ import annotations

import importlib.util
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
            "extra": {"display_name": "Stone Golem", "textures": {"base_color": local_path}},
        },
        "material_mode": "as_authored",
        "extra": {},
    }


def _run(zbc: MagicMock, **kwargs):
    module = _load_script()
    with patch("meshy_dcc_zbrush._skill_host.run_in_zbrush", lambda embedded, *_a, **_k: embedded(zbc)):
        return module.main(**kwargs)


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
    assert result["error"] == "NOTHING_IMPORTED"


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
    assert result["error"] == "UNSUPPORTED_FORMAT"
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


# ── capability declaration ─────────────────────────────────────────────────


def test_scene_import_declaration():
    from meshy_dcc_zbrush._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCENE_IMPORT_CAPABILITY == {
        "version": 1,
        "skill": "zbrush-import-to-scene",
        "tool": "zbrush_import_to_scene__import_to_scene",
        "formats": ["obj"],
        "accepts_animation": False,
        "max_file_size_mb": 1024,
        "supports_project_open_options": False,
    }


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
