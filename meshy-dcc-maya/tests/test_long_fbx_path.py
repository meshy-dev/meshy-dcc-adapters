"""FBX files on paths that make Maya on Windows crash go through a short temporary copy."""

from __future__ import annotations

import errno
import importlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import patch

import pytest
from conftest import load_and_call_with_mel, maya_modules
from fake_maya_scene import FakeScene, write_fbx
from test_meshy_import import FakeCmds

_long_path: Any = None
meshy_import: Any = None

SCENE_TOOL = "maya-import-to-scene/scripts/import_to_scene.py"
TAKES = [("Walking", 1.0), ("我的动作", 2.5), ("Jump: high", 0.5)]
#: Every tool that gives Maya an FBX file to import.
ENTRIES = ["descriptor", "asset", "import_fbx", "import_file", "curves"]


@pytest.fixture(autouse=True)
def _modules() -> None:
    """The modules that the skills import now. Other tests make Python load the package again."""
    global _long_path, meshy_import
    _long_path = importlib.import_module("meshy_dcc_maya._long_path")
    meshy_import = importlib.import_module("meshy_dcc_maya.meshy_import")


class MayaCrash(BaseException):
    """Nothing in the process gets to handle this."""


class Scene(FakeScene):
    """A scene whose importer crashes on a long path, and unpacks and finds textures as Maya does."""

    #: Textures inside the FBX file, by name.
    embedded: Dict[str, bytes] = {"skin.png": b"embedded"}
    #: Textures the FBX file refers to, relative to itself.
    beside: List[str] = []
    #: Where the importer unpacks textures, when it is not next to the FBX file.
    unpack_to = ""
    #: What the importer says about the file it was given last, once it has read this many.
    complaint: Optional[Callable[[str], BaseException]] = None
    complains_after = 1

    def file(self, path: str, **kwargs: Any) -> None:
        self.given = getattr(self, "given", []) + [path]
        if _long_path.WINDOWS and _long_path.path_length(path) > _long_path.MAX_FBX_PATH:
            raise MayaCrash
        super().file(path, **kwargs)
        if self.complaint and len(self.given) == self.complains_after:
            raise self.complaint(path)
        folder, name = os.path.split(path)
        prefix = kwargs["namespace"] + ":" if kwargs.get("namespace") else ""
        for texture, data in self.embedded.items():
            unpacked = Path(self.unpack_to or folder, os.path.splitext(name)[0] + ".fbm", texture)
            unpacked.parent.mkdir(exist_ok=True)
            unpacked.write_bytes(data)
            self._add(prefix + "embedded", "file", fileTextureName=unpacked.as_posix())
        for texture in self.beside:
            found = Path(folder, texture)
            assert found.is_file(), "the importer cannot find " + texture
            self._add(prefix + "beside", "file", fileTextureName=found.as_posix())

    def listConnections(self, plug: str, **kwargs: Any) -> Any:
        return super().listConnections(plug, **kwargs) if "." in plug else None

    def group(self, nodes: Any, name: str, world: bool) -> str:
        return self.parent(nodes, self.createNode("transform", name))[0]

    def textures(self) -> Dict[str, str]:
        return {n["name"]: n["fileTextureName"] for n in self.nodes.values() if n["type"] == "file"}


@pytest.fixture
def temp(tmp_path, monkeypatch) -> Path:
    """Windows, with a limit that leaves room for the test's own folder."""
    folder = tmp_path / "t"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    monkeypatch.setattr(_long_path, "WINDOWS", True)
    monkeypatch.setattr(_long_path, "MAX_FBX_PATH", _long_path.path_length(str(tmp_path)) + 110)
    # Textures next to a model on a long path are too long as well, unless a test says otherwise.
    monkeypatch.setattr(_long_path, "MAX_TEXTURE_PATH", _long_path.MAX_FBX_PATH)
    return folder


@pytest.fixture
def scene(tmp_path, temp) -> Scene:
    return Scene(tmp_path / "project")


