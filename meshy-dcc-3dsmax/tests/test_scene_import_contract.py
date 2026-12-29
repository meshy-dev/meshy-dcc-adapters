"""Scene import through the real executor path, plus the capability declaration."""

from __future__ import annotations

import copy
import json
import struct
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from meshy_dcc_core.asset_import import AssetDescriptor

from meshy_dcc_3dsmax import _executor

SKILL_DIR = Path(__file__).resolve().parents[1] / "src" / "meshy_dcc_3dsmax" / "skills" / "3dsmax-import-to-scene"
SCRIPT = str(SKILL_DIR / "action_import_to_scene.py")


class _Node:
    def __init__(self, name: str, handle: int) -> None:
        self.name = name
        self.handle = handle
        self.pos = self.rotation = self.scale = self.material = self.parent = None


class _Bitmap:
    """A BitmapTexture; constructing one registers it with the runtime, as pymxs does."""

    def __init__(self, runtime, filename="", name="Map #1") -> None:
        runtime.bitmaps.append(self)
        self.runtime = runtime
        self.handle = 1000 + len(runtime.bitmaps)
        self.filename = filename
        self.name = name

    @property
    def filename(self):
        return self._filename

    @filename.setter
    def filename(self, path):
        self._filename = path
        self._bitmap = self.runtime.openBitmap(path) if path else None

    @property
    def bitmap(self):
        return self._bitmap

    @bitmap.setter
    def bitmap(self, image):
        self._bitmap = image
        self._filename = image.filename


class _Material:
    def __init__(self) -> None:
        self.name = ""


class _Interval:
    def __init__(self, start, end) -> None:
        self.start = start
        self.end = end


class _Runtime:
    """Just enough of pymxs.runtime for the FBX/OBJ import path."""

    def __init__(self, new_nodes, importer_sets_rate=None) -> None:
        self.objects = [_Node("existing_root", 1)]
        self.frameRate = 30.0
        self.animationRange = _Interval(0, 100)
        self.FBXIMP = "FBXIMP"
        self.OBJIMP = "OBJIMP"
        self.fbx_params = {}
        self.fbx_params_used = {}
        self.imported = []
        self._new_nodes = new_nodes
        self._importer_sets_rate = importer_sets_rate
        self.bitmaps = []
        self.images = {}
        self.ColorPipelineMgr = None  # As before 3ds Max 2024.
        self.user_props = {}
        self.images_dir = None
        self.on_import = None
        self.BitmapTexture = lambda **kwargs: _Bitmap(self, **kwargs)
        self.PhysicalMaterial = _Material
        self.Normal_Bump = _Material

    def getClassInstances(self, cls):  # noqa: N802 - pymxs naming.
        assert cls is self.BitmapTexture
        return list(self.bitmaps)

    def classOf(self, _thing):  # noqa: N802 - pymxs naming.
        return "Editable_mesh"

    def openBitmap(self, path, gamma=2.2, **color_space):  # noqa: N802 - pymxs naming.
        """3ds Max reads a file once: opening it again in another way gives the first reading."""
        assert self.ColorPipelineMgr or not color_space
        image = types.SimpleNamespace(filename=path, read_as=(gamma, color_space.get("colorSpace", "sRGB")))
        return self.images.setdefault(path, image)

    openBitMap = openBitmap  # MAXScript names have no case.

    def getHandleByAnim(self, anim):  # noqa: N802 - pymxs naming.
        return anim.handle

    def getDir(self, name):  # noqa: N802 - pymxs naming.
        assert name == "#image"
        return str(self.images_dir)

    def setUserProp(self, node, key, value):  # noqa: N802 - pymxs naming.
        self.user_props[(node.handle, key)] = value

    def getUserProp(self, node, key):  # noqa: N802 - pymxs naming.
        return self.user_props.get((node.handle, key))

    def Name(self, value):  # noqa: N802 - pymxs naming.
        return "#" + value

    def Interval(self, start, end):  # noqa: N802 - pymxs naming.
        return _Interval(start, end)

    def FbxImporterSetParam(self, key, value):  # noqa: N802 - pymxs naming.
        self.fbx_params[key] = value
        return True

    def execute(self, code):  # The FBX importer settings as this runtime starts out.
        return self.fbx_params.get(code.split('"')[1], "default")

    def getNodeByName(self, name):  # noqa: N802 - pymxs naming.
        return next((node for node in self.objects if node.name == name), None)

    def importFile(self, path, *_args, **_kwargs):  # noqa: N802 - pymxs naming.
        self.imported.append(path)
        self.fbx_params_used = dict(self.fbx_params)
        if self._importer_sets_rate is not None:
            self.frameRate = self._importer_sets_rate
            self.animationRange = _Interval(0, 48)
        self.objects.extend(self._new_nodes)
        if self.on_import is not None:
            self.on_import()
        return True


