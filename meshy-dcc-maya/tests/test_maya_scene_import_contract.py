"""Scene import contract: standard request, legacy ``asset`` shape, readback, scene settings, declaration."""

# Import future modules
from __future__ import annotations

# Import built-in modules
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

# Import third-party modules
import jsonschema
import pytest
import yaml

# Import local modules
from conftest import load_and_call_with_mel

SKILL_DIR = Path(__file__).parent.parent / "src" / "meshy_dcc_maya" / "skills" / "maya-import-to-scene"
SCRIPT = "maya-import-to-scene/scripts/import_to_scene.py"


class FakeCmds(MagicMock):
    """A maya.cmds stand-in with a node list, scene time settings and string attributes."""

    def __init__(self, adds: List[str], importer_changes: Dict[str, Any] | None = None) -> None:
        super().__init__()
        self.nodes: List[str] = ["|persp", "|persp|perspShape"]
        self.attrs: Dict[str, Any] = {}
        self.time = {"time": "film", "linear": "cm", "angle": "deg"}
        self.playback = {"minTime": 1.0, "maxTime": 120.0, "animationStartTime": 1.0, "animationEndTime": 200.0}
        self._adds = adds
        self._changes = importer_changes or {}
        self.pluginInfo.return_value = True
        self.upAxis.return_value = "y"
        self.ls.side_effect = self._ls
        self.objectType.side_effect = lambda node: "mesh" if node.endswith("Shape") else "transform"
        self.objExists.side_effect = lambda name: self._find(name) is not None
        self.parent.side_effect = self._parent
        self.file.side_effect = self._file
        self.currentUnit.side_effect = self._current_unit
        self.playbackOptions.side_effect = self._playback
        self.attributeQuery.side_effect = lambda attr, node, exists: "{}.{}".format(node, attr) in self.attrs
        self.setAttr.side_effect = lambda plug, value, **_kw: self.attrs.__setitem__(plug, value)
        self.getAttr.side_effect = lambda plug: self.attrs.get(plug)

    def _get_child_mock(self, **kwargs):
        return MagicMock(**kwargs)

    def _find(self, name: str):
        return next((n for n in self.nodes if n == name or n.endswith("|" + name)), None)

    def _parent(self, node, parent):
        short = node.rsplit("|", 1)[-1]
        moved = "{}|{}".format(self._find(parent), short)
        self.nodes = [moved + n[len(node) :] if n == node or n.startswith(node + "|") else n for n in self.nodes]
        return [short]

    def _ls(self, *args, **kwargs):
        if args and isinstance(args[0], (list, tuple)):
            return [self._find(name) for name in args[0]]
        if args and str(args[0]).startswith("*."):
            attr = str(args[0])[2:]
            return [plug.rsplit(".", 1)[0] for plug in self.attrs if plug.endswith("." + attr)]
        if kwargs.get("selection"):
            return []
        return list(self.nodes)

    def _file(self, path, **kwargs):
        self.nodes.extend(self._adds)
        for key, value in self._changes.items():
            (self.time if key in self.time else self.playback)[key] = value

    def _current_unit(self, **kwargs):
        if kwargs.pop("query", False):
            (key,) = [k for k, v in kwargs.items() if v]
            return self.time[key]
        for key, value in kwargs.items():
            if key in self.time:
                self.time[key] = value
        return None

    def _playback(self, **kwargs):
        if kwargs.pop("query", False):
            (key,) = [k for k, v in kwargs.items() if v]
            return self.playback[key]
        self.playback.update({k: v for k, v in kwargs.items() if k in self.playback})
        return None


def _model(tmp_path: Path, suffix: str = ".fbx") -> str:
    path = tmp_path / ("golem" + suffix)
    path.write_bytes(b"model")
    return str(path)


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


def _call(cmds, mel=None, **kwargs):
    return load_and_call_with_mel(SCRIPT, cmds, mel or MagicMock(), "main", **kwargs)


def test_tool_schema_accepts_the_standard_request():
    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]

    jsonschema.validate(_standard_request("/tmp/a.fbx", "fbx"), tool["input_schema"])


def test_tool_schema_still_accepts_the_asset_shape():
    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]

    jsonschema.validate({"asset": {"path": "/tmp/a.fbx", "format": "fbx"}}, tool["input_schema"])


