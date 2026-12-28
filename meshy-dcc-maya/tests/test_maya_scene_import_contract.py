"""Scene import contract: standard request, legacy ``asset`` shape, readback, scene settings, declaration."""

# Import future modules
from __future__ import annotations

# Import built-in modules
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

# Import third-party modules
import jsonschema
import pytest
import yaml

# Import local modules
from conftest import load_and_call_with_mel
from fake_maya_scene import open_maya, write_fbx

SKILL_DIR = Path(__file__).parent.parent / "src" / "meshy_dcc_maya" / "skills" / "maya-import-to-scene"
SCRIPT = "maya-import-to-scene/scripts/import_to_scene.py"


_IDENTITY = [1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0]


class FakeCmds(MagicMock):
    """A maya.cmds stand-in with a node list, scene time settings and string attributes."""

    def __init__(
        self, adds: List[str], importer_changes: Dict[str, Any] | None = None, project: Path | None = None
    ) -> None:
        super().__init__()
        self.nodes: List[str] = ["|persp", "|persp|perspShape"]
        self.attrs: Dict[str, Any] = {}
        self.types: Dict[str, str] = {}
        self.curve_ids: Dict[str, str] = {}
        self.connections: List[tuple] = []
        self.assigned: Dict[str, str] = {}
        self.unit_calls: List[Dict[str, Any]] = []
        self.project = project
        self.time = {"time": "film", "linear": "cm", "angle": "deg"}
        self.playback = {"minTime": 1.0, "maxTime": 120.0, "animationStartTime": 1.0, "animationEndTime": 200.0}
        self._adds = adds
        self._changes = importer_changes or {}
        self.pluginInfo.return_value = True
        self.upAxis.return_value = "y"
        self.ls.side_effect = self._ls
        self.objectType.side_effect = self._object_type
        self.workspace.side_effect = self._workspace
        self.shadingNode.side_effect = self._shading_node
        self.sets.side_effect = self._sets
        self.connectAttr.side_effect = lambda source, target, **_kw: self.connections.append((source, target))
        self.objExists.side_effect = lambda name: self._find(name) is not None
        self.parent.side_effect = self._parent
        self.file.side_effect = self._file
        self.currentUnit.side_effect = self._current_unit
        self.playbackOptions.side_effect = self._playback
        self.attributeQuery.side_effect = lambda attr, node, exists: "{}.{}".format(node, attr) in self.attrs
        self.setAttr.side_effect = lambda plug, value, **_kw: self.attrs.__setitem__(plug, value)
        self.getAttr.side_effect = lambda plug: self.attrs.get(plug)
        self.matrices: Dict[str, List[float]] = {}
        self.xform.side_effect = self._xform

    def _get_child_mock(self, **kwargs):
        return MagicMock(**kwargs)

    def _xform(self, node, query=False, **kwargs):
        """World matrices only; other transform queries read as a node at rest."""
        if query and kwargs.get("matrix"):
            return list(self.matrices.get(node, _IDENTITY))
        if "matrix" in kwargs:
            self.matrices[node] = list(kwargs["matrix"])
            return None
        if query:
            return [1.0, 1.0, 1.0] if kwargs.get("scale") else [0.0, 0.0, 0.0]
        return None

    def _object_type(self, node: str) -> str:
        if node in self.types:
            return self.types[node]
        return "mesh" if node.endswith("Shape") else "transform"

    def add_file_node(self, name: str, texture: str) -> None:
        """What an importer leaves for a texture it references: a file node reading *texture*."""
        self.nodes.append(name)
        self.types[name] = "file"
        self.attrs["{}.fileTextureName".format(name)] = texture

    def _workspace(self, *args, **kwargs):
        if kwargs.get("rootDirectory"):
            return str(self.project) + "/"
        if kwargs.get("fileRuleEntry") == "sourceImages":
            return "sourceimages"
        return None

    def _shading_node(self, node_type: str, name: str = "", **_kw) -> str:
        self.nodes.append(name)
        self.types[name] = node_type
        return name

    def _sets(self, *args, **kwargs):
        if kwargs.get("edit"):
            self.assigned[args[0]] = kwargs["forceElement"]
            return None
        return kwargs.get("name", "set1")

    def feeding(self, target: str) -> str | None:
        return next((source for source, plug in self.connections if plug == target), None)

    def _find(self, name: str):
        return next((n for n in self.nodes if n == name or n.endswith("|" + name)), None)

    def _parent(self, node, parent):
        short = node.rsplit("|", 1)[-1]
        moved = "{}|{}".format(self._find(parent), short)
        self.nodes = [moved + n[len(node) :] if n == node or n.startswith(node + "|") else n for n in self.nodes]
        # Attributes belong to the node, wherever it moves.
        self.attrs = {
            moved + plug[len(node) :] if plug.startswith((node + ".", node + "|")) else plug: value
            for plug, value in self.attrs.items()
        }
        return [short]

    def uuids(self):
        return {self.curve_ids.get(node, "uuid-" + node): node for node in self.nodes}

    def curves(self):
        return {uuid: node for uuid, node in self.uuids().items() if self._object_type(node) == "animCurve"}

    def _ls(self, *args, **kwargs):
        if args and kwargs.get("uuid"):
            names = args[0] if isinstance(args[0], list) else args
            return [uid for uid, name in self.uuids().items() if name in names]
        if not args and kwargs.get("type") == "animCurve":
            # With no objects, Maya can return names even when uuid=True.
            return list(self.curves().values())
        uuids = self.uuids()
        if args and isinstance(args[0], str) and args[0] in uuids:
            return [uuids[args[0]]]
        if args and isinstance(args[0], str) and args[0].startswith("uuid-"):
            return []
        if args and isinstance(args[0], (list, tuple)):
            found = [self._find(uuids.get(name, name)) for name in args[0]]
            if "type" in kwargs:
                found = [name for name in found if name and self._object_type(name) == kwargs["type"]]
            return found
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
        self.unit_calls.append(dict(kwargs))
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
            "extra": {"display_name": "Stone Golem"},
        },
        "material_mode": "as_authored",
        "extra": {"animation": False},
    }


