"""Files other than FBX on paths that make Maya on Windows crash are refused before Maya reads them."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict
from unittest.mock import MagicMock, patch

import pytest
from conftest import load_and_call, load_and_call_with_mel, maya_modules
from fake_maya_scene import FakeScene, write_fbx

SCENE_TOOL = "maya-import-to-scene/scripts/import_to_scene.py"
ASSEMBLY = "maya-scene-assembly/scripts/"

_long_path: Any = None


@pytest.fixture(autouse=True)
def _module() -> None:
    """The module that the skills import now. Other tests make Python load the package again."""
    global _long_path
    _long_path = importlib.import_module("meshy_dcc_maya._long_path")


@pytest.fixture
def windows(tmp_path, monkeypatch) -> None:
    """Windows, with a limit that leaves room for the test's own folder."""
    monkeypatch.setattr(_long_path, "WINDOWS", True)
    monkeypatch.setattr(_long_path, "MAX_FILE_PATH", _long_path.path_length(str(tmp_path)) + 60)


def _file(tmp_path: Path, extra: int, suffix: str) -> str:
    """A file with *extra* characters more in its path than is safe."""
    folder = tmp_path / ("f" * (59 + extra - len("/hero" + suffix)))
    folder.mkdir()
    path = folder / ("hero" + suffix)
    path.write_bytes(b"model")
    assert _long_path.path_length(str(path)) == _long_path.path_length(str(tmp_path)) + 60 + extra
    return str(path)


def _descriptor(cmds: Any, path: str) -> Dict[str, Any]:
    variant = {"local_path": path, "format": Path(path).suffix[1:]}
    return load_and_call(SCENE_TOOL, cmds, descriptor={"asset_id": "Hero", "variants": [variant]})


def _asset(cmds: Any, path: str) -> Dict[str, Any]:
    return load_and_call(SCENE_TOOL, cmds, asset={"path": path, "format": Path(path).suffix[1:]})


def _tool(script: str, key: str, **more: Any) -> Callable[[Any, str], Dict[str, Any]]:
    return lambda cmds, path: load_and_call(script, cmds, **{key: path}, **more)


def _representation(kind: str) -> Callable[[Any, str], Dict[str, Any]]:
    return _tool(ASSEMBLY + "add_assembly_representation.py", "file_path", assembly="town", rep_type=kind)


IMPORT_FILE = _tool("maya-geometry/scripts/import_file.py", "file_path")
CURVES = _tool("maya-animation/scripts/import_animation_curves.py", "file_path")
OPEN = _tool("maya-scene/scripts/open_scene.py", "file_path", force=True)
MODEL = _tool("meshy-maya/scripts/import_model.py", "source_path")
REFERENCE = _tool(ASSEMBLY + "create_assembly_reference.py", "definition")

#: Every tool that makes Maya read a model or a scene, with the kinds of file it takes.
ENTRIES = [
    *[("descriptor", _descriptor, suffix) for suffix in (".obj", ".usd", ".usda", ".usdc", ".ma", ".mb")],
    *[("asset", _asset, suffix) for suffix in (".obj", ".usdc", ".mb")],
    *[
        ("import_file", IMPORT_FILE, suffix)
        for suffix in (".obj", ".USD", ".usda", ".usdc", ".abc", ".ma", ".mb", ".stl")
    ],
    *[("curves", CURVES, suffix) for suffix in (".ma", ".anim")],
    *[("open_scene", OPEN, suffix) for suffix in (".ma", ".mb", ".obj")],
    ("import_model", MODEL, ".obj"),
    ("reference", REFERENCE, ".ma"),
    ("representation", _representation("Scene"), ".ma"),
    ("representation", _representation("Cache"), ".abc"),
    ("representation", _representation("GPU"), ".abc"),
]
every_entry = pytest.mark.parametrize(
    "call, suffix", [entry[1:] for entry in ENTRIES], ids=[name + suffix for name, _, suffix in ENTRIES]
)


def _reads(cmds: MagicMock) -> int:
    """How often Maya got a file to read: ``file`` other than a query, and an assembly's definition."""
    files = [call for call in cmds.file.call_args_list if not call[1].get("query")]
    return len(files) + cmds.assembly.call_count + cmds.setAttr.call_count


@every_entry
def test_a_long_path_is_refused_before_maya_reads_it(windows, tmp_path, call, suffix):
    cmds, path = MagicMock(), _file(tmp_path, 1, suffix)

    result = call(cmds, path)

    assert result["success"] is False
    assert result["error"] == "path_too_long"
    assert "too long" in result["message"] and "shorter path" in result["message"]
    assert path in result["context"].values()
    assert _reads(cmds) == 0
    cmds.loadPlugin.assert_not_called()


