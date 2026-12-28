"""Scene import contract: touchdesigner_scripting__import_model with the standard request, and the declaration."""

from __future__ import annotations

import importlib.util
import os
import shutil
import struct
import sys
import zipfile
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
        "extra": {} if fmt == "fbx" else {"animation": True},
    }
    request.update(overrides)
    return request


def _glb_model(folder: Path, name: str = "Stone_Golem.glb", animations=()) -> Path:
    document = {"asset": {"version": "2.0"}, "buffers": [{"byteLength": 4}]}
    if animations:
        document["animations"] = [{"name": animation} for animation in animations]
    return _glb(folder / name, document)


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

    assert result["error"] == "nothing_imported"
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


@pytest.mark.parametrize(
    ("error", "name"),
    [
        (RuntimeError("importer crashed at /Users/alice/private.glb"), "RuntimeError"),
        (struct.error("importer crashed"), "StructError"),
    ],
)
def test_importer_failure_reports_an_error_message_and_cleans_up(
    fake_td, project, download, monkeypatch, error, name
):
    def broken(self, comp):
        raise error

    monkeypatch.setattr(_Td, "_import", broken)
    model = _glb_model(download)

    result = _tool(SCRIPTING)(**_request(model))

    assert result["error"] == "import_failed"
    assert result["_meta"] == {"dcc.error": {"type": name}}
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
    model = _glb_model(download, animations=["Walking"])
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


def _animation_fields(result):
    return {key: value for key, value in result["context"]["extra"].items() if "animation" in key}


BIPED = ["Running", "Walking", "runnn", "t9_hy_jump_arms", "test001", "qa_r2_kimodo", "qa_r2_hymotion", "qa_r2_uthana"]


@pytest.mark.parametrize(
    "names, menu",
    [
        # Menus of TouchDesigner 2025.33550.
        (BIPED, [f"{name}:animation{index}" for index, name in enumerate(BIPED)] + ["None:animation"]),
        (
            ["dog_dog_over", "Dance Moves (1)", "dog_walk"],
            ["dog_dog_over:animation0", "Dance Moves (1):animation1", "dog_walk:animation2", "None:animation"],
        ),
        # TouchDesigner leaves the colons of a name out.
        (
            ["a:b", "Jump:animation3", "Walk", "None", "None:animation"],
            [
                "ab:animation0",
                "Jumpanimation3:animation1",
                "Walk:animation2",
                "None:animation3",
                "Noneanimation:animation4",
                "None:animation",
            ],
        ),
        (["Walk", "Walk"], ["Walk:animation0", "Walk:animation1", "None:animation"]),
        # A menu that shows the bare names.
        (["Walking", "a:b", "Jump:animation3"], ["Walking", "a:b", "Jump:animation3"]),
        (["Jump:animation3"], ["Jump:animation3"]),
    ],
)
def test_the_animations_that_arrived_are_reported(fake_td, download, names, menu):
    fake_td.animations = menu
    model = _glb_model(download, animations=names)

    result = _tool(SCRIPTING)(**_request(model, extra={"animation": True, "animation_names": names}))

    assert result["context"]["warnings"] == []
    assert _animation_fields(result) == {
        "imported_animations": names,
        "imported_animation_count": len(names),
        "expected_animation_count": len(names),
    }


def test_a_missing_animation_is_reported_without_its_name(fake_td, download):
    # TouchDesigner leaves an animation it cannot load out of the menu and keeps the numbers of the others.
    names = ["Secret Dance", "Walking"]
    fake_td.animations = ["Walking:animation1", "None:animation"]
    model = _glb_model(download, animations=names)

    result = _tool(SCRIPTING)(**_request(model, extra={"animation": True, "animation_names": names}))

    assert result["success"] is True
    assert result["context"]["warnings"] == [
        {"code": "missing_animations", "message": "1 of 2 animations were imported"}
    ]


