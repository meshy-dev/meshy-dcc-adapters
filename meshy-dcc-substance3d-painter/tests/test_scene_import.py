"""Scene import through painter_project__create_project, against stand-ins for Painter's modules."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import struct
import sys
import tempfile
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import jsonschema
import pytest
import yaml

from meshy_dcc_substance3d_painter import _scene_import_capability as capability
from meshy_dcc_substance3d_painter import scene_import

SKILL = Path(__file__).parent.parent / "src" / "meshy_dcc_substance3d_painter" / "skills" / "painter-project"


def _load_script():
    spec = importlib.util.spec_from_file_location("create_project", SKILL / "scripts" / "create_project.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeTextureSet:
    def __init__(self, name, stacks=1, property_name=True):
        # Painter 12.2 has a name property; earlier releases a name() method.
        self.name = name if property_name else (lambda: name)
        self.stacks = [FakeStack() for _ in range(stacks)]

    def all_stacks(self):
        return self.stacks


class FakeStack:
    def __init__(self):
        self.channels = {"BaseColor", "Normal", "Roughness", "Metallic", "Height"}
        self.added = []

    def has_channel(self, channel):
        return channel in self.channels

    def add_channel(self, channel, fmt):
        self.channels.add(channel)
        self.added.append((channel, fmt))


class FakeLayer:
    def __init__(self, stack):
        self.stack = stack
        self.name = None
        self.active_channels = set()
        self.sources = {}

    def set_name(self, name):
        self.name = name

    def set_source(self, channel, source):
        self.sources[channel] = source


class Painter:
    """Stand-ins for substance_painter.project, textureset, resource and layerstack."""

    def __init__(self, monkeypatch, texture_sets=("CubeMat", "MonkeyMat")):
        self.open = False
        self.dirty = False
        self.file_path = None
        self.created = []
        self.closed = 0
        self.layers = []
        self.resources = []
        self.next_sets = [FakeTextureSet(name) for name in texture_sets]
        self.texture_sets = []
        # Like Painter, a new project loads its mesh after project.create returns.
        self.load_polls = 2
        self.loading = 0
        self.polls = 0

        project = ModuleType("substance_painter.project")
        project.is_open = lambda: self.open
        project.needs_saving = lambda: self.dirty
        project.file_path = lambda: self.file_path
        project.Settings = lambda **kwargs: SimpleNamespace(**kwargs)
        project.NormalMapFormat = SimpleNamespace(DirectX="dx", OpenGL="gl")
        project.ProjectWorkflow = SimpleNamespace(Default="default", TextureSetPerUVTile="legacy", UVTile="uv-tile")
        project.create = self._create
        project.close = self._close
        project.is_in_edition_state = self._edition

        textureset = ModuleType("substance_painter.textureset")
        textureset.all_texture_sets = self._all_texture_sets
        textureset.ChannelType = SimpleNamespace(
            BaseColor="BaseColor",
            Normal="Normal",
            Metallic="Metallic",
            Roughness="Roughness",
            Emissive="Emissive",
            Height="Height",
        )
        textureset.ChannelFormat = SimpleNamespace(sRGB8="sRGB8", RGB8="RGB8", L8="L8", L16F="L16F")

        resource = ModuleType("substance_painter.resource")
        resource.Usage = SimpleNamespace(TEXTURE="texture")
        resource.import_project_resource = self._import_resource

        layerstack = ModuleType("substance_painter.layerstack")
        layerstack.InsertPosition = SimpleNamespace(from_textureset_stack=lambda stack: stack)
        layerstack.insert_fill = self._insert_fill

        package = ModuleType("substance_painter")
        for name, module in (
            ("project", project),
            ("textureset", textureset),
            ("resource", resource),
            ("layerstack", layerstack),
        ):
            setattr(package, name, module)
            monkeypatch.setitem(sys.modules, f"substance_painter.{name}", module)
        monkeypatch.setitem(sys.modules, "substance_painter", package)
        self.project = project

    def _create(self, mesh, **kwargs):
        self.created.append((mesh, kwargs))
        self.open = True
        self.dirty = True
        self.loading = self.load_polls
        self.texture_sets = list(self.next_sets)

    def _edition(self):
        self.polls += 1
        if self.loading:
            self.loading -= 1
            return False
        return self.open

    def _all_texture_sets(self):
        if self.loading:
            raise ValueError("Failed to get the document. There is no project opened or the project is corrupted.")
        return list(self.texture_sets)

    def _close(self):
        self.closed += 1
        self.open = False
        self.texture_sets = []

    def _import_resource(self, path, usage, name, group):
        self.resources.append(
            {"path": path, "usage": usage, "name": name, "group": group, "data": Path(path).read_bytes()}
        )
        identifier = f"resource://project/{name}"
        return SimpleNamespace(identifier=lambda: identifier)

    def _insert_fill(self, stack):
        layer = FakeLayer(stack)
        self.layers.append(layer)
        return layer


def _glb(path: Path, document=None) -> Path:
    data = json.dumps(document or {"asset": {"version": "2.0"}}).encode()
    data += b" " * (-len(data) % 4)
    path.write_bytes(
        struct.pack("<4sII", b"glTF", 2, 20 + len(data)) + struct.pack("<II", len(data), 0x4E4F534A) + data
    )
    return path


def _request(model: Path, **extra):
    descriptor_extra = {"display_name": extra.pop("display_name", "Stone Golem")}
    if "textures" in extra:
        descriptor_extra["textures"] = extra.pop("textures")
    return {
        "descriptor": {
            "asset_id": "Stone Golem",
            "variants": [{"local_path": str(model), "format": model.suffix.lstrip("."), "preferred": True}],
            "extra": descriptor_extra,
        },
        "material_mode": extra.pop("material_mode", "as_authored"),
        "extra": extra,
    }


@pytest.fixture
def profile(tmp_path, monkeypatch):
    folder = tmp_path / "profile"
    monkeypatch.setenv("MESHY_DCC_SUBSTANCE3D_PAINTER_PROFILE", str(folder))
    return folder


@pytest.fixture(autouse=True)
def kept_textures(tmp_path, monkeypatch):
    """Texture copies go to this test's own temporary folder."""
    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    monkeypatch.setattr(scene_import, "_kept", None, raising=False)
    return folder