def _fbx(tmp_path: Path, length: int, takes=TAKES, textures=(), name: str = "hero") -> str:
    """An FBX file with *length* characters more in its path than Maya survives."""
    room = _long_path.MAX_FBX_PATH + length - _long_path.path_length(str(tmp_path / name)) - len("/.fbx")
    folder = tmp_path / ("f" * room)
    folder.mkdir()
    path = write_fbx(folder / (name + ".fbx"), takes, textures)
    assert _long_path.path_length(path) == _long_path.MAX_FBX_PATH + length
    return path


def _call(scene: Any, entry: str, path: str, **extra: Any) -> Dict[str, Any]:
    if entry == "descriptor":
        extra = extra or {"skeletal": True, "animation": True, "animation_names": [name for name, _ in TAKES]}
        request: Dict[str, Any] = {
            "descriptor": {"asset_id": "Hero", "variants": [{"local_path": path, "format": "fbx"}]},
            "extra": extra,
        }
        return load_and_call_with_mel(SCENE_TOOL, scene, scene.mel, **request)
    if entry == "asset":
        return load_and_call_with_mel(SCENE_TOOL, scene, scene.mel, asset={"path": path, "format": "fbx"})
    if entry == "curves":
        script = "maya-animation/scripts/import_animation_curves.py"
        scene.mel.settings["FBXImportMode"] = "add"
        return load_and_call_with_mel(script, scene, scene.mel, file_path=path)
    key = {"import_fbx": "path", "import_file": "file_path"}[entry]
    if entry == "import_file":
        # This tool imports with the settings the user has.
        scene.mel.settings["FBXImportMode"] = "add"
    return load_and_call_with_mel("maya-geometry/scripts/{}.py".format(entry), scene, scene.mel, **{key: path})


def _about_textures(result: Dict[str, Any]) -> List[Any]:
    return [warning for warning in result["context"].get("warnings", []) if "texture" in str(warning)]


def _without_paths(scene: Scene) -> Dict[str, Any]:
    """The scene, but for where its textures are and the random part of names."""
    state = scene.state()
    for node in state["nodes"].values():
        node.pop("fileTextureName", None)
    return state


# ── when a copy is made ────────────────────────────────────────────────────


def test_the_limit_leaves_room_for_textures_below_the_length_that_crashes():
    assert _long_path.MAX_FBX_PATH + len("fbm/") + 60 < 249


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_long_path_never_reaches_maya(scene, tmp_path, temp, entry):
    path = _fbx(tmp_path, 1)

    result = _call(scene, entry, path)

    assert result["success"] is True, result
    assert scene.given and path not in scene.given
    assert list(temp.iterdir()) == []


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_path_that_just_fits_is_read_in_place(scene, tmp_path, monkeypatch, entry):
    path = _fbx(tmp_path, 0, takes=TAKES[:1])
    monkeypatch.setattr(shutil, "copyfile", None)

    result = _call(scene, entry, path, animation=True)

    assert result["success"] is True, result
    assert scene.given == [path]


@pytest.mark.parametrize("entry", ENTRIES)
def test_other_systems_read_a_long_path_in_place(scene, tmp_path, monkeypatch, entry):
    path = _fbx(tmp_path, 60, takes=TAKES[:1])
    monkeypatch.setattr(_long_path, "WINDOWS", False)

    result = _call(scene, entry, path, animation=True)

    assert result["success"] is True, result
    assert scene.given == [path]