def test_one_of_two_animations_with_the_same_name_is_missing(fake_td, download):
    fake_td.animations = ["Walk:animation1", "None:animation"]
    names = ["Walk", "Walk"]

    result = _tool(SCRIPTING)(
        **_request(_glb_model(download, animations=names), extra={"animation": True, "animation_names": names})
    )

    assert result["context"]["warnings"] == [
        {"code": "missing_animations", "message": "1 of 2 animations were imported"}
    ]
    assert _animation_fields(result)["imported_animations"] == ["Walk"]


def test_a_rig_without_animations_reports_none(fake_td, download):
    # TouchDesigner's own entry for no animation is not one from the file.
    fake_td.animations = ["None:animation"]

    result = _tool(SCRIPTING)(**_request(_glb_model(download), extra={"animation": False, "animation_names": []}))

    assert result["context"]["warnings"] == []
    assert _animation_fields(result)["imported_animations"] == []


def test_a_component_without_an_animation_menu_gets_no_check(fake_td, download):
    fake_td.animations = None
    model = _glb_model(download, animations=["Walking"])

    result = _tool(SCRIPTING)(**_request(model, extra={"animation": True, "animation_names": ["Walking"]}))

    assert result["context"]["warnings"] == []
    assert _animation_fields(result) == {}


def test_an_animated_fbx_is_refused_unless_there_is_a_glb(fake_td, project, download):
    fbx = download / "Stone_Golem.fbx"
    fbx.write_bytes(b"fbx")
    request = _request(fbx, "fbx", extra={"animation": True})

    result = _tool(SCRIPTING)(**request)

    assert (result["success"], result["error"]) == (False, "unsupported_format")
    assert "GLB" in result["context"]["error_message"]
    assert not (project / "imports").exists()

    # A USDZ is no better: nothing checks its animations.
    usdz = {"local_path": str(download / "Stone_Golem.usdz"), "format": "usdz", "preferred": True}
    glb = {"local_path": str(_glb_model(download)), "format": "glb"}
    request["descriptor"]["variants"] = [usdz, *request["descriptor"]["variants"], glb]
    result = _tool(SCRIPTING)(**request)

    assert result["success"] is True
    assert fake_td.op("/project1/Stone_Golem").OPType == "gltfinCOMP"


@pytest.mark.parametrize("suffix", [".fbx", ".usdz"])
def test_a_link_named_glb_is_judged_by_the_file_it_leads_to(fake_td, project, download, suffix):
    target = download / f"real{suffix}"
    target.write_bytes(b"data")
    if suffix == ".usdz":
        with zipfile.ZipFile(target, "w") as bundle:
            bundle.writestr("model.usda", "#usda 1.0")
    link = download / "Stone_Golem.glb"
    link.symlink_to(target)

    result = _tool(SCRIPTING)(**_request(link, extra={"animation": True}))

    assert (result["success"], result["error"]) == (False, "unsupported_format")
    assert result["context"]["error_message"].endswith(f"not {suffix[1:]}")
    assert not (project / "imports").exists()


@pytest.mark.parametrize(
    "extra, animated",
    [
        ({"animation_names": ["Walk"]}, True),
        ({"animation": True, "animation_names": []}, True),
        ({"animation": False, "animation_names": ["Walk"]}, False),
        ({"animation_names": []}, False),
        ({"animation_names": "Walk"}, False),
        ({"animation_names": ["Walk", 1]}, False),
        ({"animation_names": [["Walk"]]}, False),
    ],
)
def test_names_alone_say_that_the_model_is_animated(fake_td, project, download, extra, animated):
    fbx = download / "Stone_Golem.fbx"
    fbx.write_bytes(b"fbx")

    result = _tool(SCRIPTING)(**_request(fbx, "fbx", extra=extra))

    assert result["success"] is not animated
    assert (project / "imports").exists() is not animated


@pytest.mark.parametrize("names", [["Walk", 1], [["Walk"]], "Walk"])
def test_names_that_are_not_a_list_of_text_count_as_not_given(fake_td, download, names):
    fake_td.animations = ["Walk"]
    model = _glb_model(download, animations=["Walk"])

    result = _tool(SCRIPTING)(**_request(model, extra={"animation": True, "animation_names": names}))

    assert result["context"]["warnings"] == []
    assert _animation_fields(result) == {"imported_animations": ["Walk"], "imported_animation_count": 1}