@pytest.fixture
def downloads(tmp_path):
    folder = tmp_path / "downloads"
    folder.mkdir()
    return folder


# ── declaration ───────────────────────────────────────────────────────────────


def test_the_declaration_points_at_create_project_and_takes_project_open_options():
    declared = capability.SCENE_IMPORT_CAPABILITY
    assert declared == {
        "version": 1,
        "skill": "painter-project",
        "tool": "painter_project__create_project",
        "formats": ["glb", "fbx", "obj"],
        "accepts_animation": False,
        "max_file_size_mb": 256,
        "supports_project_open_options": True,
    }
    tools = yaml.safe_load((SKILL / "tools.yaml").read_text(encoding="utf-8"))["tools"]
    assert any(tool["name"] == "create_project" for tool in tools)


def test_publishing_keeps_other_capabilities_and_never_raises():
    handle = MagicMock()
    merged = capability.publish_scene_import(handle, {"other": {"x": 1}})
    handle.update_gateway_extras.assert_called_once_with({"capabilities": merged})
    assert merged["other"] == {"x": 1}
    assert merged["scene_import"]["tool"] == "painter_project__create_project"

    broken = MagicMock()
    broken.update_gateway_extras.side_effect = RuntimeError("registry down")
    assert capability.publish_scene_import(broken)["scene_import"]
    assert capability.publish_scene_import(object())["scene_import"]


def test_the_server_declares_scene_import_when_it_starts(monkeypatch):
    from meshy_dcc_substance3d_painter import server

    handle = MagicMock()
    monkeypatch.setattr(server.DccServerBase, "start", lambda _self, *args, **kwargs: handle)
    instance = server.SubstancePainterMcpServer.__new__(server.SubstancePainterMcpServer)

    assert instance.start() is handle
    declared = handle.update_gateway_extras.call_args.args[0]["capabilities"]["scene_import"]
    assert declared == capability.SCENE_IMPORT_CAPABILITY


def test_the_schema_takes_the_standard_request_and_the_older_arguments(downloads):
    tool = next(
        tool
        for tool in yaml.safe_load((SKILL / "tools.yaml").read_text(encoding="utf-8"))["tools"]
        if tool["name"] == "create_project"
    )
    schema = tool["input_schema"]
    model = _glb(downloads / "golem.glb")
    request = _request(model, conflict_policy="ask", animation=False)
    request["extra"]["textures"] = {}
    jsonschema.validate(request, schema)
    jsonschema.validate({"mesh_path": "/a.fbx", "project_path": "/a.spp", "resolution": 1024}, schema)
    # No schema default may fill in options the request leaves to the tool.
    assert all("default" not in prop for prop in schema["properties"].values())


# ── no project open ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("suffix", [".glb", ".fbx", ".obj"])
def test_a_standard_request_creates_a_project_and_lists_its_texture_sets(monkeypatch, profile, downloads, suffix):
    painter = Painter(monkeypatch)
    model = downloads / f"golem{suffix}"
    if suffix == ".glb":
        _glb(model)
    else:
        model.write_bytes(b"mesh")

    result = _load_script().main(**_request(model))

    assert result["success"] is True, result
    context = result["context"]
    assert context["imported_nodes"] == ["CubeMat", "MonkeyMat"]
    assert context["warnings"] == []
    mesh, kwargs = painter.created[0]
    assert mesh == str(model)
    settings = kwargs["settings"]
    assert settings.default_save_path == str(profile / "projects" / "Stone Golem.spp")
    assert settings.normal_map_format == "gl"
    assert settings.default_texture_resolution == 2048
    assert settings.project_workflow == "default"
    assert (profile / "projects").is_dir()
    assert context["extra"]["saved"] is False
    assert painter.closed == 0