def test_length_counts_the_utf16_units_of_the_absolute_path(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    here = len(os.getcwd()) + 1
    assert _long_path.path_length("a.fbx") == here + 5
    assert _long_path.path_length("模型.fbx") == here + 6
    # Two units.
    assert _long_path.path_length("🐉.fbx") == here + 6
    assert _long_path.path_length("\udc80.fbx") == here + 5


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_long_chinese_file_name_never_reaches_maya(scene, tmp_path, temp, entry):
    # The name of the folder is long too, as macOS and Linux allow no more in the name of the file.
    name = "可爱的卡通小猫战士角色模型" * 4 + "かわいい猫한국어"
    (tmp_path / name).mkdir()
    path = write_fbx(tmp_path / name / (name + ".fbx"), TAKES)
    assert _long_path.path_length(path) > _long_path.MAX_FBX_PATH

    result = _call(scene, entry, path)

    assert result["success"] is True, result
    assert path not in scene.given
    assert all(_long_path.path_length(given) < _long_path.MAX_FBX_PATH for given in scene.given)
    if entry in ("import_file", "curves"):
        assert result["context"]["file_path"] == path
    # Nothing in the scene is called after the copy.
    assert not any("meshy_" in str(name) for name in scene.ls(long=True))
    assert list(temp.iterdir()) == []


@pytest.mark.parametrize(
    "path, extended",
    [
        ("C:/a/b.fbx", "\\\\?\\C:\\a\\b.fbx"),
        ("C:/a/../b.fbx", "\\\\?\\C:\\b.fbx"),
        ("\\\\?\\C:\\a\\b.fbx", "\\\\?\\C:\\a\\b.fbx"),
        ("//?/C:/a/b.fbx", "\\\\?\\C:\\a\\b.fbx"),
        ("//server/share/b.fbx", "\\\\?\\UNC\\server\\share\\b.fbx"),
        ("//?/UNC/server/share/b.fbx", "\\\\?\\UNC\\server\\share\\b.fbx"),
    ],
)
def test_long_windows_paths_are_opened_with_the_prefix(path, extended):
    assert _long_path.extended_path(path) == extended


@pytest.mark.parametrize(
    "path, plain",
    [
        ("//?/C:/a/b.fbx", "C:/a/b.fbx"),
        ("\\\\?\\UNC\\server\\share\\b.fbx", "//server/share/b.fbx"),
        ("//server/share/b.fbx", "//server/share/b.fbx"),
        ("C:\\a\\b.fbx", "C:/a/b.fbx"),
    ],
)
def test_nodes_get_paths_without_the_prefix(path, plain):
    assert _long_path.plain_path(path) == plain


# ── the same scene ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "takes, extra",
    [
        (TAKES, {"skeletal": True, "animation": True, "animation_names": [name for name, _ in TAKES]}),
        (TAKES[:1], {"animation": True}),
        (TAKES[:1], {"skeletal": True, "animation": False, "animation_names": []}),
        ([], {"skeletal": False}),
    ],
    ids=["several", "one", "rig", "static"],
)
def test_the_scene_and_the_result_are_those_of_a_short_path(tmp_path, temp, takes, extra):
    results, scenes = [], []
    for length in (0, 1):
        folder = tmp_path / str(length)
        folder.mkdir()
        scene = Scene(tmp_path / "project")
        scene.embedded = {}
        results.append(_call(scene, "descriptor", _fbx(folder, length, takes), **extra))
        scenes.append(scene)

    assert len(scenes[0].given) == len(scenes[1].given)
    assert results[0] == results[1]
    assert _without_paths(scenes[0]) == _without_paths(scenes[1])
    assert results[1]["success"] is True


def test_the_result_has_the_path_the_caller_gave(scene, tmp_path):
    path = _fbx(tmp_path, 1)

    for entry, key in (
        ("asset", "path"),
        ("import_fbx", "path"),
        ("import_file", "file_path"),
        ("curves", "file_path"),
    ):
        assert _call(scene, entry, path)["context"][key] == path


@pytest.mark.parametrize("name", ["hero", "h" * 80, "模" * 60, "🐉" * 60], ids=len)
def test_the_copy_keeps_the_name_of_the_file_as_far_as_it_fits(tmp_path, temp, monkeypatch, name):
    path = tmp_path / "models" / ("d" * 105)
    path.mkdir(parents=True)
    path = path / (name + ".fbx")
    path.write_bytes(b"fbx")

    monkeypatch.setattr(_long_path, "all_node_uuids", list)
    with _long_path.short_fbx(FakeScene(tmp_path), str(path)) as source:
        stem = Path(source.path).stem
        assert source.path != str(path)
        assert path.stem.startswith(stem) and stem
        assert _long_path.path_length(source.path) <= _long_path.MAX_FBX_PATH
        assert stem == name or len(name) >= 60