def test_an_animation_without_a_name_is_not_reported_as_an_empty_one(fake_td, download):
    fake_td.animations = ["_:animation0", "Walk:animation1", "None:animation"]
    model = _glb_model(download, animations=[None, "Walk"])

    result = _tool(SCRIPTING)(**_request(model, extra={"animation": True}))

    assert _animation_fields(result)["imported_animations"] == ["Walk"]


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


# ── what is copied into the project ──────────────────────────────────────────


def _fbx(folder: Path, *references: str, name: str = "Stone_Golem.fbx") -> Path:
    """A stand-in FBX naming its textures the way binary and ASCII FBX files store them."""
    body = b"Kaydara FBX Binary  \x00\x1a\x00"
    for reference in references:
        encoded = reference.encode("utf-8")
        body += b"\x10RelativeFilenameS" + len(encoded).to_bytes(4, "little") + encoded
        body += b'\n\t\tFileName: "' + encoded + b'"\n'
    path = folder / name
    path.write_bytes(body)
    return path


def _copied(project: Path, name: str = "Stone_Golem") -> list:
    folder = project / "imports" / name
    return sorted(str(path.relative_to(folder)) for path in folder.rglob("*") if path.is_file())


@pytest.mark.parametrize(
    "texture",
    [r"\\server\share\base.png", "//server/share/base.png", r"\\?\UNC\server\share\base.png"],
)
def test_a_texture_on_a_network_share_is_never_opened(fake_td, project, download, monkeypatch, texture):
    from meshy_dcc_touchdesigner import model_import

    def guard(original):
        def checked(*args, **kwargs):
            if any("server" in str(arg) for arg in args):
                raise AssertionError(f"the file system was asked about {args}")
            return original(*args, **kwargs)

        return checked

    for name in ("is_file", "is_dir", "exists", "resolve", "stat"):
        monkeypatch.setattr(model_import.Path, name, guard(getattr(model_import.Path, name)))
    monkeypatch.setattr(model_import.os.path, "realpath", guard(model_import.os.path.realpath))
    request = _request(_fbx(download), "fbx")
    request["descriptor"]["extra"]["textures"] = {"base_color": texture}

    result = _tool(SCRIPTING)(**request)

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx"]
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "missing_textures" and "base_color" in warning["message"]


def test_a_local_link_to_a_network_share_is_never_followed(fake_td, project, download, monkeypatch):
    from meshy_dcc_touchdesigner import model_import

    (download / "remote").symlink_to("//server/share")
    (download / "Stone_Golem.fbm").symlink_to("//server/share/fbm")
    request = _request(_fbx(download, "remote/base.png"), "fbx")
    request["descriptor"]["extra"]["textures"] = {"normal": str(download / "remote" / "normal.png")}

    def opened(*_args, **_kwargs):
        raise AssertionError("a link to a network share was followed")

    real_is_dir, real_is_file, real_realpath = model_import.Path.is_dir, model_import.Path.is_file, os.path.realpath
    monkeypatch.setattr(
        model_import.Path,
        "is_dir",
        lambda self: opened() if "remote" in str(self) or ".fbm" in str(self) else real_is_dir(self),
    )
    monkeypatch.setattr(
        model_import.Path, "is_file", lambda self: opened() if "remote" in str(self) else real_is_file(self)
    )
    monkeypatch.setattr(
        model_import.os.path,
        "realpath",
        lambda path: opened() if "remote" in str(path) or ".fbm" in str(path) else real_realpath(path),
    )

    result = _tool(SCRIPTING)(**request)

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx"]