def test_the_default_project_file_gets_a_number_when_the_name_is_taken(monkeypatch, profile, downloads):
    Painter(monkeypatch)
    (profile / "projects").mkdir(parents=True)
    (profile / "projects" / "Stone Golem.spp").write_bytes(b"spp")
    (profile / "projects" / "Stone Golem_2.spp").write_bytes(b"spp")
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model))

    assert result["context"]["extra"]["project_path"] == str(profile / "projects" / "Stone Golem_3.spp")


def test_project_options_come_from_the_arguments_or_extra(monkeypatch, profile, downloads, tmp_path):
    painter = Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")
    target = tmp_path / "work" / "mine.spp"
    request = _request(model, resolution=1024, normal_map_format="DirectX", uv_workflow="uv-tile")
    request["project_path"] = str(target)

    result = _load_script().main(**request)

    assert result["success"] is True
    settings = painter.created[0][1]["settings"]
    assert settings.default_save_path == str(target)
    assert (settings.default_texture_resolution, settings.normal_map_format, settings.project_workflow) == (
        1024,
        "dx",
        "uv-tile",
    )


def test_the_import_waits_for_painter_to_load_the_mesh(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    painter.load_polls = 5
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model))

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["CubeMat", "MonkeyMat"]
    assert painter.polls == 6


def test_a_mesh_still_loading_at_the_deadline_is_a_failure_and_the_project_is_left_alone(
    monkeypatch, profile, downloads
):
    from meshy_dcc_substance3d_painter import scene_import

    painter = Painter(monkeypatch)
    painter.load_polls = 10**6
    monkeypatch.setattr(scene_import, "CALL_SECONDS", 0.2)
    monkeypatch.setattr(scene_import, "LOAD_GRACE_SECONDS", 0)
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model))

    assert result["success"] is False
    assert result["error"] == "import_failed"
    assert "still loading golem.glb" in result["message"]
    assert result["context"]["imported_nodes"] == []
    assert painter.open is True
    assert painter.closed == 0


def test_the_wait_for_the_mesh_never_runs_past_the_limit(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    painter.load_polls = 10**6
    monkeypatch.setattr(scene_import, "CALL_SECONDS", 0)
    monkeypatch.setattr(scene_import, "LOAD_GRACE_SECONDS", 60)
    monkeypatch.setattr(scene_import, "LIMIT_SECONDS", 0.3)
    model = _glb(downloads / "golem.glb")
    started = time.monotonic()

    result = _load_script().main(**_request(model))

    assert result["error"] == "import_failed"
    assert time.monotonic() - started < 5


def test_no_texture_set_is_a_failure_and_the_new_project_is_closed(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch, texture_sets=())
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model))

    assert result["success"] is False
    assert result["error"] == "nothing_imported"
    assert result["context"]["imported_nodes"] == []
    assert painter.closed == 1


def test_a_painter_project_error_is_a_structured_failure(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)

    class ProjectError(Exception):
        pass

    def refuse(_mesh, **_kwargs):
        raise ProjectError("Failed to load mesh")

    painter.project.create = refuse
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model, animation=True))

    assert result["error"] == "import_failed"
    assert "Failed to load mesh" in result["context"]["error_message"]
    assert [warning["code"] for warning in result["context"]["warnings"]] == ["unsupported_feature"]


def test_a_project_painter_did_not_open_is_a_failure(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    painter.project.create = lambda mesh, **kwargs: None
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model))

    assert result["success"] is False
    assert result["error"] == "import_failed"


def test_control_characters_leave_texture_set_names_and_the_project_name(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch, texture_sets=("Cube\x07Mat\n",))
    painter.next_sets[0] = FakeTextureSet("Cube\x07Mat\n", property_name=False)
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model, display_name="Stone\x1bGolem\t"))

    assert result["context"]["imported_nodes"] == ["CubeMat"]
    assert result["context"]["extra"]["project_path"].endswith(os.sep + "StoneGolem.spp")


# ── a project is open ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("policy", [None, "ask", "import_resource"])
def test_an_open_project_answers_needs_action_and_is_left_alone(monkeypatch, profile, downloads, policy):
    painter = Painter(monkeypatch)
    painter.open, painter.dirty, painter.file_path = True, False, "C:/work/orb.spp"
    model = _glb(downloads / "golem.glb")
    extra = {} if policy is None else {"conflict_policy": policy}

    result = _load_script().main(**_request(model, **extra))

    assert result["success"] is False
    assert result["error"] == "project_already_open"
    needs_action = result["context"]["extra"]["needs_action"]
    assert needs_action["code"] == "project_already_open"
    assert needs_action["details"] == {"dirty": False, "file_name": "orb.spp", "allowed_policies": ["close_and_new"]}
    assert result["context"]["success"] is False
    assert painter.created == [] and painter.closed == 0
    assert not (profile / "projects").exists()


def test_close_and_new_closes_a_saved_project_then_creates_one(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    painter.open, painter.dirty, painter.file_path = True, False, "/work/orb.spp"
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model, conflict_policy="close_and_new"))

    assert result["success"] is True
    assert painter.closed == 1
    assert len(painter.created) == 1