# ── textures ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("unpacks_to_temp", [False, True])
@pytest.mark.parametrize("entry", ENTRIES)
def test_embedded_textures_stay_in_the_project(scene, tmp_path, temp, entry, unpacks_to_temp):
    scene.unpack_to = str(temp) if unpacks_to_temp else ""
    mine = scene._add("mine", "file", fileTextureName=(temp / "hero.fbm" / "mine.png").as_posix())

    result = _call(scene, entry, _fbx(tmp_path, 1, takes=TAKES[:1]))

    assert result["success"] is True, result
    textures = scene.textures()
    assert textures.pop("mine") == scene.nodes[mine]["fileTextureName"]
    folder = "Hero" if entry == "descriptor" else "hero"
    assert list(textures.values()) == [(tmp_path / "project" / "sourceimages" / folder / "skin.png").as_posix()]
    assert Path(textures["embedded"]).read_bytes() == b"embedded"
    assert _about_textures(result) == []


@pytest.mark.parametrize("reference", ["skin.png", "maps/skin.png", "../maps/skin.png", "..\\..\\maps\\皮肤.png"])
@pytest.mark.parametrize("entry", ENTRIES)
def test_textures_beside_the_file_are_found_and_kept(scene, tmp_path, entry, reference):
    parent = tmp_path / "in"
    parent.mkdir()
    path = _fbx(parent, 1, takes=TAKES[:1], textures=[reference])
    scene.embedded, scene.beside = {}, [reference.replace("\\", "/")]
    texture = Path(os.path.normpath(os.path.join(os.path.dirname(path), scene.beside[0])))
    texture.parent.mkdir(exist_ok=True)
    texture.write_bytes(b"beside")

    result = _call(scene, entry, path)

    assert result["success"] is True, result
    (kept,) = scene.textures().values()
    assert Path(kept).read_bytes() == b"beside"
    if entry == "descriptor" or _long_path.path_length(str(texture)) > _long_path.MAX_FBX_PATH:
        assert Path(kept).parent.parent == tmp_path / "project" / "sourceimages"
    else:
        # Where the file node of a short path points to.
        assert kept == texture.as_posix()


@pytest.mark.parametrize("entry", ENTRIES)
def test_textures_are_where_a_short_path_has_them_when_they_fit(scene, tmp_path, monkeypatch, entry):
    monkeypatch.setattr(_long_path, "MAX_TEXTURE_PATH", _long_path.MAX_FBX_PATH + 40)
    path = Path(_fbx(tmp_path, 1, takes=TAKES[:1], textures=["loose.png"]))
    (path.parent / "loose.png").write_bytes(b"beside")
    scene.beside = ["loose.png"]

    result = _call(scene, entry, str(path))

    assert result["success"] is True, result
    assert _about_textures(result) == []
    folder = tmp_path / "project" / "sourceimages" / "Hero"
    expected = [path.with_suffix(".fbm") / "skin.png", path.parent / "loose.png"]
    if entry == "descriptor":
        expected = [folder / "skin.png", folder / "loose.png"]
    assert list(scene.textures().values()) == [texture.as_posix() for texture in expected]
    assert [texture.read_bytes() for texture in expected] == [b"embedded", b"beside"]


def test_textures_go_to_the_project_when_the_folder_of_the_file_cannot_be_written(scene, tmp_path, monkeypatch):
    monkeypatch.setattr(_long_path, "MAX_TEXTURE_PATH", _long_path.MAX_FBX_PATH + 40)
    path = Path(_fbx(tmp_path, 1, takes=TAKES[:1]))
    # Something else has the name of the folder.
    path.with_suffix(".fbm").write_bytes(b"")

    result = _call(scene, "import_fbx", str(path))

    assert result["success"] is True, result
    assert list(scene.textures().values()) == [(tmp_path / "project/sourceimages/hero/skin.png").as_posix()]