@pytest.fixture
def runtime_factory(monkeypatch):
    def factory(new_nodes, **kwargs):
        runtime = _Runtime(new_nodes, **kwargs)
        monkeypatch.setitem(sys.modules, "pymxs", types.SimpleNamespace(runtime=runtime))
        return runtime

    return factory


def _standard_request(local_path: str, fmt: str) -> dict:
    """An ImportToSceneRequest as a caller builds it from a downloaded file."""
    return {
        "descriptor": {
            "asset_id": "Stone Golem",
            "variants": [{"local_path": local_path, "format": fmt, "preferred": True}],
            "extra": {"display_name": "Stone Golem"},
        },
        "material_mode": "as_authored",
        "extra": {"animation": True},
    }


def _model(tmp_path, suffix: str) -> str:
    path = tmp_path / ("golem" + suffix)
    path.write_bytes(b"model")
    return str(path)


def test_tool_schema_accepts_the_standard_request():
    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]

    # In a child process: other tests check that jsonschema is never imported here.
    check = "import jsonschema, json, sys; jsonschema.validate(json.loads(sys.argv[1]), json.loads(sys.argv[2]))"
    request, schema = json.dumps(_standard_request("C:/a.fbx", "fbx")), json.dumps(tool["input_schema"])
    subprocess.run([sys.executable, "-c", check, request, schema], check=True)


@pytest.mark.parametrize("suffix", [".fbx", ".obj"])
def test_standard_request_imports_through_the_executor(tmp_path, runtime_factory, suffix):
    runtime = runtime_factory([_Node("Golem", 7)])
    path = _model(tmp_path, suffix)

    result = _executor.run_skill_script(SCRIPT, _standard_request(path, suffix[1:]))

    assert result["success"] is True, result
    assert result["data"]["imported_nodes"] == ["Golem"]
    assert runtime.imported == [path]


@pytest.mark.parametrize("suffix", [".fbx", ".obj"])
def test_file_validation_failure_keeps_the_geometry_action_exception_type(tmp_path, runtime_factory, monkeypatch, suffix):
    runtime = runtime_factory([])
    model = _model(tmp_path, suffix)
    exists = Path.exists

    def deny_model_access(path):
        if str(path) == model:
            raise PermissionError("/Users/alice/private" + suffix)
        return exists(path)

    monkeypatch.setattr(Path, "exists", deny_model_access)

    result = _executor.run_skill_script(SCRIPT, _standard_request(model, suffix[1:]))

    assert result["error"] == "import_failed"
    assert result["_meta"] == {"dcc.error": {"type": "PermissionError"}}
    assert result["data"]["extra"]["import_response"]["exception_type"] == "PermissionError"
    assert runtime.imported == []


def test_an_import_that_adds_nothing_is_a_failure(tmp_path, runtime_factory):
    runtime_factory([])

    result = _executor.run_skill_script(SCRIPT, _standard_request(_model(tmp_path, ".fbx"), "fbx"))

    assert result["error"] == "nothing_imported"
    assert result["success"] is False
    assert result["data"]["imported_nodes"] == []