class _Entry:
    """A directory entry that fails the test when asked to follow a link to a network share."""

    def __init__(self, entry, reparse_tag=0):
        self._entry, self._tag = entry, reparse_tag
        self.name, self.path = entry.name, entry.path

    def __fspath__(self):
        return self.path

    def _check(self, follow_symlinks):
        if follow_symlinks and self._entry.is_symlink() and "server" in os.readlink(self.path):
            raise AssertionError(f"{self.path} was followed to a network share")

    def is_symlink(self):
        return self._entry.is_symlink()

    def is_dir(self, *, follow_symlinks=True):
        self._check(follow_symlinks)
        return self._entry.is_dir(follow_symlinks=follow_symlinks)

    def is_file(self, *, follow_symlinks=True):
        self._check(follow_symlinks)
        return self._entry.is_file(follow_symlinks=follow_symlinks)

    def stat(self, *, follow_symlinks=True):
        self._check(follow_symlinks)
        if self._tag and not follow_symlinks:
            return SimpleNamespace(st_reparse_tag=self._tag)
        return self._entry.stat(follow_symlinks=follow_symlinks)


class _Listing:
    def __init__(self, listing, tags):
        self._listing, self._tags = listing, tags

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self._listing.close()

    def close(self):
        self._listing.close()

    def __iter__(self):
        return self

    def __next__(self):
        entry = next(self._listing)
        return _Entry(entry, self._tags.get(entry.name, 0))


@pytest.fixture
def watched_listing(monkeypatch):
    """os.scandir with entries that refuse to follow a link to a network share; returns the reparse tags to fake."""
    tags = {}
    real_scandir = os.scandir
    monkeypatch.setattr(os, "scandir", lambda path=".": _Listing(real_scandir(path), tags))
    return tags


@pytest.mark.parametrize(
    "link",
    ["remote.png", "remote", "maps/remote.png"],
    ids=["file-link", "folder-link", "file-link-in-a-subfolder"],
)
def test_a_link_inside_the_fbm_folder_is_skipped_without_looking_at_its_target(
    fake_td, project, download, monkeypatch, watched_listing, link
):
    from meshy_dcc_touchdesigner import model_import

    fbm = download / "Stone_Golem.fbm"
    (fbm / "maps").mkdir(parents=True)
    (fbm / "embedded.png").write_bytes(b"png-embedded")
    target = "//server/share/textures" if link == "remote" else "//server/share/base.png"
    (fbm / link).symlink_to(target, target_is_directory=link == "remote")

    def guard(original):
        def checked(*args, **kwargs):
            if any("remote" in str(arg) for arg in args):
                raise AssertionError(f"the file system followed {args}")
            return original(*args, **kwargs)

        return checked

    for name in ("is_file", "is_dir", "exists", "resolve", "stat"):
        monkeypatch.setattr(model_import.Path, name, guard(getattr(model_import.Path, name)))
    monkeypatch.setattr(model_import.os.path, "realpath", guard(model_import.os.path.realpath))
    monkeypatch.setattr(model_import.os, "stat", guard(model_import.os.stat))

    result = _tool(SCRIPTING)(**_request(_fbx(download), "fbx"))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbm/embedded.png", "Stone_Golem.fbx"]
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "missing_textures"
    assert f"Stone_Golem.fbm/{link}" in warning["message"]


def test_a_windows_junction_inside_the_fbm_folder_is_never_entered(fake_td, project, download, watched_listing):
    fbm = download / "Stone_Golem.fbm"
    (fbm / "junction").mkdir(parents=True)
    (fbm / "junction" / "inner.png").write_bytes(b"png-inner")
    (fbm / "cloud.png").write_bytes(b"png-cloud")
    # A junction is a name surrogate; a cloud placeholder (OneDrive) is a reparse point that is not.
    watched_listing.update({"junction": 0xA0000003, "cloud.png": 0x9000001A})

    result = _tool(SCRIPTING)(**_request(_fbx(download), "fbx"))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbm/cloud.png", "Stone_Golem.fbx"]
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "missing_textures" and "Stone_Golem.fbm/junction" in warning["message"]