def test_import_to_scene_runs_synchronously():
    # A deferred tool answers with a pending job instead of the ImportToSceneResult.
    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]

    assert tool["execution"] == "sync"


@pytest.mark.parametrize("fmt", ["fbx", "obj"])
def test_standard_request_imports_and_reports_nodes(tmp_path, fmt):
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"])

    result = _call(cmds, **_standard_request(_model(tmp_path, "." + fmt), fmt))

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["|Golem"]
    assert all(set(w) >= {"code", "message"} for w in result["context"]["warnings"])
    cmds.file.assert_called_once()


def test_an_import_that_adds_nothing_is_a_failure(tmp_path):
    result = _call(FakeCmds(adds=[]), **_standard_request(_model(tmp_path), "fbx"))

    assert result["success"] is False
    # The context is a failed ImportToSceneResult, so callers can show error_message.
    assert result["context"]["imported_nodes"] == []
    assert result["context"]["error_message"] == "Import added nothing"


def test_the_asset_shape_that_adds_nothing_is_a_failure(tmp_path):
    result = _call(FakeCmds(adds=[]), asset={"path": _model(tmp_path), "format": "fbx"})

    assert result["success"] is False


def test_the_asset_shape_still_imports(tmp_path):
    cmds = FakeCmds(adds=["|hero", "|hero|heroShape"])

    result = _call(cmds, asset={"id": "abc", "name": "hero", "path": _model(tmp_path), "format": "fbx"})

    assert result["success"] is True, result
    assert result["context"]["top_level_groups"] == ["|hero"]


def test_fbx_import_does_not_take_the_file_frame_rate(tmp_path):
    mel = MagicMock()

    _call(FakeCmds(adds=["|Golem"]), mel, **_standard_request(_model(tmp_path), "fbx"))

    mel.eval.assert_any_call("FBXImportSetMayaFrameRate -v false")
    mel.eval.assert_any_call("FBXImportFillTimeline -v false")


@pytest.mark.parametrize("shape", ["descriptor", "asset"])
def test_import_restores_the_scene_time_unit_and_playback_range(tmp_path, shape):
    cmds = FakeCmds(adds=["|Golem"], importer_changes={"time": "ntsc", "minTime": 0.0, "maxTime": 48.0})
    path = _model(tmp_path)
    request = _standard_request(path, "fbx") if shape == "descriptor" else {"asset": {"path": path, "format": "fbx"}}

    result = _call(cmds, **request)

    assert result["success"] is True, result
    assert cmds.time["time"] == "film"
    assert (cmds.playback["minTime"], cmds.playback["maxTime"]) == (1.0, 120.0)
    assert "frame rate" in str(result["context"]["warnings"])


def test_skip_existing_reports_the_nodes_already_in_the_scene(tmp_path):
    path = _model(tmp_path)
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"])
    first = _call(cmds, **_standard_request(path, "fbx"))
    assert first["success"] is True, first

    again = _call(cmds, skip_existing=True, **_standard_request(path, "fbx"))

    assert again["success"] is True
    assert again["context"]["imported_nodes"] == ["|Golem"]
    assert again["context"]["extra"]["skipped"] is True
    assert cmds.file.call_count == 1


def test_target_collection_group_reports_and_tags_the_moved_nodes(tmp_path):
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"])
    cmds.nodes.append("|props")
    request = dict(_standard_request(_model(tmp_path), "fbx"), target_collection="props")

    result = _call(cmds, **request)

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["|props|Golem"]
    assert cmds.attrs == {"|props|Golem.meshy_dcc_asset_id": "Stone Golem"}
    again = _call(cmds, skip_existing=True, **request)
    assert again["context"]["extra"]["skipped"] is True
    assert cmds.file.call_count == 1


def test_placement_parent_reports_and_tags_the_moved_nodes(tmp_path):
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"])
    cmds.nodes.append("|rig")
    request = dict(_standard_request(_model(tmp_path), "fbx"), placement={"translate": [1, 2, 3], "parent_name": "rig"})

    result = _call(cmds, **request)

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["|rig|Golem"]
    assert "|rig|Golem.meshy_dcc_asset_id" in cmds.attrs
    assert not [w for w in result["context"]["warnings"] if w["message"].startswith("Could not")]