def test_close_and_new_never_closes_unsaved_work(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    painter.open, painter.dirty, painter.file_path = True, True, None
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model, conflict_policy="close_and_new"))

    assert result["error"] == "project_already_open"
    details = result["context"]["extra"]["needs_action"]["details"]
    assert details["dirty"] is True and details["file_name"] is None
    assert painter.closed == 0 and painter.created == []


def test_an_unknown_conflict_policy_is_refused_before_anything_happens(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    painter.open = True
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model, conflict_policy="replace"))

    assert result["error"] == "invalid_arguments"
    assert painter.closed == 0 and painter.created == []


# ── textures ──────────────────────────────────────────────────────────────────


def test_listed_textures_become_one_fill_layer_per_texture_set(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")
    textures = {}
    for role in ("base_color", "normal", "roughness", "metallic", "emission", "metallic_roughness"):
        image = downloads / f"golem_{role}.png"
        image.write_bytes(b"png")
        textures[role] = str(image)

    result = _load_script().main(**_request(model, textures=textures))

    assert result["success"] is True
    assert sorted(item["name"] for item in painter.resources) == sorted(
        f"Stone Golem_{role}" for role in ("base_color", "normal", "roughness", "metallic", "emission")
    )
    assert {item["usage"] for item in painter.resources} == {"texture"}
    assert len(painter.layers) == 2
    for layer in painter.layers:
        assert layer.name == "Stone Golem"
        assert layer.sources["BaseColor"] == "resource://project/Stone Golem_base_color"
        assert layer.sources["Emissive"] == "resource://project/Stone Golem_emission"
        assert layer.active_channels == {"BaseColor", "Normal", "Roughness", "Metallic", "Emissive"}
        assert ("Emissive", "sRGB8") in layer.stack.added
    codes = [warning["code"] for warning in result["context"]["warnings"]]
    assert codes == ["unsupported_feature"]
    assert "metallic_roughness" in result["context"]["warnings"][0]["message"]


def test_only_local_image_files_are_read(monkeypatch, profile, downloads, tmp_path):
    painter = Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"golem")
    outside = tmp_path / "private.png"
    outside.write_bytes(b"private")
    link = downloads / "linked.png"
    link.symlink_to(outside)
    text = downloads / "notes.txt"
    text.write_text("x")
    textures = {
        "base_color": str(image),
        "normal": str(link),
        "roughness": "//server/share/rough.png",
        "metallic": str(text),
        "height": "relative.png",
        "emission": str(downloads / "bad\x00.png"),
    }

    result = _load_script().main(**_request(model, textures=textures))

    assert result["success"] is True
    assert [item["data"] for item in painter.resources] == [b"golem"]
    warning = result["context"]["warnings"][0]
    assert warning["code"] == "missing_textures"
    for role in ("normal", "roughness", "metallic", "height", "emission"):
        assert role in warning["message"]