def test_fbx_import_keeps_the_scene_timeline(tmp_path, runtime_factory):
    runtime = runtime_factory([_Node("Golem", 7)], importer_sets_rate=24.0)

    result = _executor.run_skill_script(SCRIPT, _standard_request(_model(tmp_path, ".fbx"), "fbx"))

    assert result["success"] is True, result
    assert runtime.frameRate == 30.0
    assert (runtime.animationRange.start, runtime.animationRange.end) == (0, 100)
    assert any("frame rate" in w["message"] for w in result["data"]["warnings"])
    assert not any("left it there" in w["message"] for w in result["data"]["warnings"])


def test_a_lower_case_exception_class_is_named_after_its_module(tmp_path, monkeypatch):
    monkeypatch.setattr(AssetDescriptor, "from_dict", MagicMock(side_effect=struct.error("cut short")))

    result = _executor.run_skill_script(SCRIPT, _standard_request(_model(tmp_path, ".fbx"), "fbx"))

    assert result["error"] == "import_failed"
    assert result["_meta"] == {"dcc.error": {"type": "StructError"}}


def test_scene_timeline_is_restored_when_the_importer_raises(tmp_path, runtime_factory, monkeypatch):
    runtime = runtime_factory([_Node("Golem", 7)])

    def importer_changes_rate_then_fails(*_args, **_kwargs):
        runtime.frameRate = 24.0
        runtime.animationRange = _Interval(0, 48)
        raise RuntimeError("unreadable file /Users/alice/private.fbx")

    monkeypatch.setattr(runtime, "importFile", importer_changes_rate_then_fails)

    result = _executor.run_skill_script(SCRIPT, _standard_request(_model(tmp_path, ".fbx"), "fbx"))

    assert result["error"] == "import_failed"
    assert result["_meta"] == {"dcc.error": {"type": "RuntimeError"}}
    assert result["success"] is False
    assert runtime.frameRate == 30.0
    assert (runtime.animationRange.start, runtime.animationRange.end) == (0, 100)


def test_fbx_import_adopts_the_file_timeline_only_when_asked(tmp_path, runtime_factory, monkeypatch):
    from meshy_dcc_3dsmax import _fbx_time

    runtime = runtime_factory([_Node("Golem", 7)])
    seen = {}

    def fake_apply(rt, path, options, _moves):
        seen["mode"] = options.get("timeline_mode")
        return {"mode": options.get("timeline_mode"), "applied": False, "warnings": []}

    monkeypatch.setattr(_fbx_time, "apply_source_timeline", fake_apply)
    monkeypatch.setattr("meshy_dcc_3dsmax._geometry_io.apply_source_timeline", fake_apply)
    request = _standard_request(_model(tmp_path, ".fbx"), "fbx")

    _executor.run_skill_script(SCRIPT, request)
    assert seen["mode"] == "off"

    request["extra"]["timeline_mode"] = "source"
    _executor.run_skill_script(SCRIPT, request)
    assert seen["mode"] == "source"
    assert runtime.imported


def test_skip_existing_reports_the_nodes_already_in_the_scene(tmp_path, runtime_factory):
    runtime = runtime_factory([_Node("Golem", 7)])
    runtime.objects.append(_Node("Stone Golem", 3))
    request = dict(_standard_request(_model(tmp_path, ".fbx"), "fbx"), skip_existing=True)

    result = _executor.run_skill_script(SCRIPT, request)

    assert result["success"] is True, result
    assert result["data"]["imported_nodes"] == ["Stone Golem"]
    assert result["data"]["extra"]["skipped"] is True
    assert runtime.imported == []


@pytest.mark.parametrize(
    "extra, imported", [({"animation": False}, False), ({"include_animation": False}, False), ({}, True)]
)
def test_the_standard_animation_hint_decides_whether_animation_is_imported(tmp_path, runtime_factory, extra, imported):
    runtime = runtime_factory([_Node("Golem", 7)])
    request = dict(_standard_request(_model(tmp_path, ".fbx"), "fbx"), extra=extra)

    result = _executor.run_skill_script(SCRIPT, request)

    assert result["success"] is True, result
    assert runtime.fbx_params_used["Animation"] is imported