def test_an_fbm_folder_that_is_itself_a_windows_junction_is_never_entered(fake_td, project, download, monkeypatch):
    fbm = download / "Stone_Golem.fbm"
    fbm.mkdir()
    (fbm / "inner.png").write_bytes(b"png-inner")
    real_lstat = os.lstat

    class _Junction:
        st_reparse_tag = 0xA0000003

        def __init__(self, status):
            self._status = status

        def __getattr__(self, name):
            return getattr(self._status, name)

    def lstat(path, *args, **kwargs):
        status = real_lstat(path, *args, **kwargs)
        return _Junction(status) if os.fspath(path) == str(fbm) else status

    monkeypatch.setattr(os, "lstat", lstat)

    result = _tool(SCRIPTING)(**_request(_fbx(download), "fbx"))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx"]


def test_a_link_in_the_fbm_folder_that_the_fbx_names_is_copied_by_that_name(fake_td, project, download):
    (download / "texture_0.png").write_bytes(b"png-base")
    (download / "Stone_Golem.fbm").mkdir()
    (download / "Stone_Golem.fbm" / "alias.png").symlink_to("../texture_0.png")

    result = _tool(SCRIPTING)(**_request(_fbx(download, "Stone_Golem.fbm/alias.png"), "fbx"))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbm/alias.png", "Stone_Golem.fbx"]
    assert result["context"]["warnings"] == []


def test_a_listed_texture_with_a_null_byte_is_refused(fake_td, project, download):
    request = _request(_fbx(download), "fbx")
    request["descriptor"]["extra"]["textures"] = {"base_color": str(download / "base\x00.png")}

    result = _tool(SCRIPTING)(**request)

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx"]
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "missing_textures" and "base_color" in warning["message"]


def test_a_gltf_reference_with_a_null_byte_is_refused(fake_td, project, download):
    model = _glb(download / "Stone_Golem.glb", {"asset": {"version": "2.0"}, "images": [{"uri": "base%00.png"}]})

    result = _tool(SCRIPTING)(**_request(model))

    assert (result["success"], result["error"]) == (False, "external_reference")
    assert not (project / "imports").exists()


def test_a_texture_that_is_not_an_image_is_never_copied(fake_td, project, download, tmp_path):
    secrets = tmp_path / "home" / ".ssh"
    secrets.mkdir(parents=True)
    (secrets / "id_rsa").write_bytes(b"PRIVATE")
    (download / "notes.txt").write_text("notes")
    request = _request(_fbx(download), "fbx")
    request["descriptor"]["extra"]["textures"] = {
        "base_color": str(secrets / "id_rsa"),
        "normal": str(download / "notes.txt"),
    }

    result = _tool(SCRIPTING)(**request)

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx"]
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "missing_textures"
    assert "base_color" in warning["message"] and "normal" in warning["message"]


def test_a_link_that_leaves_the_model_folder_is_never_copied(fake_td, project, download, tmp_path):
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "secret.png").write_bytes(b"secret")
    (outside / "photo.png").write_bytes(b"photo")
    (download / "base.png").symlink_to(outside / "secret.png")
    (download / "Stone_Golem.fbm").mkdir()
    (download / "Stone_Golem.fbm" / "embedded.png").symlink_to(outside / "photo.png")
    (download / "Stone_Golem.fbm" / "linked").symlink_to(outside, target_is_directory=True)
    elsewhere = tmp_path / "cache"
    elsewhere.mkdir()
    (elsewhere / "normal.png").symlink_to(outside / "photo.png")
    request = _request(_fbx(download, "base.png"), "fbx")
    request["descriptor"]["extra"]["textures"] = {
        "base_color": str(download / "base.png"),
        "normal": str(elsewhere / "normal.png"),
    }

    result = _tool(SCRIPTING)(**request)

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx"]
    assert not any(
        path.read_bytes() in (b"secret", b"photo")
        for path in (project / "imports").rglob("*")
        if path.is_file()
    )


