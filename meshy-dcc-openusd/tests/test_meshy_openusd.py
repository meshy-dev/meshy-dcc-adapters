"""The meshy-openusd skill on the real pxr runtime: import, read back, refuse, package."""

from __future__ import annotations

import importlib.util
import shutil
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("pxr")

from meshy_model import CHANNELS, write_model_layer, write_model_usdz  # noqa: E402

SKILL = Path(__file__).parents[1] / "src" / "meshy_dcc_openusd" / "skills" / "meshy-openusd"
ROOTS_ENV = "MESHY_DCC_OPENUSD_ALLOWED_ROOTS"


def _tool(name: str):
    spec = importlib.util.spec_from_file_location(f"meshy_openusd_{name}", SKILL / "scripts" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main


@pytest.fixture
def project(tmp_path, monkeypatch) -> Path:
    """A project the instance serves: the only workspace root and the working directory."""
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setenv(ROOTS_ENV, str(root))
    monkeypatch.chdir(root)
    monkeypatch.setattr("meshy_dcc_openusd.runtime._RUNTIME_INFO", None)
    return root


@pytest.fixture
def download(tmp_path) -> Path:
    """A Meshy USDZ outside the project, as a browser download would be."""
    return write_model_usdz(tmp_path / "Downloads", "meshy_robot")


def _assert_full_material(readback: dict) -> None:
    assert readback["mesh_count"] == 1
    assert readback["point_count"] == 5
    assert readback["face_count"] == 2
    (mesh,) = readback["meshes"]
    assert mesh["uv_primvars"] == ["st"]
    assert mesh["material"].endswith("/Materials/Body")
    (material,) = readback["materials"]
    assert material["surface"] == "UsdPreviewSurface"
    assert material["parameters"]["opacity"] == pytest.approx(1.0)
    assert material["parameters"]["emissiveColor"] == pytest.approx([0.25, 0.5, 0.75])
    channels = {texture["inputs"][0]: texture for texture in material["textures"]}
    assert set(channels) == {surface_input for surface_input, _, _ in CHANNELS.values()}
    for texture_name, (surface_input, output, _) in CHANNELS.items():
        texture = channels[surface_input]
        assert texture["file"] == f"./textures/{texture_name}.png"
        assert texture["connections"] == [{"input": surface_input, "output": output}]
        assert texture["resolved"] is True
        assert texture["resolved_path"]
    assert readback["texture_count"] == 4
    assert readback["problems"] == {"meshes_without_uv": [], "meshes_without_material": [], "unresolved_textures": []}
    assert readback["complete"] is True


def test_import_usdz_copies_it_into_the_project_and_reads_everything_back(project, download):
    result = _tool("import_model")(model_path=str(download))

    assert result["success"] is True, result
    context = result["context"]
    assert context["stage_file"] == str(project / "scene.usda")
    assert context["stage_created"] is True
    assert context["prim_path"] == "/World/meshy_robot"
    assert context["asset_file"] == str(project / "assets" / "meshy_robot.usdz")
    assert context["asset_path"] == "./assets/meshy_robot.usdz"
    assert (project / "assets" / "meshy_robot.usdz").read_bytes() == download.read_bytes()
    _assert_full_material(context["readback"])

    readback = _tool("inspect_model")(stage_file="scene.usda", prim_path="/World/meshy_robot")
    assert readback["success"] is True
    _assert_full_material(readback["context"])


def test_import_applies_placement_and_payload_arc(project, download):
    from pxr import Gf, Usd, UsdGeom

    result = _tool("import_model")(
        model_path=str(download), prim_name="Robot 2", arc="payload", translate=[1, 2, 3], scale=[2, 2, 2]
    )

    assert result["success"] is True, result
    stage = Usd.Stage.Open(str(project / "scene.usda"))
    prim = stage.GetPrimAtPath("/World/Robot_2")
    assert prim.HasAuthoredPayloads()
    matrix = UsdGeom.Xformable(prim).ComputeLocalToWorldTransform(Usd.TimeCode.Default())
    assert matrix.ExtractTranslation() == Gf.Vec3d(1, 2, 3)
    _assert_full_material(result["context"]["readback"])


def test_a_second_import_of_the_same_model_shares_its_asset(project, download):
    import_model = _tool("import_model")
    assert import_model(model_path=str(download))["success"] is True

    again = import_model(model_path=str(download))
    assert again["success"] is False
    assert again["error"] == "prim_exists"

    second = import_model(model_path=str(download), prim_name="RobotB")
    assert second["success"] is True, second
    assert second["context"]["asset_file"] == str(project / "assets" / "meshy_robot.usdz")
    assert sorted(path.name for path in (project / "assets").iterdir()) == ["meshy_robot.usdz"]


def test_a_loose_usd_layer_is_packaged_into_the_project(project, tmp_path):
    layer = write_model_layer(tmp_path / "exports", "statue")

    result = _tool("import_model")(model_path=str(layer))

    assert result["success"] is True, result
    asset = project / "assets" / "statue.usdz"
    assert result["context"]["asset_file"] == str(asset)
    members = zipfile.ZipFile(asset).namelist()
    assert members[0] == "statue.usda"
    assert {f"textures/{name}.png" for name in CHANNELS} <= set(members)
    _assert_full_material(result["context"]["readback"])


@pytest.mark.parametrize("suffix", [".glb", ".gltf"])
def test_gltf_is_refused_with_the_usdz_route(project, tmp_path, suffix):
    model = tmp_path / f"meshy_robot{suffix}"
    model.write_bytes(b"glTF")

    result = _tool("import_model")(model_path=str(model))

    assert result["success"] is False
    assert result["error"] == "unsupported_format"
    assert "USDZ" in result["message"]
    assert "Blender" in result["message"]
    solutions = " ".join(result["context"]["possible_solutions"])
    assert "Download" in solutions and "Blender" in solutions
    assert list(project.iterdir()) == []


@pytest.mark.parametrize(
    ("name", "error"),
    [("robot.fbx", "unsupported_format"), ("missing.usdz", "model_not_found")],
)
def test_other_bad_models_are_refused_before_writing(project, tmp_path, name, error):
    if name.endswith(".fbx"):
        (tmp_path / name).write_bytes(b"fbx")

    result = _tool("import_model")(model_path=str(tmp_path / name))

    assert result["success"] is False
    assert result["error"] == error
    assert list(project.iterdir()) == []


def test_writes_outside_the_workspace_roots_are_refused(project, download, tmp_path):
    outside = tmp_path / "elsewhere" / "scene.usda"

    result = _tool("import_model")(model_path=str(download), stage_file=str(outside))
    assert result["success"] is False
    assert result["error"] == "path_outside_roots"
    assert not outside.parent.exists()

    escape = _tool("import_model")(model_path=str(download), stage_file="../scene.usda")
    assert escape["error"] == "path_outside_roots"
    assert list(project.iterdir()) == []


def test_validate_and_package_writes_a_self_contained_usdz(project, download, tmp_path):
    from pxr import Usd

    assert _tool("import_model")(model_path=str(download))["success"] is True

    result = _tool("validate_and_package")()

    assert result["success"] is True, result
    context = result["context"]
    package = project / "packages" / "scene.usdz"
    assert context["package_file"] == str(package)
    assert context["validation"]["summary"]["error"] == 0
    assert context["package"]["complete"] is True
    _assert_full_material(context["readback"])

    # Self-contained: it still reads back with the project gone.
    moved = tmp_path / "handoff" / "scene.usdz"
    moved.parent.mkdir()
    shutil.copy(package, moved)
    shutil.rmtree(project / "assets")
    readback = _tool("inspect_model")(stage_file=str(moved))
    assert readback["success"] is True
    _assert_full_material(readback["context"])
    assert Usd.Stage.Open(str(moved)).GetPrimAtPath("/World/meshy_robot")


def test_an_unresolved_texture_is_reported_and_blocks_packaging(project):
    from pxr import Usd

    layer = write_model_layer(project / "assets" / "broken", "broken", missing_texture=True)
    stage = Usd.Stage.CreateNew(str(project / "scene.usda"))
    world = stage.DefinePrim("/World", "Xform")
    stage.SetDefaultPrim(world)
    stage.DefinePrim("/World/broken", "Xform").GetReferences().AddReference(
        "./" + layer.relative_to(project).as_posix()
    )
    stage.GetRootLayer().Save()

    readback = _tool("inspect_model")()["context"]
    assert readback["complete"] is False
    (missing,) = readback["problems"]["unresolved_textures"]
    assert missing["file"] == "./textures/roughness.png"
    assert missing["inputs"] == ["roughness"]

    result = _tool("validate_and_package")()
    assert result["success"] is False
    assert result["error"] == "not_ready_to_package"
    assert result["context"]["unresolved_textures"][0]["file"] == "./textures/roughness.png"
    assert not (project / "packages").exists()


def test_inspect_reports_a_missing_prim_and_a_missing_stage(project, download):
    assert _tool("import_model")(model_path=str(download))["success"] is True

    missing_prim = _tool("inspect_model")(prim_path="/World/Nope")
    assert missing_prim["success"] is False
    assert missing_prim["error"] == "prim_not_found"

    missing_stage = _tool("inspect_model")(stage_file="nope.usda")
    assert missing_stage["success"] is False
    assert missing_stage["error"] == "stage_not_found"


def test_a_model_without_meshes_leaves_the_project_untouched(project, tmp_path, download):
    from pxr import Usd, UsdGeom

    empty = tmp_path / "empty.usda"
    stage = Usd.Stage.CreateNew(str(empty))
    stage.SetDefaultPrim(UsdGeom.Xform.Define(stage, "/Empty").GetPrim())
    stage.GetRootLayer().Save()

    result = _tool("import_model")(model_path=str(empty), prim_name="Robot")

    assert result["success"] is False
    assert result["error"] == "import_not_composed"
    assert list(project.iterdir()) == [project / "assets"] and list((project / "assets").iterdir()) == []

    assert _tool("import_model")(model_path=str(download), prim_name="Robot")["success"] is True
    again = _tool("import_model")(model_path=str(empty), prim_name="Empty")
    assert again["error"] == "import_not_composed"
    reopened = Usd.Stage.Open(str(project / "scene.usda"))
    assert not reopened.GetPrimAtPath("/World/Empty")
    assert sorted(path.name for path in (project / "assets").iterdir()) == ["meshy_robot.usdz"]


def test_an_untextured_model_packages(project, tmp_path):
    layer = write_model_layer(tmp_path / "plain", "plain", textured=False)
    assert _tool("import_model")(model_path=str(layer))["success"] is True

    result = _tool("validate_and_package")()

    assert result["success"] is True, result
    readback = result["context"]["readback"]
    assert readback["mesh_count"] == 1
    assert readback["problems"]["meshes_without_uv"] == ["/World/plain/Geometry/Body"]
    assert readback["complete"] is False


def test_without_configured_roots_the_filesystem_root_is_not_a_workspace(monkeypatch, download):
    monkeypatch.delenv(ROOTS_ENV, raising=False)
    monkeypatch.chdir("/")

    result = _tool("import_model")(model_path=str(download))

    assert result["success"] is False
    assert result["error"] == "path_outside_roots"