@pytest.mark.parametrize("read_only", [False, True])
def test_a_loose_texture_on_a_path_that_is_too_long_goes_to_the_project(scene, tmp_path, monkeypatch, read_only):
    monkeypatch.setattr(_long_path, "MAX_TEXTURE_PATH", _long_path.MAX_FBX_PATH + 40)
    reference = "maps/" + "m" * 50 + "/skin.png"
    path = Path(_fbx(tmp_path, 1, takes=TAKES[:1], textures=[reference]))
    (path.parent / reference).parent.mkdir(parents=True)
    (path.parent / reference).write_bytes(b"beside")
    scene.embedded, scene.beside = {}, [reference]
    if read_only:
        (tmp_path / "project").write_bytes(b"no folder")

    result = _call(scene, "import_fbx", str(path))

    assert result["success"] is True, result
    # Next to the FBX file only when the project takes nothing.
    folder = path.with_suffix(".fbm") if read_only else tmp_path / "project/sourceimages/hero"
    assert list(scene.textures().values()) == [(folder / "skin.png").as_posix()]
    assert path.with_suffix(".fbm").exists() is read_only


def test_temporary_textures_are_known_in_any_case(tmp_path, temp, monkeypatch):
    monkeypatch.setattr(_long_path, "all_node_uuids", list)
    path = Path(_fbx(tmp_path, 1, textures=["skin.png"]))
    (path.parent / "skin.png").write_bytes(b"beside")

    with _long_path.short_fbx(FakeScene(tmp_path), str(path)) as source:
        copy = str(Path(source.path).parent / "skin.png").upper()
        assert source._is_temporary(copy) and source._loose(copy) == (path.parent / "skin.png").as_posix()


def test_the_limit_counts_the_name_a_texture_gets(tmp_path):
    source, folder = tmp_path / "skin.png", tmp_path / "kept"
    source.write_bytes(b"one")
    limit = _long_path.path_length(str(folder / "skin.png"))

    with pytest.raises(OSError, match="too long"):
        _long_path.copy_out(str(source), str(folder), limit - 1)
    assert not folder.exists()
    assert _long_path.copy_out(str(source), str(folder), limit) == str(folder / "skin.png")
    # The same again takes no other name, and another one of its name does.
    assert _long_path.copy_out(str(source), str(folder), limit) == str(folder / "skin.png")
    source.write_bytes(b"two")
    with pytest.raises(OSError, match="too long"):
        _long_path.copy_out(str(source), str(folder), limit + 1)
    assert _long_path.copy_out(str(source), str(folder), limit + 2) == str(folder / "skin_1.png")


@pytest.mark.parametrize("kind", ["embedded", "loose"])
@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("project", ["read-only", "too long"])
def test_a_texture_that_fits_nowhere_is_reported(scene, tmp_path, monkeypatch, kind, entry, project):
    path = Path(_fbx(tmp_path, 1, takes=TAKES[:1], textures=["maps/skin.png"]))
    beside = path.with_suffix(".fbm") / "skin.png"
    monkeypatch.setattr(_long_path, "MAX_TEXTURE_PATH", _long_path.path_length(str(beside)) - 1)
    if project == "read-only":
        (tmp_path / "project").write_bytes(b"no folder")
    else:
        scene.project = tmp_path / ("p" * 130)
    if kind == "loose":
        long = path.parent / ("m" * 40)
        long.mkdir()
        (long / "skin.png").write_bytes(b"beside")
        write_fbx(path, TAKES[:1], [long.name + "/skin.png"])
        scene.embedded, scene.beside = {}, [long.name + "/skin.png"]

    result = _call(scene, entry, str(path))

    assert result["success"] is True, result
    assert len(_about_textures(result)) == 1
    assert not beside.parent.exists() and not (tmp_path / ("p" * 130)).exists()
    # The node says where the texture would have been, not where the deleted copy was.
    (node,) = scene.textures().values()
    assert node == ((path.parent / scene.beside[0]) if kind == "loose" else beside).as_posix()
    assert Path(scene.given[0]).parent.name not in json.dumps(result)


