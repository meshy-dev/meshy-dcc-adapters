"""Files other than FBX on paths that make Maya on Windows crash are refused before Maya reads them."""

from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
from pathlib import Path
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


@pytest.mark.parametrize("call", [REFERENCE, _representation("Scene")], ids=["reference", "representation"])
def test_other_systems_are_not_asked_for_the_project(monkeypatch, call):
    monkeypatch.setattr(_long_path, "WINDOWS", False)
    cmds = MagicMock()

    assert call(cmds, "scenes/town.ma")["success"] is True
    cmds.workspace.assert_not_called()


@pytest.mark.parametrize("call", [IMPORT_FILE, CURVES, OPEN, MODEL, _descriptor, _asset])
def test_no_path_is_a_missing_file_however_long_the_current_folder_is(monkeypatch, call):
    monkeypatch.setattr(_long_path, "WINDOWS", True)
    monkeypatch.setattr(_long_path, "MAX_FILE_PATH", 1)
    cmds = MagicMock()

    result = call(cmds, "")

    assert result["success"] is False
    assert result["error"] != "path_too_long"
    assert _reads(cmds) == 0


def _published(tmp_path: Path, monkeypatch: Any) -> Any:
    """The Asset Sync module on Windows with a real store: also the consumer's folder and the name of the file there."""
    module = importlib.import_module("test_asset_sync_skill")._module()
    store, consumer = tmp_path.resolve() / "store", tmp_path.resolve() / "consumer"
    source = tmp_path / "source.usdc"
    source.write_bytes(b"model")
    head = module._core_types()[0](store).publish(
        source, channel_id="main", asset_id="hero", format="usdc", mime="model/vnd.usdc", expected_head_revision=0
    )
    monkeypatch.setattr(_long_path, "WINDOWS", True)
    monkeypatch.setattr(module, "_usd_rig_evidence", MagicMock(side_effect=ValueError("read")))
    monkeypatch.setenv("MESHY_DCC_ASSET_SYNC_ROOT", str(store))
    monkeypatch.setenv("MESHY_DCC_MAYA_ASSET_SYNC_CONSUMER_ROOT", str(consumer))
    return module, consumer, "hero_r1_{}.usdc".format(head.digest[len("sha256:") :][:12])


def _sync(module: Any, cmds: Any, **settings: Any) -> Dict[str, Any]:
    with patch.dict(sys.modules, maya_modules(cmds, None)):
        return module.sync_usd_revision("main", "hero", **settings)


@pytest.mark.parametrize("mode", ["native", "usd_proxy"])
@pytest.mark.parametrize("length", [240, 241, 246, 251, 300])
def test_asset_sync_writes_nothing_when_the_path_would_be_too_long(tmp_path, monkeypatch, mode, length):
    module, consumer, name = _published(tmp_path, monkeypatch)
    subfolder = "f" * (length - len(str(consumer / "x" / name)) + 1)
    path = consumer / subfolder / name
    assert _long_path.path_length(str(path)) == length
    make = tempfile.mkstemp

    def make_on_windows(suffix, prefix, dir):
        if len(os.path.join(dir, prefix + "x" * 8 + suffix)) > 259:
            raise FileNotFoundError(dir)
        return make(suffix, prefix, dir)

    monkeypatch.setattr(tempfile, "mkstemp", make_on_windows)
    before = sorted(tmp_path.rglob("*"))
    cmds = MagicMock()

    result = _sync(module, cmds, editability_mode=mode, subfolder=subfolder)

    assert result["success"] is False
    cmds.mayaUSDImport.assert_not_called()
    if length == 240:
        # The copy has a longer name while it is written. That fits too, and USD gets the file.
        module._usd_rig_evidence.assert_called_once_with(path)
        assert path.read_bytes() == b"model"
        return
    assert result["error"] == "path_too_long"
    assert sorted(tmp_path.rglob("*")) == before
    module._usd_rig_evidence.assert_not_called()
    # The caller gave no path.
    assert str(consumer) not in json.dumps(result)
    assert result["context"]["materialized_name"] == name
    assert "MESHY_DCC_MAYA_ASSET_SYNC_CONSUMER_ROOT" in json.dumps(result)


@pytest.mark.parametrize("subfolder", ["//server/share", "\\\\server\\share", "a/../../b"])
def test_asset_sync_does_not_look_outside_its_folder(tmp_path, monkeypatch, subfolder):
    module, consumer, _name = _published(tmp_path, monkeypatch)
    resolve, resolved = Path.resolve, []

    def record(path, *args, **kwargs):
        resolved.append(path)
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", record)

    result = _sync(module, MagicMock(), subfolder=subfolder)

    # Looking at a share makes Windows sign in to its server.
    assert resolved and not [path for path in resolved if str(path).startswith("//") or ".." in path.parts]
    assert result["success"] is False and "subfolder" in json.dumps(result)
    assert not consumer.exists()


def test_asset_sync_measures_the_folder_a_link_leads_to(tmp_path, monkeypatch):
    module, consumer, _name = _published(tmp_path, monkeypatch)
    (consumer / ("d" * 200)).mkdir(parents=True)
    (consumer / "link").symlink_to(consumer / ("d" * 200), target_is_directory=True)
    before = sorted(tmp_path.rglob("*"))

    assert _sync(module, MagicMock(), subfolder="link")["error"] == "path_too_long"
    assert sorted(tmp_path.rglob("*")) == before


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
