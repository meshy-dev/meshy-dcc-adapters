"""Scene import contract: standard request, readback, scene settings and the capability declaration."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import jsonschema
import pytest
import yaml
from test_import_to_scene import FakeHou, FakeNode, _load_script, write_glb

SKILL_DIR = Path(__file__).parent.parent / "src" / "meshy_dcc_houdini" / "skills" / "houdini-import-to-scene"


@pytest.fixture()
def script() -> ModuleType:
    return _load_script()


@pytest.fixture()
def hou(monkeypatch: pytest.MonkeyPatch) -> FakeHou:
    import sys

    fake = FakeHou()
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
            "extra": {"display_name": "Stone Golem", "textures": {"base_color": local_path}},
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