@pytest.mark.parametrize("separator", [": ", ":", ":\t", " :  ", ":\r\n\t"])
def test_textures_of_an_ascii_file_are_found(scene, tmp_path, separator):
    path = _fbx(tmp_path, 1)
    text = '; FBX 7.4.0 project file\n\t\tRelativeFilename{}"maps/skin.png"\n'.format(separator)
    Path(path).write_bytes(text.encode("utf-8"))
    (Path(path).parent / "maps").mkdir()
    (Path(path).parent / "maps" / "skin.png").write_bytes(b"beside")
    scene.embedded, scene.beside = {}, ["maps/skin.png"]

    assert _call(scene, "import_fbx", path)["success"] is True
    assert [Path(kept).read_bytes() for kept in scene.textures().values()] == [b"beside"]


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_texture_that_cannot_be_kept_is_reported(scene, tmp_path, entry):
    (tmp_path / "project").write_bytes(b"no folder")

    result = _call(scene, entry, _fbx(tmp_path, 1, takes=TAKES[:1]))

    assert result["success"] is True, result
    assert len(_about_textures(result)) == 1


def test_a_standard_import_keeps_textures_that_maya_unpacks_to_the_temporary_folder(scene, tmp_path, temp):
    # Maya does so for some paths that are long but do not crash it.
    scene.unpack_to = str(temp)
    path = _fbx(tmp_path, 0, takes=TAKES[:1])

    result = _call(scene, "descriptor", path)

    assert result["success"] is True and scene.given == [path]
    assert _about_textures(result) == []
    (kept,) = scene.textures().values()
    assert Path(kept) == tmp_path / "project" / "sourceimages" / "Hero" / "skin.png"
    assert Path(kept).read_bytes() == b"embedded"


# ── failures ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("error", [errno.ENOSPC, errno.EACCES])
def test_a_failed_copy_is_an_error_before_maya_reads_anything(scene, tmp_path, temp, monkeypatch, entry, error):
    path, before = _fbx(tmp_path, 1), scene.state()["nodes"]

    def copyfile(_source: str, target: str) -> None:
        Path(target).write_bytes(b"half")
        raise OSError(error, os.strerror(error))

    monkeypatch.setattr(shutil, "copyfile", copyfile)
    result = _call(scene, entry, path)

    assert result["success"] is False
    assert "path is too long" in result["message"] and os.strerror(error) in result["message"]
    assert "file" not in scene.calls and scene.state()["nodes"] == before
    assert list(temp.iterdir()) == []


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_temporary_folder_that_is_too_long_is_an_error(scene, tmp_path, monkeypatch, entry):
    path, folder = _fbx(tmp_path, 1), tmp_path / ("t" * 105)
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))

    result = _call(scene, entry, path)

    assert result["success"] is False
    assert "temporary folder" in result["message"]
    assert "file" not in scene.calls
    assert list(folder.iterdir()) == []


def test_takes_are_not_split_into_a_folder_that_is_too_long(scene, tmp_path, monkeypatch):
    folder = tmp_path / ("t" * 80)
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))

    result = _call(scene, "descriptor", write_fbx(tmp_path / "a.fbx", TAKES))

    assert result["success"] is False
    assert "temporary folder" in result["message"]
    assert "file" not in scene.calls


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_failed_import_leaves_no_copy(scene, tmp_path, temp, entry):
    scene.fail["file"] = 1

    result = _call(scene, entry, _fbx(tmp_path, 1))

    assert result["success"] is False
    assert list(temp.iterdir()) == []


def _prefixed(path: str) -> str:
    return "\\\\?\\" + path.replace("/", "\\")


#: Ways to write the path of a file that all mean the same on Windows.
SPELLINGS = [str, str.upper, lambda path: path.replace("/", "\\"), lambda path: path.replace("/", "\\\\"), _prefixed]


def _names_only(result: Dict[str, Any], original: str, given: str) -> None:
    text = json.dumps(result, ensure_ascii=False)
    assert Path(given).parent.name.lower() not in text.lower()
    assert "Error reading file {} at 3".format(original) in text


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize(
    "error",
    [
        RuntimeError,
        KeyboardInterrupt,
        lambda text: OSError(errno.EIO, "I/O", text),
        lambda text: OSError(errno.EIO, text),
    ],
)
@pytest.mark.parametrize("entry", ENTRIES)
def test_an_error_of_maya_names_the_file_of_the_caller(scene, tmp_path, entry, error, spelling):
    path = _fbx(tmp_path, 1)
    scene.complaint = lambda given: error("Error reading file {} at 3".format(spelling(given)))

    result = _call(scene, entry, path)

    assert result["success"] is False
    _names_only(result, path, scene.given[0])