def test_a_texture_failure_is_a_warning_and_the_project_stays(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)

    def refuse(*_args, **_kwargs):
        raise RuntimeError("Failed load resource")

    sys.modules["substance_painter.resource"].import_project_resource = refuse
    model = _glb(downloads / "golem.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"png")

    result = _load_script().main(**_request(model, textures={"base_color": str(image)}))

    assert result["success"] is True
    assert result["context"]["imported_nodes"] == ["CubeMat", "MonkeyMat"]
    assert [warning["code"] for warning in result["context"]["warnings"]] == ["material_fallback"]
    assert painter.closed == 0


def test_textures_left_when_the_import_runs_out_of_time_are_a_warning(monkeypatch, profile, downloads):
    from meshy_dcc_substance3d_painter import scene_import

    painter = Painter(monkeypatch)
    painter.load_polls = 0
    monkeypatch.setattr(scene_import, "CALL_SECONDS", 0)
    model = _glb(downloads / "golem.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"png")

    result = _load_script().main(**_request(model, textures={"base_color": str(image)}))

    assert result["success"] is True
    assert result["context"]["imported_nodes"] == ["CubeMat", "MonkeyMat"]
    assert result["context"]["extra"]["layers"] == []
    warning = result["context"]["warnings"][0]
    assert warning["code"] == "material_fallback"
    assert "ran out of time" in warning["message"]
    assert painter.resources == []


def test_a_glb_with_its_own_images_says_painter_does_not_apply_them(monkeypatch, profile, downloads):
    Painter(monkeypatch)
    model = _glb(downloads / "golem.glb", {"asset": {"version": "2.0"}, "images": [{"bufferView": 0}]})

    result = _load_script().main(**_request(model))

    assert [warning["code"] for warning in result["context"]["warnings"]] == ["material_fallback"]


def test_options_painter_cannot_apply_come_back_as_warnings(monkeypatch, profile, downloads):
    Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")
    request = _request(model, animation=True)
    request.update(placement={"translate": [1, 2, 3]}, target_collection="Props", skip_existing=True)

    result = _load_script().main(**request)

    assert result["success"] is True
    messages = [warning["message"] for warning in result["context"]["warnings"]]
    assert len(messages) == 4
    assert all(warning["code"] == "unsupported_feature" for warning in result["context"]["warnings"])


# ── refusals ──────────────────────────────────────────────────────────────────


def test_a_model_on_a_network_share_is_never_opened(monkeypatch, profile):
    painter = Painter(monkeypatch)
    opened = []
    monkeypatch.setattr(Path, "is_file", lambda self: opened.append(self) or True)
    request = _request(Path("//server/share/golem.glb"))

    result = _load_script().main(**request)

    assert result["error"] == "file_not_found"
    assert opened == []
    assert painter.created == []


def test_a_format_painter_does_not_take_is_refused(monkeypatch, profile, downloads):
    Painter(monkeypatch)
    model = downloads / "golem.usdz"
    model.write_bytes(b"usd")

    result = _load_script().main(**_request(model))

    assert result["error"] == "unsupported_format"


def test_mixing_mesh_path_with_a_descriptor_is_refused(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")
    request = _request(model)
    request["mesh_path"] = str(model)

    result = _load_script().main(**request)

    assert result["error"] == "invalid_arguments"
    assert painter.created == []


def test_the_older_arguments_still_create_a_project(monkeypatch, tmp_path):
    painter = Painter(monkeypatch)
    mesh = tmp_path / "weapon.fbx"
    mesh.write_bytes(b"fbx")

    result = _load_script().main(mesh_path=str(mesh), project_path=str(tmp_path / "weapon.spp"))

    assert result["success"] is True
    settings = painter.created[0][1]["settings"]
    assert (settings.normal_map_format, settings.default_texture_resolution) == ("dx", 1024)
    assert "imported_nodes" not in result["context"]
    missing = _load_script().main(mesh_path=str(mesh))
    assert missing["success"] is False
    assert missing["error"] == "invalid_arguments"


def test_texture_set_names_read_the_property_or_the_older_method():
    assert scene_import.texture_set_name(FakeTextureSet("Body")) == "Body"
    assert scene_import.texture_set_name(FakeTextureSet("Body", property_name=False)) == "Body"


# ── what the model names ──────────────────────────────────────────────────────

_FBX_MAGIC = b"Kaydara FBX Binary  \x00\x1a\x00"


def _binary_fbx(path: Path, *names: str) -> Path:
    """A binary FBX 7.4 with one FileName node per name."""
    data = bytearray(_FBX_MAGIC + struct.pack("<I", 7400))
    for name in names:
        value = name.encode("utf-8")
        prop = b"S" + struct.pack("<I", len(value)) + value
        key = b"FileName"
        end = len(data) + 13 + len(key) + len(prop)
        data += struct.pack("<IIIB", end, 1, len(prop), len(key)) + key + prop
    data += b"\x00" * 13
    path.write_bytes(bytes(data))
    return path


@pytest.mark.parametrize(
    "name",
    ["\\\\server\\share\\tex.png", "//server/share/tex.png", "file:////server/share/tex.png", "https://host/tex.png"],
)
def test_an_fbx_naming_a_file_on_another_host_is_refused_before_painter_opens_it(monkeypatch, profile, downloads, name):
    painter = Painter(monkeypatch)
    model = _binary_fbx(downloads / "golem.fbx", "C:/work/local.png", name)

    result = _load_script().main(**_request(model))

    assert result["success"] is False
    assert result["error"] == "external_reference"
    assert result["context"]["imported_nodes"] == []
    assert painter.created == []


def test_an_ascii_fbx_naming_a_network_texture_is_refused(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem.fbx"
    model.write_text(
        '; FBX 7.4.0 project file\nVideo: 1, "Video::tex", "Clip" {\n'
        '\tFileName: "\\\\server\\share\\tex.png"\n\tRelativeFilename: "tex.png"\n}\n',
        encoding="utf-8",
    )

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_an_fbx_naming_local_files_is_imported(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = _binary_fbx(downloads / "golem.fbx", "C:\\Users\\artist\\golem.png", "golem.fbm/golem.png")

    result = _load_script().main(**_request(model))

    assert result["success"] is True, result
    assert painter.created[0][0] == str(model)


@pytest.mark.parametrize(
    ("section", "uri"),
    [
        ("images", "//server/share/tex.png"),
        ("images", "\\\\server\\share\\tex.png"),
        ("images", "https://host/tex.png"),
        ("images", "../outside.png"),
        ("images", "%2e%2e/outside.png"),
        ("buffers", "file:///etc/passwd"),
        ("buffers", "/etc/hosts"),
    ],
)
def test_a_glb_referring_outside_its_folder_is_refused(monkeypatch, profile, downloads, section, uri):
    painter = Painter(monkeypatch)
    resolved = []
    real = os.path.realpath
    monkeypatch.setattr(os.path, "realpath", lambda path, *a, **k: resolved.append(str(path)) or real(path, *a, **k))
    model = _glb(downloads / "golem.glb", {"asset": {"version": "2.0"}, section: [{"uri": uri}]})

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []
    # A network path is refused before anything follows it.
    assert not any("server" in path for path in resolved)


def test_a_glb_reference_through_a_link_out_of_its_folder_is_refused(monkeypatch, profile, downloads, tmp_path):
    painter = Painter(monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data.bin").write_bytes(b"bin")
    (downloads / "sub").symlink_to(outside, target_is_directory=True)
    model = _glb(downloads / "golem.glb", {"asset": {"version": "2.0"}, "buffers": [{"uri": "sub/data.bin"}]})

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_a_glb_with_a_buffer_beside_it_is_imported(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    (downloads / "golem.bin").write_bytes(b"bin")
    model = _glb(downloads / "golem.glb", {"asset": {"version": "2.0"}, "buffers": [{"uri": "golem.bin"}]})

    result = _load_script().main(**_request(model))

    assert result["success"] is True, result
    assert len(painter.created) == 1


@pytest.mark.parametrize(
    "content",
    [
        b"not a glb at all",
        struct.pack("<4sIIII", b"glTF", 2, 100, 400, 0x4E4F534A) + b"{}",
        struct.pack("<4sIIII", b"glTF", 1, 30, 4, 0x4E4F534A) + b"{}  ",
        struct.pack("<4sIIII", b"glTF", 2, 30, 4, 0x4E4F534A) + b"[1] ",
        struct.pack("<4sIIII", b"glTF", 2, 30, 4, 0x4E4F534A) + b'{"a"',
    ],
)
def test_a_glb_that_cannot_be_read_whole_is_refused(monkeypatch, profile, downloads, content):
    painter = Painter(monkeypatch)
    model = downloads / "golem.glb"
    model.write_bytes(content)

    result = _load_script().main(**_request(model))

    assert result["error"] == "model_unreadable"
    assert painter.created == []


@pytest.mark.parametrize(
    "line",
    [
        "mtllib //server/share/golem.mtl",
        "mtllib \\\\server\\share\\golem.mtl",
        "mtllib golem.mtl \\\\server\\share\\other.mtl",
        "mtllib ../golem.mtl",
        "mtllib /etc/golem.mtl",
        "mtllib file:///golem.mtl",
        "  MTLLIB https://host/golem.mtl",
    ],
)
def test_an_obj_naming_a_material_library_outside_its_folder_is_refused(monkeypatch, profile, downloads, line):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_text(f"# golem\n{line}\nv 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_an_obj_whose_material_library_names_a_network_texture_is_refused(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_text("mtllib golem.mtl\nv 0 0 0\n", encoding="utf-8")
    (downloads / "golem.mtl").write_text(
        "newmtl Stone\nmap_Kd golem.png\nmap_Bump -bm 1 \\\\server\\share\\normal.png\n", encoding="utf-8"
    )

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_an_obj_material_library_linked_out_of_its_folder_is_refused(monkeypatch, profile, downloads, tmp_path):
    painter = Painter(monkeypatch)
    outside = tmp_path / "elsewhere.mtl"
    outside.write_text("newmtl Stone\n", encoding="utf-8")
    (downloads / "golem.mtl").symlink_to(outside)
    model = downloads / "golem.obj"
    model.write_text("mtllib golem.mtl\nv 0 0 0\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_an_obj_with_local_materials_is_imported(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_text("mtllib golem.mtl\r\nusemtl Stone\r\nv 0 0 0\r\n", encoding="utf-8")
    (downloads / "golem.mtl").write_text("newmtl Stone\nmap_Kd C:\\textures\\golem.png\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["success"] is True, result
    assert len(painter.created) == 1


def test_an_obj_line_too_long_to_check_is_refused(monkeypatch, profile, downloads):
    from meshy_dcc_substance3d_painter import _model_files

    painter = Painter(monkeypatch)
    # The file is read in pieces; this line runs on past what is kept of a piece.
    monkeypatch.setattr(_model_files, "_CHUNK", 64 * 1024, raising=False)
    model = downloads / "golem.obj"
    model.write_bytes(b"v 0 0 0\n" + b"f 1 2 3 " * 30000 + b"\nmtllib " + b"a" * (200 * 1024) + b".mtl\nv 1 1 1\n")

    result = _load_script().main(**_request(model))

    assert result["error"] == "model_unreadable"
    assert painter.created == []


def test_a_directory_link_out_of_the_model_folder_does_not_bring_a_texture_in(
    monkeypatch, profile, downloads, tmp_path
):
    painter = Painter(monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.png").write_bytes(b"private")
    (downloads / "sub").symlink_to(outside, target_is_directory=True)
    image = downloads / "golem.png"
    image.write_bytes(b"golem")
    model = _glb(downloads / "golem.glb")
    textures = {"base_color": str(image), "normal": str(downloads / "sub" / "private.png")}

    result = _load_script().main(**_request(model, textures=textures))

    assert result["success"] is True
    assert [item["data"] for item in painter.resources] == [b"golem"]
    warning = result["context"]["warnings"][0]
    assert warning["code"] == "missing_textures" and "normal" in warning["message"]


def test_a_texture_link_inside_the_model_folder_is_read_from_its_target(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    (downloads / "maps").mkdir()
    image = downloads / "maps" / "golem.png"
    image.write_bytes(b"golem")
    (downloads / "alias.png").symlink_to(image)
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model, textures={"base_color": str(downloads / "alias.png")}))

    assert result["success"] is True
    assert [item["data"] for item in painter.resources] == [b"golem"]
    assert not os.path.islink(painter.resources[0]["path"])


@pytest.mark.parametrize("template", ["~\x00foo.spt", "relative.spt", 7])
def test_a_bad_template_path_is_a_structured_refusal(monkeypatch, profile, downloads, template):
    painter = Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model, template_path=template))

    assert result["success"] is False
    assert result["error"] == "invalid_arguments"
    assert painter.created == []


def test_a_template_must_be_a_painter_template_file_and_not_a_link(monkeypatch, profile, downloads, tmp_path):
    painter = Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")
    template = tmp_path / "pbr.spt"
    template.write_bytes(b"spt")
    other = tmp_path / "pbr.txt"
    other.write_bytes(b"spt")
    link = tmp_path / "linked.spt"
    link.symlink_to(template)

    for refused in (other, link):
        result = _load_script().main(**_request(model, template_path=str(refused)))
        assert result["error"] == "invalid_arguments", refused
    result = _load_script().main(**_request(model, template_path=str(template)))

    assert result["success"] is True
    assert painter.created[0][1]["template_file_path"] == str(template)


def test_a_dirty_open_project_offers_no_policy(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    painter.open, painter.dirty, painter.file_path = True, True, "/work/orb.spp"
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model))

    assert result["error"] == "project_already_open"
    assert result["context"]["extra"]["needs_action"]["details"]["allowed_policies"] == []


# ── waiting for Painter ───────────────────────────────────────────────────────


def test_an_open_dialog_is_reported_before_any_project_is_created(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    monkeypatch.setattr(scene_import, "_modal_dialog", lambda: "Configuration Issues", raising=False)
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model))

    assert result["success"] is False
    assert result["error"] == "import_failed"
    assert "Configuration Issues" in result["message"]
    assert painter.created == [] and painter.polls == 0


def test_the_mesh_load_keeps_the_whole_budget_when_textures_are_listed(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    painter.load_polls = 3
    # Less time left than the textures would take: the mesh still loads, the textures are a warning.
    monkeypatch.setattr(scene_import, "CALL_SECONDS", 0)
    model = _glb(downloads / "golem.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"png")

    result = _load_script().main(**_request(model, textures={"base_color": str(image)}))

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["CubeMat", "MonkeyMat"]
    assert [warning["code"] for warning in result["context"]["warnings"]] == ["material_fallback"]
    assert painter.polls == 4


def test_a_project_painter_closes_while_loading_ends_the_wait(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    painter.load_polls = 10**6
    monkeypatch.setattr(scene_import, "CALL_SECONDS", 1)
    edition = painter.project.is_in_edition_state

    def closes_on_the_third_poll():
        if painter.polls == 2:
            painter._close()
        return edition()

    painter.project.is_in_edition_state = closes_on_the_third_poll
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model))

    assert result["success"] is False
    assert result["error"] == "import_failed"
    assert "closed" in result["message"]
    assert painter.polls <= 4


def test_a_dialog_keeps_taking_input_while_the_mesh_loads(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    painter.load_polls = 4
    calls = []
    dialog = {"open": False}

    class QEventLoop:
        class ProcessEventsFlag:
            AllEvents = "all"
            ExcludeUserInputEvents = "no-input"

    class QCoreApplication:
        @staticmethod
        def processEvents(flags, _ms):
            calls.append(flags)
            # Painter shows a dialog while it loads; it closes again after two turns.
            dialog["open"] = len(calls) in (1, 2)

    class QApplication:
        @staticmethod
        def activeModalWidget():
            return SimpleNamespace(windowTitle=lambda: "Mesh import") if dialog["open"] else None

    monkeypatch.setattr(
        scene_import,
        "_qt",
        lambda: SimpleNamespace(QCoreApplication=QCoreApplication, QEventLoop=QEventLoop, QApplication=QApplication),
        raising=False,
    )
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model))

    assert result["success"] is True, result
    assert calls == ["no-input", "all", "all", "no-input"]


def test_painters_home_screen_is_not_a_dialog_that_blocks_the_import(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    calls = []

    class QEventLoop:
        class ProcessEventsFlag:
            AllEvents = "all"
            ExcludeUserInputEvents = "no-input"

    class QCoreApplication:
        @staticmethod
        def processEvents(flags, _ms):
            calls.append(flags)

    # Painter 12 opens its Home screen as an application-modal dialog after every start and
    # leaves it open; a new project opens behind it.
    home = SimpleNamespace(
        objectName=lambda: "WelcomeScreen",
        windowTitle=lambda: "Home screen",
        metaObject=lambda: SimpleNamespace(className=lambda: "Alg::WelcomeScreen"),
    )

    class QApplication:
        @staticmethod
        def activeModalWidget():
            return home

    monkeypatch.setattr(
        scene_import,
        "_qt",
        lambda: SimpleNamespace(QCoreApplication=QCoreApplication, QEventLoop=QEventLoop, QApplication=QApplication),
        raising=False,
    )
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model))

    assert result["success"] is True, result
    assert painter.created
    assert set(calls) == {"no-input"}


def test_textures_are_read_from_copies_that_outlive_the_download_folder(monkeypatch, profile, downloads, kept_textures):
    # Painter may read an imported image only after the import returns, and the caller
    # deletes its download folder then; the project must still be able to save its images.
    painter = Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")
    textures = {}
    for role in ("base_color", "normal"):
        image = downloads / f"golem_{role}.PNG"
        image.write_bytes(role.encode())
        textures[role] = str(image)

    result = _load_script().main(**_request(model, textures=textures))
    shutil.rmtree(downloads)

    assert result["success"] is True, result
    paths = {item["name"]: Path(item["path"]) for item in painter.resources}
    assert set(paths) == {"Stone Golem_base_color", "Stone Golem_normal"}
    for role in ("base_color", "normal"):
        copy = paths[f"Stone Golem_{role}"]
        assert copy.read_bytes() == role.encode()
        assert copy.suffix == ".png"
        assert Path(kept_textures) in copy.parents


def test_the_texture_copies_go_when_painter_quits(monkeypatch, profile, downloads, kept_textures):
    # Painter ends without running Python's atexit handlers; Qt's aboutToQuit still fires.
    painter = Painter(monkeypatch)
    on_quit = []

    class QCoreApplication:
        @staticmethod
        def instance():
            return SimpleNamespace(aboutToQuit=SimpleNamespace(connect=on_quit.append))

        @staticmethod
        def processEvents(_flags, _ms):
            pass

    class QEventLoop:
        class ProcessEventsFlag:
            AllEvents = "all"
            ExcludeUserInputEvents = "no-input"

    class QApplication:
        @staticmethod
        def activeModalWidget():
            return None

    monkeypatch.setattr(
        scene_import,
        "_qt",
        lambda: SimpleNamespace(QCoreApplication=QCoreApplication, QEventLoop=QEventLoop, QApplication=QApplication),
        raising=False,
    )
    model = _glb(downloads / "golem.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"golem")
    for _ in range(2):
        result = _load_script().main(**_request(model, textures={"base_color": str(image)}))
        assert result["success"] is True, result
        painter.open = False

    copies = [Path(item["path"]) for item in painter.resources]
    assert len(copies) == 2 and all(copy.is_file() for copy in copies)
    assert len(on_quit) == 1
    on_quit[0]()
    assert not any(copy.exists() for copy in copies)
    assert list(kept_textures.iterdir()) == []


def test_a_texture_that_cannot_be_copied_is_a_warning_and_the_project_stays(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"golem")

    def disk_full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(scene_import.shutil, "copyfile", disk_full, raising=False)

    result = _load_script().main(**_request(model, textures={"base_color": str(image)}))

    assert result["success"] is True, result
    assert painter.created and painter.closed == 0
    assert painter.resources == [] and painter.layers == []
    warning = result["context"]["warnings"][0]
    assert warning["code"] == "material_fallback" and "No space left" in warning["message"]


# ── code review follow-ups ────────────────────────────────────────────────────


def test_an_obj_material_library_of_any_name_is_checked(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_text("mtllib materials.lib\nv 0 0 0\n", encoding="utf-8")
    (downloads / "materials.lib").write_text("newmtl Stone\nmap_Kd //server/share/a.png\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_an_obj_with_old_mac_line_ends_is_checked(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_bytes(b"v 0 0 0\rmtllib //server/share/golem.mtl\rv 1 1 1\r")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_an_ascii_fbx_path_on_the_line_after_its_key_is_checked(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem.fbx"
    model.write_text('Texture: 1 {\n  FileName:\n  "\\\\server\\share\\a.png"\n}\n', encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


@pytest.mark.parametrize("written", ["textures/a.png", "textures\\a.png", "{folder}/textures/a.png"])
def test_an_fbx_path_through_a_link_to_a_share_is_refused(monkeypatch, profile, downloads, written):
    painter = Painter(monkeypatch)
    (downloads / "textures").symlink_to("//server/share")
    model = _binary_fbx(downloads / "golem.fbx", written.format(folder=downloads))

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_an_mtl_image_through_a_link_to_a_share_is_refused(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    (downloads / "textures").symlink_to("//server/share")
    model = downloads / "golem.obj"
    model.write_text("mtllib golem.mtl\nv 0 0 0\n", encoding="utf-8")
    (downloads / "golem.mtl").write_text("newmtl Stone\nmap_Kd textures/a.png\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_an_fbm_folder_linked_to_a_share_is_refused(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    # Painter writes the media an FBX embeds into <name>.fbm beside it.
    (downloads / "golem.fbm").symlink_to("//server/share")
    model = _binary_fbx(downloads / "golem.fbx")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []
