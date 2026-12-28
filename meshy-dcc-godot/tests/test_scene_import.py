"""Scene import: godot_scene__import_model, the older tool, and the declaration."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from jsonschema import Draft202012Validator
from meshy_dcc_core.bridge import BridgeConnectionError, BridgeRpcError, BridgeTimeoutError

from meshy_dcc_godot import _scene_import_capability as capability
from meshy_dcc_godot import model_import

SKILLS = Path(__file__).parents[1] / "src" / "meshy_dcc_godot" / "skills"
SCENE = SKILLS / "godot-scene"
LEGACY = SKILLS / "meshy-godot"
SERVER = Path(__file__).parents[1] / "src" / "meshy_dcc_godot" / "server.py"


class FakeGodot:
    """The editor side of the session, prepare_asset and import_model commands."""

    def __init__(self, project: Path) -> None:
        self.project = project
        self.calls = []
        self.children = set()
        self.scene_open = True
        self.imported = set()
        self.scanning_polls = 0
        self.never_import = False
        self.fail_import = None
        self.result_name = None
        self.animations = []

    def _file(self, res_path: str) -> Path:
        assert res_path.startswith("res://")
        return self.project / res_path[len("res://") :]

    def call_host(self, method, params=None):
        params = dict(params or {})
        self.calls.append((method, params))
        if method == "meshy.session":
            state = {
                "workspace": str(self.project),
                "scene": "res://main.tscn" if self.scene_open else "",
                "scene_open": self.scene_open,
                "filesystem_scanning": self.scanning_polls > 0,
                "filesystem_importing": False,
            }
            if self.scanning_polls > 0:
                self.scanning_polls -= 1
            if "asset_path" in params:
                state["asset_ready"] = (
                    params["asset_path"] in self.imported and not state["filesystem_scanning"]
                )
            return state
        if method == "meshy.prepare_asset":
            assert self._file(params["path"]).is_file()
            if not self.never_import:
                self.imported.add(params["path"])
                self.scanning_polls = max(self.scanning_polls, 2)
            return {"scan_started": True, "path": params["path"]}
        assert method == "meshy.import_model"
        if self.fail_import is not None:
            raise self.fail_import
        if any(ord(c) < 32 for c in params.get("name") or ""):
            # meshy_dcc.gd refuses it before adding anything to the scene.
            raise BridgeRpcError(
                -32000, "Model name must be a single node name without control characters"
            )
        assert params["path"] in self.imported
        assert self._file(params["path"]).is_file()
        name = params.get("name") or Path(params["path"]).stem
        if name in self.children:
            assert params.get("unique_name") is True
            base, number = name, 2
            while name in self.children:
                name = f"{base}_{number}"
                number += 1
        if self.result_name is not None:
            name = self.result_name
        self.children.add(name)
        return {
            "host_pid": 1,
            "workspace": str(self.project),
            "asset_path": params["path"],
            "scene_path": "res://main.tscn",
            "object": {
                "name": name,
                "type": "Node3D",
                "mesh_instance_count": 1,
                "vertex_count": 507,
                "triangle_count": 968,
            },
            "animations": self.animations,
            "saved": False,
        }


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "GodotProject"
    folder.mkdir()
    (folder / "project.godot").write_text("config_version=5\n", encoding="utf-8")
    return folder


@pytest.fixture
def godot(monkeypatch, project):
    fake = FakeGodot(project)
    monkeypatch.setattr(model_import.bridge, "call_host", fake.call_host)
    monkeypatch.setattr(model_import, "_POLL_SECONDS", 0)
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


def _tool(skill: Path):
    spec = importlib.util.spec_from_file_location(
        f"godot_import_{skill.name}", skill / "scripts" / "import_model.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main


def _request(path: Path, fmt: str = "glb", **overrides):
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


def _glb(download: Path, name: str = "Stone_Golem.glb", **document) -> Path:
    """A GLB file: a JSON chunk (the *document* sections given) and a small binary chunk."""
    content = {"asset": {"version": "2.0"}, "buffers": [{"byteLength": 4}], **document}
    data = json.dumps(content).encode("utf-8")
    data += b" " * (-len(data) % 4)
    chunks = struct.pack("<II", len(data), 0x4E4F534A) + data
    chunks += struct.pack("<II", 4, 0x004E4942) + b"\x00\x00\x00\x00"
    path = download / name
    path.write_bytes(struct.pack("<4sII", b"glTF", 2, 12 + len(chunks)) + chunks)
    return path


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


# ── declaration ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("error", "name"),
    [
        (ValueError("/Users/alice/private.glb"), "ValueError"),
        (struct.error("cut short"), "StructError"),
    ],
)
def test_unexpected_editor_exception_keeps_only_its_class(godot, download, error, name):
    godot.fail_import = error

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["error"] == "import_failed"
    assert result["_meta"] == {"dcc.error": {"type": name}}


def test_declaration_names_the_godot_scene_import_tool():
    declared = capability.SCENE_IMPORT_CAPABILITY
    assert declared == {
        "version": 1,
        "skill": "godot-scene",
        "tool": "godot_scene__import_model",
        "formats": ["glb"],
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
        "self._context_monitor.start()", start
    )


# ── the standard request ─────────────────────────────────────────────────────


def test_tool_schema_accepts_the_standard_request_and_the_older_path(tmp_path):
    validator = Draft202012Validator(_schema(SCENE, "import_model")["input_schema"])

    assert validator.is_valid(_request(tmp_path / "model.glb"))
    assert validator.is_valid({"path": "res://assets/meshy/hero.glb", "name": "Hero"})
    assert validator.is_valid({"path": "res://assets/imports/Hero/hero.fbx"})
    assert not validator.is_valid({"path": "res://scenes/main.tscn"})
    assert _schema(SCENE, "import_model")["timeout_hint_secs"] == 120


def test_one_call_copies_scans_waits_and_instances(godot, project, download):
    glb = _glb(download)

    result = _tool(SCENE)(**_request(glb))

    assert result["success"] is True, result
    context = result["context"]
    assert context["success"] is True
    assert context["imported_nodes"] == ["Stone Golem"]
    assert context["warnings"] == []
    asset = "res://assets/imports/Stone Golem/Stone_Golem.glb"
    assert context["extra"]["asset_path"] == asset
    methods = [method for method, _params in godot.calls]
    assert methods[0] == "meshy.session"
    assert methods[1] == "meshy.prepare_asset"
    assert methods[-1] == "meshy.import_model"
    assert methods.count("meshy.session") >= 3  # waited while the editor scanned
    assert godot.calls[-1][1] == {
        "path": asset,
        "name": "Stone Golem",
        "unique_name": True,
        "animation": True,
    }
    assert (project / "assets/imports/Stone Golem/Stone_Golem.glb").read_bytes() == glb.read_bytes()


def test_the_scene_still_finds_its_file_after_the_download_folder_is_deleted(
    godot, project, download
):
    glb = _glb(download)

    result = _tool(SCENE)(**_request(glb))
    shutil.rmtree(download)

    assert result["success"] is True, result
    instanced = godot.calls[-1][1]["path"]
    assert (project / instanced[len("res://") :]).is_file()
    assert str(download) not in instanced


def test_fbx_brings_its_textures_and_media(godot, project, download):
    (download / "Stone_Golem.fbm").mkdir()
    (download / "Stone_Golem.fbm" / "embedded.png").write_bytes(b"png-embedded")
    fbx = download / "Stone_Golem.fbx"
    fbx.write_bytes(b"fbx-binary")
    base = download / "texture_0.png"
    base.write_bytes(b"png-base")
    request = _request(fbx, "fbx")
    request["descriptor"]["extra"]["textures"] = {"base_color": str(base)}

    result = _tool(SCENE)(**request)
    shutil.rmtree(download)

    assert result["success"] is True, result
    folder = project / "assets/imports/Stone Golem"
    assert (folder / "Stone_Golem.fbx").is_file()
    assert (folder / "texture_0.png").read_bytes() == b"png-base"
    assert (folder / "Stone_Golem.fbm" / "embedded.png").is_file()
    assert result["context"]["extra"]["copied_files"] == 3


def test_different_textures_with_one_name_get_their_own_copies(godot, project, download):
    fbx = download / "Stone_Golem.fbx"
    fbx.write_bytes(b"fbx-binary")
    textures = {}
    for role in ("base_color", "normal"):
        folder = download.parent / f"elsewhere_{role}"
        folder.mkdir()
        (folder / "texture.png").write_bytes(f"png-{role}".encode())
        textures[role] = str(folder / "texture.png")
    request = _request(fbx, "fbx")
    request["descriptor"]["extra"]["textures"] = textures

    result = _tool(SCENE)(**request)

    assert result["success"] is True, result
    folder = project / "assets/imports/Stone Golem"
    assert (folder / "texture.png").read_bytes() == b"png-base_color"
    assert (folder / "texture_normal.png").read_bytes() == b"png-normal"
    assert (folder / "Stone_Golem.fbx").read_bytes() == b"fbx-binary"


def test_neither_path_nor_descriptor_is_refused(godot):
    result = _tool(SCENE)()

    assert result["success"] is False
    assert result["error"] == "invalid_arguments"
    assert result["message"] == "path or descriptor is required"
    assert godot.calls == []


def test_a_glb_is_preferred_over_an_fbx(godot, download):
    glb = _glb(download)
    fbx = download / "Stone_Golem.fbx"
    fbx.write_bytes(b"fbx")
    request = _request(glb)
    request["descriptor"]["variants"] = [
        {"local_path": str(fbx), "format": "fbx"},
        {"local_path": str(glb), "format": "glb"},
    ]

    result = _tool(SCENE)(**request)

    assert result["context"]["extra"]["format"] == "glb"


def test_a_second_import_gets_its_own_folder_and_a_numbered_name(godot, project, download):
    glb = _glb(download)

    first = _tool(SCENE)(**_request(glb))
    second = _tool(SCENE)(**_request(glb))

    assert first["context"]["imported_nodes"] == ["Stone Golem"]
    assert second["context"]["imported_nodes"] == ["Stone Golem_2"]
    assert (
        second["context"]["extra"]["asset_path"]
        == "res://assets/imports/Stone Golem_2/Stone_Golem.glb"
    )
    assert [warning["code"] for warning in second["context"]["warnings"]] == ["names_collided"]


def test_an_empty_result_is_a_failure(godot, download):
    godot.result_name = ""

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["success"] is False
    assert result["context"]["imported_nodes"] == []
    assert result["error"] == "nothing_imported"


def test_without_an_open_scene_nothing_is_copied(godot, project, download):
    godot.scene_open = False

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["error"] == "no_open_scene"
    assert not (project / "assets").exists()
    assert [method for method, _params in godot.calls] == ["meshy.session"]


def test_a_file_godot_never_imports_fails_without_touching_the_scene(
    godot, monkeypatch, project, download
):
    godot.never_import = True
    monkeypatch.setattr(model_import, "_IDLE_SECONDS", 0)

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["success"] is False
    assert result["error"] == "import_failed"
    methods = [method for method, _params in godot.calls]
    assert "meshy.import_model" not in methods
    assert methods.count("meshy.prepare_asset") == model_import._RESCANS + 1
    assert list((project / "assets" / "imports").iterdir()) == []


def test_an_import_still_running_at_the_deadline_keeps_the_copy(
    godot, monkeypatch, project, download
):
    godot.scanning_polls = 10**9
    monkeypatch.setattr(model_import, "READY_TIMEOUT_SECONDS", 0.05)

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["error"] == "import_timeout"
    assert "meshy.import_model" not in [method for method, _params in godot.calls]
    assert (project / "assets/imports/Stone Golem/Stone_Golem.glb").is_file()


def test_a_refused_instance_leaves_no_copy(godot, project, download):
    godot.fail_import = BridgeRpcError(
        -32000, "Imported GLB root is not a Node3D /Users/alice/private.fbx"
    )

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["_meta"] == {"dcc.error": {"type": "BridgeRpcError"}}
    assert result["error"] == "import_failed"
    assert "not a Node3D" in result["context"]["error_message"]
    assert list((project / "assets" / "imports").iterdir()) == []


def test_an_unanswered_instance_is_an_unknown_outcome(godot, project, download):
    godot.fail_import = BridgeTimeoutError("no answer in 60 s")

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["error"] == "outcome_unknown"
    assert (project / "assets/imports/Stone Golem/Stone_Golem.glb").is_file()


def test_unused_request_options_come_back_as_warnings(godot, download):
    glb = _glb(download)
    texture = download / "texture_0.png"
    texture.write_bytes(b"png")
    request = _request(glb, placement={"translate": [1, 2, 3]}, material_mode="default_gray")
    request["descriptor"]["extra"]["textures"] = {"base_color": str(texture)}

    result = _tool(SCENE)(**request)

    assert result["success"] is True
    codes = [warning["code"] for warning in result["context"]["warnings"]]
    assert codes == ["unsupported_feature"] * 3


def _import_animations(godot, download, names, **extra):
    godot.animations = names
    result = _tool(SCENE)(**_request(_glb(download), extra=extra))
    assert result["success"] is True, result
    context = result["context"]
    fields = {key: value for key, value in context["extra"].items() if "animation" in key}
    return fields, context["warnings"]


def test_the_animations_in_the_scene_are_reported(godot, download):
    fields, warnings = _import_animations(
        godot, download, ["Running", "Walking"], animation_names=["Walking", "Running"]
    )

    assert fields == {
        "imported_animations": ["Running", "Walking"],
        "imported_animation_count": 2,
        "expected_animation_count": 2,
    }
    assert warnings == []


def test_a_missing_animation_is_reported_without_its_name(godot, download):
    fields, warnings = _import_animations(
        godot, download, ["Walking"], animation_names=["Walking", "Secret Dance"]
    )

    assert (fields["imported_animation_count"], fields["expected_animation_count"]) == (1, 2)
    assert [warning["code"] for warning in warnings] == ["missing_animations"]
    assert "Secret Dance" not in str(warnings)


def test_animations_are_reported_when_the_caller_names_none(godot, download):
    fields, warnings = _import_animations(godot, download, ["RESET", "Walking"])

    assert fields == {"imported_animations": ["Walking"], "imported_animation_count": 1}
    assert warnings == []


@pytest.mark.parametrize(
    "in_godot, in_file, reported",
    [
        # Replaced characters, and an ending that turns looping on.
        (
            ["a_b", "Walk", "Run2"],
            ["a/b", "Walk_loop", "Run-cycle2"],
            ["a/b", "Walk_loop", "Run-cycle2"],
        ),
        (["Walk", "Walk_loop"], ["Walk", "Walk_loop"], ["Walk", "Walk_loop"]),
        # Nothing tells which one became which, but both are there.
        (["a_b", "a_b2"], ["a/b", "a:b"], ["a_b", "a_b2"]),
    ],
)
def test_names_godot_changed_do_not_count_as_missing(godot, download, in_godot, in_file, reported):
    fields, warnings = _import_animations(godot, download, in_godot, animation_names=in_file)

    assert fields["imported_animations"] == reported
    assert fields["imported_animation_count"] == len(in_file)
    assert warnings == []


def test_an_unclear_name_does_not_hide_a_missing_animation(godot, download):
    fields, warnings = _import_animations(
        godot, download, ["a_b", "Other"], animation_names=["a/b", "a:b", "Walk"]
    )

    assert fields["imported_animation_count"] == 1
    assert [warning["message"] for warning in warnings] == ["1 of 3 animations were imported"]


def test_a_number_in_the_files_own_name_is_not_a_changed_name(godot, download):
    fields, warnings = _import_animations(godot, download, ["Walk1"], animation_names=["Walk2"])

    assert fields["imported_animation_count"] == 0
    assert [warning["code"] for warning in warnings] == ["missing_animations"]


@pytest.mark.parametrize("names", [["a/b", "a:b", 1], ["a_b", None], [1], "a_b", {"a_b": 1}, None])
def test_anything_but_a_list_of_names_counts_as_not_given(godot, download, names):
    fields, warnings = _import_animations(
        godot, download, ["RESET", "a_b", "a_b2"], animation_names=names
    )

    assert fields == {"imported_animations": ["a_b", "a_b2"], "imported_animation_count": 2}
    assert warnings == []


def test_an_empty_list_means_a_rig_without_animations(godot, download):
    fields, warnings = _import_animations(godot, download, [], animation_names=[])

    assert fields == {
        "imported_animations": [],
        "imported_animation_count": 0,
        "expected_animation_count": 0,
    }
    assert warnings == []


def test_an_addon_that_reports_no_animations_gets_no_check(godot, download):
    fields, warnings = _import_animations(godot, download, None, animation_names=["Walking"])

    assert fields == {}
    assert warnings == []


def test_the_editor_is_told_to_leave_the_animation_out(godot, download):
    _import_animations(godot, download, [], animation=False)

    assert godot.calls[-1][1]["animation"] is False


@pytest.mark.parametrize("request_extra", [{}, {"skeletal": True, "animation_names": []}])
def test_animation_the_project_keeps_is_reported(godot, download, request_extra):
    fields, warnings = _import_animations(
        godot, download, ["rest"], animation=False, **request_extra
    )

    assert fields["imported_animations"] == ["rest"]
    assert [warning["code"] for warning in warnings] == ["unsupported_feature"]


def test_a_rig_without_animations_gets_no_warning(godot, download):
    _fields, warnings = _import_animations(
        godot, download, [], skeletal=True, animation=False, animation_names=[]
    )

    assert warnings == []


def test_other_formats_are_refused(godot, download):
    obj = download / "model.obj"
    obj.write_text("v 0 0 0\n", encoding="utf-8")

    result = _tool(SCENE)(**_request(obj, "obj"))

    assert result["error"] == "unsupported_format"
    assert godot.calls == []


def test_mixing_the_older_path_with_a_descriptor_is_refused(godot, download):
    result = _tool(SCENE)(path="res://assets/meshy/a.glb", **_request(_glb(download)))

    assert result["error"] == "invalid_arguments"
    assert godot.calls == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Stone Golem", "Stone Golem"),
        ("a/b\\c:d", "a_b_c_d"),
        ("v1.2@x", "v1_2_x"),
        ("", "model"),
        ("石像", "石像"),
    ],
)
def test_folder_names_are_safe(text, expected):
    assert model_import.safe_name(text) == expected


# ── what may be copied ───────────────────────────────────────────────────────


def _codes(result):
    return [warning["code"] for warning in result["context"]["warnings"]]


def _copied(project: Path, name: str = "Stone Golem"):
    folder = project / "assets" / "imports" / name
    return sorted(
        path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file()
    )


def _fbx_request(download: Path, textures=None, **fbx):
    model = _fbx(download / "Stone_Golem.fbx", **fbx)
    request = _request(model, "fbx")
    if textures is not None:
        request["descriptor"]["extra"]["textures"] = textures
    return request


def test_a_texture_link_that_leaves_the_download_folder_is_not_copied(
    godot, project, download, tmp_path
):
    private = tmp_path / "private"
    private.mkdir()
    (private / "id_rsa.png").write_bytes(b"private")
    (download / "texture_0.png").symlink_to(private / "id_rsa.png")

    result = _tool(SCENE)(**_fbx_request(download, {"base_color": str(download / "texture_0.png")}))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx"]
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "missing_textures"
    assert "base_color" in warning["message"]


@pytest.mark.parametrize("name", ["tool.gd", "native.gdextension", "scene.tscn", "notes.txt"])
def test_a_listed_file_that_is_not_an_image_is_not_copied(godot, project, download, name):
    other = download.parent / "other"
    other.mkdir()
    (other / name).write_bytes(b"@tool\nextends Node\n")

    result = _tool(SCENE)(**_fbx_request(download, {"emission": str(other / name)}))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx"]
    assert _codes(result) == ["missing_textures"]


def test_an_fbm_folder_that_is_a_link_is_not_followed(godot, project, download, tmp_path):
    outside = tmp_path / "home_ssh"
    outside.mkdir()
    (outside / "key.png").write_bytes(b"private")
    (download / "Stone_Golem.fbm").symlink_to(outside, target_is_directory=True)

    result = _tool(SCENE)(**_fbx_request(download))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx"]


def test_an_fbm_folder_that_is_a_junction_is_not_followed(godot, project, download, junction):
    request = _fbx_request(download)
    fbm = download / "Stone_Golem.fbm"
    fbm.mkdir()
    (fbm / "key.png").write_bytes(b"private")
    junction.add(str(fbm))

    result = _tool(SCENE)(**request)

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx"]


@pytest.mark.parametrize("kind", ["symlink", "junction"])
def test_a_link_in_the_import_folder_is_refused(godot, project, download, junction, tmp_path, kind):
    imports = project / "assets" / "imports"
    imports.parent.mkdir()
    if kind == "symlink":
        outside = tmp_path / "outside"
        outside.mkdir()
        imports.symlink_to(outside, target_is_directory=True)
    else:
        imports.mkdir()
        junction.add(str(imports))

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["error"] == "copy_failed"
    assert "is a link" in result["message"]
    assert list(imports.iterdir()) == []
    assert [method for method, _params in godot.calls] == ["meshy.session"]


def test_links_in_the_fbm_folder_are_not_followed(godot, project, download, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "outside.png").write_bytes(b"private")
    fbm = download / "Stone_Golem.fbm"
    fbm.mkdir()
    (fbm / "real.png").write_bytes(b"png")
    (fbm / "leak.png").symlink_to(outside / "outside.png")

    result = _tool(SCENE)(**_fbx_request(download))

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
    godot, project, download, no_network, location
):
    result = _tool(SCENE)(**_fbx_request(download, {"emission": location}))

    assert result["success"] is True, result
    assert no_network == []
    assert "emission" in result["context"]["warnings"][-1]["message"]


@pytest.mark.parametrize("target", ["model.fbx", "passwd"])
def test_a_model_link_to_another_kind_of_file_is_refused(godot, project, download, target):
    real = download / target
    real.write_bytes(b"data")
    alias = download / "alias.glb"
    alias.symlink_to(real)

    result = _tool(SCENE)(**_request(alias))

    assert result["error"] == "unsupported_format"
    assert not (project / "assets").exists()


def test_a_texture_role_never_becomes_part_of_a_path(godot, project, download):
    for role in ("base_color", "../../addons/x"):
        folder = download.parent / f"elsewhere_{len(role)}"
        folder.mkdir()
        (folder / "texture.png").write_bytes(role.encode())
    textures = {
        "base_color": str(download.parent / "elsewhere_10" / "texture.png"),
        "../../addons/x": str(download.parent / "elsewhere_14" / "texture.png"),
    }

    result = _tool(SCENE)(**_fbx_request(download, textures))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx", "texture.png", "texture_addons_x.png"]
    assert not (project / "addons").exists()


# ── what a GLB refers to ─────────────────────────────────────────────────────


def test_a_glb_brings_the_buffers_and_images_it_refers_to(godot, project, download):
    (download / "tex").mkdir()
    (download / "tex" / "wood grain.png").write_bytes(b"png-wood")
    (download / "Stone_Golem.bin").write_bytes(b"\x00" * 8)
    glb = _glb(
        download,
        buffers=[{"byteLength": 4}, {"uri": "Stone_Golem.bin", "byteLength": 8}],
        images=[{"uri": "tex/wood%20grain.png"}, {"uri": "data:image/png;base64,AAAA"}],
    )

    result = _tool(SCENE)(**_request(glb))
    shutil.rmtree(download)

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.bin", "Stone_Golem.glb", "tex/wood grain.png"]
    assert result["context"]["warnings"] == []
    assert result["context"]["extra"]["copied_files"] == 3


@pytest.mark.parametrize(
    "uri",
    [
        "../outside.png",
        "tex/../../outside.png",
        "%2e%2e/outside.png",
        "/etc/outside.png",
        "//server/share/a.png",
        "\\\\server\\share\\a.png",
        "file:///etc/outside.png",
        "C:/Users/outside.png",
        "https://example.com/a.png",
    ],
)
def test_a_glb_that_refers_outside_its_folder_is_refused(godot, project, download, uri):
    glb = _glb(download, images=[{"uri": uri}])

    result = _tool(SCENE)(**_request(glb))

    assert result["success"] is False
    assert result["error"] == "external_reference"
    assert [method for method, _params in godot.calls] == ["meshy.session"]
    assert not (project / "assets").exists()


def test_a_glb_image_that_is_not_beside_it_is_reported(godot, project, download):
    (download / "evil.gd").write_text("@tool\nextends Node\n", encoding="utf-8")
    glb = _glb(download, images=[{"uri": "gone.png"}, {"uri": "evil.gd"}])

    result = _tool(SCENE)(**_request(glb))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.glb"]
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "missing_textures"
    assert "gone.png" in warning["message"]
    assert "evil.gd" in warning["message"]


@pytest.mark.parametrize("uri", ["gone.bin", "evil.gd"])
def test_a_glb_whose_buffer_cannot_be_copied_is_refused(godot, project, download, uri):
    (download / "evil.gd").write_text("@tool\nextends Node\n", encoding="utf-8")
    glb = _glb(download, buffers=[{"uri": uri, "byteLength": 4}])

    result = _tool(SCENE)(**_request(glb))

    assert result["error"] == "file_not_found"
    assert not (project / "assets").exists()


def test_a_file_that_is_not_a_glb_is_refused(godot, project, download):
    glb = download / "Stone_Golem.glb"
    glb.write_bytes(b"not a glTF file")

    result = _tool(SCENE)(**_request(glb))

    assert result["error"] == "unsupported_format"
    assert not (project / "assets").exists()


def test_a_glb_too_deeply_nested_to_read_is_refused(godot, project, download):
    glb = _glb(download)
    data = b"[" * 200_000 + b"]" * 200_000
    chunks = struct.pack("<II", len(data), 0x4E4F534A) + data
    glb.write_bytes(struct.pack("<4sII", b"glTF", 2, 12 + len(chunks)) + chunks)

    result = _tool(SCENE)(**_request(glb))

    assert result["error"] == "unsupported_format"
    assert not (project / "assets").exists()


def test_a_file_the_glb_refers_to_keeps_its_name(godot, project, download):
    (download / "~mesh.bin").write_bytes(b"\x00" * 4)
    (download / "aux.png").write_bytes(b"png")
    glb = _glb(
        download,
        buffers=[{"uri": "~mesh.bin", "byteLength": 4}],
        images=[{"uri": "aux.png"}],
    )

    result = _tool(SCENE)(**_request(glb))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.glb", "aux.png", "~mesh.bin"]


def test_files_beside_a_linked_model_are_found_next_to_the_link(godot, project, download, tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    real = _glb(store, "ab12.glb", images=[{"uri": "chair_wood.png"}])
    (download / "chair_wood.png").write_bytes(b"png-wood")
    (download / "chair.glb").symlink_to(real)

    result = _tool(SCENE)(**_request(download / "chair.glb"))

    assert result["success"] is True, result
    assert _copied(project) == ["chair.glb", "chair_wood.png"]


# ── what an FBX names beside it ──────────────────────────────────────────────


def test_an_fbx_brings_the_images_it_names_beside_it(godot, project, download):
    (download / "maps").mkdir()
    (download / "maps" / "wood.png").write_bytes(b"png-wood")
    (download / "bark.png").write_bytes(b"png-bark")

    result = _tool(SCENE)(
        **_fbx_request(download, names=["maps/wood.png", "C:\\Users\\artist\\bark.png"])
    )
    shutil.rmtree(download)

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx", "bark.png", "maps/wood.png"]
    assert result["context"]["warnings"] == []


def test_images_an_fbx_names_but_lacks_are_reported(godot, project, download):
    result = _tool(SCENE)(
        **_fbx_request(download, names=["gone.png", "Take.tak"], embedded=["inside.png"])
    )

    assert result["success"] is True, result
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "missing_textures"
    assert "gone.png" in warning["message"]
    assert "inside.png" not in warning["message"]


# ── empty geometry, a lost response ──────────────────────────────────────────


def test_a_model_without_vertices_is_nothing_imported_and_leaves_no_copy(godot, project, download):
    godot.fail_import = BridgeRpcError(-32000, "Imported model scene contains no mesh geometry")

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["success"] is False
    assert result["error"] == "nothing_imported"
    assert list((project / "assets" / "imports").iterdir()) == []


def test_the_editor_refuses_a_model_without_vertices_before_adding_it():
    script = (
        Path(__file__).parents[1]
        / "src/meshy_dcc_godot/godot_addon/addons/meshy_dcc_godot/meshy_dcc.gd"
    ).read_text(encoding="utf-8")
    check = script.index("if not _has_geometry(instance):")
    assert check < script.index("undo.commit_action()")
    assert model_import.EMPTY_GEOMETRY in script[check : check + 200]


def test_a_response_too_large_after_the_instance_keeps_the_copy(godot, project, download):
    godot.fail_import = BridgeRpcError(
        -32005,
        "Godot bridge response exceeds the message byte limit.",
        {"direction": "response", "outcome": "unknown"},
    )

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["error"] == "outcome_unknown"
    assert result["context"]["folder"] == "res://assets/imports/Stone Golem"
    assert (project / "assets/imports/Stone Golem/Stone_Golem.glb").is_file()


def test_a_request_too_large_to_send_leaves_no_copy(godot, project, download):
    godot.fail_import = BridgeRpcError(
        -32005,
        "Godot bridge request exceeds the negotiated message byte limit.",
        {"direction": "request", "outcome": "not_dispatched"},
    )

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["error"] == "import_failed"
    assert list((project / "assets" / "imports").iterdir()) == []


def test_an_instance_request_that_was_never_sent_leaves_no_copy(godot, project, download):
    godot.fail_import = BridgeConnectionError(
        "No DCC plugin is connected.", outcome="not_dispatched"
    )

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["error"] == "host_unavailable"
    assert list((project / "assets" / "imports").iterdir()) == []


@pytest.mark.parametrize(
    "message",
    [
        "Godot did not attach the imported model to the active scene",
        "Imported GLB scene contains no readable MeshInstance3D nodes",
    ],
)
def test_an_error_after_the_node_was_added_keeps_the_copy(godot, project, download, message):
    godot.fail_import = BridgeRpcError(-32000, message)

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["error"] == "outcome_unknown"
    assert (project / "assets/imports/Stone Golem/Stone_Golem.glb").is_file()


def test_the_errors_after_adding_the_node_are_the_ones_the_editor_sends_after_adding_it():
    script = (
        Path(__file__).parents[1]
        / "src/meshy_dcc_godot/godot_addon/addons/meshy_dcc_godot/meshy_dcc.gd"
    ).read_text(encoding="utf-8")
    start = script.index("func import_model(")
    added = script.index("undo.commit_action()", start)
    end = script.index("\nfunc ", added)
    for message in model_import.AFTER_ADDING:
        assert added < script.index(message, start) < end
    assert script.index(model_import.EMPTY_GEOMETRY, start) < added


# ── the ready deadline ──────────────────────────────────────────────────────


def test_nothing_new_is_asked_after_the_deadline(godot, monkeypatch, project, download):
    monkeypatch.setattr(model_import, "READY_TIMEOUT_SECONDS", 0)

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["error"] == "import_timeout"
    assert "was not asked to import it" in result["context"]["error_message"]
    assert [method for method, _params in godot.calls] == ["meshy.session"]
    assert (project / "assets/imports/Stone Golem/Stone_Golem.glb").is_file()


def test_an_unanswered_wait_is_a_timeout_and_keeps_the_copy(godot, project, download):
    original = godot.call_host

    def slow(method, params=None):
        if method == "meshy.prepare_asset":
            raise BridgeTimeoutError("no answer in 60 s")
        return original(method, params)

    model_import.bridge.call_host = slow
    try:
        result = _tool(SCENE)(**_request(_glb(download)))
    finally:
        model_import.bridge.call_host = original

    assert result["error"] == "import_timeout"
    assert (project / "assets/imports/Stone Golem/Stone_Golem.glb").is_file()


# ── small edges ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("extra", [[], "", False, 0])
def test_extra_that_is_not_an_object_is_refused(godot, download, extra):
    result = _tool(SCENE)(**_request(_glb(download), extra=extra))

    assert result["error"] == "invalid_arguments"
    assert godot.calls == []


def test_an_older_argument_given_empty_is_still_refused(godot, download):
    result = _tool(SCENE)(name="", **_request(_glb(download)))

    assert result["error"] == "invalid_arguments"


def test_a_blank_display_name_falls_back_to_the_asset_id(godot, download):
    request = _request(_glb(download))
    request["descriptor"]["extra"]["display_name"] = "   "

    result = _tool(SCENE)(**request)

    assert result["context"]["imported_nodes"] == ["Stone Golem"]


def test_an_empty_material_mode_is_the_default(godot, download):
    result = _tool(SCENE)(**_request(_glb(download), material_mode=""))

    assert result["success"] is True
    assert result["context"]["warnings"] == []


def test_a_name_windows_keeps_for_a_device_is_not_used(godot, download):
    request = _request(_glb(download))
    request["descriptor"]["extra"]["display_name"] = "aux"

    result = _tool(SCENE)(**request)

    assert result["context"]["extra"]["asset_path"].startswith("res://assets/imports/aux_/")


@pytest.mark.parametrize(
    ("display_name", "expected"),
    [("\x00", "Stone Golem"), ("Evil\x00Hidden", "EvilHidden"), ("Two\r\nLines\x1f", "TwoLines")],
)
def test_control_characters_never_reach_the_name(godot, project, download, display_name, expected):
    request = _request(_glb(download))
    request["descriptor"]["extra"]["display_name"] = display_name

    result = _tool(SCENE)(**request)

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == [expected]
    assert result["context"]["warnings"] == []
    assert result["context"]["extra"]["asset_path"].startswith(f"res://assets/imports/{expected}/")
    assert [path.name for path in (project / "assets" / "imports").iterdir()] == [expected]


def test_an_asset_id_of_control_characters_falls_back_to_the_file_name(godot, download):
    request = _request(_glb(download))
    request["descriptor"]["asset_id"] = "\x01\x02"
    request["descriptor"]["extra"]["display_name"] = "\x00"

    result = _tool(SCENE)(**request)

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["Stone_Golem"]


def test_the_editor_refuses_control_characters_in_the_name():
    script = (
        Path(__file__).parents[1]
        / "src/meshy_dcc_godot/godot_addon/addons/meshy_dcc_godot/meshy_dcc.gd"
    ).read_text(encoding="utf-8")
    check = script.index("_has_control_character(requested_name)")
    assert check < script.index("undo.commit_action()")
    helper = script[script.index("func _has_control_character(") :]
    assert "unicode_at(index) < 32" in helper[:300]


def test_the_model_can_be_read_back_by_its_import_path():
    validator = Draft202012Validator(_schema(LEGACY, "inspect_model")["input_schema"])

    assert validator.is_valid({"path": "res://assets/imports/Stone Golem/Stone_Golem.glb"})
    assert validator.is_valid({"path": "res://assets/imports/Fbx Golem/golem.FBX"})
    assert validator.is_valid({"path": "res://assets/meshy/hero.glb"})
    assert not validator.is_valid({"path": "res://scenes/main.tscn"})


# ── the older path and tool ─────────────────────────────────────────────────


def test_the_older_tool_forwards_its_arguments_unchanged(monkeypatch):
    calls = []

    def record(method, params=None):
        calls.append((method, dict(params or {})))
        return {"asset_path": params["path"], "object": {"name": "Hero"}, "saved": False}

    monkeypatch.setattr(model_import.bridge, "call_host", record)

    result = _tool(LEGACY)(path="res://assets/meshy/hero.glb", name="Hero")

    assert calls == [
        ("meshy.import_model", {"path": "res://assets/meshy/hero.glb", "name": "Hero"})
    ]
    assert result["success"] is True
    assert (
        result["message"]
        == "GLB instanced in the active scene; inspect the returned node before saving."
    )
    assert result["context"]["object"] == {"name": "Hero"}
    assert result["context"]["imported_nodes"] == ["Hero"]


def test_the_older_tool_without_a_name_sends_none(monkeypatch):
    calls = []
    monkeypatch.setattr(
        model_import.bridge,
        "call_host",
        lambda method, params=None: calls.append(params) or {"object": {"name": "hero"}},
    )

    _tool(LEGACY)(path="res://assets/meshy/hero.glb")

    assert calls == [{"path": "res://assets/meshy/hero.glb"}]


def test_the_older_tool_stays_listed_and_points_to_the_new_one():
    legacy = _schema(LEGACY, "import_model")
    assert legacy["input_schema"]["required"] == ["path"]
    assert "godot_scene__import_model" in legacy["description"]
    assert "godot_scene__import_model" in (LEGACY / "SKILL.md").read_text(encoding="utf-8")


def test_the_editor_accepts_the_import_folder_and_numbers_taken_names():
    script = (
        Path(__file__).parents[1]
        / "src/meshy_dcc_godot/godot_addon/addons/meshy_dcc_godot/meshy_dcc.gd"
    ).read_text(encoding="utf-8")
    assert '"res://assets/meshy/", "res://assets/imports/"' in script
    assert 'params.get("unique_name", false) != true' in script
    # The mesh check runs before the node is added, so a refused import leaves the scene alone.
    assert script.index("_mesh_instance_count(instance) < 1") < script.index("undo.commit_action()")
