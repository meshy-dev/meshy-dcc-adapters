"""Scene import contract: touchdesigner_scripting__import_model with the standard request, and the declaration."""

from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml
from jsonschema import Draft202012Validator
from test_meshy_ops import _glb, _Op, _Td

SKILLS = Path(__file__).parents[1] / "src" / "meshy_dcc_touchdesigner" / "skills"
SCRIPTING = SKILLS / "touchdesigner-scripting"
LEGACY = SKILLS / "meshy-touchdesigner"


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    return folder


@pytest.fixture
def fake_td(monkeypatch, project):
    td = _Td()
    td.project = SimpleNamespace(folder=str(project), name="show.toe", cookRate=60.0, realTime=True)
    td.op("/").time = SimpleNamespace(rate=60.0, start=1.0, end=600.0, frame=1.0)
    monkeypatch.setitem(sys.modules, "td", td)
    return td


@pytest.fixture
def download(tmp_path):
    folder = tmp_path / "download"
    folder.mkdir()
    return folder


def _tool(skill: Path):
    spec = importlib.util.spec_from_file_location(f"td_import_{skill.name}", skill / "scripts" / "import_model.py")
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


def _glb_model(folder: Path, name: str = "Stone_Golem.glb") -> Path:
    return _glb(folder / name, {"asset": {"version": "2.0"}, "buffers": [{"byteLength": 4}]})


def _schema():
    tools = yaml.safe_load((SCRIPTING / "tools.yaml").read_text(encoding="utf-8"))["tools"]
    return next(tool for tool in tools if tool["name"] == "import_model")


# ── the standard request ─────────────────────────────────────────────────────


def test_tool_schema_accepts_the_standard_request_and_the_older_path(tmp_path):
    validator = Draft202012Validator(_schema()["input_schema"])

    assert validator.is_valid(_request(tmp_path / "model.glb"))
    assert validator.is_valid({"path": str(tmp_path / "model.glb"), "parent_path": "/project1", "name": "hero"})
    assert _schema()["execution"] == "sync"


def test_standard_request_imports_a_copy_inside_the_project(fake_td, project, download):
    model = _glb_model(download)

    result = _tool(SCRIPTING)(**_request(model))

    assert result["success"] is True, result
    context = result["context"]
    assert context["success"] is True
    assert context["imported_nodes"] == ["/project1/Stone_Golem"]
    assert context["warnings"] == []
    comp = fake_td.op("/project1/Stone_Golem")
    assert comp.OPType == "gltfinCOMP"
    assert comp.par.imp.pulses == 1
    copy = Path(comp.par.file.val)
    assert copy == project / "imports" / "Stone_Golem" / "Stone_Golem.glb"
    assert copy.read_bytes() == model.read_bytes()
    assert context["extra"]["readback"]["complete"] is True


def test_the_project_still_finds_its_files_after_the_download_folder_is_deleted(fake_td, project, download):
    (download / "Stone_Golem.fbm").mkdir()
    (download / "Stone_Golem.fbm" / "embedded.png").write_bytes(b"png-embedded")
    fbx = download / "Stone_Golem.fbx"
    fbx.write_bytes(b"fbx")
    base = download / "texture_0.png"
    base.write_bytes(b"png-base")
    (download / "textures").mkdir()
    normal = download / "textures" / "texture_0_normal.png"
    normal.write_bytes(b"png-normal")
    request = _request(fbx, "fbx")
    request["descriptor"]["extra"]["textures"] = {"base_color": str(base), "normal": str(normal)}

    result = _tool(SCRIPTING)(**request)
    shutil.rmtree(download)

    assert result["success"] is True, result
    comp = fake_td.op("/project1/Stone_Golem")
    assert comp.OPType == "fbxCOMP"
    copy = Path(comp.par.file.val)
    folder = project / "imports" / "Stone_Golem"
    assert copy == folder / "Stone_Golem.fbx" and copy.read_bytes() == b"fbx"
    # The FBX finds its textures where they were beside it.
    assert (folder / "texture_0.png").read_bytes() == b"png-base"
    assert (folder / "textures" / "texture_0_normal.png").read_bytes() == b"png-normal"
    assert (folder / "Stone_Golem.fbm" / "embedded.png").read_bytes() == b"png-embedded"
    assert result["context"]["extra"]["copied_files"] == 4


def test_a_gltf_brings_its_buffers_and_images_along(fake_td, project, download):
    (download / "textures").mkdir()
    (download / "textures" / "base.png").write_bytes(b"png")
    (download / "model.bin").write_bytes(b"\0" * 4)
    gltf = download / "model.gltf"
    gltf.write_text(
        '{"asset": {"version": "2.0"}, "buffers": [{"uri": "model.bin", "byteLength": 4}],'
        ' "images": [{"uri": "textures/base.png"}, {"uri": "data:image/png;base64,AAAA"}]}',
        encoding="utf-8",
    )

    result = _tool(SCRIPTING)(**_request(gltf, "gltf"))
    shutil.rmtree(download)

    folder = project / "imports" / "Stone_Golem"
    assert result["success"] is True, result
    assert sorted(str(path.relative_to(folder)) for path in folder.rglob("*") if path.is_file()) == [
        "model.bin",
        "model.gltf",
        "textures/base.png",
    ]


def test_a_passed_texture_never_overwrites_a_file_the_model_reads(fake_td, project, download, tmp_path):
    (download / "base.png").write_bytes(b"model image")
    gltf = download / "model.gltf"
    gltf.write_text('{"asset": {"version": "2.0"}, "images": [{"uri": "base.png"}]}', encoding="utf-8")
    elsewhere = tmp_path / "cache"
    elsewhere.mkdir()
    (elsewhere / "base.png").write_bytes(b"other image")
    (elsewhere / "normal.png").write_bytes(b"normal")
    request = _request(gltf, "gltf")
    request["descriptor"]["extra"]["textures"] = {
        "base_color": str(elsewhere / "base.png"),
        "normal": str(elsewhere / "normal.png"),
    }

    result = _tool(SCRIPTING)(**request)

    folder = project / "imports" / "Stone_Golem"
    assert result["success"] is True, result
    assert (folder / "base.png").read_bytes() == b"model image"
    assert (folder / "normal.png").read_bytes() == b"normal"


@pytest.mark.parametrize("suffix", [".usd", ".usda", ".usdc"])
def test_a_loose_usd_layer_is_refused_by_the_standard_request(fake_td, download, suffix):
    layer = download / f"model{suffix}"
    layer.write_text("#usda 1.0\n")

    result = _tool(SCRIPTING)(**_request(layer, suffix[1:]))

    assert (result["success"], result["error"]) == (False, "unsupported_format")
    assert "usdz" in result["context"]["error_message"]
    assert fake_td.op("/project1/Stone_Golem") is None


def test_a_taken_name_gets_a_number(fake_td, project, download):
    model = _glb_model(download)
    fake_td.project1.create("baseCOMP", "Stone_Golem")
    (project / "imports" / "Stone_Golem_2").mkdir(parents=True)

    first = _tool(SCRIPTING)(**_request(model))
    second = _tool(SCRIPTING)(**_request(model))

    assert first["context"]["imported_nodes"] == ["/project1/Stone_Golem_2"]
    assert second["context"]["imported_nodes"] == ["/project1/Stone_Golem_3"]
    # A folder left from an earlier import is never written into.
    assert Path(fake_td.op("/project1/Stone_Golem_2").par.file.val).parent.name == "Stone_Golem_2_2"
    assert list((project / "imports" / "Stone_Golem_2").iterdir()) == []


def test_an_import_that_builds_nothing_is_a_failure_and_leaves_nothing(fake_td, project, download, monkeypatch):
    monkeypatch.setattr(_Td, "_import", lambda self, comp: None)
    model = _glb_model(download)

    result = _tool(SCRIPTING)(**_request(model))

    assert result["success"] is False
    assert result["context"]["success"] is False
    assert result["context"]["imported_nodes"] == []
    assert "built no geometry" in result["context"]["error_message"]
    assert fake_td.op("/project1/Stone_Golem") is None
    assert list((project / "imports").iterdir()) == []


def test_an_empty_import_cleans_up_even_when_the_component_cannot_be_destroyed(
    fake_td, project, download, monkeypatch
):
    monkeypatch.setattr(_Td, "_import", lambda self, comp: None)

    def refuse(self):
        raise RuntimeError("locked")

    monkeypatch.setattr(_Op, "destroy", refuse)
    model = _glb_model(download)

    result = _tool(SCRIPTING)(**_request(model))

    assert (result["success"], result["error"]) == (False, "nothing_imported")
    assert result["context"]["error_message"]
    assert list((project / "imports").iterdir()) == []


def test_importer_failure_reports_an_error_message_and_cleans_up(fake_td, project, download):
    fake_td.fail_import = True
    model = _glb_model(download)

    result = _tool(SCRIPTING)(**_request(model))

    assert (result["success"], result["context"]["success"]) == (False, False)
    assert "importer crashed" in result["context"]["error_message"]
    assert fake_td.op("/project1/Stone_Golem") is None
    assert list((project / "imports").iterdir()) == []


def test_the_import_keeps_cook_rate_and_timeline(fake_td, download):
    model = _glb_model(download)

    result = _tool(SCRIPTING)(**_request(model))

    assert result["success"] is True
    assert (fake_td.project.cookRate, fake_td.project.realTime) == (60.0, True)
    time = fake_td.op("/").time
    assert (time.rate, time.start, time.end) == (60.0, 1.0, 600.0)


def test_an_importer_that_changes_timing_is_undone_and_reported(fake_td, download, monkeypatch):
    original = _Td._import

    def import_and_retime(self, comp):
        original(self, comp)
        self.project.cookRate = 24.0
        self.op("/").time.end = 48.0

    monkeypatch.setattr(_Td, "_import", import_and_retime)
    model = _glb_model(download)

    result = _tool(SCRIPTING)(**_request(model))

    assert result["success"] is True
    assert fake_td.project.cookRate == 60.0 and fake_td.op("/").time.end == 600.0
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "unsupported_feature"
    assert "project.cookRate 24.0 -> 60.0 (restored)" in warning["message"]
    assert "time.end 48.0 -> 600.0 (restored)" in warning["message"]


def test_a_project_without_a_folder_copies_into_the_adapter_folder(fake_td, download, monkeypatch, tmp_path):
    root = tmp_path / "integration"
    monkeypatch.setenv("MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT", str(root))
    fake_td.project.folder = ""
    model = _glb_model(download)

    result = _tool(SCRIPTING)(**_request(model))

    assert result["success"] is True
    assert Path(fake_td.op("/project1/Stone_Golem").par.file.val) == root / "imports" / "Stone_Golem" / model.name
    (warning,) = result["context"]["warnings"]
    assert "no folder it can write to" in warning["message"]


def test_options_touchdesigner_cannot_apply_are_reported(fake_td, download):
    model = _glb_model(download)
    request = _request(
        model,
        material_mode="skip",
        placement={"translate": [1, 2, 3]},
        target_collection="models",
        skip_existing=True,
        extra={"animation": False},
    )

    result = _tool(SCRIPTING)(**request)

    assert result["success"] is True
    warnings = result["context"]["warnings"]
    assert [warning["message"].split(" was ignored")[0] for warning in warnings] == [
        "material_mode",
        "placement",
        "target_collection",
        "skip_existing",
        "extra.animation false",
    ]
    assert all(set(warning) == {"code", "message"} for warning in warnings)


def test_a_format_touchdesigner_cannot_import_fails_with_an_error_message(fake_td, download):
    obj = download / "model.obj"
    obj.write_text("v 0 0 0\n")

    result = _tool(SCRIPTING)(**_request(obj, "obj"))

    assert (result["success"], result["error"]) == (False, "unsupported_format")
    assert result["context"]["error_message"].endswith("not obj")
    assert fake_td.op("/project1/model") is None


def test_mixing_the_standard_request_with_path_is_refused(fake_td, download):
    model = _glb_model(download)

    result = _tool(SCRIPTING)(path=str(model), **_request(model))

    assert (result["success"], result["error"]) == (False, "invalid_arguments")
    assert result["context"]["error_message"]


@pytest.mark.parametrize("descriptor", [None, {"variants": []}, {"asset_id": "x", "variants": []}])
def test_an_invalid_descriptor_is_refused(fake_td, descriptor):
    result = _tool(SCRIPTING)(descriptor=descriptor, extra={})

    assert (result["success"], result["error"]) == (False, "invalid_descriptor")
    assert result["context"]["error_message"]


# ── the older arguments and the older tool name ──────────────────────────────


@pytest.mark.parametrize("skill", [SCRIPTING, LEGACY], ids=["scripting", "meshy"])
def test_the_older_path_arguments_still_import_in_place(fake_td, download, skill):
    model = _glb_model(download, "Meshy Robot.glb")

    result = _tool(skill)(path=str(model), parent_path="/project1", name="hero")

    assert result["success"] is True, result
    context = result["context"]
    assert context["operator"]["path"] == "/project1/hero"
    assert context["imported_nodes"] == ["/project1/hero"]
    assert context["warnings"] == []
    assert context["format"] == "glb"
    assert fake_td.op("/project1/hero").par.file.val == str(model.resolve())


def test_a_call_without_path_or_descriptor_is_refused(fake_td):
    result = _tool(SCRIPTING)(name="hero")

    assert result["success"] is False
    assert result["context"]["code"] == "invalid_arguments"
    assert fake_td.op("/project1/hero") is None


def test_the_older_tool_still_refuses_a_taken_name(fake_td, download):
    model = _glb_model(download)

    result = _tool(LEGACY)(path=str(model), name="existing")

    assert result["success"] is False
    assert result["context"]["code"] == "operator_exists"


# ── capability declaration ───────────────────────────────────────────────────


def test_scene_import_declaration():
    from meshy_dcc_touchdesigner._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCENE_IMPORT_CAPABILITY == {
        "version": 1,
        "skill": "touchdesigner-scripting",
        "tool": "touchdesigner_scripting__import_model",
        "formats": ["glb", "fbx"],
        "accepts_animation": True,
        "max_file_size_mb": 1024,
        "supports_project_open_options": False,
    }


def test_declared_tool_is_the_skill_tool():
    from meshy_dcc_touchdesigner._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCRIPTING.name == SCENE_IMPORT_CAPABILITY["skill"]
    assert SCENE_IMPORT_CAPABILITY["tool"] == "{}__{}".format(SCRIPTING.name.replace("-", "_"), _schema()["name"])


def test_publishing_keeps_other_capabilities():
    from meshy_dcc_touchdesigner._scene_import_capability import SCENE_IMPORT_CAPABILITY, publish_scene_import

    handle = MagicMock()
    published = publish_scene_import(handle, {"timeline": {"version": 1}})

    expected = {"timeline": {"version": 1}, "scene_import": SCENE_IMPORT_CAPABILITY}
    handle.update_gateway_extras.assert_called_once_with({"capabilities": expected})
    assert published == expected


@pytest.mark.parametrize("handle", [object(), MagicMock(**{"update_gateway_extras.side_effect": RuntimeError("x")})])
def test_publishing_never_raises(handle):
    from meshy_dcc_touchdesigner._scene_import_capability import publish_scene_import

    assert "scene_import" in publish_scene_import(handle, None)


def test_server_start_declares_scene_import_right_away(monkeypatch):
    from meshy_dcc_core.server_base import DccServerBase

    from meshy_dcc_touchdesigner import server as server_module
    from meshy_dcc_touchdesigner.server import TouchDesignerMcpServer

    handle = MagicMock()
    monkeypatch.setattr(DccServerBase, "start", lambda self, **_kw: handle)
    monkeypatch.setattr(server_module, "attach_safe_stop", lambda *args: None)
    server = TouchDesignerMcpServer(port=0)
    server._gateway_capabilities = {"timeline": {"version": 1}}

    assert server.start() is server

    (extras,), _ = handle.update_gateway_extras.call_args
    assert extras["capabilities"]["timeline"] == {"version": 1}
    assert extras["capabilities"]["scene_import"]["tool"] == "touchdesigner_scripting__import_model"