@pytest.mark.parametrize("up_axis, refused", [(None, True), ("y", False)])
def test_obj_up_axis_counts_only_when_the_descriptor_states_it(tmp_path, up_axis, refused):
    request = _standard_request(_model(tmp_path, ".obj"), "obj")
    request["descriptor"]["unit_hint"] = "centimeter"
    if up_axis:
        request["descriptor"]["up_axis"] = up_axis
    request["extra"] = {"require_semantics": True}

    result = _call(FakeCmds(adds=["|Golem", "|Golem|GolemShape"]), **request)

    assert (result["success"] is False) is refused, result


def test_scene_time_is_restored_when_the_importer_raises(tmp_path):
    cmds = FakeCmds(adds=[], importer_changes={"time": "ntsc", "maxTime": 48.0})
    change_time = cmds._file

    def broken(path, **kwargs):
        change_time(path, **kwargs)
        raise ValueError("unreadable file")

    cmds.file.side_effect = broken

    result = _call(cmds, **_standard_request(_model(tmp_path), "fbx"))

    assert result["success"] is False
    assert (cmds.time["time"], cmds.playback["maxTime"]) == ("film", 120.0)


def test_material_mode_default_gray_assigns_a_gray_material(tmp_path):
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"])
    request = dict(_standard_request(_model(tmp_path), "fbx"), material_mode="default_gray")

    result = _call(cmds, **request)

    assert result["success"] is True, result
    assert cmds.shadingNode.call_args.args[0] == "lambert"


def test_a_request_without_descriptor_or_asset_is_refused():
    result = _call(FakeCmds(adds=[]))

    assert result["success"] is False


# ── capability declaration ─────────────────────────────────────────────────


def test_scene_import_declaration():
    from meshy_dcc_maya._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCENE_IMPORT_CAPABILITY == {
        "version": 1,
        "skill": "maya-import-to-scene",
        "tool": "maya_import_to_scene__import_to_scene",
        "formats": ["fbx", "obj"],
        "accepts_animation": True,
        "max_file_size_mb": 1024,
        "supports_project_open_options": False,
    }


def test_declared_tool_is_the_skill_tool():
    from meshy_dcc_maya._scene_import_capability import SCENE_IMPORT_CAPABILITY

    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]["name"]
    assert SKILL_DIR.name == SCENE_IMPORT_CAPABILITY["skill"]
    assert SCENE_IMPORT_CAPABILITY["tool"] == "{}__{}".format(SKILL_DIR.name.replace("-", "_"), tool)


def test_publishing_keeps_other_capabilities():
    from meshy_dcc_maya._scene_import_capability import SCENE_IMPORT_CAPABILITY, publish_scene_import

    handle = MagicMock()
    published = publish_scene_import(handle, {"timeline": {"version": 1}})

    expected = {"timeline": {"version": 1}, "scene_import": SCENE_IMPORT_CAPABILITY}
    handle.update_gateway_extras.assert_called_once_with({"capabilities": expected})
    assert published == expected


@pytest.mark.parametrize("handle", [object(), MagicMock(**{"update_gateway_extras.side_effect": RuntimeError("x")})])
def test_publishing_never_raises(handle):
    from meshy_dcc_maya._scene_import_capability import publish_scene_import

    assert "scene_import" in publish_scene_import(handle, None)


def test_server_start_declares_scene_import_right_away(monkeypatch):
    from meshy_dcc_core.server_base import DccServerBase

    from meshy_dcc_maya import _safe_stop
    from meshy_dcc_maya.server import MayaMcpServer

    handle = MagicMock()
    monkeypatch.setattr(DccServerBase, "start", lambda self, **_kw: handle)
    monkeypatch.setattr(_safe_stop, "attach_safe_stop", lambda server: None)
    server = MayaMcpServer(port=0, enable_gateway_failover=False, gateway_port=0)
    server._gateway_capabilities = {"timeline": {"version": 1}}

    assert server.start() is handle

    (extras,), _ = handle.update_gateway_extras.call_args
    assert extras["capabilities"]["timeline"] == {"version": 1}
    assert extras["capabilities"]["scene_import"]["tool"] == "maya_import_to_scene__import_to_scene"
