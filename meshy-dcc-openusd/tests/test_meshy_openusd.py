"""The meshy-openusd skill on the real pxr runtime: import, read back, refuse, package."""

from __future__ import annotations

import importlib.util
import io
import os
import shutil
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("pxr")

from meshy_model import CHANNELS, write_model_layer, write_model_usdz, write_png  # noqa: E402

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
    assert context["skipped_dependencies"] == []
    assert context["external_dependencies"] == []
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


# ── what a package may carry ────────────────────────────────────────────────

TRIANGLE = """#usda 1.0
(
    defaultPrim = "Model"
    upAxis = "Y"
    metersPerUnit = 1
)
def Xform "Model"
{
    def Mesh "Tri" (
        prepend apiSchemas = ["MaterialBindingAPI"]
    )
    {
        int[] faceVertexCounts = [3]
        int[] faceVertexIndices = [0, 1, 2]
        point3f[] points = [(0, 0, 0), (1, 0, 0), (0, 1, 0)]
        texCoord2f[] primvars:st = [(0, 0), (1, 0), (0, 1)] (interpolation = "vertex")
        rel material:binding = </Model/Mat>
    }
    def Material "Mat"
    {
        token outputs:surface.connect = </Model/Mat/S.outputs:surface>
        def Shader "S"
        {
            uniform token info:id = "UsdPreviewSurface"
            color3f inputs:diffuseColor.connect = </Model/Mat/T.outputs:rgb>
            token outputs:surface
        }
        def Shader "T"
        {
            uniform token info:id = "UsdUVTexture"
            asset inputs:file = @TEXTURE@
            float3 outputs:rgb
        }
    }
}
"""
SECRET = b"secret bytes that must stay out of packages"


def _secret(tmp_path: Path) -> Path:
    secret = tmp_path / "private" / "secret.txt"
    secret.parent.mkdir()
    secret.write_bytes(SECRET)
    return secret


def _carries(package: Path, needle: bytes) -> bool:
    """Whether any member of the package, or of a USDZ nested in it, contains *needle*."""

    def search(archive: zipfile.ZipFile) -> bool:
        for name in archive.namelist():
            data = archive.read(name)
            if needle in data:
                return True
            if name.endswith(".usdz") and search(zipfile.ZipFile(io.BytesIO(data))):
                return True
        return False

    return search(zipfile.ZipFile(package))


def _resolved(entries):
    return [Path(entry["resolved_path"]).resolve() for entry in entries]


@pytest.mark.parametrize("reference", ["absolute", "relative"])
def test_a_loose_layer_cannot_carry_other_files_into_the_project(project, tmp_path, reference):
    secret = _secret(tmp_path)
    exports = tmp_path / "exports"
    exports.mkdir()
    layer = exports / "lure.usda"
    layer.write_text(TRIANGLE.replace("TEXTURE", str(secret) if reference == "absolute" else "../private/secret.txt"))

    result = _tool("import_model")(model_path=str(layer))

    assert result["success"] is True, result
    context = result["context"]
    assert not _carries(project / "assets" / "lure.usdz", SECRET)
    assert _resolved(context["skipped_dependencies"]) == [secret.resolve()]
    assert secret.resolve() in _resolved(context["external_dependencies"])
    # The dropped file shows up as a missing texture, so packaging refuses rather than ship the hole.
    assert context["readback"]["problems"]["unresolved_textures"]
    assert _tool("validate_and_package")()["error"] == "not_ready_to_package"
    assert not (project / "packages").exists()


def test_textures_in_a_sibling_folder_still_package_and_are_listed(project, tmp_path):
    exports = tmp_path / "exports"
    layer = write_model_layer(exports / "model", "statue")
    shutil.move(str(exports / "model" / "textures"), str(exports / "textures"))
    layer.write_text(layer.read_text().replace("./textures/", "../textures/"))

    result = _tool("import_model")(model_path=str(layer))

    assert result["success"] is True, result
    context = result["context"]
    assert context["skipped_dependencies"] == []
    expected = sorted((exports / "textures" / f"{name}.png").resolve() for name in CHANNELS)
    assert sorted(_resolved(context["external_dependencies"])) == expected
    assert sum(name.endswith(".png") for name in zipfile.ZipFile(project / "assets" / "statue.usdz").namelist()) == 4
    assert context["readback"]["complete"] is True

    packaged = _tool("validate_and_package")()
    assert packaged["success"] is True, packaged
    assert packaged["context"]["external_dependencies"] == []
    assert packaged["context"]["readback"]["complete"] is True