def test_a_non_mapping_extra_fails_with_an_import_result(tmp_path, runtime_factory):
    runtime = runtime_factory([_Node("Golem", 7)])
    request = dict(_standard_request(_model(tmp_path, ".fbx"), "fbx"), extra=["animation"])

    result = _executor.run_skill_script(SCRIPT, request)

    assert result["success"] is False
    assert result["data"]["success"] is False
    assert result["data"]["error_message"]
    assert runtime.imported == []


def test_imported_nodes_are_tagged_so_skip_existing_finds_them(tmp_path, runtime_factory):
    runtime = runtime_factory([_Node("Golem_mesh", 7)])
    request = _standard_request(_model(tmp_path, ".fbx"), "fbx")
    first = _executor.run_skill_script(SCRIPT, request)
    assert first["success"] is True, first

    again = _executor.run_skill_script(SCRIPT, dict(request, skip_existing=True))

    assert again["data"]["imported_nodes"] == ["Golem_mesh"]
    assert again["data"]["extra"]["skipped"] is True
    assert len(runtime.imported) == 1


def test_a_timeline_that_cannot_be_put_back_says_so_in_the_message(tmp_path, runtime_factory, monkeypatch):
    import importlib

    runtime_factory([_Node("Golem", 7)], importer_sets_rate=24.0)
    action = importlib.import_module("meshy_dcc_3dsmax._fbx_time")
    monkeypatch.setattr(action, "_set_scene_timeline", lambda *_args: ["frameRate is read-only"])
    monkeypatch.setitem(sys.modules, "meshy_dcc_3dsmax._fbx_time", action)

    result = _executor.run_skill_script(SCRIPT, _standard_request(_model(tmp_path, ".fbx"), "fbx"))

    messages = [w["message"] for w in result["data"]["warnings"]]
    assert any("could not be put back" in m and "frameRate is read-only" in m for m in messages), messages
    assert not any("the scene keeps its own" in m for m in messages)


def test_tool_schema_accepts_variants_in_any_format():
    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]
    request = _standard_request("C:/a.fbx", "fbx")
    request["descriptor"]["variants"].insert(0, {"local_path": "C:/a.glb", "format": "glb"})
    request["descriptor"]["extra"]["textures"] = {"base_color": "C:/a.png"}

    check = "import jsonschema, json, sys; jsonschema.validate(json.loads(sys.argv[1]), json.loads(sys.argv[2]))"
    subprocess.run([sys.executable, "-c", check, json.dumps(request), json.dumps(tool["input_schema"])], check=True)


# ── the scene must not depend on the source folder ─────────────────────────


def _download(tmp_path) -> Path:
    folder = tmp_path / "download"
    folder.mkdir()
    (folder / "golem.fbx").write_bytes(b"model")
    return folder


def test_textures_the_importer_references_are_copied_into_the_project(tmp_path, runtime_factory):
    import shutil

    folder = _download(tmp_path)
    (folder / "golem.fbm").mkdir()
    (folder / "golem.fbm" / "stone.png").write_bytes(b"extracted from the fbx")
    runtime = runtime_factory([_Node("Golem", 7)])
    runtime.images_dir = tmp_path / "project" / "sceneassets" / "images"
    users_bitmap = _Bitmap(runtime, filename=str(tmp_path / "user.png"))
    imported = []
    runtime.on_import = lambda: imported.append(_Bitmap(runtime, filename=str(folder / "golem.fbm" / "stone.png")))

    result = _executor.run_skill_script(SCRIPT, _standard_request(str(folder / "golem.fbx"), "fbx"))
    shutil.rmtree(folder)

    assert result["success"] is True, result
    kept = runtime.images_dir / "Stone_Golem" / "stone.png"
    assert imported[0].filename == str(kept)
    assert kept.read_bytes() == b"extracted from the fbx"
    assert users_bitmap.filename == str(tmp_path / "user.png")


JPEG, PNG = b"\xff\xd8\xff\xe0 a photo", b"\x89PNG\r\n\x1a\n pixels"