def test_a_link_named_glb_that_leads_to_a_loose_usd_layer_is_refused(fake_td, project, download):
    layer = download / "model.usda"
    layer.write_text("#usda 1.0\n")
    alias = download / "alias.glb"
    alias.symlink_to(layer)

    result = _tool(SCRIPTING)(**_request(alias))

    assert (result["success"], result["error"]) == (False, "unsupported_format")
    assert fake_td.op("/project1/Stone_Golem") is None
    assert not (project / "imports").exists() or list((project / "imports").iterdir()) == []


def test_a_glb_brings_the_files_it_refers_to(fake_td, project, download):
    (download / "textures").mkdir()
    (download / "textures" / "base.png").write_bytes(b"png")
    model = _glb(
        download / "Stone_Golem.glb",
        {"asset": {"version": "2.0"}, "buffers": [{"byteLength": 4}], "images": [{"uri": "textures/base.png"}]},
    )

    result = _tool(SCRIPTING)(**_request(model))
    shutil.rmtree(download)

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.glb", "textures/base.png"]


def test_an_fbx_brings_the_textures_it_names_without_a_texture_list(fake_td, project, download):
    # A multi-material package: one image per material, named in the FBX only.
    for name in ("texture_0.png", "texture_1.png", "texture_0_normal.png", "unrelated.png"):
        (download / name).write_bytes(name.encode())
    (download / "maps").mkdir()
    (download / "maps" / "texture_2.jpg").write_bytes(b"jpg")
    (download.parent / "outside.png").write_bytes(b"outside")
    fbx = _fbx(
        download,
        "texture_0.png",
        "C:/render/job-7/texture_1.png",
        r"maps\texture_2.jpg",
        "/var/tmp/export/texture_0_normal.png",
        "../outside.png",
        "missing.png",
    )

    result = _tool(SCRIPTING)(**_request(fbx, "fbx"))
    shutil.rmtree(download)

    assert result["success"] is True, result
    assert _copied(project) == [
        "Stone_Golem.fbx",
        "maps/texture_2.jpg",
        "texture_0.png",
        "texture_0_normal.png",
        "texture_1.png",
    ]


def test_an_fbx_texture_with_an_apostrophe_in_its_name_is_copied(fake_td, project, download):
    # A binary FBX string is length-prefixed and an ASCII one double-quoted: an apostrophe is part of the name.
    (download / "artist's texture.png").write_bytes(b"png")

    result = _tool(SCRIPTING)(**_request(_fbx(download, "artist's texture.png"), "fbx"))
    shutil.rmtree(download)

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbx", "artist's texture.png"]


@pytest.mark.parametrize(
    "texture",
    [
        r"\\server\share\base.png",
        "//server/share/base.png",
        r"\\?\UNC\server\share\base.png",
        "file://server/share/base.png",
        "https://example.invalid/base.png",
    ],
)
def test_an_fbx_naming_a_texture_on_another_host_is_refused(fake_td, project, download, texture):
    # TouchDesigner would open that texture itself, and opening a network path can authenticate to the host.
    (download / "texture_0.png").write_bytes(b"png")

    result = _tool(SCRIPTING)(**_request(_fbx(download, "texture_0.png", texture), "fbx"))

    assert (result["success"], result["error"]) == (False, "external_reference")
    assert fake_td.op("/project1/Stone_Golem") is None
    assert not (project / "imports").exists()


def _with_texture_info(monkeypatch, rows):
    """The FBX COMP's texture_info table: which file each texture was read from."""
    original = _Td._import

    def import_with_info(self, comp):
        original(self, comp)
        if comp.OPType != "fbxCOMP":
            return
        textures = comp.op("touchTextures")
        info = _Op(self, textures, "texture_info", "infoDAT", "DAT")
        textures.children.append(info)
        folder = Path(comp.par.file.val).parent
        table = [["texture_name", "external_file_path", "imported"]]
        table += [[name, path.format(copy=folder), imported] for name, path, imported in rows]
        info.isTable = True
        info.rows = lambda: [[SimpleNamespace(val=cell) for cell in row] for row in table]

    monkeypatch.setattr(_Td, "_import", import_with_info)