@every_entry
@pytest.mark.parametrize("extra, system", [(0, True), (1, False)], ids=["fits", "other system"])
def test_other_paths_reach_maya_as_they_are(windows, tmp_path, monkeypatch, call, suffix, extra, system):
    monkeypatch.setattr(_long_path, "WINDOWS", system)
    cmds, path = MagicMock(), _file(tmp_path, extra, suffix)
    cmds.objExists.side_effect = lambda name: name == "town"

    result = call(cmds, path)

    assert result.get("error") != "path_too_long"
    assert _reads(cmds) > 0
    assert path in [arg for each in (cmds.file, cmds.setAttr) for one in each.call_args_list for arg in one[0]]


def test_the_limit_is_240_characters(monkeypatch):
    monkeypatch.setattr(_long_path, "WINDOWS", True)

    assert _long_path.refusal("/" + "a" * 239) is None
    assert _long_path.refusal("/" + "a" * 240)["error"] == "path_too_long"
    # Characters, not bytes, and two for one outside the basic plane.
    assert _long_path.refusal("/" + "模" * 239) is None
    assert _long_path.refusal("/" + "🐉" * 119) is None
    assert _long_path.refusal("/" + "🐉" * 120) is not None
    # The prefix for long paths is not part of the path.
    assert _long_path.refusal("\\\\?\\/" + "a" * 239) is None
    # An FBX file has a limit and a way of its own.
    assert _long_path.refusal("/" + "a" * 300, "FBX") is None


def test_a_path_too_long_for_python_is_not_called_missing(windows, tmp_path):
    result = _descriptor(MagicMock(), str(tmp_path / ("f" * 100) / "hero.obj"))

    assert result["error"] == "path_too_long"
    assert result["context"]["error_message"] == result["message"]


def test_an_assembly_can_name_a_node_or_a_file_of_the_project(windows, tmp_path):
    project = tmp_path / ("p" * 70)
    cmds = MagicMock()
    cmds.workspace.side_effect = lambda expandName: str(project / expandName)

    assert REFERENCE(cmds, "town")["success"] is True
    assert REFERENCE(cmds, "scenes/town.ma")["error"] == "path_too_long"
    assert _representation("Scene")(cmds, "scenes/town.ma")["error"] == "path_too_long"
    # A locator has a label, not a file.
    assert _representation("Locator")(cmds, "a/" * 100)["success"] is True


@pytest.mark.parametrize("mode", ["native", "usd_proxy"])
@pytest.mark.parametrize("extra", [0, 1])
def test_asset_sync_stops_before_usd_is_read(windows, tmp_path, monkeypatch, mode, extra):
    module = importlib.import_module("test_asset_sync_skill")._module()
    path = Path(_file(tmp_path, extra, ".usdc"))
    head = SimpleNamespace(format="usdc", metadata={}, digest="d", revision=1, to_dict=dict)
    store = MagicMock()
    store.return_value.read_head.return_value = head
    store.return_value.materialize.return_value = path
    read = MagicMock(side_effect=ValueError("read"))
    monkeypatch.setattr(module, "_core_types", lambda: (store, None, None))
    monkeypatch.setattr(module, "_configured_root", lambda _name: tmp_path)
    monkeypatch.setattr(module, "_usd_rig_evidence", read)
    cmds = MagicMock()

    with patch.dict(sys.modules, maya_modules(cmds, None)):
        result = module.sync_usd_revision("main", "hero", editability_mode=mode)

    assert result["success"] is False
    assert (result["error"] == "path_too_long") is bool(extra) and read.called is not bool(extra)
    cmds.mayaUSDImport.assert_not_called()
    if extra:
        # The caller gave no path.
        assert str(path) not in json.dumps(result)
        assert "MESHY_DCC_MAYA_ASSET_SYNC_CONSUMER_ROOT" in json.dumps(result)


@pytest.mark.parametrize("preferred", [None, "fbx"])
def test_an_fbx_beside_other_formats_is_still_imported_from_a_short_copy(tmp_path, monkeypatch, preferred):
    monkeypatch.setattr(_long_path, "WINDOWS", True)
    monkeypatch.setattr(_long_path, "MAX_FBX_PATH", _long_path.path_length(str(tmp_path)) + 110)
    monkeypatch.setattr(_long_path, "MAX_FILE_PATH", _long_path.path_length(str(tmp_path)) + 120)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    folder = tmp_path / ("f" * 130)
    folder.mkdir()
    (folder / "hero.obj").write_bytes(b"model")
    variants = [
        {"local_path": write_fbx(folder / "hero.fbx", [("Walk", 1.0)]), "format": "fbx"},
        {"local_path": str(folder / "hero.obj"), "format": "obj"},
    ]
    if preferred:
        variants[0]["preferred"] = True
        variants.reverse()
    scene = FakeScene(tmp_path / "project")

    result = load_and_call_with_mel(
        SCENE_TOOL, scene, scene.mel, descriptor={"asset_id": "Hero", "variants": variants}, extra={"animation": True}
    )

    assert result["success"] is True, result
    assert result["context"]["extra"]["format"] == "fbx"
    ((given, _settings),) = scene.read
    assert Path(given).name == "hero.fbx" and Path(given).parent != folder