@pytest.mark.parametrize(
    ("name", "data", "kept"),
    [
        ("stone.png", JPEG, "stone.jpg"),
        ("stone.jpg", PNG, "stone.png"),
        ("stone.JPEG", PNG, "stone.png"),
        ("stone.JPEG", JPEG, "stone.JPEG"),
        ("stone.PNG", PNG, "stone.PNG"),
        ("stone.v2", JPEG, "stone.v2.jpg"),
        ("stone.png", b"BM a bitmap", "stone.bmp"),
        ("stone.tiff", b"II*\0 a scan", "stone.tiff"),
        ("stone.tga", b"\0\0\x02 no signature", "stone.tga"),
        ("stone.png", b"", "stone.png"),
    ],
)
def test_a_texture_is_kept_under_the_ending_of_what_it_really_is(tmp_path, runtime_factory, name, data, kept):
    # 3ds Max picks the reader by the ending, and opens nothing when that is the wrong one.
    folder = _download(tmp_path)
    source = folder / "golem.fbm" / name
    source.parent.mkdir()
    source.write_bytes(data)
    runtime = runtime_factory([_Node("Golem", 7)])
    runtime.images_dir = tmp_path / "project" / "sceneassets" / "images"
    users_file = tmp_path / "user.png"
    users_file.write_bytes(JPEG)
    users_bitmap = _Bitmap(runtime, filename=str(users_file))
    imported = []
    runtime.on_import = lambda: imported.append(_Bitmap(runtime, filename=str(source)))
    request = _standard_request(str(folder / "golem.fbx"), "fbx")

    assert _executor.run_skill_script(SCRIPT, request)["success"]

    files = runtime.images_dir / "Stone_Golem"
    assert [path.name for path in files.iterdir()] == [kept]
    assert (files / kept).read_bytes() == source.read_bytes() == data
    assert imported[0].filename == str(files / kept)
    assert (users_bitmap.filename, users_file.read_bytes()) == (str(users_file), JPEG)


def test_a_channel_texture_with_the_wrong_ending_is_opened_too(tmp_path, runtime_factory):
    folder = _download(tmp_path)
    golem = _Node("Golem", 7)
    runtime = runtime_factory([golem])
    runtime.images_dir = tmp_path / "project" / "sceneassets" / "images"
    (folder / "colour.png").write_bytes(JPEG)
    request = _standard_request(str(folder / "golem.fbx"), "fbx")
    request["descriptor"]["extra"]["textures"] = {"base_color": str(folder / "colour.png")}

    assert _executor.run_skill_script(SCRIPT, request)["success"]

    assert golem.material.base_color_map.filename == str(runtime.images_dir / "Stone_Golem" / "colour.jpg")


def test_a_texture_that_cannot_be_kept_is_reported(tmp_path, runtime_factory):
    folder = _download(tmp_path)
    runtime = runtime_factory([_Node("Golem", 7)])
    runtime.images_dir = tmp_path / "project" / "sceneassets" / "images"
    runtime.on_import = lambda: _Bitmap(runtime, filename=str(folder / "lost.png"), name="lost")

    result = _executor.run_skill_script(SCRIPT, _standard_request(str(folder / "golem.fbx"), "fbx"))

    assert result["success"] is True, result
    (warning,) = [w for w in result["data"]["warnings"] if w["code"] == "missing_textures"]
    assert "lost" in warning["detail"]


def _textures(folder, *channels):
    textures = {}
    for channel in channels:
        (folder / "golem_{}.png".format(channel)).write_bytes(channel.encode())
        textures[channel] = str(folder / "golem_{}.png".format(channel))
    return textures


