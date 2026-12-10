"""Scene import: godot_scene__import_model, the older tool, and the declaration."""

from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from jsonschema import Draft202012Validator
from meshy_dcc_core.bridge import BridgeRpcError, BridgeTimeoutError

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


def _glb(download: Path, name: str = "Stone_Golem.glb") -> Path:
    path = download / name
    path.write_bytes(b"glTF-binary")
    return path


# ── declaration ──────────────────────────────────────────────────────────────


def test_declaration_names_the_godot_scene_import_tool():
    declared = capability.SCENE_IMPORT_CAPABILITY
    assert declared == {
        "version": 1,
        "skill": "godot-scene",
        "tool": "godot_scene__import_model",
        "formats": ["glb"],
        "accepts_animation": True,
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
    assert godot.calls[-1][1] == {"path": asset, "name": "Stone Golem", "unique_name": True}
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
        -32000, "Imported model scene contains no MeshInstance3D nodes"
    )

    result = _tool(SCENE)(**_request(_glb(download)))

    assert result["error"] == "import_failed"
    assert "no MeshInstance3D" in result["context"]["error_message"]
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
    request["extra"] = {"animation": False}
    request["descriptor"]["extra"]["textures"] = {"base_color": str(texture)}

    result = _tool(SCENE)(**request)

    assert result["success"] is True
    codes = [warning["code"] for warning in result["context"]["warnings"]]
    assert codes == ["unsupported_feature"] * 4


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