def test_packaging_skips_other_files_the_stage_references(project, tmp_path, download):
    from pxr import Sdf, Usd

    secret = _secret(tmp_path)
    assert _tool("import_model")(model_path=str(download))["success"] is True
    stage = Usd.Stage.Open(str(project / "scene.usda"))
    stage.GetPrimAtPath("/World").CreateAttribute("notes", Sdf.ValueTypeNames.Asset).Set(str(secret))
    stage.GetRootLayer().Save()

    result = _tool("validate_and_package")()

    assert result["success"] is True, result
    context = result["context"]
    assert not _carries(project / "packages" / "scene.usdz", SECRET)
    assert _resolved(context["skipped_dependencies"]) == [secret.resolve()]
    assert _resolved(context["external_dependencies"]) == [secret.resolve()]
    _assert_full_material(context["readback"])


# ── unreadable input, failed output ─────────────────────────────────────────


@pytest.mark.parametrize("payload", [b"", b"this is not a zip", b"glTF\x02\x00\x00\x00" + bytes(64)])
def test_a_corrupt_usdz_is_reported_unreadable(project, tmp_path, payload):
    broken = tmp_path / "broken.usdz"
    broken.write_bytes(payload)

    result = _tool("import_model")(model_path=str(broken))

    assert result["success"] is False
    assert result["error"] == "model_unreadable"
    assert "traceback" not in result["context"]
    assert "Error in" not in result["message"]
    assert list(project.iterdir()) == []

    inspected = _tool("inspect_model")(stage_file=str(broken))
    assert inspected["error"] == "stage_unreadable"


def test_a_package_that_does_not_read_back_keeps_the_previous_one(project, download, monkeypatch):
    from meshy_dcc_openusd import meshy_import

    assert _tool("import_model")(model_path=str(download))["success"] is True
    real_inspect = meshy_import.inspect_model
    broken = {"on": True}

    def inspect(stage_file="scene.usda", prim_path=None):
        result = real_inspect(stage_file, prim_path)
        if broken["on"] and str(stage_file).endswith(".usdz"):
            result = dict(result, mesh_count=result["mesh_count"] + 1)
        return result

    monkeypatch.setattr(meshy_import, "inspect_model", inspect)
    packages = project / "packages"

    first = _tool("validate_and_package")()
    assert first["error"] == "package_readback_failed"
    assert list(packages.iterdir()) == []

    broken["on"] = False
    assert _tool("validate_and_package")()["success"] is True
    previous = (packages / "scene.usdz").read_bytes()

    broken["on"] = True
    assert _tool("import_model")(model_path=str(download), prim_name="Second")["success"] is True
    again = _tool("validate_and_package")()
    assert again["error"] == "package_readback_failed"
    assert (packages / "scene.usdz").read_bytes() == previous
    assert [path.name for path in packages.iterdir()] == ["scene.usdz"]


def test_a_stage_that_cannot_be_created_takes_the_copied_asset_with_it(project, download, monkeypatch):
    from meshy_dcc_openusd import meshy_import

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(meshy_import, "create_stage", fail)

    result = _tool("import_model")(model_path=str(download))

    assert result["success"] is False
    assert not (project / "scene.usda").exists()
    assert list((project / "assets").iterdir()) == []


def test_different_non_ascii_names_get_different_assets(project, tmp_path):
    robot = write_model_usdz(tmp_path / "a", "机器人")
    car = write_model_usdz(tmp_path / "b", "小汽车")

    first = _tool("import_model")(model_path=str(robot))
    second = _tool("import_model")(model_path=str(car))

    assert first["success"] is True, first
    assert second["success"] is True, second
    assert first["context"]["asset_file"] != second["context"]["asset_file"]
    assert first["context"]["prim_path"] != second["context"]["prim_path"]
    assert len(list((project / "assets").glob("*.usdz"))) == 2
    again = _tool("import_model")(model_path=str(robot), prim_name="RobotAgain")
    assert again["context"]["asset_file"] == first["context"]["asset_file"]


def test_a_usdz_that_points_outside_itself_brings_nothing_in(project, tmp_path):
    from pxr import Sdf

    secret = _secret(tmp_path)
    inner = tmp_path / "inner.usda"
    inner.write_text(TRIANGLE.replace("TEXTURE", str(secret)))
    package = tmp_path / "lure.usdz"
    with Sdf.ZipFileWriter.CreateNew(str(package)) as writer:
        writer.AddFile(str(inner), "inner.usda")

    imported = _tool("import_model")(model_path=str(package))

    assert imported["success"] is True, imported
    assert _resolved(imported["context"]["external_dependencies"]) == [secret.resolve()]
    packaged = _tool("validate_and_package")()
    assert packaged["success"] is True, packaged
    assert not _carries(project / "packages" / "scene.usdz", SECRET)