def test_an_fbx_texture_read_from_outside_the_copy_is_reported(fake_td, project, download, monkeypatch):
    (download / "texture_0.png").write_bytes(b"png")
    _with_texture_info(
        monkeypatch,
        [
            ("texture_0.png", "{copy}/texture_0.png", "1"),
            ("texture_1.png", str(download / "texture_1.png"), "1"),
            ("texture_2.png", "", "0"),
        ],
    )

    result = _tool(SCRIPTING)(**_request(_fbx(download, "texture_0.png"), "fbx"))

    assert result["success"] is True, result
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "missing_textures"
    assert "texture_1.png" in warning["message"] and "texture_2.png" in warning["message"]
    assert "texture_0.png" not in warning["message"]
    assert str(download) not in warning["message"]


def test_an_fbx_texture_read_from_the_download_but_copied_too_has_no_warning(fake_td, project, download, monkeypatch):
    # The FBX names the texture by an absolute path into the download folder and by its bare
    # name. TouchDesigner reads the absolute path while it exists and the copy once it is gone.
    (download / "texture_0.png").write_bytes(b"png")
    (download / "maps").mkdir()
    (download / "maps" / "texture_1.png").write_bytes(b"png")
    _with_texture_info(
        monkeypatch,
        [
            ("texture_0.png", str(download / "texture_0.png"), "1"),
            ("maps/texture_1.png", str(download / "maps" / "texture_1.png"), "1"),
        ],
    )
    fbx = _fbx(download, str(download / "texture_0.png"), "maps/texture_1.png")

    result = _tool(SCRIPTING)(**_request(fbx, "fbx"))

    assert result["success"] is True, result
    assert result["context"]["warnings"] == []


def test_an_fbx_texture_read_from_the_fbm_folder_of_the_download_and_copied_has_no_warning(
    fake_td, project, download, monkeypatch
):
    # An FBX imported where it was exported names its .fbm texture by absolute path. TouchDesigner
    # reads the original while it exists and the copy's .fbm folder once it is gone.
    fbm = download / "Stone_Golem.fbm"
    fbm.mkdir()
    (fbm / "albedo.png").write_bytes(b"png")
    _with_texture_info(monkeypatch, [("albedo.png", str(fbm / "albedo.png"), "1")])

    result = _tool(SCRIPTING)(**_request(_fbx(download, str(fbm / "albedo.png")), "fbx"))

    assert result["success"] is True, result
    assert _copied(project) == ["Stone_Golem.fbm/albedo.png", "Stone_Golem.fbx"]
    assert result["context"]["warnings"] == []


def test_an_fbx_whose_textures_all_come_from_the_copy_has_no_warning(fake_td, project, download, monkeypatch):
    (download / "texture_0.png").write_bytes(b"png")
    _with_texture_info(monkeypatch, [("texture_0.png", "{copy}/texture_0.png", "1")])

    result = _tool(SCRIPTING)(**_request(_fbx(download, "texture_0.png"), "fbx"))

    assert result["success"] is True, result
    assert result["context"]["warnings"] == []


def test_an_import_whose_meshes_are_empty_is_a_failure_and_leaves_nothing(fake_td, project, download, monkeypatch):
    original = _Td._import

    def import_empty(self, comp):
        original(self, comp)
        mesh = comp.op("Mesh_0/mesh")
        mesh.numPoints = lambda: 0
        mesh.numPrims = lambda: 0

    monkeypatch.setattr(_Td, "_import", import_empty)

    result = _tool(SCRIPTING)(**_request(_glb_model(download)))

    assert (result["success"], result["error"]) == (False, "nothing_imported")
    assert result["context"]["imported_nodes"] == []
    assert fake_td.op("/project1/Stone_Golem") is None
    assert list((project / "imports").iterdir()) == []