def test_channel_textures_become_a_physical_material_on_the_imported_nodes(tmp_path, runtime_factory):
    import shutil

    folder = _download(tmp_path)
    golem = _Node("Golem", 7)
    runtime = runtime_factory([golem])
    runtime.images_dir = tmp_path / "project" / "sceneassets" / "images"
    request = _standard_request(str(folder / "golem.fbx"), "fbx")
    channels = ("base_color", "metallic", "roughness", "normal", "emission", "height")
    request["descriptor"]["extra"]["textures"] = _textures(folder, *channels)

    result = _executor.run_skill_script(SCRIPT, request)
    shutil.rmtree(folder)

    assert result["success"] is True, result
    # The stand-in FBX has no readable time settings or nodes; those notes are all the import has to say.
    assert [w["code"] for w in result["data"]["warnings"]] == ["unknown", "unknown"]
    material = golem.material
    assert material.name == "Stone_Golem_material"
    kept = runtime.images_dir / "Stone_Golem"
    for channel, slot in (
        ("base_color", "base_color_map"),
        ("metallic", "metalness_map"),
        ("roughness", "roughness_map"),
        ("emission", "emit_color_map"),
        ("height", "displacement_map"),
    ):
        path = Path(getattr(material, slot).filename)
        assert kept in path.parents and path.name == "golem_{}.png".format(channel)
        assert path.read_bytes() == channel.encode()
    assert Path(material.bump_map.normal_map.filename).read_bytes() == b"normal"
    assert (material.bump_map_amt, material.emission) == (1.0, 1.0)


@pytest.mark.parametrize("in_the_file", [False, True], ids=["only listed", "also in the FBX"])
@pytest.mark.parametrize(
    ("pipeline", "data"),
    [(types.SimpleNamespace(DataColorSpace="studio data"), (1.0, "studio data")), (None, (1.0, "sRGB"))],
    ids=["color management", "3ds Max before 2024"],
)
def test_data_channels_are_read_as_data_and_nothing_else_is(tmp_path, runtime_factory, pipeline, data, in_the_file):
    folder = _download(tmp_path)
    golems = []
    runtime = runtime_factory(golems)
    runtime.images_dir = tmp_path / "project" / "sceneassets" / "images"
    runtime.ColorPipelineMgr, settings = pipeline, copy.deepcopy(pipeline)
    channels = ("base_color", "emission", "metallic", "roughness", "normal", "height")
    textures = _textures(folder, *channels)
    users = runtime.BitmapTexture(filename=textures["roughness"])
    if in_the_file:
        runtime.on_import = lambda: [runtime.BitmapTexture(filename=path) for path in textures.values()]
    request = _standard_request(str(folder / "golem.fbx"), "fbx")
    request["descriptor"]["extra"]["textures"] = textures

    for handle in (7, 8):
        golems[:] = [_Node("Golem", handle)]
        first_new = len(runtime.bitmaps)
        result = _executor.run_skill_script(SCRIPT, request)

        assert result["success"] is True, result
        material = golems[0].material
        colour = [material.base_color_map, material.emit_color_map]
        maps = [material.metalness_map, material.roughness_map, material.bump_map.normal_map, material.displacement_map]
        assert [b.bitmap.read_as for b in colour] == [(2.2, "sRGB")] * 2
        assert [b.bitmap.read_as for b in maps] == [data] * 4
        others = [b for b in runtime.bitmaps[first_new:] if b not in colour + maps]
        assert [b.bitmap.read_as for b in [users, *others]] == [(2.2, "sRGB")] * (1 + 6 * in_the_file)
    assert runtime.ColorPipelineMgr == settings


def test_a_data_texture_that_opens_only_as_colour_is_bound_and_reported(tmp_path, runtime_factory):
    folder = _download(tmp_path)
    golem = _Node("Golem", 7)
    runtime = runtime_factory([golem])
    runtime.images_dir = tmp_path / "project" / "sceneassets" / "images"
    read = runtime.openBitmap

    def refuse_data(path, **options):
        if options:
            raise RuntimeError("-- Runtime error")
        return read(path)

    runtime.openBitmap = runtime.openBitMap = refuse_data
    request = _standard_request(str(folder / "golem.fbx"), "fbx")
    request["descriptor"]["extra"]["textures"] = _textures(folder, "roughness")

    result = _executor.run_skill_script(SCRIPT, request)

    assert Path(golem.material.roughness_map.filename).read_bytes() == b"roughness"
    assert ["Data texture(s) are read as colour"] == [
        w["message"] for w in result["data"]["warnings"] if w["code"] == "unsupported_feature"
    ]