def test_file_format_arguments_do_not_hide_a_layer_from_the_filter(tmp_path):
    from pxr import Sdf, UsdUtils

    from meshy_dcc_openusd.meshy_import import _DependencyFilter

    exports = tmp_path / "exports"
    write_model_layer(exports, "part")
    wrapper = exports / "wrapper.usda"
    wrapper.write_text(
        '#usda 1.0\n(\n    defaultPrim = "Wrapper"\n)\n\n'
        'def Xform "Wrapper" (\n    prepend references = @./part.usda:SDF_FORMAT_ARGS:note=kept@\n)\n{\n}\n'
    )
    dependency_filter = _DependencyFilter(exports)

    layers, _, unresolved = UsdUtils.ComputeAllDependencies(Sdf.AssetPath(str(wrapper)), dependency_filter)

    assert dependency_filter.report() == {"skipped": [], "external": []}
    assert any(layer.identifier.startswith(str((exports / "part.usda").resolve())) for layer in layers)
    assert unresolved == []


def test_a_texture_of_an_unsupported_type_is_named_before_packaging(project, tmp_path):
    from pxr import Usd

    assert _tool("import_model")(model_path=str(write_model_usdz(tmp_path / "dl", "robot")))["success"] is True
    (project / "albedo.webp").write_bytes(b"RIFF....WEBP")
    stage = Usd.Stage.Open(str(project / "scene.usda"))
    over = stage.OverridePrim("/World/robot/Materials/Body/base_color")
    over.GetAttribute("inputs:file").Set("./albedo.webp")
    stage.GetRootLayer().Save()

    result = _tool("validate_and_package")()

    assert result["success"] is False
    assert result["error"] == "unsupported_texture_format"
    assert "albedo.webp" in result["message"]
    assert not (project / "packages" / "scene.usdz").exists()


# ── symbolic links are judged by what they point at ─────────────────────────

needs_symlinks = pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")


def _linked_texture_model(folder: Path, target: Path) -> Path:
    """A loose layer whose texture ``./textures/a.png`` is a symlink to *target*."""
    (folder / "textures").mkdir(parents=True)
    os.symlink(target, folder / "textures" / "a.png")
    layer = folder / "linked.usda"
    layer.write_text(TRIANGLE.replace("TEXTURE", "./textures/a.png"))
    return layer


@needs_symlinks
def test_a_symlink_to_an_outside_file_that_is_not_an_image_is_skipped(project, tmp_path):
    secret = _secret(tmp_path)
    layer = _linked_texture_model(tmp_path / "exports", secret)
    link = layer.parent / "textures" / "a.png"

    result = _tool("import_model")(model_path=str(layer))

    assert result["success"] is True, result
    context = result["context"]
    assert not _carries(project / "assets" / "linked.usdz", SECRET)
    (skipped,) = context["skipped_dependencies"]
    assert Path(skipped["resolved_path"]) == secret.resolve()
    assert Path(skipped["link_path"]) == link
    assert _resolved(context["external_dependencies"]) == [secret.resolve()]
    assert context["readback"]["problems"]["unresolved_textures"]


@needs_symlinks
def test_a_symlink_to_an_outside_image_packages_and_is_listed_by_its_target(project, tmp_path):
    outside = tmp_path / "library" / "albedo.png"
    write_png(outside)
    layer = _linked_texture_model(tmp_path / "exports", outside)

    result = _tool("import_model")(model_path=str(layer))

    assert result["success"] is True, result
    context = result["context"]
    assert context["skipped_dependencies"] == []
    (external,) = context["external_dependencies"]
    assert Path(external["resolved_path"]) == outside.resolve()
    assert Path(external["link_path"]) == layer.parent / "textures" / "a.png"
    package = zipfile.ZipFile(project / "assets" / "linked.usdz")
    assert outside.read_bytes() in [package.read(name) for name in package.namelist()]
    assert context["readback"]["complete"] is True


@needs_symlinks
def test_a_symlink_inside_the_model_folder_is_an_ordinary_texture(project, tmp_path):
    exports = tmp_path / "exports"
    pool = exports / "pool" / "albedo.png"
    write_png(pool)
    layer = _linked_texture_model(exports, pool)

    result = _tool("import_model")(model_path=str(layer))

    assert result["success"] is True, result
    assert result["context"]["skipped_dependencies"] == []
    assert result["context"]["external_dependencies"] == []
    assert result["context"]["readback"]["complete"] is True


@needs_symlinks
def test_packaging_judges_a_symlinked_file_by_its_target(project, tmp_path, download):
    from pxr import Sdf, Usd

    secret = _secret(tmp_path)
    os.symlink(secret, project / "notes.png")
    assert _tool("import_model")(model_path=str(download))["success"] is True
    stage = Usd.Stage.Open(str(project / "scene.usda"))
    stage.GetPrimAtPath("/World").CreateAttribute("notes", Sdf.ValueTypeNames.Asset).Set("./notes.png")
    stage.GetRootLayer().Save()

    result = _tool("validate_and_package")()

    assert result["success"] is True, result
    context = result["context"]
    assert not _carries(project / "packages" / "scene.usdz", SECRET)
    (skipped,) = context["skipped_dependencies"]
    assert Path(skipped["resolved_path"]) == secret.resolve()
    assert Path(skipped["link_path"]) == project / "notes.png"
    assert _resolved(context["external_dependencies"]) == [secret.resolve()]