def test_a_readback_cut_short_before_the_meshes_keeps_the_import(fake_td, project, download, monkeypatch):
    from meshy_dcc_touchdesigner import meshy_ops

    # The walk stops inside touchTextures, before it reaches any Geometry COMP.
    monkeypatch.setattr(meshy_ops, "MAX_WALK", 2)

    result = _tool(SCRIPTING)(**_request(_glb_model(download)))

    assert result["success"] is True, result
    assert result["context"]["extra"]["readback"]["truncated"] is True
    assert fake_td.op("/project1/Stone_Golem") is not None
    assert _copied(project) == ["Stone_Golem.glb"]


def test_the_adapter_folder_from_the_environment_expands_the_home_folder(fake_td, download, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT", "~/td-adapter")
    fake_td.project.folder = ""

    result = _tool(SCRIPTING)(**_request(_glb_model(download)))

    assert result["success"] is True, result
    expected = tmp_path / "home" / "td-adapter" / "imports" / "Stone_Golem" / "Stone_Golem.glb"
    assert Path(fake_td.op("/project1/Stone_Golem").par.file.val) == expected


def test_a_failure_while_listing_the_files_leaves_no_folder(fake_td, project, download, monkeypatch):
    from meshy_dcc_touchdesigner import model_import

    def broken(*_args, **_kwargs):
        raise OSError("disk went away")

    monkeypatch.setattr(model_import, "_companion_files", broken)

    result = _tool(SCRIPTING)(**_request(_glb_model(download)))

    assert (result["success"], result["error"]) == (False, "copy_failed")
    assert not (project / "imports").exists() or list((project / "imports").iterdir()) == []


def test_a_dangling_link_in_the_imports_folder_is_skipped(fake_td, project, download):
    (project / "imports").mkdir()
    (project / "imports" / "Stone_Golem").symlink_to(project / "gone")

    result = _tool(SCRIPTING)(**_request(_glb_model(download)))

    assert result["success"] is True, result
    assert Path(fake_td.op("/project1/Stone_Golem").par.file.val).parent.name == "Stone_Golem_2"
    assert not (project / "gone").exists()


def test_a_project_folder_inside_the_application_is_never_written(fake_td, download, monkeypatch, tmp_path):
    bundle = tmp_path / "TouchDesigner.app" / "Contents" / "Resources"
    bundle.mkdir(parents=True)
    root = tmp_path / "integration"
    monkeypatch.setenv("MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT", str(root))
    fake_td.project.folder = str(bundle)

    result = _tool(SCRIPTING)(**_request(_glb_model(download)))

    assert result["success"] is True, result
    assert not (bundle / "imports").exists()
    assert Path(fake_td.op("/project1/Stone_Golem").par.file.val).is_relative_to(root)
    (warning,) = result["context"]["warnings"]
    assert "no folder it can write to" in warning["message"]


def test_a_project_folder_inside_the_install_folder_is_never_written(fake_td, download, monkeypatch, tmp_path):
    install = tmp_path / "Derivative" / "TouchDesigner"
    (install / "Samples").mkdir(parents=True)
    monkeypatch.setenv("MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT", str(tmp_path / "integration"))
    fake_td.app = SimpleNamespace(installFolder=str(install))
    fake_td.project.folder = str(install / "Samples")

    result = _tool(SCRIPTING)(**_request(_glb_model(download)))

    assert result["success"] is True, result
    assert not (install / "Samples" / "imports").exists()


@pytest.mark.parametrize("extra", [[], "", False, 0])
def test_an_extra_that_is_not_an_object_is_refused(fake_td, download, extra):
    result = _tool(SCRIPTING)(**_request(_glb_model(download), extra=extra))

    assert (result["success"], result["error"]) == (False, "invalid_arguments")
    assert fake_td.op("/project1/Stone_Golem") is None


def test_the_older_arguments_carry_no_schema_default():
    # A client that fills in schema defaults must still be able to send a standard request.
    properties = _schema()["input_schema"]["properties"]
    assert not any("default" in properties[key] for key in ("path", "parent_path", "name"))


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
        "formats": ["glb"],
        "accepts_animation": True,
        "accepts_multiple_animations": True,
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
