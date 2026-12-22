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
import uuid
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import jsonschema
import pytest
import yaml

from meshy_dcc_substance3d_painter import _scene_import_capability as capability
from meshy_dcc_substance3d_painter import scene_import

SKILL = Path(__file__).parent.parent / "src" / "meshy_dcc_substance3d_painter" / "skills" / "painter-project"


def _symlink(link: Path, target, directory: bool = False) -> None:
    """Make a symbolic link; skip where this account may not (Windows without the privilege)."""
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if os.name == "nt":
            pytest.skip(f"symbolic links are unavailable: {exc}")
        raise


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
        # Painter 12.0.2 and newer unwrap a model only when asked to.
        project.AutoUnwrapSettings = object
        # What project.close raises instead of closing, and whether Painter wrote that the mesh did not load.
        self.close_error = None
        self.load_error = b""
        self.log = None

        # What tells one project from another; None when Painter cannot say yet.
        self.uuid = None
        project.get_uuid = self._get_uuid
        project.last_imported_mesh_path = lambda: self.mesh
        self.mesh = None

        self.listeners = []
        event = ModuleType("substance_painter.event")
        event.ProjectAboutToClose = type("ProjectAboutToClose", (), {})
        event.DISPATCHER = SimpleNamespace(
            connect_strong=lambda kind, callback: self.listeners.append(callback),
            disconnect=lambda kind, callback: self.listeners.remove(callback),
        )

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
            ("event", event),
        ):
            setattr(package, name, module)
            monkeypatch.setitem(sys.modules, f"substance_painter.{name}", module)
        monkeypatch.setitem(sys.modules, "substance_painter", package)
        self.project = project

    def _create(self, mesh, **kwargs):
        self.created.append((mesh, kwargs))
        self.open = True
        self.dirty = True
        self.uuid = uuid.uuid4()
        self.mesh = mesh.replace("\\", "/")
        self.loading = self.load_polls
        self.texture_sets = list(self.next_sets)
        if self.load_error:
            with self.log.open("ab") as stream:
                stream.write(self.load_error)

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
        if self.close_error is not None:
            raise self.close_error
        self.announce_close()
        self.open = False
        self.texture_sets = []

    def _get_uuid(self):
        if self.uuid is None:
            raise ValueError("No project is opened")
        return self.uuid

    def the_user_opens_their_own(self, announced=True):
        """The user closes the new project and opens one of theirs."""
        if announced:
            self.announce_close()
        self.uuid = uuid.uuid4()
        self.mesh = "C:/Users/me/hero.fbx"
        self.loading = 0
        self.texture_sets = [FakeTextureSet("Hero")]

    def announce_close(self):
        for callback in list(self.listeners):
            callback(object())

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


# What a model needs for Painter to load it, in each format: a face with UV coordinates.
_MESHES = [{"primitives": [{"attributes": {"POSITION": 0, "TEXCOORD_0": 1}}]}]
_OBJ_MESH = "v 0 0 0\nvt 0 0\nf 1/1 1/1 1/1\n"
_FBX_MESH = "Geometry: 1 {\n  PolygonVertexIndex: *3 {\n  }\n  LayerElementUV: 0 {\n  }\n}\n"


def _glb(path: Path, document=None) -> Path:
    data = json.dumps(document or {"asset": {"version": "2.0"}, "meshes": _MESHES}).encode()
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
        model.write_text(_OBJ_MESH if suffix == ".obj" else _FBX_MESH)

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
    assert "still loading the model" in result["message"]
    # The project Painter is still loading blocks the next import: the message says how to clear it.
    assert "close it in Painter" in result["message"] and "restart Painter" in result["message"]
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
        raise ProjectError("Failed to load mesh /Users/alice/private.fbx")

    painter.project.create = refuse
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model, animation=True))

    assert result["_meta"] == {"dcc.error": {"type": "ProjectError"}}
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
    _symlink(link, outside)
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
    model = _glb(
        downloads / "golem.glb", {"asset": {"version": "2.0"}, "meshes": _MESHES, "images": [{"bufferView": 0}]}
    )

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


def _fbx_node(at: int, name: bytes, *children, faces=None, version: int = 7400) -> bytes:
    """A binary FBX node at offset *at*: *children* are (name, *children) tuples; *faces* its int array's length."""
    record = struct.Struct("<QQQB" if version >= 7500 else "<IIIB")
    values = b"" if faces is None else b"i" + struct.pack("<III", faces, 0, 4 * faces) + b"\0" * 4 * faces
    body = b""
    for child in children:
        inner = at + record.size + len(name) + len(values) + len(body)
        if child[0] == b"PolygonVertexIndex":
            body += _fbx_node(inner, child[0], faces=child[1], version=version)
        else:
            body += _fbx_node(inner, *child, version=version)
    if children:
        body += b"\0" * record.size
    end = at + record.size + len(name) + len(values) + len(body)
    return record.pack(end, int(faces is not None), len(values), len(name)) + name + values + body


_FACES, _UV = (b"PolygonVertexIndex", 3), (b"LayerElementUV",)


def _fbx_objects(*objects, version: int = 7400) -> bytes:
    """A binary FBX whose Objects node holds *objects*."""
    data = _FBX_MAGIC + struct.pack("<I", version)
    data += _fbx_node(len(data), b"Objects", *objects, version=version)
    return data + b"\0" * (25 if version >= 7500 else 13)