@pytest.mark.parametrize("length", [0, 1])
@pytest.mark.parametrize("complains_after", [2, 3])
def test_an_error_about_the_copy_of_a_take_names_the_file_of_the_caller(scene, tmp_path, length, complains_after):
    path = _fbx(tmp_path, length)
    scene.complains_after = complains_after
    scene.complaint = lambda given: RuntimeError("Error reading file {} at 3".format(given))

    _names_only(_call(scene, "descriptor", path), path, scene.given[-1])


def test_errors_name_unpacked_textures_and_folders_of_the_caller(tmp_path, temp, monkeypatch):
    monkeypatch.setattr(_long_path, "all_node_uuids", list)
    parent = tmp_path / "in"
    parent.mkdir()
    path = Path(_fbx(parent, 1, textures=["../maps/skin.png"]))
    (parent / "maps").mkdir()
    (parent / "maps" / "skin.png").write_bytes(b"beside")

    with _long_path.short_fbx(FakeScene(tmp_path), str(path)) as source:
        folder = Path(source.path).parent
        for given, original in (
            (folder / "hero.fbm" / "a.png", path.with_suffix(".fbm") / "a.png"),
            (folder, path.parent),
            (folder.parent / "maps" / "skin.png", parent / "maps" / "skin.png"),
            # Windows can write a folder in short, which is then without spaces.
            ("C:/USERS~1/T/{}/d/hero.fbx".format(folder.parent.name), path),
            (tmp_path / "other.fbx", tmp_path / "other.fbx"),
        ):
            assert source.original_names("in '{}'.".format(given)) == "in '{}'.".format(original)


# ── the Meshy model tool, and opening ──────────────────────────────────────


class MeshyCmds(FakeCmds):
    project = ""
    path = ""

    def file(self, path=None, i=False, **kwargs):
        if i:
            self.path = path
            assert _long_path.path_length(path) <= _long_path.MAX_FBX_PATH
            unpacked = Path(path).with_suffix(".fbm") / "skin.png"
            unpacked.parent.mkdir()
            unpacked.write_bytes(b"embedded")
            self.types["skin"] = "file"
            self.attrs["skin.fileTextureName"] = unpacked.as_posix()
        return super().file(path, i=i, **kwargs)

    def ls(self, *names, type=None, uuid=False, **kwargs):
        if uuid:
            return list(names[0] if isinstance(names[0], list) else names)
        if type or names:
            return [name for name, kind in self.types.items() if kind == type]
        return super().ls(**kwargs)

    def workspace(self, **kwargs):
        return self.project if kwargs.get("rootDirectory") else "sourceimages"


def test_the_meshy_model_tool_reads_a_short_copy(tmp_path, temp):
    path = Path(_fbx(tmp_path, 1))
    (path.parent / "hero.png").write_bytes(b"color")
    (path.parent / "hero_roughness.png").write_bytes(b"rough")
    cmds = MeshyCmds()
    cmds.project = str(tmp_path / "project")

    with patch.dict(sys.modules, maya_modules(cmds, None)):
        result = meshy_import.import_model(cmds, str(path))

    assert result["success"], result
    assert result["message"] == "Imported hero.fbx as hero with a standardSurface from 2 map(s)"
    images = tmp_path / "project" / "sourceimages" / "hero"
    assert cmds.attrs["skin.fileTextureName"] == (images / "skin.png").as_posix()
    # Next to the model, these are on paths at least as long.
    assert cmds.attrs["hero_base_color.fileTextureName"] == (images / "hero.png").as_posix()
    assert cmds.attrs["hero_roughness.fileTextureName"] == (images / "hero_roughness.png").as_posix()
    assert list(temp.iterdir()) == []


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_the_meshy_model_tool_names_the_file_of_the_caller_in_errors(tmp_path, temp, monkeypatch, spelling):
    path = _fbx(tmp_path, 1)
    cmds = MeshyCmds()

    def file(given, **_kwargs):
        cmds.path = given
        raise RuntimeError("Error reading file {} at 3".format(spelling(given)))

    monkeypatch.setattr(cmds, "file", file)
    with patch.dict(sys.modules, maya_modules(cmds, None)):
        result = load_and_call_with_mel("meshy-maya/scripts/import_model.py", cmds, None, source_path=path)

    _names_only(result, path, cmds.path)