def test_a_packed_metallic_roughness_texture_is_reported_not_used(tmp_path, runtime_factory):
    folder = _download(tmp_path)
    golem = _Node("Golem", 7)
    runtime = runtime_factory([golem])
    runtime.images_dir = tmp_path / "project" / "sceneassets" / "images"
    request = _standard_request(str(folder / "golem.fbx"), "fbx")
    request["descriptor"]["extra"]["textures"] = _textures(folder, "base_color", "metallic_roughness")

    result = _executor.run_skill_script(SCRIPT, request)

    assert result["success"] is True, result
    (warning,) = [w for w in result["data"]["warnings"] if w["code"] == "unsupported_feature"]
    assert "metallic_roughness" in warning["message"]
    assert golem.material.base_color_map.filename.endswith("golem_base_color.png")
    assert not hasattr(golem.material, "metalness_map")


def test_channel_textures_are_not_used_for_default_gray(tmp_path, runtime_factory):
    folder = _download(tmp_path)
    golem = _Node("Golem", 7)
    runtime = runtime_factory([golem])
    runtime.images_dir = tmp_path / "project" / "sceneassets" / "images"
    request = dict(_standard_request(str(folder / "golem.fbx"), "fbx"), material_mode="default_gray")
    request["descriptor"]["extra"]["textures"] = _textures(folder, "base_color")

    result = _executor.run_skill_script(SCRIPT, request)

    assert result["success"] is True, result
    assert getattr(golem.material, "name", "") != "Stone_Golem_material"
    assert not (runtime.images_dir / "Stone_Golem").exists()


def test_textures_that_cannot_be_copied_keep_the_files_own_materials(tmp_path, runtime_factory):
    folder = _download(tmp_path)
    golem = _Node("Golem", 7)
    runtime = runtime_factory([golem])
    runtime.images_dir = tmp_path / "project" / "sceneassets" / "images"
    request = _standard_request(str(folder / "golem.fbx"), "fbx")
    request["descriptor"]["extra"]["textures"] = {"base_color": str(tmp_path / "gone" / "golem_base_color.png")}

    result = _executor.run_skill_script(SCRIPT, request)

    assert result["success"] is True, result
    assert golem.material is None
    assert [w["code"] for w in result["data"]["warnings"] if w["code"] != "unknown"] == ["missing_textures"]


def test_an_error_after_the_import_is_a_warning_and_the_nodes_stay_tagged(tmp_path, runtime_factory):
    folder = _download(tmp_path)
    golem = _Node("Golem", 7)
    runtime = runtime_factory([golem])
    runtime.images_dir = tmp_path / "project" / "sceneassets" / "images"

    def no_material():
        raise RuntimeError("-- Runtime error: out of memory")

    runtime.PhysicalMaterial = no_material
    request = _standard_request(str(folder / "golem.fbx"), "fbx")
    request["descriptor"]["extra"]["textures"] = _textures(folder, "base_color")

    result = _executor.run_skill_script(SCRIPT, request)

    assert result["success"] is True, result
    assert result["data"]["imported_nodes"] == ["Golem"]
    assert runtime.user_props[(7, "meshy_dcc_asset_id")] == "Stone Golem"
    (warning,) = [w for w in result["data"]["warnings"] if w["code"] == "material_fallback"]
    assert "out of memory" in warning["detail"]


def test_an_fbx_is_added_as_new_nodes_by_default(tmp_path, runtime_factory):
    # In 3ds Max 2027 only #create adds a file whose node names are already in
    # the scene; #merge and #exmerge add nothing and leave those nodes as they are.
    runtime = runtime_factory([_Node("Golem", 7)])

    result = _executor.run_skill_script(SCRIPT, _standard_request(_model(tmp_path, ".fbx"), "fbx"))

    assert result["success"] is True, result
    assert runtime.fbx_params_used["Mode"] == "#create"