def _binary_fbx(path: Path, *names: str) -> Path:
    """A binary FBX 7.4 with one FileName node per name."""
    data = bytearray(_FBX_MAGIC + struct.pack("<I", 7400))
    for name in names:
        value = name.encode("utf-8")
        prop = b"S" + struct.pack("<I", len(value)) + value
        key = b"FileName"
        end = len(data) + 13 + len(key) + len(prop)
        data += struct.pack("<IIIB", end, 1, len(prop), len(key)) + key + prop
    data += _fbx_node(len(data), b"Objects", (b"Geometry", _FACES, _UV))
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
    _symlink(downloads / "sub", outside, directory=True)
    model = _glb(downloads / "golem.glb", {"asset": {"version": "2.0"}, "buffers": [{"uri": "sub/data.bin"}]})

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_a_glb_with_a_buffer_beside_it_is_imported(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    (downloads / "golem.bin").write_bytes(b"bin")
    model = _glb(
        downloads / "golem.glb", {"asset": {"version": "2.0"}, "meshes": _MESHES, "buffers": [{"uri": "golem.bin"}]}
    )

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
    _symlink(downloads / "golem.mtl", outside)
    model = downloads / "golem.obj"
    model.write_text("mtllib golem.mtl\nv 0 0 0\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_an_obj_with_local_materials_is_imported(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_text("mtllib golem.mtl\r\nusemtl Stone\r\n" + _OBJ_MESH, encoding="utf-8")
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
    _symlink(downloads / "sub", outside, directory=True)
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
    _symlink(downloads / "alias.png", image)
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
    _symlink(link, template)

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
    _symlink(downloads / "textures", "//server/share")
    model = _binary_fbx(downloads / "golem.fbx", written.format(folder=downloads))

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_an_mtl_image_through_a_link_to_a_share_is_refused(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    _symlink(downloads / "textures", "//server/share")
    model = downloads / "golem.obj"
    model.write_text("mtllib golem.mtl\nv 0 0 0\n", encoding="utf-8")
    (downloads / "golem.mtl").write_text("newmtl Stone\nmap_Kd textures/a.png\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_an_fbm_folder_linked_to_a_share_is_refused(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    # Painter writes the media an FBX embeds into <name>.fbm beside it.
    _symlink(downloads / "golem.fbm", "//server/share")
    model = _binary_fbx(downloads / "golem.fbx")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


# ── qa follow-ups ─────────────────────────────────────────────────────────────


def _glb_bytes(document, binary: bytes = b"", length=None) -> bytes:
    """A GLB with a JSON chunk (*document*, or raw JSON text) and, given *binary*, a BIN chunk."""
    data = (document if isinstance(document, str) else json.dumps(document)).encode()
    data += b" " * (-len(data) % 4)
    body = struct.pack("<II", len(data), 0x4E4F534A) + data
    if binary:
        body += struct.pack("<II", len(binary), 0x004E4942) + binary
    return struct.pack("<4sII", b"glTF", 2, 12 + len(body) if length is None else length) + body


def _cut(content: bytes, size: int, header: bool = False) -> bytes:
    """*content* cut to *size* bytes; with *header*, the GLB header gives the new size too."""
    content = content[:size]
    return content[:8] + struct.pack("<I", size) + content[12:] if header else content


def _record_readlink(monkeypatch):
    """os.readlink, recorded; a path under /net is never read (that would ask the network)."""
    seen = []
    real = os.readlink

    def readlink(path, *args, **kwargs):
        seen.append(str(path))
        if str(path).replace("\\", "/").lower().startswith(("/net", "/network")):
            raise OSError(22, "not read in a test")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "readlink", readlink)
    return seen


_DOCUMENT = {"meshes": _MESHES, "asset": {"version": "2.0"}, "buffers": [{"byteLength": 64}]}
_WHOLE = _glb_bytes(_DOCUMENT, b"\0" * 64)


@pytest.mark.parametrize(
    "content",
    [
        # The binary chunk cut short; the header still gives the whole length.
        _cut(_WHOLE, len(_WHOLE) - 40),
        # The header gives a length that does not even hold the JSON chunk.
        _glb_bytes(_DOCUMENT, b"\0" * 64, length=24),
        # The header was rewritten to the cut size, but the binary chunk still runs past it.
        _cut(_WHOLE, len(_WHOLE) - 40, header=True),
    ],
    ids=["binary-cut", "short-header", "chunk-past-end"],
)
def test_a_glb_cut_short_is_refused_before_painter_opens_it(monkeypatch, profile, downloads, content):
    painter = Painter(monkeypatch)
    model = downloads / "golem.glb"
    model.write_bytes(content)

    result = _load_script().main(**_request(model))

    assert result["error"] == "model_unreadable", result
    assert painter.created == []


def test_a_whole_glb_with_a_binary_chunk_is_imported(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem.glb"
    model.write_bytes(_WHOLE)

    result = _load_script().main(**_request(model))

    assert result["success"] is True, result
    assert len(painter.created) == 1


@pytest.mark.parametrize(
    "text",
    [
        '{"asset":{"version":"2.0"},"images":[{"uri":"//server/share/a.png"}],"images":[]}',
        '{"asset":{"version":"2.0"},"images":[{"uri":"//server/share/a.png","uri":"a.png"}]}',
        '{"asset":{"version":"2.0"},"buffers":[{"uri":"../hidden.bin"}],"buffers":[]}',
    ],
)
def test_a_glb_giving_a_key_twice_is_refused(monkeypatch, profile, downloads, text):
    # Readers differ on which of the two counts; Python's json keeps the last.
    painter = Painter(monkeypatch)
    model = downloads / "golem.glb"
    model.write_bytes(_glb_bytes(text))

    result = _load_script().main(**_request(model))

    assert result["error"] == "model_unreadable", result
    assert painter.created == []


def test_a_listed_texture_below_a_linked_folder_elsewhere_is_left_out(monkeypatch, profile, downloads, tmp_path):
    painter = Painter(monkeypatch)
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "hidden.png").write_bytes(b"hidden")
    maps = tmp_path / "maps"
    maps.mkdir()
    _symlink(maps / "mj", hidden, directory=True)
    image = downloads / "golem.png"
    image.write_bytes(b"golem")
    model = _glb(downloads / "golem.glb")
    textures = {"base_color": str(image), "normal": str(maps / "mj" / "hidden.png")}

    result = _load_script().main(**_request(model, textures=textures))

    assert result["success"] is True, result
    assert [item["data"] for item in painter.resources] == [b"golem"]
    warning = result["context"]["warnings"][0]
    assert warning["code"] == "missing_textures" and "normal" in warning["message"]


def test_a_model_folder_named_through_a_link_keeps_a_linked_texture_out(monkeypatch, profile, downloads, tmp_path):
    # The same folder under two names, as /tmp and /private/tmp on macOS or \\?\C:\ and C:\ on Windows.
    painter = Painter(monkeypatch)
    alias = tmp_path / "alias"
    _symlink(alias, downloads, directory=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.png").write_bytes(b"private")
    _symlink(downloads / "sub", outside, directory=True)
    (downloads / "golem.png").write_bytes(b"golem")
    model = _glb(downloads / "golem.glb")
    textures = {
        "base_color": str(alias / "golem.png"),
        "normal": str(downloads / "sub" / "private.png"),
        "roughness": str(alias / "sub" / "private.png"),
    }

    for given in (alias / "golem.glb", model):
        painter.resources.clear()
        painter.open = False
        result = _load_script().main(**_request(given, textures=textures))
        assert result["success"] is True, result
        assert [item["data"] for item in painter.resources] == [b"golem"], given
        message = result["context"]["warnings"][0]["message"]
        assert "normal" in message and "roughness" in message


def test_a_model_folder_named_in_another_case_keeps_a_linked_texture_out(monkeypatch, profile, downloads, tmp_path):
    painter = Painter(monkeypatch)
    upper = downloads.parent / downloads.name.upper()
    if not upper.is_dir():
        pytest.skip("this file system tells upper and lower case apart")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.png").write_bytes(b"private")
    _symlink(downloads / "sub", outside, directory=True)
    _glb(downloads / "golem.glb")

    result = _load_script().main(
        **_request(upper / "golem.glb", textures={"normal": str(downloads / "sub" / "private.png")})
    )

    assert result["success"] is True, result
    assert painter.resources == []


def test_a_template_below_a_linked_folder_is_refused(monkeypatch, profile, downloads, tmp_path):
    painter = Painter(monkeypatch)
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "pbr.spt").write_bytes(b"spt")
    _symlink(tmp_path / "mj", hidden, directory=True)
    model = _glb(downloads / "golem.glb")

    result = _load_script().main(**_request(model, template_path=str(tmp_path / "mj" / "pbr.spt")))

    assert result["error"] == "invalid_arguments"
    assert painter.created == []


@pytest.mark.parametrize(
    "name",
    ["\\??\\UNC\\server\\share\\a.png", "/??/UNC/server/share/a.png", "\\??\\GLOBALROOT\\Device\\Mup\\server\\a.png"],
)
def test_an_nt_path_is_refused_before_anything_reads_it(monkeypatch, profile, downloads, name):
    painter = Painter(monkeypatch)
    seen = _record_readlink(monkeypatch)
    model = _binary_fbx(downloads / "golem.fbx", name)

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []
    assert not any("server" in path for path in seen)


_NOT_ON_WINDOWS = pytest.mark.skipif(os.name == "nt", reason="the automounted /net is a macOS and Linux folder")


@pytest.mark.parametrize(
    "path",
    [
        "\\??\\UNC\\server\\share\\a.png",
        "\\??\\C:\\textures\\a.png",
        "/??/UNC/server/share/a.png",
        pytest.param("/net/server/share/a.png", marks=_NOT_ON_WINDOWS),
        pytest.param("/Network/Servers/server/a.png", marks=_NOT_ON_WINDOWS),
        pytest.param("/NET/server/a.png", marks=_NOT_ON_WINDOWS),
        pytest.param("/./net/server/a.png", marks=_NOT_ON_WINDOWS),
        pytest.param("/Users/../net/server/a.png", marks=_NOT_ON_WINDOWS),
        pytest.param("//net/server/a.png", marks=_NOT_ON_WINDOWS),
    ],
)
def test_nt_and_automounted_paths_are_network_paths(path):
    from meshy_dcc_substance3d_painter import _model_files

    assert _model_files.network_path(path)


@pytest.mark.parametrize("path", ["\\\\?\\C:\\models\\a.png", "/Users/me/net/a.png", "/network-drive/a.png", "/netx"])
def test_local_paths_that_look_alike_are_not_network_paths(path):
    from meshy_dcc_substance3d_painter import _model_files

    assert not _model_files.network_path(path)


@_NOT_ON_WINDOWS
@pytest.mark.parametrize(
    ("target", "written"), [("/net/server/share", "textures/a.png"), ("/", "textures/net/server/a.png")]
)
def test_a_link_into_an_automounted_folder_is_never_followed(monkeypatch, profile, downloads, target, written):
    painter = Painter(monkeypatch)
    _symlink(downloads / "textures", target, directory=True)
    seen = _record_readlink(monkeypatch)
    model = _binary_fbx(downloads / "golem.fbx", written)

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []
    assert not any(path.lower().startswith("/net") for path in seen)


def test_an_mtl_map_continued_on_the_next_line_is_checked(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_text("mtllib golem.mtl\nv 0 0 0\n", encoding="utf-8")
    (downloads / "golem.mtl").write_text("newmtl Stone\nmap_Kd \\\n\\\\server\\share\\a.png\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_an_mtllib_after_a_long_run_of_spaces_across_pieces_is_checked(monkeypatch, profile, downloads):
    from meshy_dcc_substance3d_painter import _model_files

    painter = Painter(monkeypatch)
    monkeypatch.setattr(_model_files, "_CHUNK", 64 * 1024, raising=False)
    model = downloads / "golem.obj"
    model.write_bytes(b"v 0 0 0\n" + b" " * (200 * 1024) + b"mtllib //server/share/golem.mtl\nv 1 1 1\n")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_an_mtl_map_name_with_spaces_after_its_options_is_checked(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    _symlink(downloads / "my link", "//server/share", directory=True)
    model = downloads / "golem.obj"
    model.write_text("mtllib golem.mtl\nv 0 0 0\n", encoding="utf-8")
    (downloads / "golem.mtl").write_text("newmtl Stone\nmap_Kd -s 1 1 1 my link/a.png\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_a_model_that_cannot_be_read_names_no_local_folder(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")
    model.chmod(0)
    try:
        if os.access(model, os.R_OK):
            pytest.skip("this account reads the file anyway")
        result = _load_script().main(**_request(model))
    finally:
        model.chmod(0o644)

    assert result["error"] == "model_unreadable"
    assert "golem.glb" in result["message"]
    assert str(downloads) not in repr(result)
    assert painter.created == []


def test_a_model_path_with_a_nul_byte_is_not_echoed(monkeypatch, profile, downloads):
    Painter(monkeypatch)

    result = _load_script().main(**_request(downloads / "golem\x00.glb"))

    assert result["error"] == "file_not_found"
    assert "\x00" not in result["message"] and "\x00" not in result["context"]["error_message"]


def test_a_painter_error_naming_the_model_path_names_only_the_file(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")

    def create(mesh, **_kwargs):
        raise RuntimeError(f"Could not load {mesh}")

    painter.project.create = create

    result = _load_script().main(**_request(model))

    assert result["error"] == "import_failed"
    assert "golem.glb" in result["message"]
    assert str(downloads) not in repr(result)


def test_a_texture_copy_error_names_no_local_folder(monkeypatch, profile, downloads):
    Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"golem")

    def denied(source, destination, *_args, **_kwargs):
        raise PermissionError(13, "Permission denied", str(destination))

    monkeypatch.setattr(scene_import.shutil, "copyfile", denied, raising=False)

    result = _load_script().main(**_request(model, textures={"base_color": str(image)}))

    message = result["context"]["warnings"][0]["message"]
    assert "Permission denied" in message
    assert "meshy-dcc-painter-textures" not in message and str(downloads) not in message


def test_an_ascii_fbx_with_old_mac_line_ends_is_read_line_by_line(monkeypatch, profile, downloads):
    Painter(monkeypatch)
    model = downloads / "golem.fbx"
    head = b"; FBX 7.4.0 project file\r" + b"; padding line\r" * 2000
    model.write_bytes(head + _FBX_MESH.encode() + b'Texture: 1 {\r\tFileName: "C:\\\\work\\\\a.png"\r}\r')

    assert _load_script().main(**_request(model))["success"] is True
    model.write_bytes(head + b'Texture: 1 {\r\tFileName: "\\\\\\\\server\\\\share\\\\a.png"\r}\r')
    assert _load_script().main(**_request(model))["error"] == "external_reference"


@pytest.mark.parametrize(
    "line",
    [
        '; FileName: "https://host/a.png"',
        '\t; RelativeFilename:\n\t"https://host/a.png"',
        'Original|FileName: "https://host/a.png"',
        '\tP: "Original|FileName", "KString", "", "", "https://host/a.png"',
    ],
)
def test_a_url_in_an_fbx_comment_or_original_file_name_is_not_a_texture_path(monkeypatch, profile, downloads, line):
    painter = Painter(monkeypatch)
    model = downloads / "golem.fbx"
    model.write_text(f"; FBX 7.4.0 project file\nObjects:  {{\n{line}\n}}\n{_FBX_MESH}", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["success"] is True, result
    assert len(painter.created) == 1


def test_a_comment_between_an_fbx_key_and_its_path_does_not_hide_the_path(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem.fbx"
    model.write_text('Texture: 1 {\n  FileName: ; the texture\n  "\\\\server\\share\\a.png"\n}\n', encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


@pytest.mark.parametrize(
    "line",
    [
        '\tP: "Path", "KString", "XRefUrl", "", "\\\\server\\share\\t.png"',
        '\tP: "Path", "KString", "XRefUrl", "",\n\t\t"\\\\server\\share\\t.png"',
        '\tP: "RelPath", "charptr", "",\n\t\t"\\\\server\\share\\t.png"',
    ],
)
def test_an_fbx_property_path_on_its_line_or_the_next_is_checked(monkeypatch, profile, downloads, line):
    painter = Painter(monkeypatch)
    model = downloads / "golem.fbx"
    model.write_text(f"; FBX 7.4.0 project file\nObjects:  {{\n{line}\n}}\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference"
    assert painter.created == []


def test_an_error_quoting_a_path_in_another_spelling_names_only_the_file():
    from meshy_dcc_substance3d_painter import _model_files

    error = RuntimeError("Could not load C:\\Users\\me\\dl\\chair.glb from C:/Users/me/dl\x00")

    said = _model_files.reason(error, "\\\\?\\C:\\Users\\me\\dl\\chair.glb", "\\\\?\\C:\\Users\\me\\dl")

    assert said == "Could not load chair.glb from dl"


@pytest.mark.skipif(os.name != "nt", reason="how Windows writes where a junction leads")
@pytest.mark.parametrize(
    ("target", "network"),
    [
        ("\\\\?\\C:\\Windows", False),
        ("\\??\\C:\\Windows", False),
        ("\\\\?\\UNC\\server\\share", True),
        ("\\\\?\\Volume{12345678-0000-0000-0000-000000000000}\\data", True),
    ],
)
def test_a_junction_is_followed_only_to_a_local_drive(monkeypatch, target, network):
    from meshy_dcc_substance3d_painter import _model_files

    link = "C:\\meshy-test-link"
    monkeypatch.setattr(
        _model_files.os, "readlink", lambda path, *a, **k: target if str(path) == link else _no_link(path)
    )

    assert _model_files.link_reaches_network(link + "\\a.png") is network


def _no_link(path):
    raise OSError(22, "not a link")


def test_textures_that_reach_only_some_texture_sets_say_how_many(monkeypatch, profile, downloads):
    Painter(monkeypatch)
    layerstack = sys.modules["substance_painter.layerstack"]
    insert = layerstack.insert_fill
    calls = []

    def insert_fill(stack):
        calls.append(stack)
        if len(calls) > 1:
            raise RuntimeError("the stack is locked")
        return insert(stack)

    monkeypatch.setattr(layerstack, "insert_fill", insert_fill)
    model = _glb(downloads / "golem.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"png")

    result = _load_script().main(**_request(model, textures={"base_color": str(image)}))

    assert result["success"] is True, result
    assert len(result["context"]["extra"]["layers"]) == 1
    message = result["context"]["warnings"][0]["message"]
    assert "reached only 1 texture set stack" in message and "the stack is locked" in message


# ── more preflight cases ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "library",
    [
        # A comment or a colour ending in a backslash: a reader that takes each line as it is reads the map.
        "newmtl Stone\n# \\\nmap_Kd \\\\server\\share\\a.png\n",
        "newmtl Stone\nKd 1 1 1 \\\nmap_Kd \\\\server\\share\\a.png\n",
        "newmtl Stone\r\n# note \\\r\nmap_Kd \\\\server\\share\\a.png\r\n",
        # A reader that joins the lines with nothing between reads //server/share/a.png.
        "newmtl Stone\nmap_Kd /\\\n/server/share/a.png\n",
        # One that takes the comment as it is but carries the map on to the next line.
        "newmtl Stone\n# \\\nmap_Kd \\\n\\\\server\\share\\a.png\n",
        "newmtl Stone\nKd 1 1 1 \\\nmap_Kd -s 1 1 1 \\\n\\\\server\\share\\a.png\n",
        # The statement name itself split across lines.
        "newmtl Stone\nmap_\\\nKd \\\\server\\share\\a.png\n",
    ],
    ids=[
        "comment",
        "colour",
        "comment-crlf",
        "joined-without-space",
        "comment-then-map",
        "colour-then-map",
        "split-name",
    ],
)
def test_an_mtl_map_is_checked_however_its_line_ends_are_read(monkeypatch, profile, downloads, library):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_text("mtllib golem.mtl\nv 0 0 0\n", encoding="utf-8")
    (downloads / "golem.mtl").write_bytes(library.encode())

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference", result
    assert painter.created == []


def test_an_mtl_with_continued_lines_and_local_maps_is_imported(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_text("mtllib golem.mtl\n" + _OBJ_MESH, encoding="utf-8")
    (downloads / "golem.mtl").write_text(
        "newmtl Stone\n# a note \\\nmap_Kd golem.png\nKd 1 1 1 \\\n  0.5\nmap_Bump -bm 1 \\\n golem_n.png\n",
        encoding="utf-8",
    )

    result = _load_script().main(**_request(model))

    assert result["success"] is True, result
    assert len(painter.created) == 1


def test_a_statement_carried_over_too_many_lines_is_refused(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_text("mtllib golem.mtl\nv 0 0 0\n", encoding="utf-8")
    (downloads / "golem.mtl").write_text("newmtl Stone\nmap_Kd \\\n" + " \\\n" * 100 + "golem.png\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "model_unreadable", result
    assert painter.created == []


@pytest.mark.parametrize(
    "obj",
    [
        # A reader that joins with a space reads two libraries: golem.mtl and evil.mtl.
        b"mtllib golem.mtl\\\nevil.mtl\nv 0 0 0\n",
        # One that joins with nothing reads evil.mtl.
        b"mtllib ev\\\nil.mtl\nv 0 0 0\n",
        b"mtl\\\nlib evil.mtl\nv 0 0 0\n",
        # One that takes the vertex as it is but carries mtllib on.
        b"v 0 0 0 \\\nmtllib ev\\\nil.mtl\nv 1 1 1\n",
        b"# \\\r\nmtllib\\\r\n evil.mtl\r\n",
    ],
    ids=["space", "nothing", "split-keyword", "vertex-then-mtllib", "comment-crlf"],
)
def test_an_mtllib_continued_on_the_next_line_is_checked(monkeypatch, profile, downloads, obj):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_bytes(obj)
    (downloads / "golem.mtl").write_text("newmtl Stone\nmap_Kd golem.png\n", encoding="utf-8")
    (downloads / "evil.mtl").write_text("newmtl Stone\nmap_Kd //server/share/a.png\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference", result
    assert painter.created == []


def test_an_mtllib_continued_across_pieces_is_checked(monkeypatch, profile, downloads):
    from meshy_dcc_substance3d_painter import _model_files

    painter = Painter(monkeypatch)
    monkeypatch.setattr(_model_files, "_CHUNK", 64, raising=False)
    model = downloads / "golem.obj"
    model.write_bytes(b"v 0 0 0\n" * 7 + b"mtllib ev\\\nil.mtl\nv 1 1 1\n" + b"v 2 2 2\n" * 20)
    (downloads / "evil.mtl").write_text("newmtl Stone\nmap_Kd //server/share/a.png\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference", result
    assert painter.created == []


@pytest.mark.parametrize("split", [1, 2, 3, 4, 5])
def test_an_mtllib_parted_right_at_the_end_of_a_piece_is_checked(monkeypatch, profile, downloads, split):
    from meshy_dcc_substance3d_painter import _model_files

    painter = Painter(monkeypatch)
    monkeypatch.setattr(_model_files, "_CHUNK", 64, raising=False)
    head = b"mtllib"[:split] + b"\\\n"
    padding = b"v 0 0 0\n" * 6
    padding += b"v" + b" " * (64 - len(padding) - len(head) - 3) + b"0\n"
    model = downloads / "golem.obj"
    # The first piece ends right after the backslash that parts mtllib.
    model.write_bytes(padding + head + b"mtllib"[split:] + b" evil.mtl\nv 1 1 1\n")
    assert len(padding + head) == 64
    (downloads / "evil.mtl").write_text("newmtl Stone\nmap_Kd //server/share/a.png\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference", result
    assert painter.created == []


@pytest.mark.parametrize(
    "obj",
    [
        b"mtllib \\\ngolem.mtl\nv 0 0 0\n",
        b"mtllib\t\\\r\n golem.mtl\r\nv 0 0 0\r\n",
        b"mtllib golem.mtl \\\nv 0 0 0\n",
        b"mtllib golem.mtl \\",
    ],
    ids=["name-on-the-next-line", "crlf", "backslash-after-the-name", "backslash-at-the-end"],
)
def test_an_mtllib_carried_on_by_a_lone_backslash_is_imported(monkeypatch, profile, downloads, obj):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_bytes(_OBJ_MESH.encode() + obj)
    (downloads / "golem.mtl").write_text("newmtl Stone\nmap_Kd \\\ngolem.png\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["success"] is True, result
    assert len(painter.created) == 1


@pytest.mark.parametrize("name", [b"../evil.mtl", b"//server/share/evil.mtl", b"evil.mtl"])
def test_an_mtllib_carried_on_by_a_lone_backslash_is_still_checked(monkeypatch, profile, downloads, name):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_bytes(b"mtllib \\\n" + name + b"\nv 0 0 0\n")
    (downloads / "evil.mtl").write_text("newmtl Stone\nmap_Kd //server/share/a.png\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "external_reference", result
    assert painter.created == []


def test_an_obj_with_a_few_hundred_carried_mtllib_lines_is_imported(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_bytes(b"".join(b"mtllib a%d.mtl\\\n b%d.mtl\n" % (n, n) for n in range(300)) + _OBJ_MESH.encode())

    result = _load_script().main(**_request(model))

    assert result["success"] is True, result
    assert len(painter.created) == 1


def test_an_obj_with_continued_faces_is_imported(monkeypatch, profile, downloads):
    from meshy_dcc_substance3d_painter import _model_files

    painter = Painter(monkeypatch)
    monkeypatch.setattr(_model_files, "_CHUNK", 64, raising=False)
    model = downloads / "golem.obj"
    model.write_bytes(b"mtllib golem.mtl\n" + _OBJ_MESH.encode() + b"v 0 0 0\n" * 3 + b"f 1 2 \\\n 3\n" * 40)
    (downloads / "golem.mtl").write_text("newmtl Stone\nmap_Kd golem.png\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["success"] is True, result
    assert len(painter.created) == 1


_FAR = "\n" * 9000


@pytest.mark.parametrize(
    "line",
    [
        f'\tP: "Path", "KString", "XRefUrl", "",{_FAR}"\\\\server\\share\\a.png"',
        f'\tP: "Path", "KString", "XRefUrl",{_FAR}"", "\\\\server\\share\\a.png"',
        f'\tP: "Path", "KString", "XRefUrl"{_FAR}, "", "\\\\server\\share\\a.png"',
        f'\tP: "RelPath", "charptr", "",{_FAR}"\\\\server\\share\\a.png"',
        f'\tP: "RelPath", "charptr"{_FAR}, "", "\\\\server\\share\\a.png"',
        f'\tFileName{_FAR}: "\\\\server\\share\\a.png"',
        f'\tRelativeFilename{_FAR}: "\\\\server\\share\\a.png"',
        f'\tFilename:{_FAR}"\\\\server\\share\\a.png"',
        "\tFileName:" + "\n; padding" * 1200 + '\n"\\\\server\\share\\a.png"',
    ],
    ids=[
        "xrefurl-value",
        "xrefurl-flag",
        "xrefurl-comma",
        "charptr-value",
        "charptr-comma",
        "filename-colon",
        "relativefilename-colon",
        "filename-value",
        "filename-comments",
    ],
)
def test_an_fbx_path_too_far_from_its_key_to_read_is_refused(monkeypatch, profile, downloads, line):
    painter = Painter(monkeypatch)
    model = downloads / "golem.fbx"
    model.write_text(f"; FBX 7.4.0 project file\nObjects:  {{\n{line}\n}}\n", encoding="utf-8")

    result = _load_script().main(**_request(model))

    assert result["error"] == "model_unreadable", result
    assert painter.created == []


@pytest.mark.parametrize("trailing", [1, 4, 7])
def test_a_glb_with_a_few_bytes_after_its_last_chunk_is_refused(monkeypatch, profile, downloads, trailing):
    # The header's length takes them in, so they are a chunk cut short, not padding after the file.
    painter = Painter(monkeypatch)
    whole = _glb_bytes({"asset": {"version": "2.0"}})
    model = downloads / "golem.glb"
    model.write_bytes(whole[:8] + struct.pack("<I", len(whole) + trailing) + whole[12:] + b"\0" * trailing)

    result = _load_script().main(**_request(model))

    assert result["error"] == "model_unreadable", result
    assert painter.created == []


def _simulated_root(monkeypatch, links, aliases=()):
    """through_link on paths of the given flavour, with *links* the only links, and *aliases* the root folders
    the system keeps as links."""
    from pathlib import PurePosixPath, PureWindowsPath

    from meshy_dcc_substance3d_painter import _model_files

    flavour = PureWindowsPath if any(":" in link for link in links) else PurePosixPath
    monkeypatch.setattr(_model_files, "Path", flavour)
    monkeypatch.setattr(_model_files, "local_form", lambda text: text)
    monkeypatch.setattr(_model_files, "is_link", lambda path: str(path) in links)
    monkeypatch.setattr(_model_files, "_ROOT_ALIASES", frozenset(aliases), raising=False)
    return lambda text: _model_files.through_link(flavour(text))


@pytest.mark.parametrize(
    ("path", "links"),
    [
        # A junction right below a drive: a user may make one there.
        ("C:\\junc\\a.png", {"C:\\junc"}),
        ("D:\\junc\\maps\\a.spt", {"D:\\junc"}),
        # A link that is itself the file, right below the root.
        ("C:\\evil.png", {"C:\\evil.png"}),
        ("/evil.spt", {"/evil.spt"}),
        # A folder right below the root that the system does not keep as a link.
        ("/junc/a.png", {"/junc"}),
    ],
)
def test_a_link_right_below_the_root_counts(monkeypatch, path, links):
    through_link = _simulated_root(monkeypatch, links, aliases=("tmp", "var", "etc"))

    assert through_link(path) is True


@pytest.mark.parametrize("path", ["/tmp/a.png", "/var/folders/x/a.png", "/private/var/a.png", "/TMP/a.png"])
def test_the_system_folders_macos_keeps_as_links_do_not_count(monkeypatch, path):
    through_link = _simulated_root(monkeypatch, {"/tmp", "/var", "/etc", "/TMP"}, aliases=("tmp", "var", "etc"))

    assert through_link(path) is False


def test_a_system_folder_link_counts_where_the_system_keeps_none(monkeypatch):
    through_link = _simulated_root(monkeypatch, {"/tmp"}, aliases=())

    assert through_link("/tmp/a.png") is True


def test_the_system_folder_itself_still_counts_as_the_file(monkeypatch):
    through_link = _simulated_root(monkeypatch, {"/tmp"}, aliases=("tmp", "var", "etc"))

    assert through_link("/tmp") is True


@pytest.mark.skipif(sys.platform != "darwin", reason="the root folders macOS keeps as links into /private")
def test_macos_temporary_folders_are_not_links_on_the_way():
    from meshy_dcc_substance3d_painter import _model_files

    assert _model_files.through_link(Path("/tmp/meshy-dcc-no-such-file.png")) is False
    assert _model_files.through_link(Path("/var/folders/meshy-dcc-no-such-file.png")) is False


def test_a_painter_error_naming_a_texture_copy_names_only_the_file(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"png")

    def refuse(path, *_args, **_kwargs):
        raise RuntimeError(f"Could not import {path} (from {Path(path).parent})")

    sys.modules["substance_painter.resource"].import_project_resource = refuse

    result = _load_script().main(**_request(model, textures={"base_color": str(image)}))

    assert result["success"] is True, result
    assert painter.layers == []
    message = result["context"]["warnings"][0]["message"]
    assert "base_color.png" in message
    assert "meshy-dcc-painter-textures" not in message and os.sep + "base_color" not in message


# Windows file names cannot hold control characters, so these models cannot exist there.
_CONTROL_NAMES = pytest.mark.skipif(os.name == "nt", reason="Windows file names cannot hold control characters")


@_CONTROL_NAMES
def test_control_characters_in_a_model_name_are_not_echoed(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem\x1b[31m\x07.glb"
    model.write_bytes(b"glTF")

    result = _load_script().main(**_request(model))

    assert result["error"] == "model_unreadable", result
    for text in (result["message"], result["context"]["error_message"]):
        assert "golem" in text
        assert not any(ord(character) < 0x20 or character == "\x7f" for character in text), text
    assert painter.created == []


@_CONTROL_NAMES
def test_control_characters_in_a_model_name_leave_the_warnings_and_the_layer_name(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = _glb(downloads / "golem\x1b[31m.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"png")
    request = _request(model, display_name="", textures={"base_color": str(image), "sheen": str(image)})
    request["descriptor"]["asset_id"] = "\x1b"

    result = _load_script().main(**request, placement={"translate": [1, 0, 0]})

    assert result["success"] is True, result
    context = result["context"]
    shown = [warning["message"] for warning in context["warnings"]] + [layer.name for layer in painter.layers]
    shown += [layer["layer"] for layer in context["extra"]["layers"]] + [Path(context["extra"]["project_path"]).name]
    assert any("golem" in text for text in shown), shown
    assert not any("\x1b" in text for text in shown), shown


def test_a_long_line_of_mtllib_words_is_read_once(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = downloads / "golem.obj"
    # Read once per line, not once per word: this took seconds when each word was looked at to the line's end.
    model.write_bytes(b"mtllib" * 40_000 + b"\n\\\n" + _OBJ_MESH.encode())

    started = time.monotonic()
    result = _load_script().main(**_request(model))

    assert result["success"] is True, result
    assert time.monotonic() - started < 2
    assert len(painter.created) == 1


def test_a_texture_copy_error_quoting_the_copy_names_only_the_file(monkeypatch, profile, downloads, kept_textures):
    Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"png")

    def same(source, destination, *_args, **_kwargs):
        raise shutil.SameFileError(f"{source!r} and {destination!r} are the same file")

    monkeypatch.setattr(scene_import.shutil, "copyfile", same, raising=False)

    result = _load_script().main(**_request(model, textures={"base_color": str(image)}))

    message = result["context"]["warnings"][0]["message"]
    assert "base_color.png" in message
    assert "meshy-dcc-painter-textures" not in message and str(downloads) not in message
    # Nothing is left of the copy that failed.
    assert [path for path in kept_textures.rglob("*") if path.is_file()] == []


@pytest.mark.parametrize(
    "folder",
    [
        "C:\\Users\\me\\AppData\\Local\\Temp\\meshy-dcc-copy",
        "\\\\?\\C:\\Temp\\meshy-dcc-copy",
        "/tmp/meshy-dcc-copy",
        # repr escapes these, so the quoted path is not written as the path is.
        "C:\\Users\\Jo\xa0Doe\\meshy-dcc-copy",
        "C:\\Users\\Jo\u200bDoe\\meshy-dcc-copy",
        "/home/me/golem\x1b/meshy-dcc-copy",
        "/home/o'neil/meshy-dcc-copy",
        '/home/o\'neil "q"/meshy-dcc-copy',
    ],
)
def test_an_error_quoting_a_path_names_only_the_file(folder):
    from meshy_dcc_substance3d_painter import _model_files

    sep = "/" if folder.startswith("/") else "\\"
    source, destination = folder + sep + "a" + sep + "base_color.png", folder + sep + "base_color.png"
    # shutil quotes both paths with repr, which doubles each backslash.
    said = _model_files.reason(
        shutil.SameFileError(f"{source!r} and {destination!r} are the same file"), source, destination
    )

    assert "meshy-dcc-copy" not in said and said.count("base_color.png") == 2, said
    assert said.endswith(" are the same file"), said


# ── models Painter cannot load ────────────────────────────────────────────────

_FBX_HEAD = b"Kaydara FBX Binary  \x00\x1a\x00"
_LOAD_FAILED = b'[ERROR] <Qt> "[Scene 3D]" "Failed to load 3D scene"\n'
# What Painter 12.2 for Windows writes in Chinese for a mesh without UV coordinates.
_CHINESE = [
    b'[ ERR] <Qt> "[DBG ERROR][Assimp]" "Error, T4460: Failed to compute tangents; need UV data in channel0"\r\n',
    b"[ ERR] <Scene 3D> Failed to compute tangents; need UV data in channel0\r\n",
    "[ ERR] <Paint editor> 场景无效，模型'defaultobject'没有 UV 坐标\r\n".encode(),
]


def _fbx_nodes(*names: bytes, version: int = 7400) -> bytes:
    """A binary FBX with one empty top-level node per name."""
    record = struct.Struct("<QQQB" if version >= 7500 else "<IIIB")
    data = _FBX_HEAD + struct.pack("<I", version)
    for name in names:
        data += record.pack(len(data) + record.size + len(name), 0, 0, len(name)) + name
    return data + b"\0" * record.size


@pytest.fixture
def session_log(tmp_path, monkeypatch):
    """Painter's log file, with a load that failed earlier in the session."""
    log = tmp_path / "log.txt"
    log.write_bytes(_LOAD_FAILED)
    monkeypatch.setattr(scene_import, "_log_file", lambda: log)
    return log


@pytest.fixture
def painter_log(session_log, monkeypatch):
    monkeypatch.setattr(scene_import, "LOAD_FAILED_SECONDS", 0.05)
    return session_log


def _stuck(monkeypatch, painter_log, *lines: bytes) -> Painter:
    """A Painter that writes *lines* to its log and never lets the new project be edited."""
    painter = Painter(monkeypatch)
    painter.load_polls = 10**6
    painter.log = painter_log
    painter.load_error = b"".join(lines)
    return painter


@pytest.mark.parametrize(
    ("content", "said"),
    [
        (b"", "is empty"),
        (_FBX_HEAD, "is cut short"),
        (_FBX_HEAD + struct.pack("<I", 7400), "is cut short"),
        (_FBX_HEAD + struct.pack("<I", 7400) + b"\xff" * 512, "is cut short"),
        (_fbx_nodes(b"Vertices", b"LayerElementUV")[:60], "is cut short"),
        (_fbx_nodes(b"Vertices", b"LayerElementUV", version=7700)[:70], "is cut short"),
        # Between the last node and the end of the record that closes the list.
        (_fbx_nodes(b"Vertices", b"LayerElementUV")[:-13], "is cut short"),
        (_fbx_nodes(b"Vertices", b"LayerElementUV")[:-12], "is cut short"),
        (_fbx_nodes(b"Vertices", b"LayerElementUV", version=7700)[:-1], "is cut short"),
        # After an inner block.
        (b"; FBX 7.4.0 project file\nObjects:  {\n  Vertices: *9 {\n  }\n  LayerElementUV: 0 {\n  }\n", "is cut short"),
        (bytes(range(256)) * 64, "is not an FBX file"),
        (b"not a model", "is not an FBX file"),
        (
            b'; FBX 7.4.0 project file\nObjects:  {\n  Geometry: 1, "Geometry::", "Mesh" {\n    Vertices: *9 {\n      a: 0,0',
            "is cut short",
        ),
    ],
)
def test_a_damaged_fbx_is_refused_before_painter_opens_it(monkeypatch, profile, downloads, content, said):
    painter = Painter(monkeypatch)
    model = downloads / "golem.fbx"
    model.write_bytes(content)

    result = _load_script().main(**_request(model))

    assert result["error"] == "model_unreadable"
    assert said in result["message"]
    assert painter.created == []


@pytest.mark.parametrize("version", [7400, 7700])
def test_a_whole_binary_fbx_is_imported(monkeypatch, profile, downloads, version):
    Painter(monkeypatch)
    model = downloads / "golem.fbx"
    model.write_bytes(_fbx_objects((b"Model",), (b"Geometry", _FACES, _UV), version=version))

    assert _load_script().main(**_request(model))["success"] is True


def _document(attributes, mode=4):
    return {"asset": {"version": "2.0"}, "meshes": [{"primitives": [{"attributes": attributes, "mode": mode}]}]}


def _model(folder: Path, content) -> Path:
    if isinstance(content, dict):
        return _glb(folder / "golem.glb", content)
    model = folder / ("golem.fbx" if content.startswith((b"Kaydara", b";")) else "golem.obj")
    model.write_bytes(content)
    return model


@pytest.mark.parametrize(
    "content",
    [
        {"asset": {"version": "2.0"}},
        _document({"POSITION": 0}, mode=1),
        b"# No vertices or faces\n",
        b"v 0 0 0\nv 1 0 0\nl 1 2\n",
        _fbx_nodes(b"Objects"),
    ],
)
def test_a_model_without_a_mesh_imports_nothing_and_creates_no_project(monkeypatch, profile, downloads, content):
    painter = Painter(monkeypatch)
    # Even with a project the caller agreed to close: it stays.
    painter.open = True

    result = _load_script().main(**_request(_model(downloads, content), conflict_policy="close_and_new"))

    assert result["error"] == "nothing_imported"
    assert "_meta" not in result or "dcc.error" not in result["_meta"]
    assert painter.created == [] and painter.closed == 0


@pytest.mark.parametrize("selected", [{"nodes": [0]}, {"nodes": []}, {}])
def test_a_mesh_in_another_scene_cannot_trigger_close_and_new(monkeypatch, profile, downloads, selected):
    painter = Painter(monkeypatch)
    painter.open = True
    document = _document({"POSITION": 0, "TEXCOORD_0": 1})
    document.update(scene=1, scenes=[{"nodes": [1]}, selected], nodes=[{"name": "Empty"}, {"mesh": 0}])

    result = _load_script().main(**_request(_model(downloads, document), conflict_policy="close_and_new"))

    assert result.get("error") == "nothing_imported"
    assert painter.open and painter.closed == 0 and not painter.created


_NO_UVS = [
    _document({"POSITION": 0}),
    b"v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n",
    b"v 0 0 0\rv 1 0 0\rv 0 1 0\rvn 0 0 1\rf 1//1 2//1 3//1\r",
    # Coordinates no face uses.
    b"v 0 0 0\nv 1 0 0\nv 0 1 0\nvt 0 0\nf 1 2 3\nf 1//1 2//1 3//1\n# 1/1\n",
    _fbx_objects((b"Geometry", _FACES)),
    b"; FBX 7.4.0 project file\nObjects:  {\n  Geometry: 1 {\n    PolygonVertexIndex: *3 {\n    }\n  }\n}\n",
]


def _primitive(uv=True, **more):
    return {"attributes": {"POSITION": 0, **({"TEXCOORD_0": 1} if uv else {})}, **more}


# Painter 12.2 loads none of these: each has one mesh without UV coordinates.
_PARTLY_NO_UVS = [
    {"meshes": [{"primitives": [_primitive()]}, {"primitives": [_primitive(False)]}]},
    {"meshes": [{"primitives": [_primitive(), _primitive(False)]}]},
    # Only the first set of coordinates counts.
    {"meshes": [{"primitives": [_primitive(), {"attributes": {"POSITION": 0, "TEXCOORD_1": 1}}]}]},
    b"v 0 0 0\nvt 0 0\no A\nf 1/1 1/1 1/1\no B\nf 1 1 1\n",
    b"v 0 0 0\r\nvt 0 0\r\nf 1 1 1\r\ng B\r\nf 1/1 1/1 1/1\r\n",
    b"v 0 0 0\nvt 0 0\nusemtl A\nf 1/1 1/1 1/1\nusemtl B\nf 1//1 1//1 1//1\n",
    _fbx_objects((b"Geometry", _FACES, _UV), (b"Geometry", _FACES)),
    _fbx_objects((b"Geometry", _FACES), (b"Geometry", _FACES, _UV), version=7700),
    f"; FBX 7.4.0 project file\nObjects:  {{\n{_FBX_MESH}Geometry: 2 {{\n  PolygonVertexIndex: *3 {{\n  }}\n}}\n}}\n".encode(),
    b'; FBX 6.1.0 project file\nObjects:  {\n  Model: "Model::A", "Mesh" {\n    PolygonVertexIndex: 0,1,-3\n'
    b'    LayerElementUV: 0 {\n    }\n  }\n  Model: "Model::B", "Mesh" {\n    PolygonVertexIndex: 0,1,-3\n  }\n}\n',
]


@pytest.mark.parametrize("content", _PARTLY_NO_UVS)
def test_a_model_with_one_mesh_without_uvs_is_refused_before_painter_opens_it(
    monkeypatch, profile, downloads, content
):
    painter = Painter(monkeypatch)

    result = _load_script().main(**_request(_model(downloads, content)))

    assert result["error"] == "import_failed"
    assert "a mesh with no UV coordinates" in result["message"]
    assert painter.created == []


@pytest.mark.parametrize("content", _PARTLY_NO_UVS)
def test_a_painter_that_unwraps_by_its_own_settings_gets_a_mesh_without_uvs(monkeypatch, profile, downloads, content):
    painter = Painter(monkeypatch)
    del painter.project.AutoUnwrapSettings

    assert _load_script().main(**_request(_model(downloads, content)))["success"] is True


@pytest.mark.parametrize(
    "content",
    [
        # Nodes without a mesh, a mesh no node uses, one without faces, and lines and points.
        {
            "scene": 0,
            "scenes": [{"nodes": [0, 1]}],
            "nodes": [{"children": [2]}, {"name": "Empty"}, {"mesh": 0}, {"mesh": 1}],
            "meshes": [{"primitives": [_primitive()]}, {"primitives": [_primitive(False)]}],
        },
        {
            "accessors": [{"count": 24}, {"count": 24}, {"count": 0}],
            "meshes": [{"primitives": [_primitive(indices=0), _primitive(False, indices=2)]}],
        },
        {"meshes": [{"primitives": [_primitive(), _primitive(False, mode=1), _primitive(False, mode=0)]}]},
        b"v 0 0 0\nvt 0 0\no Empty\no A\nf 1/1 1/1 1/1\ng Line\nl 1 1\ng\nusemtl B\n",
        # The same object goes on, and one face without coordinates in a mesh that has them.
        b"v 0 0 0\nvt 0 0\no A\nf 1 1 1\no A\nf 1/1 1/1 1/1\n",
        _fbx_objects((b"Model",), (b"Geometry", _FACES, _UV), (b"Geometry", (b"PolygonVertexIndex", 0)), (b"Geometry",)),
        f'; FBX 7.4.0 project file\nObjects:  {{\n{_FBX_MESH}Geometry: 2, "Geometry::", "Shape" {{\n  Vertices: *3 {{\n  }}\n}}\n'
        '  Geometry: 3 {\n  PolygonVertexIndex: *0 {\n  }\n}\n  Model: 4, "Model::Empty", "Null" {\n  }\n}\n',
        # Records that share a line, which Painter is left to read.
        b"; FBX 7.4.0 project file\nObjects: { Geometry: 1 { PolygonVertexIndex: *3 { a: 0,1,-3 } LayerElementUV: 0 { } } }\n",
        b"; FBX 7.4.0 project file\nObjects: {\n Geometry: 1 {\n PolygonVertexIndex: *3 { a: 0,1,-3 } LayerElementUV: 0 {\n"
        b" }\n }\n}\n",
        b'; FBX 6.1.0 project file\nObjects:  {\n  Model: "Model::A", "Mesh" {\n    PolygonVertexIndex:\n    0,1,-3\n  }\n}\n',
    ],
)
def test_only_meshes_with_faces_need_uvs(monkeypatch, profile, downloads, content):
    Painter(monkeypatch)
    if isinstance(content, str):
        content = content.encode()

    assert _load_script().main(**_request(_model(downloads, content)))["success"] is True


@pytest.mark.parametrize(
    ("content", "missing"),
    [
        (b"v 0 0 0\nvt 0 0\no A\nf 1/1 1/1 1/1\no B\nf 1 1 1\n", "some uv"),
        (_PARTLY_NO_UVS[8], "some uv"),
        (f"; FBX 7.4.0 project file\n{_FBX_MESH}{_FBX_MESH}".encode(), None),
    ],
)
def test_a_mesh_split_between_the_pieces_read_is_found(monkeypatch, downloads, content, missing):
    from meshy_dcc_substance3d_painter import _model_files

    model = _model(downloads, content)
    for size in range(1, 60):
        monkeypatch.setattr(_model_files, "_CHUNK", size)
        assert _model_files.lacks(model, None) == missing, size


@pytest.mark.parametrize("content", _NO_UVS)
def test_a_model_without_uvs_is_refused_before_painter_opens_it(monkeypatch, profile, downloads, content):
    painter = Painter(monkeypatch)

    result = _load_script().main(**_request(_model(downloads, content)))

    assert result["error"] == "import_failed"
    assert "no UV coordinates" in result["message"]
    assert painter.created == []


@pytest.mark.parametrize("content", _NO_UVS)
def test_a_painter_that_unwraps_by_its_own_settings_gets_a_model_without_uvs(monkeypatch, profile, downloads, content):
    painter = Painter(monkeypatch)
    del painter.project.AutoUnwrapSettings

    assert _load_script().main(**_request(_model(downloads, content)))["success"] is True


@pytest.mark.parametrize(
    "obj",
    [
        b"vt 0 0\nf 1/1 1/1 1/1",
        b"v 0 0 0\rvt 0 0\rf 1/1 1/1 1/1\r",
        b"v 0 0 0\r\n  vt\t0 0\r\n\tf\t-1/-1 -1/-1 -1/-1\r\n",
        b"v 0 0 0\nvt \\\n0 0\nf \\\n1/1/1 1/1/1 1/1/1\n",
        b"v 0 0 0\nvt 0 0\nf 1 1 1\nf 1 1 \\\r\n1/1\n",
        b"v 0 0 0\rvt \\\r0 0\rf \\\r1/1 1/1 1/1\r",
    ],
)
def test_an_obj_mesh_is_found_however_it_is_written(monkeypatch, profile, downloads, obj):
    Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_bytes(obj)

    assert _load_script().main(**_request(model))["success"] is True


def test_a_face_split_between_the_pieces_read_is_found(monkeypatch, profile, downloads):
    from meshy_dcc_substance3d_painter import _model_files

    Painter(monkeypatch)
    model = downloads / "golem.obj"
    model.write_bytes(b"v 0 0 0\nv 1 0 0\nv 0 1 0\nvt 0 0\nf 1/1 2/1 3/1\n")
    for size in range(1, 45):
        monkeypatch.setattr(_model_files, "_CHUNK", size)
        assert _model_files.lacks(model, None) is None, size


# ── a mesh Painter reports it could not load ──────────────────────────────────


# What Painter 12.2.1 for Windows wrote for each of these models in Chinese, but for the folder names.
_LOGS = Path(__file__).parent / "painter_logs"
_NOT_LOADED = (
    "out.obj",
    "flat-spec.obj",
    "glb_coincident_zero.glb",
    "glb_bad_index.glb",
    "fbx_ascii_bad_index.fbx",
    "fbx_ascii_degenerate.fbx",
)
# Painter's own translations of "Failed to load 3D scene.\n%1".
_TRANSLATIONS = {
    "zh": "无法加载 3D 场景。\n%1",
    "ja": "3D シーンの読み込みに失敗しました。\n%1",
    "ko": "3D 장면을 로드하지 못했습니다.\n%1",
    "de": "3D-Szene konnte nicht geladen werden.\n%1",
    "fr": "Échec du chargement de la scène 3D.\n%1",
    "es": "Error al cargar la escena 3D.\n%1",
    "it": "Impossibile caricare la scena 3D.\n%1",
    "pt": "Falha ao carregar cena 3D.\n%1",
}
# Painter logs this pair for an OBJ it goes on to load, too.
_MISSING_MATERIAL = (
    b'[ ERR] <Qt> "[DBG ERROR][Assimp]" "Error, T59788: OBJ: failed to locate material Same, creating a new one"\r\n'
    b"[ ERR] <Scene 3D> OBJ: failed to locate material Same, creating a new one\r\n"
)
_SCENE_FAILED = "[ ERR] <Scene 3D> 无法加载 3D 场景。\r\n场景中没有模型\r\n".encode()


def _logged(name: str) -> bytes:
    """What Painter logged for the model *name*, with the line ends it writes."""
    return b"".join(line + b"\r\n" for line in (_LOGS / f"{name}.txt").read_bytes().splitlines())


def _speaks(monkeypatch, language):
    """Painter's Qt in *language*: without a translation Qt gives the text back; None is no Qt at all."""

    def translate(context, text):
        known = {("Alg::ResourceScene", "Failed to load 3D scene.\n%1"): _TRANSLATIONS.get(language)}
        return known.get((context, text)) or text

    qt = SimpleNamespace(QCoreApplication=SimpleNamespace(translate=translate))
    monkeypatch.setattr(scene_import, "_qt", lambda: qt if language else None)


@pytest.fixture
def load_clock(monkeypatch):
    """Run one second of the load loop per turn, with the production deadlines."""
    clock = SimpleNamespace(seconds=0)

    def pump():
        clock.seconds += 1

    monkeypatch.setattr(scene_import, "time", SimpleNamespace(monotonic=lambda: clock.seconds))
    monkeypatch.setattr(scene_import, "_event_pump", lambda: pump)
    return clock


# With the text Painter's own translation gives, and by the shape of the log alone.
@pytest.mark.parametrize("language", ["zh", None])
@pytest.mark.parametrize("name", _NOT_LOADED)
def test_a_model_painter_could_not_load_fails_within_seconds(
    monkeypatch, profile, downloads, session_log, load_clock, name, language
):
    _speaks(monkeypatch, language)
    painter = _stuck(monkeypatch, session_log, _logged(name))

    result = _load_script().main(**_request(_glb(downloads / "private-name.glb")))

    assert load_clock.seconds < 10
    assert result["error"] == "import_failed"
    assert "was closed" in result["message"]
    assert painter.closed == 1 and not painter.open
    assert "private-name" not in json.dumps(result) and "downloads" not in json.dumps(result)
    # The next import finds no project in its way.
    painter.load_polls, painter.load_error = 2, _logged("valid-uv.glb")
    assert _load_script().main(**_request(_glb(downloads / "golem.glb")))["success"] is True


@pytest.mark.parametrize("language", [*_TRANSLATIONS, "en"])
def test_painters_own_translation_names_the_failure(monkeypatch, profile, downloads, session_log, load_clock, language):
    _speaks(monkeypatch, language)
    said = _TRANSLATIONS.get(language, "Failed to load 3D scene.\n%1").split("\n")[0]
    painter = _stuck(monkeypatch, session_log, f"[ ERR] <Scene 3D> {said}\r\n[INFO] <Qt> next\r\n".encode())

    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert load_clock.seconds < 10
    assert result["error"] == "import_failed" and painter.closed == 1


@pytest.mark.parametrize("answer", [RuntimeError("no translator"), None, "", "\n%1", "\ud800"])
def test_a_translation_that_cannot_be_had_leaves_the_shape_of_the_log(
    monkeypatch, profile, downloads, session_log, load_clock, answer
):
    translate = MagicMock(side_effect=[answer] * 2)
    qt = SimpleNamespace(QCoreApplication=SimpleNamespace(translate=translate))
    monkeypatch.setattr(scene_import, "_qt", lambda: qt)
    painter = _stuck(monkeypatch, session_log, _logged("glb_bad_index.glb"))

    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert load_clock.seconds < 10
    assert result["error"] == "import_failed" and painter.closed == 1
    # Nor does it stand in the way of a model that loads.
    painter.load_polls, painter.load_error = 2, _logged("valid-uv.glb")
    assert _load_script().main(**_request(_glb(downloads / "golem.glb")))["success"] is True
    assert translate.call_count == 2


@pytest.mark.parametrize(
    "summary",
    [
        "3D シーンの読み込みに失敗しました。\r\nシーンにメッシュがありません\r\n".encode("shift_jis"),
        "Nie można wczytać sceny 3D.\r\n\r\n".encode(),
    ],
    ids=["another encoding", "a language Painter does not have"],
)
def test_a_failure_in_words_nobody_knows_is_told_by_its_shape(
    monkeypatch, profile, downloads, session_log, load_clock, summary
):
    _speaks(monkeypatch, "en")
    painter = _stuck(monkeypatch, session_log, _MISSING_MATERIAL, b"[ ERR] <Scene 3D> " + summary)

    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert load_clock.seconds < 10
    assert result["error"] == "import_failed" and painter.closed == 1


@pytest.mark.parametrize("language", ["zh", None])
@pytest.mark.parametrize("seconds", [5, 60])
@pytest.mark.parametrize(
    "lines",
    [
        (_logged("valid-uv.glb"),),
        (_MISSING_MATERIAL, *_CHINESE[:2]),
        # The importer's thread and Painter's write between each other.
        _MISSING_MATERIAL.splitlines(True)[:1]
        + [b'[ ERR] <Qt> "[DBG ERROR][Assimp]" "Error, T7: No meshes remaining"\r\n']
        + _MISSING_MATERIAL.splitlines(True)[1:]
        + [b"[INFO] <Qt> next\r\n"],
        # Qt escapes the text it quotes; Scene 3D writes it as it is, here over two lines.
        (
            b'[ ERR] <Qt> "[DBG ERROR][Assimp]" "Error, T7: FBX-DOM: \\"skin\\" skipped\\nnot \\\\ supported"\r\n',
            b'[ ERR] <Scene 3D> FBX-DOM: "skin" skipped\r\nnot \\ supported\r\n',
        ),
        # An error of one line that Painter may give for something else.
        ("[ ERR] <Scene 3D> 场景中没有材质\r\n[INFO] <Qt> next\r\n".encode(),),
        (b"[ ERR] <Scene 3D> Failed to open qt:///quad.fbx\r\nNo such file\r\n",),
    ],
    ids=["loaded", "missing material and tangents", "interleaved", "quoted", "one line", "built in"],
)
def test_other_scene_errors_leave_the_whole_loading_budget(
    monkeypatch, profile, downloads, session_log, load_clock, seconds, lines, language
):
    _speaks(monkeypatch, language)
    # Written before this import began.
    with session_log.open("ab") as stream:
        stream.write(_logged("flat-spec.obj"))
    painter = _stuck(monkeypatch, session_log, *lines)
    painter.load_polls = seconds

    result = _load_script().main(**_request(_glb(downloads / "large.glb")))

    assert result["success"] is True
    assert load_clock.seconds == seconds
    assert painter.closed == 0


def test_a_scene_error_counts_once_all_of_it_is_written(monkeypatch, session_log, load_clock):
    _speaks(monkeypatch, None)
    with session_log.open("ab") as stream:
        stream.write(_SCENE_FAILED[:20])
    log = scene_import._PainterLog()
    for piece in (_SCENE_FAILED[20:], _SCENE_FAILED[:-1]):
        with session_log.open("ab") as stream:
            stream.write(piece)
        assert not log.load_failed()
        load_clock.seconds += 60
        assert not log.load_failed()
    with session_log.open("ab") as stream:
        stream.write(b"\n")
    assert not log.load_failed()
    load_clock.seconds += scene_import.LOAD_FAILED_SECONDS
    assert log.load_failed()


def test_a_load_painter_logs_as_failed_ends_at_once_and_its_project_is_closed(
    monkeypatch, profile, downloads, painter_log
):
    painter = _stuck(monkeypatch, painter_log, _LOAD_FAILED)
    started = time.monotonic()

    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert time.monotonic() - started < 5
    assert result["error"] == "import_failed"
    assert "could not load the model" in result["message"]
    assert "was closed" in result["message"]
    assert painter.open is False and painter.closed == 1
    assert painter.listeners == []
    # The next import finds no project in its way.
    painter.load_polls, painter.load_error = 2, b""
    assert _load_script().main(**_request(_glb(downloads / "golem.glb")))["success"] is True


def test_a_load_painter_logs_as_failed_in_another_language_ends_at_once(monkeypatch, profile, downloads, painter_log):
    painter = _stuck(monkeypatch, painter_log, *_CHINESE)
    started = time.monotonic()

    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert time.monotonic() - started < 5
    assert result["error"] == "import_failed"
    assert "could not load the model: it has no UV coordinates" in result["message"]
    assert "was closed" in result["message"]
    assert painter.open is False and painter.closed == 1


@pytest.mark.parametrize("encoding", ["utf-8", "gbk"])
def test_the_module_that_reports_the_error_decides_not_its_words(
    monkeypatch, profile, downloads, painter_log, encoding
):
    painter = _stuck(monkeypatch, painter_log, "[ ERR] <Paint editor> 场景无效\r\n".encode(encoding))

    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert "Painter reports that loading the mesh failed" in result["message"]
    assert painter.closed == 1


@pytest.mark.parametrize(
    "line",
    [
        b"[ ERR] <Project> Failed to save project to ''\r\n",
        b"[ ERR] <GPUIssuesCheck> Installed driver for graphics adapter 'GPU' is known to have issues.\r\n",
        b'[ ERR] <Qt> "[DBG ERROR][Library agent]" "wingding cannot be imported because the file is unsupported."\r\n',
        _CHINESE[0],
        _CHINESE[1],
        b"[WARN] <Paint editor> Something to know\r\n",
        b"[INFO] <Python> [ ERR] <Paint editor> quoted\r\n",
        # Not yet a whole line.
        b"[ ERR] <Paint editor> ",
    ],
)
def test_other_lines_of_the_log_do_not_end_a_load(monkeypatch, profile, downloads, painter_log, line):
    painter = _stuck(monkeypatch, painter_log, line)
    monkeypatch.setattr(scene_import, "CALL_SECONDS", 0.4)
    monkeypatch.setattr(scene_import, "LOAD_GRACE_SECONDS", 0)

    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert "still loading" in result["message"]
    assert painter.closed == 0


def test_a_mesh_still_being_read_after_a_logged_error_is_waited_for(monkeypatch, profile, downloads, painter_log):
    painter = _stuck(monkeypatch, painter_log, _CHINESE[2])
    monkeypatch.setattr(scene_import, "LOAD_FAILED_SECONDS", 0.3)
    painter.load_polls = 20
    edition = painter.project.is_in_edition_state

    def loading():
        with painter_log.open("ab") as stream:
            stream.write(b'[INFO] <Qt> "[DBG INFO][Assimp]" "Debug, T4316: JoinVerticesProcess begin"\r\n')
        return edition()

    painter.project.is_in_edition_state = loading

    # Twenty turns of the wait take longer than the error alone is given.
    assert _load_script().main(**_request(_glb(downloads / "golem.glb")))["success"] is True
    assert painter.closed == 0


def test_the_reason_painter_logs_names_no_path(monkeypatch, profile, downloads, painter_log):
    line = b"[ERROR] mesh 'alice' of C:/Users/alice/golem.glb has no UV coordinates\n"
    _stuck(monkeypatch, painter_log, line, _LOAD_FAILED)

    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert "no UV coordinates" in result["message"]
    assert "alice" not in json.dumps(result)


def test_a_failed_load_whose_project_does_not_close_says_how_to_clear_it(monkeypatch, profile, downloads, painter_log):
    monkeypatch.setattr(scene_import, "CLOSE_SECONDS", 0.05)
    painter = _stuck(monkeypatch, painter_log, _LOAD_FAILED)
    painter.close_error = RuntimeError("Cannot do 'Lock' action from current 'Project locked' state")

    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert result["error"] == "import_failed"
    assert "close it in Painter (discard it)" in result["message"]
    assert painter.open is True


@pytest.mark.parametrize("failure", [_LOAD_FAILED, _SCENE_FAILED], ids=["english", "localized"])
def test_a_project_the_user_opened_meanwhile_is_never_closed(monkeypatch, profile, downloads, painter_log, failure):
    painter = _stuck(monkeypatch, painter_log, failure)
    edition = painter.project.is_in_edition_state

    def the_user_opens_another_project():
        if painter.polls == 1:
            painter.the_user_opens_their_own()
        return edition()

    painter.project.is_in_edition_state = the_user_opens_another_project

    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert result["error"] == "import_failed"
    assert "golem.glb" not in json.dumps(result)
    assert painter.closed == 0 and painter.open is True


@pytest.mark.parametrize("announced", [True, False])
def test_a_project_the_user_opened_meanwhile_is_not_taken_for_the_import(monkeypatch, profile, downloads, announced):
    painter = Painter(monkeypatch)
    painter.load_polls = 10**6
    edition = painter.project.is_in_edition_state

    def swapped():
        if painter.polls == 1:
            painter.the_user_opens_their_own(announced)
        return edition()

    painter.project.is_in_edition_state = swapped
    read = []
    sets = sys.modules["substance_painter.textureset"]
    monkeypatch.setattr(sets, "all_texture_sets", lambda: read.append(1) or list(painter.texture_sets))
    image = downloads / "golem.png"
    image.write_bytes(b"png")
    started = time.monotonic()

    result = _load_script().main(**_request(_glb(downloads / "golem.glb"), textures={"base_color": str(image)}))

    assert time.monotonic() - started < 5
    assert result["error"] == "import_failed"
    assert "was closed before the import finished" in result["message"]
    assert "Hero" not in json.dumps(result)
    assert read == [] and painter.resources == [] and painter.layers == []
    assert painter.closed == 0 and painter.open is True


def _swap_after(painter: Painter, module: str, name: str, monkeypatch, calls: int = 1):
    """The user's own project is open once *name* was called *calls* times."""
    owner = sys.modules[f"substance_painter.{module}"]
    original = getattr(owner, name)
    seen = []

    def call(*args, **kwargs):
        result = original(*args, **kwargs)
        seen.append(name)
        if len(seen) == calls:
            painter.the_user_opens_their_own()
        return result

    monkeypatch.setattr(owner, name, call)


@pytest.mark.parametrize(
    ("module", "name", "calls", "resources", "layers"),
    [
        ("textureset", "all_texture_sets", 2, 0, 0),
        ("resource", "import_project_resource", 1, 1, 0),
        ("resource", "import_project_resource", 2, 2, 0),
        ("layerstack", "insert_fill", 1, 2, 1),
    ],
)
def test_nothing_more_is_written_once_the_project_is_another_one(
    monkeypatch, profile, downloads, module, name, calls, resources, layers
):
    painter = Painter(monkeypatch)
    _swap_after(painter, module, name, monkeypatch, calls)
    textures = {}
    for role in ("base_color", "normal"):
        (downloads / f"{role}.png").write_bytes(b"png")
        textures[role] = str(downloads / f"{role}.png")

    result = _load_script().main(**_request(_glb(downloads / "golem.glb"), textures=textures))

    assert result["error"] == "import_failed"
    assert "was closed before the import finished" in result["message"]
    assert len(painter.resources) == resources and len(painter.layers) == layers
    assert all(layer.sources == {} for layer in painter.layers)
    assert painter.closed == 0


def test_a_project_closed_while_the_textures_are_applied_is_a_failed_import(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    (downloads / "golem.png").write_bytes(b"png")

    def closed(*_args, **_kwargs):
        painter.announce_close()
        painter.open = False
        raise RuntimeError("No project is opened")

    monkeypatch.setattr(sys.modules["substance_painter.resource"], "import_project_resource", closed)
    request = _request(_glb(downloads / "golem.glb"), textures={"base_color": str(downloads / "golem.png")})

    result = _load_script().main(**request)

    assert result["error"] == "import_failed"
    assert "was closed before the import finished" in result["message"]


def test_a_settling_uuid_accepts_the_real_path_of_a_link(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    model = _glb(downloads / "golem.glb")
    link = downloads / "alias.glb"
    _symlink(link, model)
    edition = painter.project.is_in_edition_state

    def loading():
        if painter.polls == 1:
            painter.uuid = uuid.uuid4()
            painter.mesh = str(model.resolve())
        return edition()

    painter.project.is_in_edition_state = loading
    assert _load_script().main(**_request(link))["success"] is True


@pytest.mark.parametrize("reported", ["C:/models/golem.glb", r"c:\models\golem.glb", "c:/models/golem.glb"])
def test_a_settling_uuid_accepts_windows_drive_spellings(monkeypatch, reported):
    from pathlib import PureWindowsPath

    from meshy_dcc_substance3d_painter import _model_files

    painter = Painter(monkeypatch)
    # Use Windows path semantics on every test host, with no junctions or mapped drives.
    monkeypatch.setattr(scene_import, "Path", PureWindowsPath)
    monkeypatch.setattr(_model_files, "Path", PureWindowsPath)
    monkeypatch.setattr(_model_files, "os", SimpleNamespace(name="nt", path=SimpleNamespace(realpath=str)))
    monkeypatch.setattr(_model_files, "remote", lambda path: False)
    monkeypatch.setattr(_model_files, "_remote_drive", lambda path: False)
    model = PureWindowsPath(r"\\?\C:\models\golem.glb")
    created = scene_import._NewProject(painter.project, model)
    painter.project.create(str(model))
    created.before_loading()
    painter.uuid = uuid.uuid4()
    painter.mesh = reported
    created.check()


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize("same_mesh", [True, False])
def test_a_late_uuid_without_close_events_cannot_claim_a_user_project(
    monkeypatch, profile, downloads, saved, same_mesh
):
    painter = Painter(monkeypatch)
    monkeypatch.setitem(sys.modules, "substance_painter.event", None)
    model = _glb(downloads / "golem.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"png")
    edition = painter.project.is_in_edition_state
    create = painter.project.create

    def start(*args, **kwargs):
        create(*args, **kwargs)
        painter.uuid = None

    def loading():
        if painter.polls == 1:
            painter.the_user_opens_their_own()
            painter.file_path = "C:/work/hero.spp" if saved else None
            if same_mesh:
                painter.mesh = str(model)
        return edition()

    painter.project.create = start
    painter.project.is_in_edition_state = loading
    read = MagicMock(wraps=painter._all_texture_sets)
    monkeypatch.setattr(sys.modules["substance_painter.textureset"], "all_texture_sets", read)

    result = _load_script().main(**_request(model, textures={"base_color": str(image)}))

    assert result.get("error") == "import_failed"
    read.assert_not_called()
    assert not painter.resources and not painter.layers
    assert painter.closed == 0 and painter.open


def test_without_events_a_stable_uuid_allows_a_slow_load_but_not_a_later_swap(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    monkeypatch.setitem(sys.modules, "substance_painter.event", None)
    model = _glb(downloads / "golem.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"png")
    painter.project.last_imported_mesh_path = lambda: None if painter.loading else painter.mesh

    def swap(textures):
        painter.uuid = uuid.uuid4()
        return textures

    keep = MagicMock(side_effect=swap)
    monkeypatch.setattr(scene_import, "_keep", keep)
    result = _load_script().main(**_request(model, textures={"base_color": str(image)}))

    keep.assert_called_once()
    assert result.get("error") == "import_failed"
    assert not painter.resources and not painter.layers and painter.closed == 0


@pytest.mark.parametrize("missing", [None, "", "raises", "unresolved"])
def test_a_missing_mesh_at_readiness_prevents_readback(monkeypatch, profile, downloads, missing):
    painter = Painter(monkeypatch)

    def mesh():
        if missing == "raises":
            raise RuntimeError("Unavailable")
        return missing

    if missing == "unresolved":
        # Two resolution failures are not a match.
        monkeypatch.setattr(scene_import, "resolved", lambda path: None)
    painter.project.last_imported_mesh_path = mesh
    read = MagicMock(wraps=painter._all_texture_sets)
    monkeypatch.setattr(sys.modules["substance_painter.textureset"], "all_texture_sets", read)
    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert result.get("error") == "import_failed"
    read.assert_not_called()
    assert painter.closed == 0


@pytest.mark.parametrize(
    ("failure", "reason"),
    [(b"".join(_CHINESE), "no UV coordinates"), (_SCENE_FAILED, "loading the mesh failed")],
    ids=["uv", "scene"],
)
def test_a_failed_load_with_unknown_mesh_is_not_closed(monkeypatch, profile, downloads, painter_log, failure, reason):
    painter = _stuck(monkeypatch, painter_log, failure)
    painter.project.last_imported_mesh_path = lambda: None
    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert reason in result["message"]
    assert result["error"] == "import_failed"
    assert painter.closed == 0


@pytest.mark.parametrize("before", ["resource", "layer"])
def test_identity_is_checked_immediately_before_writing(monkeypatch, profile, downloads, before):
    painter = Painter(monkeypatch)
    image = downloads / "golem.png"
    image.write_bytes(b"png")

    def lose_identity(value):
        painter.mesh = None
        return value

    if before == "resource":
        monkeypatch.setattr(scene_import, "_keep", lose_identity)
    else:
        position = sys.modules["substance_painter.layerstack"].InsertPosition
        monkeypatch.setattr(position, "from_textureset_stack", lose_identity)
    result = _load_script().main(**_request(_glb(downloads / "golem.glb"), textures={"base_color": str(image)}))

    assert result.get("error") == "import_failed"
    assert len(painter.resources) == (1 if before == "layer" else 0)
    assert not painter.layers and painter.closed == 0


@pytest.mark.parametrize("identity", ["late", "settles"])
def test_a_slow_project_can_finish_identifying_itself_when_ready(monkeypatch, profile, downloads, identity):
    painter = Painter(monkeypatch)
    edition = painter.project.is_in_edition_state
    create = painter.project.create

    def created(*args, **kwargs):
        create(*args, **kwargs)
        painter.uuid = None if identity == "late" else uuid.UUID(int=1)

    def loaded():
        if not painter.loading:
            painter.uuid = uuid.UUID(int=2)
        return edition()

    def mesh():
        if painter.loading:
            raise RuntimeError("Still loading")
        return painter.mesh

    painter.project.create, painter.project.is_in_edition_state = created, loaded
    painter.project.last_imported_mesh_path = mesh
    assert _load_script().main(**_request(_glb(downloads / "golem.glb")))["success"] is True


def test_a_project_that_never_reports_its_identity_is_left_alone(monkeypatch, profile, downloads):
    painter = Painter(monkeypatch)
    del painter.project.get_uuid, painter.project.last_imported_mesh_path
    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))
    assert result["error"] == "import_failed"
    assert painter.closed == 0


def test_a_project_is_not_closed_when_painter_reports_no_events(monkeypatch, profile, downloads, painter_log):
    painter = _stuck(monkeypatch, painter_log, _LOAD_FAILED)
    monkeypatch.setitem(sys.modules, "substance_painter.event", None)

    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert result["error"] == "import_failed"
    assert painter.closed == 0


def test_a_project_that_loads_after_a_logged_failure_is_imported(monkeypatch, profile, downloads, painter_log):
    # The project that opens decides, whatever the log says.
    monkeypatch.setattr(scene_import, "LOAD_FAILED_SECONDS", 30)
    painter = _stuck(monkeypatch, painter_log, _LOAD_FAILED)
    painter.load_polls = 3

    assert _load_script().main(**_request(_glb(downloads / "golem.glb")))["success"] is True
    assert painter.closed == 0


def test_a_logged_failure_of_a_painter_mesh_is_not_the_model(monkeypatch, profile, downloads, painter_log):
    painter = _stuck(monkeypatch, painter_log, b'[ERROR] "Failed to load 3D scene qt:///gizmo/axis.obj"\n')
    monkeypatch.setattr(scene_import, "CALL_SECONDS", 0.3)
    monkeypatch.setattr(scene_import, "LOAD_GRACE_SECONDS", 0)

    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert "still loading" in result["message"]
    assert painter.closed == 0


def test_a_painter_without_a_log_file_waits_for_the_limit(monkeypatch, profile, downloads, tmp_path):
    painter = Painter(monkeypatch)
    painter.load_polls = 10**6
    monkeypatch.setattr(scene_import, "_log_file", lambda: tmp_path / "missing" / "log.txt")
    monkeypatch.setattr(scene_import, "CALL_SECONDS", 0.2)
    monkeypatch.setattr(scene_import, "LOAD_GRACE_SECONDS", 0)

    result = _load_script().main(**_request(_glb(downloads / "golem.glb")))

    assert result["error"] == "import_failed" and painter.closed == 0


def test_the_wait_ends_well_before_the_caller_gives_up():
    # The caller allows 120 s, loading the skill included; a gateway may be set to 100 s.
    assert scene_import.CALL_SECONDS <= scene_import.LIMIT_SECONDS <= 95
    assert scene_import.LIMIT_SECONDS + scene_import.CLOSE_SECONDS < 99


def test_a_lower_case_exception_class_is_named_after_its_module():
    try:
        struct.unpack("<I", b"")
    except struct.error as exc:
        result = scene_import.failed("cut short", "import_failed", exc=exc)
    assert result["_meta"] == {"dcc.error": {"type": "StructError"}}

    class alice(Exception):  # noqa: N801
        pass

    assert "dcc.error" not in (scene_import.failed("x", "import_failed", exc=alice()).get("_meta") or {})
