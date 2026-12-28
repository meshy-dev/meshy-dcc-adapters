"""Scene import: unity_scene__import_model, the older tool, and the declaration."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import shutil
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from jsonschema import Draft202012Validator
from meshy_dcc_core.bridge import BridgeConnectionError, BridgeRpcError, BridgeTimeoutError

from meshy_dcc_unity import _scene_import_capability as capability
from meshy_dcc_unity import model_import

SKILLS = Path(__file__).parents[1] / "src" / "meshy_dcc_unity" / "skills"
SCENE = SKILLS / "unity-scene"
LEGACY = SKILLS / "meshy-unity"
SERVER = Path(__file__).parents[1] / "src" / "meshy_dcc_unity" / "server.py"


class FakeUnity:
    """The Editor side of meshy.session and meshy.model.instantiate, on a project folder."""

    def __init__(self, project: Path) -> None:
        self.project = project
        self.calls = []
        self.roots = set()
        self.session = {
            "workspace": str(project),
            "scene": "Assets/Scenes/Main.unity",
            "is_playing": False,
        }
        self.fail = None
        self.result_name = None
        self.delivery = None
        self.animations = ["Take 001"]
        # How many more readiness checks find the main thread not dispatching yet.
        self.blocked_checks = 0

    def is_host_dispatch_ready(self):
        if self.blocked_checks > 0:
            self.blocked_checks -= 1
            return False
        return True

    def call_host(self, method, params=None):
        params = dict(params or {})
        if self.blocked_checks > 0:
            # bridge.call_host refuses before sending while the main thread does not dispatch.
            raise BridgeConnectionError("not dispatching", outcome="not_dispatched")
        self.calls.append((method, params))
        if method == "meshy.session":
            return dict(self.session)
        assert method == "meshy.model.instantiate"
        if self.fail is not None:
            raise self.fail
        if any(ord(c) < 32 for c in params.get("name") or ""):
            # MeshyDccHandoff.RequestedName refuses it before importing anything.
            raise BridgeRpcError(
                -32000, "name must be 1 to 120 characters without '/' or control characters."
            )
        model = self.project / params["path"]
        assert model.is_file(), f"{params['path']} is not in the project"
        for path in params.get("companion_paths", []):
            assert (self.project / path).is_file(), f"{path} is not in the project"
        for role, record in (params.get("material_textures") or {}).items():
            if role == "set":
                continue
            data = (self.project / record["path"]).read_bytes()
            assert record["bytes"] == len(data)
            assert record["sha256"] == hashlib.sha256(data).hexdigest()
        name = params.get("name") or model.stem
        number, candidate = 2, name
        while candidate in self.roots:
            candidate = f"{name}_{number}"
            number += 1
        if self.result_name is not None:
            candidate = self.result_name
        self.roots.add(candidate)
        delivery = self.delivery
        if delivery is None:
            delivery = (
                {"status": "verified", "set": 0}
                if params.get("material_textures")
                else {"status": "geometry_only", "reason": "No keyed texture set was supplied."}
            )
        return {
            "path": params["path"],
            "guid": "0" * 32,
            "meshes": 1,
            "vertices": 507,
            "materials": ["Material"],
            "animations": self.animations if params.get("import_animation", True) else [],
            "dependencies": [params["path"]],
            "instance_id": "12345",
            "name": candidate,
            "renderers": 1,
            "material_delivery": delivery,
        }


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "UnityProject"
    (folder / "Assets").mkdir(parents=True)
    return folder


@pytest.fixture
def unity(monkeypatch, project):
    fake = FakeUnity(project)
    monkeypatch.setattr(model_import.bridge, "call_host", fake.call_host)
    monkeypatch.setattr(model_import.bridge, "is_host_dispatch_ready", fake.is_host_dispatch_ready)
    monkeypatch.setattr(model_import.time, "sleep", lambda _seconds: None)
    return fake


@pytest.fixture
def download(tmp_path):
    folder = tmp_path / "downloads"
    folder.mkdir()
    return folder


@pytest.fixture
def junction(monkeypatch):
    """Folders that read as Windows junctions: a name-surrogate reparse tag on a directory.

    Python 3.11 on Windows reports a junction as neither ``islink`` nor ``is_symlink``.
    """
    folders = set()
    real_lstat = os.lstat

    class Junction:
        st_reparse_tag = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT

        def __init__(self, info):
            self._info = info

        def __getattr__(self, name):
            return getattr(self._info, name)

    def lstat(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        return Junction(info) if os.fspath(path) in folders else info

    monkeypatch.setattr(os, "lstat", lstat)
    return folders


def _tool(skill: Path, name: str):
    spec = importlib.util.spec_from_file_location(
        f"unity_import_{skill.name}_{name}", skill / "scripts" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main


def _request(path: Path, fmt: str = "fbx", **overrides):
    request = {
        "descriptor": {
            "asset_id": "Stone Golem",
            "variants": [{"local_path": str(path), "format": fmt, "preferred": True}],
            "extra": {"display_name": "Stone Golem"},
        },
        "material_mode": "as_authored",
        "extra": {"animation": True},
    }
    request.update(overrides)
    return request


def _schema(folder: Path, name: str):
    tools = yaml.safe_load((folder / "tools.yaml").read_text(encoding="utf-8"))["tools"]
    return next(tool for tool in tools if tool["name"] == name)


def _fbx(path: Path, names=(), embedded=()) -> Path:
    """A binary FBX 7.4 with one Video object per image name; *embedded* ones carry Content."""

    def text(value):
        data = value.encode("utf-8")
        return b"S" + struct.pack("<I", len(data)) + data

    def raw(data):
        return b"R" + struct.pack("<I", len(data)) + data

    def node(start, name, props=(), children=()):
        packed = b"".join(props)
        body = start + 13 + len(name) + len(packed)
        inner = b""
        for child in children:
            inner += child(body + len(inner))
        if children:
            inner += b"\x00" * 13
        end = body + len(inner)
        return struct.pack("<IIIB", end, len(props), len(packed), len(name)) + name + packed + inner

    videos = []
    for name in [*names, *embedded]:
        kids = [lambda at, n=name: node(at, b"RelativeFilename", [text(n)])]
        if name in embedded:
            kids.append(lambda at: node(at, b"Content", [raw(b"png-inside")]))
        videos.append(lambda at, k=kids: node(at, b"Video", [text("Video::tex")], k))
    head = b"Kaydara FBX Binary  \x00\x1a\x00" + struct.pack("<I", 7400)
    path.write_bytes(head + node(len(head), b"Objects", (), videos) + b"\x00" * 13 + b"footer")
    return path


def _fbx_with_textures(download: Path):
    fbx = _fbx(download / "Stone_Golem.fbx")
    textures = {}
    for role, name in (
        ("base_color", "texture_0.png"),
        ("normal", "texture_0_normal.png"),
        ("metallic", "texture_0_metallic.png"),
        ("roughness", "texture_0_roughness.png"),
    ):
        path = download / name
        path.write_bytes(f"png-{role}".encode())
        textures[role] = str(path)
    return fbx, textures


# ── declaration ──────────────────────────────────────────────────────────────


def test_declaration_names_the_unity_scene_import_tool():
    declared = capability.SCENE_IMPORT_CAPABILITY
    assert declared == {
        "version": 1,
        "skill": "unity-scene",
        "tool": "unity_scene__import_model",
        "formats": ["fbx", "obj"],
        "accepts_animation": True,
        "accepts_multiple_animations": True,
        "max_file_size_mb": 256,
        "supports_project_open_options": False,
    }
    assert declared["tool"].startswith(declared["skill"].replace("-", "_") + "__")
    assert _schema(SCENE, "import_model")["execution"] == "sync"


def test_declaring_keeps_the_other_capabilities():
    published = []
    handle = SimpleNamespace(update_gateway_extras=published.append)

    merged = capability.publish_scene_import(handle, {"ui_control": {"version": 1}})

    assert published == [{"capabilities": merged}]
    assert merged["ui_control"] == {"version": 1}
    assert merged["scene_import"] == capability.SCENE_IMPORT_CAPABILITY
    assert merged["scene_import"] is not capability.SCENE_IMPORT_CAPABILITY


def test_declaring_never_raises():
    def broken(_extras):
        raise RuntimeError("registry is gone")

    assert "scene_import" in capability.publish_scene_import(
        SimpleNamespace(update_gateway_extras=broken)
    )
    assert "scene_import" in capability.publish_scene_import(object())


def test_the_server_declares_right_after_it_starts():
    source = SERVER.read_text(encoding="utf-8")
    start = source.index("handle = super().start(**kwargs)")
    assert source.index("publish_scene_import(", start) < source.index(
        "self._start_readiness_monitor()", start
    )


# ── the standard request ─────────────────────────────────────────────────────


def test_tool_schema_accepts_the_standard_request_and_the_older_path(tmp_path):
    validator = Draft202012Validator(_schema(SCENE, "import_model")["input_schema"])

    assert validator.is_valid(_request(tmp_path / "model.fbx"))
    assert validator.is_valid({"path": "Assets/Models/model.fbx"})
    assert not validator.is_valid({"path": "Assets/model.fbx", "unknown": 1})
    assert _schema(SCENE, "import_model")["timeout_hint_secs"] == 120


def test_standard_request_imports_a_copy_inside_assets(unity, project, download):
    fbx, textures = _fbx_with_textures(download)
    request = _request(fbx)
    request["descriptor"]["extra"]["textures"] = textures

    result = _tool(SCENE, "import_model")(**request)

    assert result["success"] is True, result
    context = result["context"]
    assert context["success"] is True
    assert context["imported_nodes"] == ["Stone Golem"]
    assert context["warnings"] == []
    method, params = unity.calls[-1]
    assert method == "meshy.model.instantiate"
    assert params["path"] == "Assets/Imports/Stone Golem/Stone_Golem.fbx"
    assert params["name"] == "Stone Golem"
    assert params["material_fallback"] is True
    assert params["material_root"] == "Assets/Imports/Stone Golem"
    assert sorted(params["companion_paths"]) == sorted(
        f"Assets/Imports/Stone Golem/{Path(path).name}" for path in textures.values()
    )
    keyed = params["material_textures"]
    assert keyed["set"] == 0
    assert keyed["base_color"]["key"] == "texture_0_base_color"
    assert keyed["base_color"]["path"] == "Assets/Imports/Stone Golem/texture_0.png"
    assert set(keyed) == {"set", "base_color", "normal", "metallic", "roughness"}
    assert (project / params["path"]).read_bytes() == fbx.read_bytes()
    assert context["extra"]["folder"] == "Assets/Imports/Stone Golem"
    assert context["extra"]["copied_files"] == 5


def test_the_scene_still_finds_its_files_after_the_download_folder_is_deleted(
    unity, project, download
):
    (download / "Stone_Golem.fbm").mkdir()
    (download / "Stone_Golem.fbm" / "embedded.png").write_bytes(b"png-embedded")
    fbx, textures = _fbx_with_textures(download)
    request = _request(fbx)
    request["descriptor"]["extra"]["textures"] = textures

    result = _tool(SCENE, "import_model")(**request)
    shutil.rmtree(download)

    assert result["success"] is True, result
    _method, params = unity.calls[-1]
    referenced = [params["path"], *params["companion_paths"]]
    referenced += [
        record["path"] for role, record in params["material_textures"].items() if role != "set"
    ]
    assert "Assets/Imports/Stone Golem/Stone_Golem.fbm/embedded.png" in referenced
    for path in referenced:
        assert (project / path).is_file(), path
        assert str(download) not in path


def test_obj_brings_its_mtl_and_images(unity, project, download):
    (download / "maps").mkdir()
    (download / "maps" / "diffuse.png").write_bytes(b"png")
    (download / "golem.mtl").write_text(
        "newmtl m\nmap_Kd -bm 1 maps/diffuse.png\n", encoding="utf-8"
    )
    obj = download / "golem.obj"
    obj.write_text(
        "mtllib golem.mtl\nv 0 0 0\nv 1 0 0\nv 0 1 0\nusemtl m\nf 1 2 3\n", encoding="utf-8"
    )

    result = _tool(SCENE, "import_model")(**_request(obj, "obj"))

    assert result["success"] is True, result
    _method, params = unity.calls[-1]
    assert params["path"] == "Assets/Imports/Stone Golem/golem.obj"
    assert sorted(params["companion_paths"]) == [
        "Assets/Imports/Stone Golem/golem.mtl",
        "Assets/Imports/Stone Golem/maps/diffuse.png",
    ]
    assert "material_textures" not in params


def test_obj_maps_are_found_beside_their_mtl_and_may_contain_spaces(unity, project, download):
    (download / "materials" / "maps").mkdir(parents=True)
    (download / "materials" / "maps" / "golem diffuse.png").write_bytes(b"png")
    (download / "materials" / "golem.mtl").write_text(
        "newmtl m\nmap_Kd -o 0 0 0 maps/golem diffuse.png\n", encoding="utf-8"
    )
    obj = download / "golem.obj"
    obj.write_text("mtllib materials/golem.mtl\nv 0 0 0\nf 1 1 1\n", encoding="utf-8")

    result = _tool(SCENE, "import_model")(**_request(obj, "obj"))

    assert result["success"] is True, result
    _method, params = unity.calls[-1]
    assert sorted(params["companion_paths"]) == [
        "Assets/Imports/Stone Golem/materials/golem.mtl",
        "Assets/Imports/Stone Golem/materials/maps/golem diffuse.png",
    ]


def test_long_texture_names_keep_their_extension(unity, project, download):
    fbx, textures = _fbx_with_textures(download)
    long_name = download / ("base_color_" + "x" * 90 + ".png")
    long_name.write_bytes(b"png-long")
    textures["base_color"] = str(long_name)
    request = _request(fbx)
    request["descriptor"]["extra"]["textures"] = textures

    result = _tool(SCENE, "import_model")(**request)

    assert result["success"] is True, result
    record = unity.calls[-1][1]["material_textures"]["base_color"]
    assert record["path"] == f"Assets/Imports/Stone Golem/{long_name.name}"
    assert (project / record["path"]).read_bytes() == b"png-long"


def test_different_textures_with_one_name_get_their_own_copies(unity, project, download):
    fbx, textures = _fbx_with_textures(download)
    for role in ("base_color", "normal"):
        folder = download.parent / f"elsewhere_{role}"
        folder.mkdir()
        (folder / "texture.png").write_bytes(f"png-{role}".encode())
        textures[role] = str(folder / "texture.png")
    request = _request(fbx)
    request["descriptor"]["extra"]["textures"] = textures

    result = _tool(SCENE, "import_model")(**request)

    assert result["success"] is True, result
    keyed = unity.calls[-1][1]["material_textures"]
    assert keyed["base_color"]["path"] == "Assets/Imports/Stone Golem/texture.png"
    assert keyed["normal"]["path"] == "Assets/Imports/Stone Golem/texture_normal.png"
    assert (project / keyed["base_color"]["path"]).read_bytes() == b"png-base_color"
    assert (project / keyed["normal"]["path"]).read_bytes() == b"png-normal"


def test_a_texture_never_replaces_the_file_the_model_reads(unity, project, download):
    (download / "Stone_Golem.fbm").mkdir()
    (download / "Stone_Golem.fbm" / "texture_0.png").write_bytes(b"png-embedded")
    fbx, textures = _fbx_with_textures(download)
    _fbx(fbx, names=["texture_0.png"])
    other = download.parent / "other"
    other.mkdir()
    (other / "texture_0.png").write_bytes(b"png-other")
    textures["emission"] = str(other / "texture_0.png")
    request = _request(fbx)
    request["descriptor"]["extra"]["textures"] = textures

    result = _tool(SCENE, "import_model")(**request)

    assert result["success"] is True, result
    folder = project / "Assets/Imports/Stone Golem"
    assert (folder / "Stone_Golem.fbx").read_bytes() == fbx.read_bytes()
    assert (folder / "texture_0.png").read_bytes() == b"png-base_color"
    assert (folder / "texture_0_emission.png").read_bytes() == b"png-other"
    assert (folder / "Stone_Golem.fbm" / "texture_0.png").read_bytes() == b"png-embedded"


def test_a_second_import_gets_its_own_folder_and_a_numbered_name(unity, project, download):
    fbx, _textures = _fbx_with_textures(download)

    first = _tool(SCENE, "import_model")(**_request(fbx))
    second = _tool(SCENE, "import_model")(**_request(fbx))

    assert first["context"]["imported_nodes"] == ["Stone Golem"]
    assert second["context"]["imported_nodes"] == ["Stone Golem_2"]
    assert second["context"]["extra"]["folder"] == "Assets/Imports/Stone Golem_2"
    assert (project / "Assets/Imports/Stone Golem/Stone_Golem.fbx").is_file()
    assert (project / "Assets/Imports/Stone Golem_2/Stone_Golem.fbx").is_file()
    assert [warning["code"] for warning in second["context"]["warnings"]] == ["names_collided"]


def test_an_empty_result_is_a_failure(unity, project, download):
    fbx, _textures = _fbx_with_textures(download)
    unity.result_name = ""

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["success"] is False
    assert result["context"]["success"] is False
    assert result["context"]["imported_nodes"] == []
    assert result["error"] == "nothing_imported"


def test_a_lower_case_exception_class_is_named_after_its_module():
    result = model_import._failed("cut short", "import_failed", exc=struct.error("cut short"))

    assert result["_meta"] == {"dcc.error": {"type": "StructError"}}


def test_a_refused_import_leaves_no_copy(unity, project, download):
    fbx, _textures = _fbx_with_textures(download)
    unity.fail = BridgeRpcError(
        -32000, "Unity could not load a model from Assets/x.fbx /Users/alice/private.fbx"
    )

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["_meta"] == {"dcc.error": {"type": "BridgeRpcError"}}
    assert result["success"] is False
    assert result["error"] == "import_failed"
    assert "could not load" in result["context"]["error_message"]
    assert list((project / "Assets" / "Imports").iterdir()) == []


def test_an_unanswered_import_is_an_unknown_outcome_and_keeps_the_copy(unity, project, download):
    fbx, _textures = _fbx_with_textures(download)
    unity.fail = BridgeTimeoutError("no answer in 60 s")

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["success"] is False
    assert result["error"] == "outcome_unknown"
    assert (project / "Assets/Imports/Stone Golem/Stone_Golem.fbx").is_file()


def test_a_busy_editor_is_refused_before_anything_is_copied(unity, project, download):
    fbx, _textures = _fbx_with_textures(download)
    unity.session["is_compiling"] = True

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["error"] == "editor_busy"
    assert not (project / "Assets" / "Imports").exists()
    assert [method for method, _params in unity.calls] == ["meshy.session"]


def test_a_link_in_the_import_folder_is_refused(unity, project, download, tmp_path):
    fbx, _textures = _fbx_with_textures(download)
    outside = tmp_path / "outside"
    outside.mkdir()
    (project / "Assets" / "Imports").symlink_to(outside, target_is_directory=True)

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["error"] == "copy_failed"
    assert list(outside.iterdir()) == []


def test_a_junction_in_the_import_folder_is_refused(unity, project, download, junction):
    fbx, _textures = _fbx_with_textures(download)
    imports = project / "Assets" / "Imports"
    imports.mkdir()
    junction.add(str(imports))

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["error"] == "copy_failed"
    assert "is a link" in result["message"]
    assert list(imports.iterdir()) == []
    assert unity.calls == [("meshy.session", {})]


def test_textures_unity_cannot_wire_are_reported(unity, project, download):
    fbx, textures = _fbx_with_textures(download)
    del textures["roughness"]
    emission = download / "texture_0_emission.png"
    emission.write_bytes(b"png-emission")
    textures["emission"] = str(emission)
    request = _request(fbx)
    request["descriptor"]["extra"]["textures"] = textures

    result = _tool(SCENE, "import_model")(**request)

    assert result["success"] is True, result
    _method, params = unity.calls[-1]
    assert set(params["material_textures"]) == {"set", "base_color", "normal"}
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "unsupported_feature"
    assert "emission, metallic" in warning["message"]
    assert (project / "Assets/Imports/Stone Golem/texture_0_emission.png").is_file()


def test_a_material_the_editor_cannot_build_falls_back_with_a_warning(unity, project, download):
    fbx, textures = _fbx_with_textures(download)
    request = _request(fbx)
    request["descriptor"]["extra"]["textures"] = textures
    unity.delivery = {
        "status": "geometry_only",
        "reason": "Transparent base_color PNGs are unsupported.",
    }

    result = _tool(SCENE, "import_model")(**request)

    assert result["success"] is True
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "material_fallback"
    assert "Transparent" in warning["message"]


def test_unused_request_options_come_back_as_warnings(unity, project, download):
    fbx, _textures = _fbx_with_textures(download)
    request = _request(
        fbx, placement={"translate": [1, 2, 3]}, skip_existing=True, material_mode="skip"
    )
    request["extra"] = {"animation": False}

    result = _tool(SCENE, "import_model")(**request)

    warnings = result["context"]["warnings"]
    assert [warning["code"] for warning in warnings] == ["unsupported_feature"] * 3
    assert warnings[0]["message"].startswith("material_mode skip was ignored")
    assert "material_textures" not in unity.calls[-1][1]


def _import_animated(unity, download, clips, **extra):
    unity.animations = clips
    fbx, _textures = _fbx_with_textures(download)
    result = _tool(SCENE, "import_model")(**_request(fbx, extra=extra))
    assert result["success"] is True, result
    context = result["context"]
    fields = {key: value for key, value in context["extra"].items() if "imported_anim" in key}
    return fields, context["warnings"]


def test_the_clips_that_arrived_are_reported(unity, download):
    names = ["Walking", "Running"]

    fields, warnings = _import_animated(
        unity, download, names, animation=True, animation_names=names
    )

    assert fields == {"imported_animations": names, "imported_animation_count": 2}
    assert warnings == []


def test_a_missing_clip_is_reported_without_its_name(unity, download):
    _fields, warnings = _import_animated(
        unity, download, ["Walking"], animation=True, animation_names=["Walking", "Secret Dance"]
    )

    assert warnings == [
        {"code": "missing_animations", "message": "1 of 2 animations were imported"}
    ]


@pytest.mark.parametrize("names", [["Walking", 1], [["Walking"]], [None], "Walking", {"a": 1}, None])
def test_anything_but_a_list_of_names_counts_as_not_given(unity, download, names):
    fields, warnings = _import_animated(unity, download, ["Walking"], animation_names=names)

    assert fields == {"imported_animations": ["Walking"], "imported_animation_count": 1}
    assert warnings == []


def test_no_clip_is_imported_when_the_caller_wants_none(unity, download):
    fields, warnings = _import_animated(
        unity, download, ["rest"], animation=False, animation_names=[]
    )

    assert unity.calls[-1][1]["import_animation"] is False
    assert fields["imported_animations"] == []
    assert warnings == []


def test_glb_is_refused_as_an_unsupported_format(unity, download):
    glb = download / "model.glb"
    glb.write_bytes(b"glTF")

    result = _tool(SCENE, "import_model")(**_request(glb, "glb"))

    assert result["error"] == "unsupported_format"
    assert unity.calls == []


def test_mixing_the_older_path_with_a_descriptor_is_refused(unity, download):
    fbx, _textures = _fbx_with_textures(download)

    result = _tool(SCENE, "import_model")(path="Assets/model.fbx", **_request(fbx))

    assert result["error"] == "invalid_arguments"
    assert unity.calls == []


def test_neither_path_nor_descriptor_is_refused(unity):
    result = _tool(SCENE, "import_model")()

    assert result["success"] is False
    assert result["error"] == "invalid_arguments"
    assert result["message"] == "path or descriptor is required"
    assert unity.calls == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Stone Golem", "Stone Golem"),
        ("a/b\\c:d", "a_b_c_d"),
        ("..hidden~", "hidden"),
        ("", "model"),
        ("石像", "石像"),
    ],
)
def test_folder_names_are_safe(text, expected):
    assert model_import.safe_name(text) == expected


def test_the_editor_keeps_the_new_name_and_its_own_materials():
    handoff = (
        Path(__file__).parents[1] / "src/meshy_dcc_unity/unity_package/Editor/MeshyDccHandoff.cs"
    ).read_text(encoding="utf-8")
    rename = handoff.index("created.name = UniqueRootName(")
    # A reimport of the model keeps the name only when it is an instance override.
    assert (
        handoff.index("RecordPrefabInstancePropertyModifications(created)", rename) - rename < 300
    )
    keep = handoff[handoff.index("ApplyMaterialOrKeepOwn(MaterialPlan") :]
    assert "catch (Exception error)" in keep
    assert "sharedMaterials = original[i]" in keep
    assert "AssetDatabase.DeleteAsset(plan.Output)" in keep


# ── what may be copied ───────────────────────────────────────────────────────


def _codes(result):
    return [warning["code"] for warning in result["context"]["warnings"]]


def _copied(project: Path, name: str = "Stone Golem"):
    folder = project / "Assets" / "Imports" / name
    return sorted(
        path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()
    )


def test_a_texture_link_that_leaves_the_download_folder_is_not_copied(
    unity, project, download, tmp_path
):
    private = tmp_path / "private"
    private.mkdir()
    (private / "id_rsa.png").write_bytes(b"private")
    fbx, textures = _fbx_with_textures(download)
    (download / "texture_0.png").unlink()
    (download / "texture_0.png").symlink_to(private / "id_rsa.png")
    request = _request(fbx)
    request["descriptor"]["extra"]["textures"] = textures

    result = _tool(SCENE, "import_model")(**request)

    assert result["success"] is True, result
    assert "texture_0.png" not in _copied(project)
    assert "id_rsa.png" not in _copied(project)
    assert "missing_textures" in _codes(result)
    assert "base_color" in result["context"]["warnings"][-1]["message"]


@pytest.mark.parametrize("name", ["Evil.cs", "Plugin.dll", "Code.asmdef", "notes.txt"])
def test_a_listed_file_that_is_not_an_image_is_not_copied(unity, project, download, name):
    fbx, textures = _fbx_with_textures(download)
    other = download.parent / "other"
    other.mkdir()
    (other / name).write_bytes(b"code")
    textures["emission"] = str(other / name)
    request = _request(fbx)
    request["descriptor"]["extra"]["textures"] = textures

    result = _tool(SCENE, "import_model")(**request)

    assert result["success"] is True, result
    assert not any(path.endswith(Path(name).suffix) for path in _copied(project))
    assert not any(
        path.endswith(Path(name).suffix) for path in unity.calls[-1][1]["companion_paths"]
    )
    (warning,) = [w for w in result["context"]["warnings"] if w["code"] == "missing_textures"]
    assert "emission" in warning["message"]


def test_an_fbm_folder_that_is_a_link_is_not_followed(unity, project, download, tmp_path):
    outside = tmp_path / "home_ssh"
    outside.mkdir()
    (outside / "key.png").write_bytes(b"private")
    fbx = _fbx(download / "Stone_Golem.fbx")
    (download / "Stone_Golem.fbm").symlink_to(outside, target_is_directory=True)

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx"]


def test_an_fbm_folder_that_is_a_junction_is_not_followed(unity, project, download, junction):
    fbx = _fbx(download / "Stone_Golem.fbx")
    fbm = download / "Stone_Golem.fbm"
    fbm.mkdir()
    (fbm / "key.png").write_bytes(b"private")
    junction.add(str(fbm))

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx"]


def test_links_in_the_fbm_folder_are_not_followed(unity, project, download, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.png").write_bytes(b"private")
    fbm = download / "Stone_Golem.fbm"
    fbm.mkdir()
    (fbm / "real.png").write_bytes(b"png")
    (fbm / "leak.png").symlink_to(outside / "outside.png")
    (fbm / "leak_dir").symlink_to(outside, target_is_directory=True)
    fbx = _fbx(download / "Stone_Golem.fbx")

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbm/real.png", "Stone_Golem.fbx"]
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "missing_textures"
    assert "Stone_Golem.fbm/leak.png" in warning["message"]


@pytest.fixture
def no_network(monkeypatch):
    """Fail the test when anything asks the file system about a path on a network share."""
    touched = []

    def guard(original):
        def checked(path, *args, **kwargs):
            text = os.fspath(path)
            if isinstance(text, str) and ("server" in text or "evil" in text):
                touched.append(text)
                raise AssertionError(f"opened {text}")
            return original(path, *args, **kwargs)

        return checked

    monkeypatch.setattr(os, "stat", guard(os.stat))
    monkeypatch.setattr(os.path, "realpath", guard(os.path.realpath))
    return touched


@pytest.mark.parametrize(
    "location", ["//server/share/a.png", "\\\\server\\share\\a.png", "//?/UNC/server/share/a.png"]
)
def test_a_texture_on_a_network_share_is_never_opened(
    unity, project, download, no_network, location
):
    fbx, textures = _fbx_with_textures(download)
    textures["emission"] = location
    request = _request(fbx)
    request["descriptor"]["extra"]["textures"] = textures

    result = _tool(SCENE, "import_model")(**request)

    assert result["success"] is True, result
    assert no_network == []
    assert "emission" in result["context"]["warnings"][-1]["message"]


def test_obj_names_on_a_network_share_are_never_opened(unity, project, download, no_network):
    (download / "golem.mtl").write_text(
        "newmtl m\nmap_Kd \\\\evil\\share\\a.png\nmap_Ks //evil/share/b.png\n", encoding="utf-8"
    )
    obj = download / "golem.obj"
    obj.write_text(
        "mtllib //server/share/a.mtl\nmtllib golem.mtl\nv 0 0 0\nf 1 1 1\n", encoding="utf-8"
    )

    result = _tool(SCENE, "import_model")(**_request(obj, "obj"))

    assert result["success"] is True, result
    assert no_network == []
    assert _copied(project) == ["golem.mtl", "golem.obj"]


def test_obj_brings_only_material_libraries_and_images(unity, project, download):
    (download / "evil.cs").write_text("class Evil {}", encoding="utf-8")
    (download / "payload.dll").write_bytes(b"MZ")
    (download / "diffuse.png").write_bytes(b"png")
    (download / "golem.mtl").write_text(
        "newmtl m\nmap_Kd diffuse.png\nmap_Ks payload.dll\n", encoding="utf-8"
    )
    obj = download / "golem.obj"
    obj.write_text("mtllib golem.mtl evil.cs\nv 0 0 0\nf 1 1 1\n", encoding="utf-8")

    result = _tool(SCENE, "import_model")(**_request(obj, "obj"))

    assert result["success"] is True, result
    assert _copied(project) == ["diffuse.png", "golem.mtl", "golem.obj"]
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "missing_textures"
    assert "payload.dll" in warning["message"]


def test_obj_maps_written_with_backslashes_are_found(unity, project, download):
    (download / "maps").mkdir()
    (download / "maps" / "diffuse.png").write_bytes(b"png")
    (download / "golem.mtl").write_text("newmtl m\nmap_Kd maps\\diffuse.png\n", encoding="utf-8")
    obj = download / "golem.obj"
    obj.write_text("mtllib golem.mtl\nv 0 0 0\nf 1 1 1\n", encoding="utf-8")

    result = _tool(SCENE, "import_model")(**_request(obj, "obj"))

    assert result["success"] is True, result
    assert _copied(project) == ["golem.mtl", "golem.obj", "maps/diffuse.png"]


@pytest.mark.parametrize("target", ["model.obj", "passwd"])
def test_a_model_link_to_another_kind_of_file_is_refused(unity, project, download, target):
    real = download / target
    real.write_text("v 0 0 0\n", encoding="utf-8")
    alias = download / "alias.fbx"
    alias.symlink_to(real)

    result = _tool(SCENE, "import_model")(**_request(alias))

    assert result["error"] == "unsupported_format"
    assert not (project / "Assets" / "Imports").exists()


def test_a_texture_role_never_becomes_part_of_a_path(unity, project, download):
    fbx, textures = _fbx_with_textures(download)
    other = download.parent / "other"
    other.mkdir()
    (other / "texture_0.png").write_bytes(b"png-other")
    textures["../../Editor/x"] = str(other / "texture_0.png")
    request = _request(fbx)
    request["descriptor"]["extra"]["textures"] = textures

    result = _tool(SCENE, "import_model")(**request)

    assert result["success"] is True, result
    copied = _copied(project)
    assert "texture_0_Editor_x.png" in [Path(path).name for path in copied]
    assert all("/" not in path for path in copied)
    assert not (project / "Assets" / "Editor").exists()


# ── what an FBX names beside it ──────────────────────────────────────────────


def test_an_fbx_brings_the_images_it_names_beside_it(unity, project, download):
    (download / "maps").mkdir()
    (download / "maps" / "wood.png").write_bytes(b"png-wood")
    (download / "bark.png").write_bytes(b"png-bark")
    fbx = _fbx(
        download / "Stone_Golem.fbx",
        names=["maps/wood.png", "C:\\Users\\artist\\textures\\bark.png"],
    )

    result = _tool(SCENE, "import_model")(**_request(fbx))
    shutil.rmtree(download)

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx", "bark.png", "maps/wood.png"]
    assert sorted(unity.calls[-1][1]["companion_paths"]) == [
        "Assets/Imports/Stone Golem/bark.png",
        "Assets/Imports/Stone Golem/maps/wood.png",
    ]
    assert result["context"]["warnings"] == []


def test_images_an_fbx_names_but_lacks_are_reported(unity, project, download):
    fbx = _fbx(
        download / "Stone_Golem.fbx", names=["gone.png", "E2E|Take.tak"], embedded=["inside.png"]
    )

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["success"] is True, result
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "missing_textures"
    assert "gone.png" in warning["message"]
    assert "inside.png" not in warning["message"]
    assert "Take" not in warning["message"]


# ── empty geometry, a busy main thread, a lost response ──────────────────────


def test_a_model_without_vertices_is_nothing_imported_and_leaves_no_copy(unity, project, download):
    fbx, _textures = _fbx_with_textures(download)
    unity.fail = BridgeRpcError(-32000, "Imported asset contains no geometry.")

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["success"] is False
    assert result["error"] == "nothing_imported"
    assert list((project / "Assets" / "Imports").iterdir()) == []


def test_an_editor_that_turns_busy_after_the_copy_is_editor_busy_and_leaves_no_copy(
    unity, project, download
):
    handoff = (
        Path(__file__).parents[1] / "src/meshy_dcc_unity/unity_package/Editor/MeshyDccHandoff.cs"
    ).read_text(encoding="utf-8")
    assert f'"{model_import.EDITOR_BUSY}."' in handoff
    unity.fail = BridgeRpcError(-32000, f"{model_import.EDITOR_BUSY}.")
    fbx, _textures = _fbx_with_textures(download)

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["error"] == "editor_busy"
    assert list((project / "Assets" / "Imports").iterdir()) == []


def test_a_model_unity_logged_an_import_error_for_is_import_failed_and_leaves_no_copy(
    unity, project, download
):
    handoff = (
        Path(__file__).parents[1] / "src/meshy_dcc_unity/unity_package/Editor/MeshyDccHandoff.cs"
    ).read_text(encoding="utf-8")
    prefix = "Unity's import log reports an error: "
    assert prefix in handoff
    fbx, _textures = _fbx_with_textures(download)
    unity.fail = BridgeRpcError(-32000, f"{prefix}Couldn't read file Assets/Imports/a/a.fbx.")

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["success"] is False
    assert result["error"] == "import_failed"
    assert "Couldn't read file" in result["message"]
    assert list((project / "Assets" / "Imports").iterdir()) == []


def test_the_editor_refuses_a_model_without_vertices_before_instantiating():
    handoff = (
        Path(__file__).parents[1] / "src/meshy_dcc_unity/unity_package/Editor/MeshyDccHandoff.cs"
    ).read_text(encoding="utf-8")
    check = handoff.index("meshes.Length == 0 || (instantiate && vertices == 0)")
    assert check < handoff.index("PrefabUtility.InstantiatePrefab(model")
    assert model_import.EMPTY_GEOMETRY in handoff[check : check + 200]


def test_the_import_waits_for_the_main_thread_before_asking_for_the_session(
    unity, project, download
):
    fbx, _textures = _fbx_with_textures(download)
    unity.blocked_checks = 3

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["success"] is True, result
    assert [method for method, _params in unity.calls] == [
        "meshy.session",
        "meshy.model.instantiate",
    ]


def test_a_main_thread_that_never_dispatches_is_refused_before_copying(
    unity, project, download, monkeypatch
):
    fbx, _textures = _fbx_with_textures(download)
    unity.blocked_checks = 10**9
    monkeypatch.setattr(model_import, "_READY_WAIT_SECONDS", 0)

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["error"] == "host_unavailable"
    assert unity.calls == []
    assert not (project / "Assets" / "Imports").exists()


def test_a_response_too_large_after_the_import_keeps_the_copy(unity, project, download):
    fbx, _textures = _fbx_with_textures(download)
    unity.fail = BridgeRpcError(
        -32003, "Unity response exceeds 900 KiB; request a smaller bounded result."
    )

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["success"] is False
    assert result["error"] == "outcome_unknown"
    assert result["context"]["folder"] == "Assets/Imports/Stone Golem"
    assert (project / "Assets/Imports/Stone Golem/Stone_Golem.fbx").is_file()


def test_files_beside_a_linked_model_are_found_next_to_the_link(unity, project, download, tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    real = _fbx(store / "ab12.fbx", names=["chair_wood.png"])
    (download / "chair.fbm").mkdir()
    (download / "chair.fbm" / "embedded.png").write_bytes(b"png")
    (download / "chair_wood.png").write_bytes(b"png-wood")
    (download / "chair.fbx").symlink_to(real)

    result = _tool(SCENE, "import_model")(**_request(download / "chair.fbx"))

    assert result["success"] is True, result
    assert _copied(project) == ["chair.fbm/embedded.png", "chair.fbx", "chair_wood.png"]
    assert (project / "Assets/Imports/Stone Golem/chair.fbx").read_bytes() == real.read_bytes()


def test_a_file_the_model_names_keeps_its_name(unity, project, download):
    (download / "aux.png").write_bytes(b"png")
    (download / "~bark.png").write_bytes(b"png")
    fbx = _fbx(download / "Stone_Golem.fbx", names=["aux.png", "~bark.png"])

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx", "aux.png", "~bark.png"]


def test_a_link_in_the_fbm_folder_the_fbx_names_is_copied_under_a_shortened_name(
    unity, project, download
):
    stem = "Golem_" + "x" * 70
    (download / "real_tex.png").write_bytes(b"png")
    (download / f"{stem}.fbm").mkdir()
    (download / f"{stem}.fbm" / "tex.png").symlink_to(download / "real_tex.png")
    fbx = _fbx(download / f"{stem}.fbx", names=["tex.png"])

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["success"] is True, result
    copy_stem = model_import.safe_name(stem)
    assert f"{copy_stem}.fbm/tex.png" in _copied(project)
    assert result["context"]["warnings"] == []


# ── small edges ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("extra", [[], "", False, 0])
def test_extra_that_is_not_an_object_is_refused(unity, download, extra):
    fbx, _textures = _fbx_with_textures(download)

    result = _tool(SCENE, "import_model")(**_request(fbx, extra=extra))

    assert result["error"] == "invalid_arguments"
    assert unity.calls == []


def test_a_blank_display_name_falls_back_to_the_asset_id(unity, download):
    fbx, _textures = _fbx_with_textures(download)
    request = _request(fbx)
    request["descriptor"]["extra"]["display_name"] = "   "

    result = _tool(SCENE, "import_model")(**request)

    assert result["context"]["imported_nodes"] == ["Stone Golem"]


def test_an_empty_material_mode_is_the_default(unity, download):
    fbx, _textures = _fbx_with_textures(download)

    result = _tool(SCENE, "import_model")(**_request(fbx, material_mode=""))

    assert result["success"] is True
    assert result["context"]["warnings"] == []


def test_a_name_windows_keeps_for_a_device_is_not_used(unity, project, download):
    fbx, _textures = _fbx_with_textures(download)
    request = _request(fbx)
    request["descriptor"]["extra"]["display_name"] = "CON"

    result = _tool(SCENE, "import_model")(**request)

    assert result["context"]["extra"]["folder"] == "Assets/Imports/CON_"


@pytest.mark.parametrize(
    ("display_name", "expected"),
    [("\x00", "Stone Golem"), ("Evil\x00Hidden", "EvilHidden"), ("Two\r\nLines\x1f", "TwoLines")],
)
def test_control_characters_never_reach_the_name(unity, project, download, display_name, expected):
    fbx, _textures = _fbx_with_textures(download)
    request = _request(fbx)
    request["descriptor"]["extra"]["display_name"] = display_name

    result = _tool(SCENE, "import_model")(**request)

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == [expected]
    assert result["context"]["warnings"] == []
    assert result["context"]["extra"]["folder"] == f"Assets/Imports/{expected}"
    assert [path.name for path in (project / "Assets" / "Imports").iterdir()] == [expected]


def test_an_asset_id_of_control_characters_falls_back_to_the_file_name(unity, download):
    fbx, _textures = _fbx_with_textures(download)
    request = _request(fbx)
    request["descriptor"]["asset_id"] = "\x01\x02"
    request["descriptor"]["extra"]["display_name"] = "\x00"

    result = _tool(SCENE, "import_model")(**request)

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["Stone_Golem"]


def test_the_editor_refuses_control_characters_in_the_name():
    handoff = (
        Path(__file__).parents[1] / "src/meshy_dcc_unity/unity_package/Editor/MeshyDccHandoff.cs"
    ).read_text(encoding="utf-8")
    requested = handoff[handoff.index("private static string RequestedName(") :]
    requested = requested[: requested.index("return name;")]
    assert "name.Any(c => c < ' ')" in requested


def test_a_dangling_meta_link_takes_the_folder_name(unity, project, download, tmp_path):
    fbx, _textures = _fbx_with_textures(download)
    imports = project / "Assets" / "Imports"
    imports.mkdir()
    (imports / "Stone Golem.meta").symlink_to(tmp_path / "nowhere.meta")

    result = _tool(SCENE, "import_model")(**_request(fbx))

    assert result["context"]["extra"]["folder"] == "Assets/Imports/Stone Golem_2"


# ── the older path and tool ─────────────────────────────────────────────────


def test_the_older_tool_forwards_its_arguments_unchanged(unity, project):
    texture_set = {
        "set": 0,
        "base_color": {
            "key": "texture_0_base_color",
            "path": "Assets/M/t.png",
            "bytes": 1,
            "sha256": "0" * 64,
        },
    }
    (project / "Assets" / "M").mkdir()
    (project / "Assets" / "M" / "model.fbx").write_bytes(b"fbx")
    unity.calls.clear()
    original = unity.call_host

    def record_only(method, params=None):
        unity.calls.append((method, dict(params or {})))
        return {
            "path": params["path"],
            "name": "model",
            "instance_id": "7",
            "material_delivery": {"status": "verified"},
        }

    model_import.bridge.call_host = record_only
    try:
        result = _tool(LEGACY, "instantiate_model")(
            path="Assets/M/model.fbx", material_root="Assets/M", material_textures=texture_set
        )
    finally:
        model_import.bridge.call_host = original

    assert unity.calls == [
        (
            "meshy.model.instantiate",
            {
                "path": "Assets/M/model.fbx",
                "material_root": "Assets/M",
                "material_textures": texture_set,
            },
        )
    ]
    assert result["success"] is True
    assert result["message"] == "Unity model instantiated."
    assert result["context"]["name"] == "model"
    assert result["context"]["instance_id"] == "7"
    assert result["context"]["imported_nodes"] == ["model"]


def test_the_new_tool_takes_the_older_path(unity, project):
    (project / "Assets" / "model.fbx").write_bytes(b"fbx")

    result = _tool(SCENE, "import_model")(path="Assets/model.fbx")

    assert result["success"] is True
    assert unity.calls == [("meshy.model.instantiate", {"path": "Assets/model.fbx"})]
    assert result["context"]["imported_nodes"] == ["model"]


def test_the_older_tool_stays_listed_and_points_to_the_new_one():
    legacy = _schema(LEGACY, "instantiate_model")
    assert legacy["input_schema"]["required"] == ["path"]
    assert "unity_scene__import_model" in legacy["description"]
    assert "unity_scene__import_model" in (LEGACY / "SKILL.md").read_text(encoding="utf-8")