def test_an_fbx_merged_into_nodes_already_there_says_why_nothing_was_added(tmp_path, runtime_factory):
    runtime = runtime_factory([])
    request = _standard_request(_model(tmp_path, ".fbx"), "fbx")
    request["extra"]["fbx_mode"] = "merge"

    result = _executor.run_skill_script(SCRIPT, request)

    assert result["success"] is False
    assert runtime.fbx_params_used["Mode"] == "#merge"
    assert "updates nodes with the same names" in result["data"]["error_message"]


def test_an_fbx_that_adds_nothing_in_create_mode_fails_without_blaming_merge(tmp_path, runtime_factory):
    runtime_factory([])

    result = _executor.run_skill_script(SCRIPT, _standard_request(_model(tmp_path, ".fbx"), "fbx"))

    assert result["success"] is False
    assert "added no nodes" in result["data"]["error_message"]
    assert "merge" not in result["data"]["error_message"]


def test_a_null_material_mode_is_as_authored(tmp_path, runtime_factory):
    golem = _Node("Golem", 7)
    runtime_factory([golem])

    result = _executor.run_skill_script(
        SCRIPT, dict(_standard_request(_model(tmp_path, ".fbx"), "fbx"), material_mode=None)
    )

    assert result["success"] is True, result
    assert result["data"]["extra"]["material_mode"] == "as_authored"
    assert golem.material is None


def test_an_unknown_timeline_mode_is_refused(tmp_path, runtime_factory):
    runtime = runtime_factory([_Node("Golem", 7)])
    request = dict(_standard_request(_model(tmp_path, ".fbx"), "fbx"), extra={"timeline_mode": "sources"})

    result = _executor.run_skill_script(SCRIPT, request)

    assert result["success"] is False
    assert "timeline_mode 'sources'" in result["data"]["error_message"]
    assert runtime.imported == []


# ── capability declaration ─────────────────────────────────────────────────


def test_scene_import_declaration():
    from meshy_dcc_3dsmax._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCENE_IMPORT_CAPABILITY == {
        "version": 1,
        "skill": "3dsmax-import-to-scene",
        "tool": "3dsmax_import_to_scene__import_to_scene",
        "formats": ["fbx", "obj"],
        "accepts_animation": True,
        "accepts_multiple_animations": True,
        "max_file_size_mb": 1024,
        "supports_project_open_options": False,
    }


def test_declared_tool_is_the_skill_tool():
    from meshy_dcc_3dsmax._scene_import_capability import SCENE_IMPORT_CAPABILITY

    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]["name"]
    assert SKILL_DIR.name == SCENE_IMPORT_CAPABILITY["skill"]
    assert SCENE_IMPORT_CAPABILITY["tool"] == "{}__{}".format(SKILL_DIR.name.replace("-", "_"), tool)


def test_publishing_keeps_other_capabilities():
    from meshy_dcc_3dsmax._scene_import_capability import SCENE_IMPORT_CAPABILITY, publish_scene_import

    handle = MagicMock()
    published = publish_scene_import(handle, {"timeline": {"version": 1}})

    expected = {"timeline": {"version": 1}, "scene_import": SCENE_IMPORT_CAPABILITY}
    handle.update_gateway_extras.assert_called_once_with({"capabilities": expected})
    assert published == expected


@pytest.mark.parametrize("handle", [object(), MagicMock(**{"update_gateway_extras.side_effect": RuntimeError("x")})])
def test_publishing_never_raises(handle):
    from meshy_dcc_3dsmax._scene_import_capability import publish_scene_import

    assert "scene_import" in publish_scene_import(handle, None)


def test_server_start_declares_scene_import_right_away(monkeypatch):
    from meshy_dcc_core.server_base import DccServerBase

    from meshy_dcc_3dsmax.server import MaxMcpServer

    handle = MagicMock()
    monkeypatch.setattr(DccServerBase, "start", lambda self, **_kw: handle)
    server = MaxMcpServer(port=0)
    server._gateway_capabilities = {"timeline": {"version": 1}}

    server.start()

    (extras,), _ = handle.update_gateway_extras.call_args
    assert extras["capabilities"]["timeline"] == {"version": 1}
    assert extras["capabilities"]["scene_import"]["tool"] == "3dsmax_import_to_scene__import_to_scene"