def _call(cmds, mel=None, **kwargs):
    om = open_maya(lambda curves: list(cmds.curves() if curves else cmds.uuids()))
    with patch.dict("sys.modules", {"maya.api": SimpleNamespace(OpenMaya=om)}):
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
    # A file with many animations is read once for each of them.
    assert tool["timeout_hint_secs"] == 600


def test_the_affinity_annotator_keeps_the_import_timeout():
    import importlib.util

    path = Path(__file__).parent.parent / "tools" / "annotate_skill_affinity.py"
    spec = importlib.util.spec_from_file_location("annotate_skill_affinity_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tool = {"name": "import_to_scene", "execution": "sync", "affinity": "main", "timeout_hint_secs": 600}

    assert module.annotate_tool(tool, "maya-import-to-scene") is False
    assert tool["timeout_hint_secs"] == 600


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

    assert result["error"] == "nothing_imported"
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
    # Restoring the unit must not rescale the keys already in the scene.
    (restore,) = [call for call in cmds.unit_calls if not call.get("query")]
    assert restore == {"time": "film", "updateAnimation": False}
    if shape == "descriptor":
        assert [w["code"] for w in result["context"]["warnings"]] == ["unsupported_feature"]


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


def test_placement_goes_on_top_of_the_unit_and_axis_conversion(tmp_path):
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"])
    # What the import left: metres to centimetres (x100) and Z-up turned Y-up (-90 degrees about X).
    converted = [100.0, 0.0, 0.0, 0.0, 0.0, 0.0, -100.0, 0.0, 0.0, 100.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0]
    cmds.matrices["|Golem"] = list(converted)
    request = dict(
        _standard_request(_model(tmp_path), "fbx"),
        placement={"translate": [5, 0, 0], "rotate": [0, 0, 90], "scale": [2, 2, 2]},
    )

    result = _call(cmds, **request)

    assert result["success"] is True, result
    placed = cmds.matrices["|Golem"]
    # Each axis keeps its length times the hint's scale: 100 * 2.
    for row in range(3):
        assert sum(value * value for value in placed[row * 4 : row * 4 + 3]) == pytest.approx(200.0**2)
    # The file's +Z, which the conversion turned to +Y, is then turned 90 degrees about Z, to -X.
    assert placed[8:11] == pytest.approx([-200.0, 0.0, 0.0])
    assert placed[0:3] == pytest.approx([0.0, 200.0, 0.0])
    assert placed[12:15] == pytest.approx([5.0, 0.0, 0.0])
    assert not [call for call in cmds.xform.call_args_list if "translation" in call.kwargs or "scale" in call.kwargs]


@pytest.mark.parametrize("up_axis, refused", [(None, True), ("y", False)])
def test_obj_up_axis_counts_only_when_the_descriptor_states_it(tmp_path, up_axis, refused):
    request = _standard_request(_model(tmp_path, ".obj"), "obj")
    request["descriptor"]["unit_hint"] = "centimeter"
    if up_axis:
        request["descriptor"]["up_axis"] = up_axis
    request["extra"] = {"require_semantics": True}

    result = _call(FakeCmds(adds=["|Golem", "|Golem|GolemShape"]), **request)

    assert (result["success"] is False) is refused, result


@pytest.mark.parametrize("shape", ["descriptor", "asset"])
@pytest.mark.parametrize("stage, code", [("file", "import_failed"), ("plugin", "plugin_unavailable")])
def test_import_keeps_the_host_explanation_local(tmp_path, shape, stage, code):
    cmds = FakeCmds(adds=[])
    path = write_fbx(tmp_path / "golem.fbx", [])
    request = _standard_request(path, "fbx") if shape == "descriptor" else {"asset": {"path": path, "format": "fbx"}}
    reason = "Unsupported version in /Users/alice/private.fbx"
    if stage == "plugin":
        cmds.pluginInfo.return_value = False
        cmds.loadPlugin.side_effect = RuntimeError(reason)
    else:
        cmds.file.side_effect = RuntimeError(reason)

    result = _call(cmds, **request)

    assert result["error"] == code
    assert result["_meta"] == {"dcc.error": {"type": "RuntimeError"}}
    assert result["context"]["host_message"] == reason
    assert reason not in result["message"]
    if shape == "descriptor":
        assert result["context"]["error_message"] == result["message"]


def test_scene_time_is_restored_when_the_importer_raises(tmp_path):
    cmds = FakeCmds(adds=[], importer_changes={"time": "ntsc", "maxTime": 48.0})
    change_time = cmds._file

    def broken(path, **kwargs):
        change_time(path, **kwargs)
        raise ValueError("unreadable file /Users/alice/private.fbx")

    cmds.file.side_effect = broken

    result = _call(cmds, **_standard_request(_model(tmp_path), "fbx"))

    assert result["error"] == "import_failed"
    assert result["_meta"] == {"dcc.error": {"type": "ValueError"}}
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
    assert result["context"]["success"] is False
    assert result["context"]["imported_nodes"] == []
    assert result["context"]["error_message"] == "Missing descriptor"


@pytest.mark.parametrize(
    "mixed",
    [
        {"asset": {"path": "/tmp/a.fbx", "format": "fbx"}},
        {"namespace": "golem"},
    ],
)
def test_a_descriptor_mixed_with_the_older_shape_is_refused(tmp_path, mixed):
    cmds = FakeCmds(adds=["|Golem"])

    result = _call(cmds, **_standard_request(_model(tmp_path), "fbx"), **mixed)

    assert result["success"] is False
    assert result["context"]["error_message"] == "Mixed request shapes"
    cmds.file.assert_not_called()


@pytest.mark.parametrize(
    "mixed", [{"placement": {"translate": [1, 2, 3]}}, {"skip_existing": True}, {"extra": {"namespace": "golem"}}]
)
def test_the_asset_shape_with_standard_arguments_is_refused(tmp_path, mixed):
    cmds = FakeCmds(adds=["|hero"])

    result = _call(cmds, asset={"path": _model(tmp_path), "format": "fbx"}, **mixed)

    assert result["success"] is False
    assert result["context"]["error_message"] == "Mixed request shapes"
    cmds.file.assert_not_called()


# ── the scene must not depend on the source folder ─────────────────────────


def _download(tmp_path: Path) -> Path:
    folder = tmp_path / "download"
    folder.mkdir()
    (folder / "golem.fbx").write_bytes(b"model")
    return folder


def test_textures_the_importer_references_are_copied_into_the_project(tmp_path):
    import shutil

    folder = _download(tmp_path)
    (folder / "golem.fbm").mkdir()
    (folder / "golem.fbm" / "stone.png").write_bytes(b"extracted from the fbx")
    (folder / "moss.png").write_bytes(b"sidecar texture")
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"], project=tmp_path / "project")
    add_nodes = cmds._file

    def import_with_textures(path, **kwargs):
        add_nodes(path, **kwargs)
        cmds.add_file_node("stone_file", str(folder / "golem.fbm" / "stone.png"))
        cmds.add_file_node("moss_file", str(folder / "moss.png"))

    cmds.file.side_effect = import_with_textures

    result = _call(cmds, **_standard_request(str(folder / "golem.fbx"), "fbx"))
    shutil.rmtree(folder)

    assert result["success"] is True, result
    assert result["context"]["warnings"] == []
    kept = tmp_path / "project" / "sourceimages" / "Stone_Golem"
    assert cmds.attrs["stone_file.fileTextureName"] == str(kept / "stone.png")
    assert cmds.attrs["moss_file.fileTextureName"] == str(kept / "moss.png")
    assert (kept / "stone.png").read_bytes() == b"extracted from the fbx"
    assert (kept / "moss.png").read_bytes() == b"sidecar texture"


def test_a_texture_that_cannot_be_kept_is_reported(tmp_path):
    folder = _download(tmp_path)
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"], project=tmp_path / "project")
    add_nodes = cmds._file

    def import_with_missing_texture(path, **kwargs):
        add_nodes(path, **kwargs)
        cmds.add_file_node("lost_file", str(folder / "lost.png"))

    cmds.file.side_effect = import_with_missing_texture

    result = _call(cmds, **_standard_request(str(folder / "golem.fbx"), "fbx"))

    assert result["success"] is True, result
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "missing_textures"
    assert "lost_file" in warning["detail"]


def _textures(folder: Path, *channels: str) -> Dict[str, str]:
    textures = {}
    for channel in channels:
        (folder / "golem_{}.png".format(channel)).write_bytes(channel.encode())
        textures[channel] = str(folder / "golem_{}.png".format(channel))
    return textures


def test_channel_textures_become_a_standard_surface_on_the_imported_meshes(tmp_path):
    import shutil

    folder = _download(tmp_path)
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"], project=tmp_path / "project")
    request = _standard_request(str(folder / "golem.fbx"), "fbx")
    channels = ("base_color", "metallic", "roughness", "normal", "emission", "height")
    request["descriptor"]["extra"]["textures"] = _textures(folder, *channels)

    result = _call(cmds, **request)
    shutil.rmtree(folder)

    assert result["success"] is True, result
    assert result["context"]["warnings"] == []
    assert cmds.types["Stone_Golem_material"] == "standardSurface"
    assert cmds.assigned == {"|Golem|GolemShape": "Stone_Golem_materialSG"}
    kept = tmp_path / "project" / "sourceimages" / "Stone_Golem"
    for channel in channels:
        texture = cmds.attrs["Stone_Golem_{}.fileTextureName".format(channel)]
        assert Path(texture) == kept / "golem_{}.png".format(channel)
        assert Path(texture).read_bytes() == channel.encode()
    assert cmds.attrs["Stone_Golem_base_color.colorSpace"] == "sRGB"
    assert cmds.attrs["Stone_Golem_normal.colorSpace"] == "Raw"
    assert cmds.feeding("Stone_Golem_material.baseColor") == "Stone_Golem_base_color.outColor"
    assert cmds.feeding("Stone_Golem_material.metalness") == "Stone_Golem_metallic.outColorR"
    assert cmds.feeding("Stone_Golem_material.specularRoughness") == "Stone_Golem_roughness.outColorR"
    assert cmds.feeding("Stone_Golem_material.normalCamera") == "Stone_Golem_normal_bump.outNormal"
    assert cmds.feeding("Stone_Golem_normal_bump.bumpValue") == "Stone_Golem_normal.outAlpha"
    assert cmds.attrs["Stone_Golem_normal_bump.bumpInterp"] == 1
    assert cmds.feeding("Stone_Golem_material.emissionColor") == "Stone_Golem_emission.outColor"
    assert cmds.attrs["Stone_Golem_material.emission"] == 1.0
    assert cmds.feeding("Stone_Golem_materialSG.displacementShader") == "Stone_Golem_height.displacement"
    assert cmds.feeding("Stone_Golem_height.displacement") == "Stone_Golem_height.outColorR"


def test_a_packed_metallic_roughness_texture_is_split_by_channel(tmp_path):
    folder = _download(tmp_path)
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"], project=tmp_path / "project")
    request = _standard_request(str(folder / "golem.fbx"), "fbx")
    request["descriptor"]["extra"]["textures"] = _textures(folder, "metallic_roughness")

    result = _call(cmds, **request)

    assert result["success"] is True, result
    assert cmds.feeding("Stone_Golem_material.specularRoughness") == "Stone_Golem_metallic_roughness.outColorG"
    assert cmds.feeding("Stone_Golem_material.metalness") == "Stone_Golem_metallic_roughness.outColorB"


def test_material_nodes_of_an_asset_id_that_starts_with_a_digit_have_valid_names(tmp_path):
    folder = _download(tmp_path)
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"], project=tmp_path / "project")
    request = _standard_request(str(folder / "golem.fbx"), "fbx")
    request["descriptor"]["asset_id"] = "0195b3c4-1234-7000-8000-000000000001"
    channels = ("base_color", "metallic", "roughness", "normal", "emission", "height")
    request["descriptor"]["extra"]["textures"] = _textures(folder, *channels)

    result = _call(cmds, **request)

    assert result["success"] is True, result
    made = [name for name in cmds.types if "0195b3c4" in name]
    assert len(made) > len(channels)
    assert all(name.startswith("Meshy_0195b3c4_1234_7000_8000_000000000001_") for name in made)


def test_channel_textures_are_not_used_for_default_gray(tmp_path):
    folder = _download(tmp_path)
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"], project=tmp_path / "project")
    request = dict(_standard_request(str(folder / "golem.fbx"), "fbx"), material_mode="default_gray")
    request["descriptor"]["extra"]["textures"] = _textures(folder, "base_color")

    result = _call(cmds, **request)

    assert result["success"] is True, result
    assert "standardSurface" not in cmds.types.values()


def test_textures_that_cannot_be_copied_keep_the_files_own_materials(tmp_path):
    folder = _download(tmp_path)
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"], project=tmp_path / "project")
    request = _standard_request(str(folder / "golem.fbx"), "fbx")
    request["descriptor"]["extra"]["textures"] = {"base_color": str(tmp_path / "gone" / "golem_base_color.png")}

    result = _call(cmds, **request)

    assert result["success"] is True, result
    assert "standardSurface" not in cmds.types.values()
    assert cmds.assigned == {}
    assert [w["code"] for w in result["context"]["warnings"]] == ["missing_textures"]


def test_preserve_is_as_authored_for_channel_textures(tmp_path):
    folder = _download(tmp_path)
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"], project=tmp_path / "project")
    request = dict(_standard_request(str(folder / "golem.fbx"), "fbx"), material_mode="preserve")
    request["descriptor"]["extra"]["textures"] = _textures(folder, "base_color")

    result = _call(cmds, **request)

    assert result["success"] is True, result
    assert cmds.assigned == {"|Golem|GolemShape": "Stone_Golem_materialSG"}


def test_an_error_after_the_import_is_a_warning_and_the_nodes_stay_tagged(tmp_path):
    folder = _download(tmp_path)
    cmds = FakeCmds(adds=["|Golem", "|Golem|GolemShape"], project=tmp_path / "project")
    cmds.shadingNode.side_effect = RuntimeError("Maya is out of memory")
    request = _standard_request(str(folder / "golem.fbx"), "fbx")
    request["descriptor"]["extra"]["textures"] = _textures(folder, "base_color")

    result = _call(cmds, **request)

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["|Golem"]
    assert cmds.attrs["|Golem.meshy_dcc_asset_id"] == "Stone Golem"
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "material_fallback"
    assert "out of memory" in warning["detail"]


# ── capability declaration ─────────────────────────────────────────────────


def test_scene_import_declaration():
    from meshy_dcc_maya._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCENE_IMPORT_CAPABILITY == {
        "version": 1,
        "skill": "maya-import-to-scene",
        "tool": "maya_import_to_scene__import_to_scene",
        "formats": ["fbx", "obj"],
        "accepts_animation": True,
        "accepts_multiple_animations": True,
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


ANIMATION = 'FBXProperty "Import|IncludeGrp|Animation"'
DEFORMATION = 'FBXProperty "Import|IncludeGrp|Animation|Deformation"'
AUTO_UNITS = 'FBXProperty "Import|AdvOptGrp|UnitsGrp|DynamicScaleConversion"'
UNIT = 'FBXProperty "Import|AdvOptGrp|UnitsGrp|UnitsSelector"'
FACTORY = {
    "FBXImportMode": "merge",
    "FBXImportSkins": True,
    "FBXImportShapes": True,
    "FBXImportConvertDeformingNullsToJoint": True,
    "FBXImportMergeBackNullPivots": True,
    "FBXImportUnlockNormals": False,
    "FBXImportHardEdges": False,
    "FBXImportSetMayaFrameRate": True,
    "FBXImportFillTimeline": True,
    "FBXImportGenerateLog": False,
    "FBXImportMergeAnimationLayers": True,
    ANIMATION: True,
    DEFORMATION: True,
    AUTO_UNITS: True,
    UNIT: "Centimeters",
    "take": "No Animation",
}


class FakeMel:
    """Maya's FBX settings have one backup slot, which another tool may already own."""

    def __init__(self) -> None:
        self.settings = dict(
            FACTORY,
            FBXImportMode="exmerge",
            FBXImportSkins=False,
            FBXImportShapes=False,
            FBXImportConvertDeformingNullsToJoint=False,
            FBXImportMergeBackNullPivots=False,
            FBXImportUnlockNormals=True,
            FBXImportHardEdges=True,
            FBXImportGenerateLog=True,
        )
        self.settings[ANIMATION] = False
        self.settings[DEFORMATION] = False
        self.saved = None
        self.takes: List[str] = []
        self.ignore_unknown_take = False
        self.fail = ""

    def eval(self, command: str) -> Any:
        take = re.fullmatch(r'FBXProperty "Import\|IncludeGrp\|Animation\|ExtraGrp\|Take" (?:-q|-v "(.*)")', command)
        if take:
            if take.group(1) is None:
                return self.settings["take"]
            if take.group(1) not in ["No Animation", *self.takes]:
                if self.ignore_unknown_take:
                    return None
                raise RuntimeError("bad value")
            self.settings["take"] = take.group(1)
            return None
        if command.endswith(" -q"):
            return self.settings[command[:-3]]
        name, _, value = command.partition(" -v ")
        if name == self.fail:
            raise RuntimeError("Maya said no")
        if name == "FBXPushSettings":
            self.saved = dict(self.settings)
        elif name == "FBXPopSettings":
            now, self.settings = self.settings, self.saved
            self.settings["take"] = self.settings["take"] or now["take"]
        elif name == "FBXResetImport":
            self.settings = dict(FACTORY)
        elif name.startswith("FBXImportSetTake -takeIndex "):
            # In Maya 2027.3 both zero and -1 can read back as an empty string.
            self.settings["take"] = {-1: "", 0: "", 1: "Walk"}[int(command.split()[-1])]
        elif name == UNIT:
            self.settings[name] = value.strip('"')
        elif name in self.settings:
            self.settings[name] = {"true": True, "false": False}.get(value, value)
        else:
            raise RuntimeError("Cannot find procedure " + name)
        return None


@pytest.mark.parametrize("shape", ["descriptor", "asset", "geometry"])
def test_a_single_take_keeps_its_curves(tmp_path, shape):
    mel = FakeMel()
    before = dict(mel.settings)
    cmds = FakeCmds(adds=["|Golem"])
    path = _model(tmp_path)
    Path(path).write_bytes(b"KeyTime: *2 { a: 0,100 }")
    during = {}

    def read(*args, **kwargs):
        during.update(mel.settings)
        cmds._file(*args, **kwargs)
        if mel.settings[ANIMATION] and mel.settings["FBXImportSkins"] and mel.settings["take"] != "No Animation":
            cmds.nodes.append("hips_rotateX")
            cmds.types["hips_rotateX"] = "animCurve"

    cmds.file.side_effect = read
    if shape == "geometry":
        result = load_and_call_with_mel("maya-geometry/scripts/import_fbx.py", cmds, mel, path=path)
    elif shape == "asset":
        result = _call(cmds, mel, asset={"path": path, "format": "fbx"})
    else:
        # With "animation" it is imported as a rig: see test_fbx_rig_import.py.
        result = _call(cmds, mel, **dict(_standard_request(path, "fbx"), extra={}))
        assert result["context"]["warnings"] == []

    assert result["success"] is True, result
    assert "hips_rotateX" in cmds.nodes
    assert during[DEFORMATION] and during["FBXImportShapes"] and during["FBXImportSkins"]
    assert during["FBXImportConvertDeformingNullsToJoint"] and during["FBXImportMergeBackNullPivots"]
    assert not during["FBXImportUnlockNormals"] and not during["FBXImportHardEdges"]
    assert mel.settings == before
    assert mel.saved is None


@pytest.mark.parametrize("listed_take", [True, False])
@pytest.mark.parametrize("animation", [False, None])
def test_fbx_motion_is_optional_even_when_the_file_lists_no_takes(tmp_path, listed_take, animation):
    mel = FakeMel()
    before = dict(mel.settings)
    cmds = FakeCmds(adds=["|Golem"])
    cmds.nodes.append("existing_curve")
    cmds.types.update(existing_curve="animCurve", hips_rotateX="animCurve", skin="skinCluster", smile="blendShape")
    request = _standard_request(_model(tmp_path), "fbx")
    request["extra"] = {} if animation is None else {"animation": animation}

    def read(*args, **kwargs):
        cmds._file(*args, **kwargs)
        if mel.settings[DEFORMATION]:
            if mel.settings["FBXImportSkins"]:
                cmds.nodes.append("skin")
            if mel.settings["FBXImportShapes"]:
                cmds.nodes.append("smile")
        # Maya ignores the no-animation settings when the Takes section is empty.
        if not listed_take or (mel.settings[ANIMATION] and mel.settings["take"] != "No Animation"):
            cmds.nodes.append("hips_rotateX")

    def delete(nodes):
        for node in nodes:
            cmds.nodes.remove(node)

    cmds.file.side_effect = read
    cmds.delete.side_effect = delete
    result = _call(cmds, mel, **request)

    assert result["success"] is True, result
    assert result["context"]["warnings"] == []
    assert ("hips_rotateX" in cmds.nodes) is (animation is not False)
    assert {"existing_curve", "skin", "smile", "|Golem"}.issubset(cmds.nodes)
    if not listed_take and animation is False:
        cmds.delete.assert_called_once_with(["hips_rotateX"])
    else:
        cmds.delete.assert_not_called()
    assert mel.settings == before


@pytest.mark.parametrize("rename_existing", [True, False])
def test_static_import_only_deletes_the_new_curve_after_a_name_clash(tmp_path, rename_existing):
    cmds = FakeCmds(adds=["|Golem"])
    cmds.nodes.append("hips_rotateX")
    cmds.types.update(hips_rotateX="animCurve", hips_rotateX1="animCurve")
    cmds.curve_ids["hips_rotateX"] = "original-id"
    old, new = ("hips_rotateX1", "hips_rotateX") if rename_existing else ("hips_rotateX", "hips_rotateX1")

    def read(*args, **kwargs):
        cmds._file(*args, **kwargs)
        cmds.nodes.append("hips_rotateX1")
        cmds.curve_ids = {old: "original-id", new: "imported-id"}

    cmds.file.side_effect = read
    cmds.delete.side_effect = lambda nodes: cmds.nodes.remove(nodes[0])
    request = _standard_request(_model(tmp_path), "fbx")
    request["extra"]["animation"] = False
    result = _call(cmds, FakeMel(), **request)

    assert result["success"] is True, result
    cmds.delete.assert_called_once_with([new])
    assert cmds.curves() == {"original-id": old}


@pytest.mark.parametrize("take", ["", "No Animation", "Walk"])
@pytest.mark.parametrize("fails", ["", "file", "FBXImportFillTimeline"])
def test_the_users_settings_are_back_after_every_import(tmp_path, take, fails):
    mel = FakeMel()
    mel.takes = ["Walk"]
    other = dict(mel.settings)
    mel.eval("FBXPushSettings")
    mel.settings["FBXImportMode"] = "merge"
    mel.settings["take"] = take
    before = dict(mel.settings)
    cmds = FakeCmds(adds=["|Golem"])
    if fails == "file":
        cmds.file.side_effect = RuntimeError("could not read file")
    else:
        mel.fail = fails

    result = _call(cmds, mel, **_standard_request(_model(tmp_path), "fbx"))

    assert result["success"] is not bool(fails)
    assert mel.settings == before
    mel.eval("FBXPopSettings")
    assert mel.settings == other


@pytest.mark.parametrize("take", [0, 1])
def test_geometry_keeps_explicit_options_and_restores_the_empty_take(tmp_path, take):
    mel = FakeMel()
    mel.settings["take"] = ""
    mel.settings["FBXImportGenerateLog"] = False
    before = dict(mel.settings)
    cmds = FakeCmds(adds=["|Golem"])
    during = {}

    def read(*args, **kwargs):
        during.update(mel.settings)
        cmds._file(*args, **kwargs)

    cmds.file.side_effect = read
    result = load_and_call_with_mel(
        "maya-geometry/scripts/import_fbx.py", cmds, mel, path=_model(tmp_path), generate_log=True, take=take
    )

    assert result["success"] is True, result
    assert during["take"] == ("Walk" if take else "")
    assert during[ANIMATION] is bool(take)
    assert during[DEFORMATION]
    assert during["FBXImportGenerateLog"] is True
    assert mel.settings == before


@pytest.mark.parametrize("take", [None, 0, 1], ids=["animation-false", "take-0", "take-1"])
@pytest.mark.parametrize("silent", [False, True], ids=["raises", "ignored"])
@pytest.mark.parametrize("fails", [False, True])
def test_a_take_from_another_file_falls_back_to_the_last_take(tmp_path, caplog, take, silent, fails):
    mel = FakeMel()
    mel.settings["take"] = "Running"
    mel.takes = ["Running"]
    mel.ignore_unknown_take = silent
    before = dict(mel.settings)
    cmds = FakeCmds(adds=["|Golem"])
    path = _model(tmp_path)
    during = {}

    def read(*args, **kwargs):
        during.update(mel.settings)
        mel.takes = ["Walk"] if take == 1 else []
        # Reading a file can change the selection after the take index was set.
        mel.settings["take"] = "Walk" if take == 1 else "No Animation"
        if fails:
            raise RuntimeError("could not import the model")
        cmds._file(*args, **kwargs)

    cmds.file.side_effect = read
    if take is not None:
        result = load_and_call_with_mel("maya-geometry/scripts/import_fbx.py", cmds, mel, path=path, take=take)
    else:
        request = _standard_request(path, "fbx")
        request["extra"]["animation"] = False
        result = _call(cmds, mel, **request)

    assert result["success"] is not fails
    assert mel.settings == dict(before, take="")
    assert during[ANIMATION] is (take == 1)
    assert during["take"] == ("Walk" if take == 1 else "")
    assert "of another file" in caplog.text
    assert "Running" not in caplog.text


def test_failed_take_fallback_is_detected_by_readback(tmp_path, caplog):
    mel = FakeMel()
    mel.settings["take"] = "Running"
    mel.ignore_unknown_take = True
    real = mel.eval

    def ignores(command):
        return None if command == "FBXImportSetTake -takeIndex -1" else real(command)

    mel.eval = ignores
    load_and_call_with_mel(
        "maya-geometry/scripts/import_fbx.py", FakeCmds(adds=["|Golem"]), mel, path=_model(tmp_path), take=1
    )

    assert "Could not restore the take" in caplog.text
    assert "Running" not in caplog.text


@pytest.mark.parametrize("requested", [False, None])
def test_no_missing_animation_warning_for_unrequested_animation(tmp_path, requested):
    path = tmp_path / "model.fbx"
    path.write_bytes(b"KeyTime: *2")
    request = _standard_request(str(path), "fbx")
    request["extra"] = {} if requested is None else {"animation": requested}
    mel = FakeMel()
    mel.settings["take"] = ""

    result = _call(FakeCmds(adds=["|Golem"]), mel, **request)

    assert result["success"] is True, result
    assert result["context"]["warnings"] == []
    assert mel.settings["take"] == ""


@pytest.mark.parametrize("setting", ["FBXImportSkins", DEFORMATION])
def test_one_rejected_setting_does_not_prevent_restoring_the_others(tmp_path, caplog, setting):
    mel = FakeMel()
    before = dict(mel.settings)
    real = mel.eval

    def ignores(command):
        if command != setting + " -v false":
            return real(command)

    mel.eval = ignores
    result = _call(FakeCmds(adds=["|Golem"]), mel, **_standard_request(_model(tmp_path), "fbx"))

    assert result["success"] is True, result
    assert "Could not restore " + setting in caplog.text
    assert mel.settings == {**before, setting: True}


@pytest.mark.parametrize("fails", [False, True])
def test_import_uses_scene_units_and_restores_the_manual_target(tmp_path, fails):
    mel = FakeMel()
    mel.settings.update({AUTO_UNITS: False, UNIT: "Meters"})
    before = dict(mel.settings)
    cmds = FakeCmds(adds=["|Golem"])
    during = {}

    def read(*args, **kwargs):
        during.update(mel.settings)
        mel.settings[UNIT] = "Centimeters"
        if fails:
            raise RuntimeError("could not read file")
        cmds._file(*args, **kwargs)

    cmds.file.side_effect = read
    result = _call(cmds, mel, **_standard_request(_model(tmp_path), "fbx"))

    assert result["success"] is not fails
    assert during[AUTO_UNITS] is True
    assert mel.settings == before


def test_manual_meters_in_a_meter_scene_keeps_the_model_at_its_authored_size(tmp_path):
    mel = FakeMel()
    mel.settings.update({AUTO_UNITS: False, UNIT: "Meters"})
    before = dict(mel.settings)
    cmds = FakeCmds(adds=["|Golem"])
    cmds.time["linear"] = "m"
    heights_cm = []

    def read(*args, **kwargs):
        # Measured in Maya 2027.3. In a cm scene both modes gave 99.95 cm.
        manual_meters = not mel.settings[AUTO_UNITS] and mel.settings[UNIT] == "Meters"
        heights_cm.append(9995.0 if cmds.time["linear"] == "m" and manual_meters else 99.95)
        cmds._file(*args, **kwargs)

    cmds.file.side_effect = read
    result = _call(cmds, mel, **_standard_request(_model(tmp_path), "fbx"))

    assert result["success"] is True, result
    assert result["context"]["extra"]["target_unit"] == "m"
    assert heights_cm == [99.95]
    assert mel.settings == before


@pytest.mark.parametrize("request_kind", ["static", "default", "legacy", "geometry"])
@pytest.mark.parametrize("ignored", [0, 1, 2])
def test_default_take_is_verified_before_import(tmp_path, request_kind, ignored):
    mel = FakeMel()
    mel.settings["take"] = "Previous"
    mel.takes = ["Previous"]
    before = dict(mel.settings)
    cmds = FakeCmds(adds=["|Golem"])
    path = _model(tmp_path)
    evaluate = mel.eval
    indices = []

    def select(command):
        if command.startswith("FBXImportSetTake"):
            indices.append(int(command.split()[-1]))
            if len(indices) <= ignored:
                return None
        return evaluate(command)

    mel.eval = select
    if request_kind == "geometry":
        result = load_and_call_with_mel("maya-geometry/scripts/import_fbx.py", cmds, mel, path=path)
    elif request_kind == "legacy":
        result = _call(cmds, mel, asset={"path": path, "format": "fbx"})
    else:
        request = _standard_request(path, "fbx")
        request["extra"] = {"animation": False} if request_kind == "static" else {}
        result = _call(cmds, mel, **request)

    assert indices == [-1] * min(ignored + 1, 2)
    assert mel.settings == before
    assert result["success"] is (ignored < 2), result
    assert cmds.file.call_count == int(ignored < 2)
    if ignored == 2:
        assert "take" in result["message"].lower()
        assert "Previous" not in str(result)


@pytest.mark.parametrize("skins", [True, False])
def test_restore_deformation_children_while_parent_is_enabled(tmp_path, skins):
    mel = FakeMel()
    mel.settings["FBXImportSkins"] = skins
    before = dict(mel.settings)
    evaluate = mel.eval

    def set_child(command):
        if command.startswith(("FBXImportSkins -v", "FBXImportShapes -v")) and not mel.settings[DEFORMATION]:
            raise RuntimeError("Deformed Models is disabled")
        return evaluate(command)

    mel.eval = set_child
    _call(FakeCmds(adds=["|Golem"]), mel, **_standard_request(_model(tmp_path), "fbx"))
    assert mel.settings == before


@pytest.mark.parametrize("obstacle", ["locked", "referenced", "partial", "ignored"])
def test_static_import_finishes_even_if_maya_rejects_curve_deletion(tmp_path, obstacle):
    cmds = FakeCmds(adds=["|Golem", "blocked", "free", "other"])
    cmds.nodes.append("existing")
    cmds.types.update(dict.fromkeys(["blocked", "free", "other", "existing"], "animCurve"))

    def delete(nodes):
        if isinstance(nodes, str):
            nodes = [nodes]
        if "blocked" in nodes:
            if obstacle == "ignored":
                return
            if obstacle == "partial" and len(nodes) > 1:
                cmds.nodes.remove("other")
            raise RuntimeError(obstacle)
        for node in nodes:
            cmds.nodes.remove(node)

    cmds.delete.side_effect = delete
    request = _standard_request(_model(tmp_path), "fbx")
    request["extra"]["animation"] = False
    result = _call(cmds, FakeMel(), **request)
    assert result["success"] is True, result
    (warning,) = result["context"]["warnings"]
    assert "animation" in warning["message"].lower()
    assert set(cmds.curves().values()) == {"existing", "blocked"}
    assert result["context"]["imported_nodes"] == ["|Golem"]


@pytest.mark.parametrize("existing", [[], ["|Existing"]])
def test_geometry_rejects_fbx_that_adds_nothing(tmp_path, existing):
    cmds = FakeCmds(adds=[])
    cmds.nodes = existing
    mel = FakeMel()
    before = dict(mel.settings)
    result = load_and_call_with_mel(
        "maya-geometry/scripts/import_fbx.py", cmds, mel, path=_model(tmp_path), group_name="Group"
    )
    assert not result["success"]
    assert result["error"] == "nothing_imported"
    cmds.group.assert_not_called()
    assert mel.settings == before


def test_take_selection_error_stops_before_the_file_and_restores_the_options(tmp_path):
    cmds = FakeCmds(adds=["|Golem"])
    mel = FakeMel()
    saved = dict(mel.settings)
    mel.fail = "FBXImportSetTake -takeIndex -1"
    result = _call(cmds, mel, **_standard_request(_model(tmp_path), "fbx"))
    assert not result["success"]
    assert "take" in result["message"].lower()
    cmds.file.assert_not_called()
    assert mel.settings == saved


@pytest.mark.parametrize("entry", ["scene", "legacy", "geometry"])
def test_only_new_data_textures_are_read_as_raw(tmp_path, entry):
    cmds = FakeCmds(adds=["|Golem"], project=tmp_path / "project")
    cmds.add_file_node("user", "user.png")
    cmds.attrs["user.colorSpace"] = "sRGB"
    cmds.curve_ids["user"] = "original-user-id"
    plugs = {
        "user": ["shader.metalness"],
        "renamed": ["shader.metalness"],
        "normal": ["bump.bumpValue", "list.textures[1]"],
        "direct": ["shader.normalCamera"],
        "arnold": ["normalMap.input"],
        "metal": ["shader.metalness"],
        "rough": ["shader.specularRoughness"],
        "packed": ["shader.metalness", "shader.specularRoughness"],
        "albedo": ["shader.baseColor"],
        "shared": ["shader.baseColor", "shader.metalness"],
        "other": ["something.input"],
    }
    cmds.types.update(bump="bump2d", normalMap="aiNormalMap")
    cmds.listConnections.side_effect = lambda node, **kw: plugs.get(node, [])
    path = _model(tmp_path)
    texture = tmp_path / "sample.png"
    texture.write_bytes(b"image")

    def read(*args, **kwargs):
        cmds._file(*args, **kwargs)
        cmds.nodes.remove("user")
        cmds.curve_ids["renamed"] = cmds.curve_ids["user"]
        for node in plugs:
            if node != "user":
                cmds.add_file_node(node, str(texture))
                cmds.attrs[node + ".colorSpace"] = "sRGB"

    cmds.file.side_effect = read
    if entry == "geometry":
        result = load_and_call_with_mel("maya-geometry/scripts/import_fbx.py", cmds, FakeMel(), path=path)
    elif entry == "legacy":
        result = _call(cmds, FakeMel(), asset={"path": path, "format": "fbx"})
    else:
        result = _call(cmds, FakeMel(), **_standard_request(path, "fbx"))
    assert result["success"] is True, result
    for node in ("normal", "direct", "arnold", "metal", "rough", "packed"):
        assert cmds.attrs[node + ".colorSpace"] == "Raw"
        assert cmds.attrs[node + ".ignoreColorSpaceFileRules"] == 1
    assert cmds.attrs["renamed.fileTextureName"] == str(texture)
    for node in ("user", "renamed", "albedo", "shared", "other"):
        assert cmds.attrs[node + ".colorSpace"] == "sRGB"
        assert node + ".ignoreColorSpaceFileRules" not in cmds.attrs
    cmds.colorManagementPrefs.assert_not_called()


def test_unavailable_texture_list_does_not_discard_the_import(tmp_path):
    cmds = FakeCmds(adds=["|Golem"])

    def ls(*args, **kwargs):
        if kwargs.get("type") == "file":
            raise RuntimeError("Could not list file nodes")
        return cmds._ls(*args, **kwargs)

    cmds.ls.side_effect = ls
    result = _call(cmds, FakeMel(), **_standard_request(_model(tmp_path), "fbx"))
    assert result["success"], result
    assert result["context"]["imported_nodes"] == ["|Golem"]
    assert result["context"]["warnings"][0]["code"] == "missing_textures"


@pytest.mark.parametrize("fmt", ["ma", "mb"])
def test_native_scene_keeps_authored_color_space_when_copying_texture(tmp_path, fmt):
    cmds = FakeCmds(adds=["|Golem"], project=tmp_path / "project")
    texture = tmp_path / "roughness.png"
    texture.write_bytes(b"map")

    def read(*args, **kwargs):
        cmds._file(*args, **kwargs)
        cmds.add_file_node("roughness", str(texture))
        cmds.attrs["roughness.colorSpace"] = "sRGB"

    cmds.file.side_effect = read
    cmds.listConnections.return_value = ["shader.specularRoughness"]
    result = _call(cmds, **_standard_request(_model(tmp_path, "." + fmt), fmt))
    assert result["success"], result
    assert cmds.attrs["roughness.colorSpace"] == "sRGB"
    assert "roughness.ignoreColorSpaceFileRules" not in cmds.attrs
    assert cmds.attrs["roughness.fileTextureName"] == str(tmp_path / "project/sourceimages/Stone_Golem/roughness.png")