def test_the_meshy_model_tool_gives_file_nodes_plain_paths(tmp_path, temp, monkeypatch):
    path = Path(_fbx(tmp_path, 1))
    monkeypatch.setattr(_long_path, "MAX_TEXTURE_PATH", _long_path.MAX_FBX_PATH + 40)
    monkeypatch.setattr(_long_path, "all_node_uuids", list)
    problems: List[str] = []

    with _long_path.short_fbx(MeshyCmds(), str(path)) as source:
        assert source.keep_long("\\\\?\\C:\\maps\\skin.png", "hero", problems) == "C:/maps/skin.png"
    assert problems == []


def test_the_meshy_model_tool_reports_a_map_that_fits_nowhere(tmp_path, temp):
    path = Path(_fbx(tmp_path, 1))
    (path.parent / "hero.png").write_bytes(b"color")
    cmds = MeshyCmds()
    cmds.project = str(tmp_path / ("p" * 130))

    with patch.dict(sys.modules, maya_modules(cmds, None)):
        result = meshy_import.import_model(cmds, str(path))

    assert result["success"], result
    # The map next to the file, and the one inside it.
    assert len(_about_textures(result)) == 2
    assert not Path(cmds.project).exists()


def test_the_meshy_model_tool_reports_a_failed_copy(tmp_path, temp, monkeypatch):
    path = _fbx(tmp_path, 1)
    monkeypatch.setattr(shutil, "copyfile", lambda *_: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left")))
    cmds = MeshyCmds()

    with patch.dict(sys.modules, maya_modules(cmds, None)):
        result = meshy_import.import_model(cmds, path)

    assert not result["success"] and "No space left" in result["message"]
    assert cmds.path == "" and cmds.chunks[-1] == {"closeChunk": True}
    assert list(temp.iterdir()) == []


def test_an_fbx_on_a_long_path_is_not_opened(scene, tmp_path):
    script = "maya-scene/scripts/open_scene.py"

    result = load_and_call_with_mel(script, scene, scene.mel, file_path=_fbx(tmp_path, 1), force=True)

    assert result["success"] is False and "too long" in result["message"]
    assert "file" not in scene.calls


def test_other_formats_are_read_in_place(scene, tmp_path):
    path = Path(_fbx(tmp_path, 40)).with_suffix(".ma")
    path.write_bytes(b"//Maya ASCII")

    with _long_path.short_fbx(scene, str(path), "mayaAscii") as source:
        assert source.path == str(path)


def test_only_an_fbx_is_looked_for_on_a_path_maya_cannot_open(tmp_path, monkeypatch):
    path = tmp_path / "model"
    monkeypatch.setattr(_long_path, "openable", lambda _path: str(path))
    path.write_bytes(b"model")

    assert _long_path.is_file("long path", "FBX")
    assert not _long_path.is_file("long path", "OBJ")


@pytest.mark.parametrize(
    "script", ["maya-asset-source/scripts/resolve_asset.py", "maya-geometry/scripts/file_exists.py"]
)
def test_a_long_path_is_looked_up_in_the_form_that_python_can_open(tmp_path, monkeypatch, script):
    path = tmp_path / "model"
    path.write_bytes(b"model")
    monkeypatch.setattr(_long_path, "openable", lambda _path: str(path))

    context = load_and_call_with_mel(script, None, None, path="/long path/hero.fbx")["context"]

    assert context.get("exists") is True or context["asset"]["size_bytes"] == 5
