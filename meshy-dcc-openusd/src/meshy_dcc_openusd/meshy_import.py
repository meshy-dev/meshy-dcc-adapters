"""Meshy models in an OpenUSD stage: import, read back, validate and package.

Backs the ``meshy-openusd`` skill. Everything here needs Pixar's ``pxr``
bindings, which the Meshy DCC package bundles. Writes stay inside the
workspace roots (``MESHY_DCC_OPENUSD_ALLOWED_ROOTS``, the project first). A
model may be read from anywhere: it is copied into the project's ``assets/``
as one self-contained USDZ before the stage references it, so the project
carries everything it needs.
"""

from __future__ import annotations

import filecmp
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from meshy_dcc_openusd.runtime import (
    OpenUsdError,
    _reuse_xform_op,
    create_stage,
    package_usdz,
    require_pxr,
    validate_stage,
)

ROOTS_ENV = "MESHY_DCC_OPENUSD_ALLOWED_ROOTS"
USD_SUFFIXES = (".usdz", ".usd", ".usda", ".usdc")
GLTF_SUFFIXES = (".glb", ".gltf")
GLTF_MESSAGE = (
    "The OpenUSD adapter imports USD files (.usdz, .usd, .usda, .usdc), not glTF. "
    "Download the model from Meshy as USDZ, or import the GLB with the Blender "
    "connector and export it as USDZ, then import that file."
)
GLTF_SOLUTIONS = [
    "Download the model from Meshy in USDZ format and import the .usdz file.",
    "Import the GLB with the Blender connector, export the scene as USDZ, and import that file.",
]
#: Validation codes that block packaging on top of every error.
BLOCKING_CODES = ("UNRESOLVED_REFERENCE", "UNBOUND_MATERIAL")
#: The readback lists at most this many meshes; counts always cover all of them.
MAX_LISTED_MESHES = 200


class MeshyOpenUsdError(OpenUsdError):
    """A refusal with a stable code, the steps that fix it and its evidence."""

    def __init__(self, message: str, code: str, solutions: Sequence[str] = (), **context: Any) -> None:
        super().__init__(message)
        self.code = code
        self.solutions = list(solutions)
        self.context = context


def allowed_roots() -> List[Path]:
    """The configured workspace roots, else the working directory unless it is a filesystem root."""
    configured = [item.strip() for item in os.environ.get(ROOTS_ENV, "").split(os.pathsep) if item.strip()]
    if configured:
        return [Path(item).expanduser().resolve() for item in configured]
    cwd = Path.cwd().resolve()
    return [] if cwd == Path(cwd.anchor) else [cwd]


def writable_path(value: str, what: str) -> Path:
    """Resolve *value* against the working directory and keep it inside a root."""
    path = Path(value).expanduser().resolve()
    roots = allowed_roots()
    if any(path == root or root in path.parents for root in roots):
        return path
    raise MeshyOpenUsdError(
        f"{what} {path} is outside the workspace roots: {', '.join(str(root) for root in roots) or 'none configured'}",
        "path_outside_roots",
        [f"Write inside the project, or add a root with {ROOTS_ENV}."],
    )


def import_model(
    model_path: str,
    stage_file: str = "scene.usda",
    prim_name: Optional[str] = None,
    arc: str = "reference",
    translate: Optional[List[float]] = None,
    rotate: Optional[List[float]] = None,
    scale: Optional[List[float]] = None,
) -> Dict[str, Any]:
    """Copy a Meshy USD model into the project and reference it from the stage."""
    source = Path(model_path).expanduser().resolve()
    suffix = source.suffix.lower()
    if suffix in GLTF_SUFFIXES:
        raise MeshyOpenUsdError(GLTF_MESSAGE, "unsupported_format", GLTF_SOLUTIONS)
    if suffix not in USD_SUFFIXES:
        raise MeshyOpenUsdError(
            f"Unsupported model format {suffix or '(none)'}: import a .usdz, .usd, .usda or .usdc file.",
            "unsupported_format",
            GLTF_SOLUTIONS[:1],
        )
    if not source.is_file():
        raise MeshyOpenUsdError(f"Model file not found: {source}", "model_not_found")
    if arc not in ("reference", "payload"):
        raise MeshyOpenUsdError("arc must be 'reference' or 'payload'", "invalid_arguments")
    for label, value in (("translate", translate), ("rotate", rotate), ("scale", scale)):
        if value is not None and len(value) != 3:
            raise MeshyOpenUsdError(f"{label} must hold exactly 3 numbers", "invalid_arguments")
    require_pxr("Importing a Meshy model")
    from pxr import Sdf, Usd, UsdGeom  # type: ignore

    model = Usd.Stage.Open(str(source))
    if model is None:
        raise MeshyOpenUsdError(f"Could not open the model as USD: {source}", "model_unreadable")
    model_root = model.GetDefaultPrim() or next(iter(model.GetPseudoRoot().GetChildren()), None)
    if not model_root:
        raise MeshyOpenUsdError(f"The model has no prims: {source}", "model_empty")
    model_up_axis = str(UsdGeom.GetStageUpAxis(model))
    model_meters = float(UsdGeom.GetStageMetersPerUnit(model))

    stage_path = writable_path(stage_file, "stage_file")
    name = _identifier(prim_name or source.stem)
    asset = writable_path(str(stage_path.parent / "assets" / f"{_identifier(source.stem)}.usdz"), "asset")

    stage_created = not stage_path.exists()
    if not stage_created:
        # Refuse before copying anything when the target prim is already taken.
        existing = Usd.Stage.Open(str(stage_path))
        if existing is None:
            raise MeshyOpenUsdError(f"Could not open the stage: {stage_path}", "stage_unreadable")
        parent = existing.GetDefaultPrim()
        if parent and existing.GetPrimAtPath(parent.GetPath().AppendChild(name)):
            raise MeshyOpenUsdError(
                f"{parent.GetPath().AppendChild(name)} already exists in {stage_path}",
                "prim_exists",
                ["Pass a different prim_name."],
            )
    asset_created = _place_asset(source, asset)
    if stage_created:
        create_stage(str(stage_path), name=stage_path.stem, up_axis=model_up_axis, meters_per_unit=model_meters)
    stage = Usd.Stage.Open(str(stage_path))
    layer = stage.GetRootLayer()
    asset_path = "./" + asset.relative_to(stage_path.parent).as_posix()
    # Every edit stays in memory until one save at the end; a failure leaves the
    # project as it was.
    try:
        parent = stage.GetDefaultPrim()
        if not parent:
            parent = stage.DefinePrim("/World", "Xform")
            stage.SetDefaultPrim(parent)
        prim_path = parent.GetPath().AppendChild(name)
        if stage.GetPrimAtPath(prim_path):
            raise MeshyOpenUsdError(
                f"{prim_path} already exists in {stage_path}", "prim_exists", ["Pass a different prim_name."]
            )
        prim = stage.DefinePrim(prim_path, "Xform")
        # A model without a defaultPrim is referenced through its first root prim.
        target = Sdf.Path() if model.GetRootLayer().defaultPrim else model_root.GetPath()
        if arc == "payload":
            prim.GetPayloads().AddPayload(asset_path, target)
        else:
            prim.GetReferences().AddReference(asset_path, target)
        if not any(descendant.IsA(UsdGeom.Mesh) for descendant in Usd.PrimRange(prim)):
            raise MeshyOpenUsdError(
                f"{prim_path} composed no meshes from {asset_path}",
                "import_not_composed",
                ["Check that the model has a mesh under its default prim."],
            )
        _place(prim, translate, rotate, scale)
        layer.Save()
    except Exception:
        layer.Reload()
        if stage_created:
            stage_path.unlink()
        if asset_created:
            asset.unlink()
        raise

    warnings = []
    stage_up_axis = str(UsdGeom.GetStageUpAxis(stage))
    stage_meters = float(UsdGeom.GetStageMetersPerUnit(stage))
    if stage_up_axis != model_up_axis:
        warnings.append(f"The model is {model_up_axis}-up and the stage {stage_up_axis}-up; rotate the prim to match.")
    if abs(stage_meters - model_meters) > 1e-9:
        warnings.append(
            f"The model uses {model_meters} meters per unit and the stage {stage_meters}; scale the prim to match."
        )

    readback = inspect_model(str(stage_path), str(prim_path))
    return {
        "stage_file": str(stage_path),
        "stage_created": stage_created,
        "prim_path": str(prim_path),
        "arc": arc,
        "model_file": str(source),
        "asset_file": str(asset),
        "asset_path": asset_path,
        "warnings": warnings,
        "readback": readback,
        "runtime": "pxr",
    }


def inspect_model(stage_file: str = "scene.usda", prim_path: Optional[str] = None) -> Dict[str, Any]:
    """Read back the composed meshes, UVs, material bindings and textures."""
    path = Path(stage_file).expanduser().resolve()
    if not path.is_file():
        raise MeshyOpenUsdError(f"Stage file not found: {path}", "stage_not_found")
    require_pxr("Reading a model back")
    from pxr import Usd, UsdGeom, UsdShade  # type: ignore

    stage = Usd.Stage.Open(str(path))
    if stage is None:
        raise MeshyOpenUsdError(f"Could not open the stage: {path}", "stage_unreadable")
    root = stage.GetPrimAtPath(prim_path) if prim_path else stage.GetPseudoRoot()
    if not root or not root.IsValid():
        raise MeshyOpenUsdError(f"Prim not found: {prim_path}", "prim_not_found")

    meshes: List[Dict[str, Any]] = []
    materials: Dict[str, Any] = {}
    points = faces = 0
    for prim in Usd.PrimRange(root):
        if not prim.IsA(UsdGeom.Mesh):
            continue
        mesh = UsdGeom.Mesh(prim)
        count = len(mesh.GetPointsAttr().Get() or [])
        face_count = len(mesh.GetFaceVertexCountsAttr().Get() or [])
        points += count
        faces += face_count
        bound, _ = UsdShade.MaterialBindingAPI(prim).ComputeBoundMaterial()
        material_path = str(bound.GetPath()) if bound else None
        if bound and material_path not in materials:
            materials[material_path] = _read_material(bound)
        meshes.append(
            {
                "path": str(prim.GetPath()),
                "points": count,
                "faces": face_count,
                "uv_primvars": _uv_primvars(mesh),
                "material": material_path,
            }
        )

    textures = [texture for material in materials.values() for texture in material["textures"]]
    problems = {
        "meshes_without_uv": [mesh["path"] for mesh in meshes if not mesh["uv_primvars"]],
        "meshes_without_material": [mesh["path"] for mesh in meshes if not mesh["material"]],
        "unresolved_textures": [texture for texture in textures if not texture["resolved"]],
    }
    return {
        "stage_file": str(path),
        "prim_path": str(root.GetPath()),
        "up_axis": str(UsdGeom.GetStageUpAxis(stage)),
        "meters_per_unit": float(UsdGeom.GetStageMetersPerUnit(stage)),
        "mesh_count": len(meshes),
        "point_count": points,
        "face_count": faces,
        "texture_count": len(textures),
        "meshes": meshes[:MAX_LISTED_MESHES],
        "meshes_truncated": len(meshes) > MAX_LISTED_MESHES,
        "materials": list(materials.values()),
        "problems": problems,
        "complete": bool(meshes) and not any(problems.values()),
        "runtime": "pxr",
    }


def validate_and_package(
    stage_file: str = "scene.usda", output_file: Optional[str] = None, strict: bool = False
) -> Dict[str, Any]:
    """Validate the stage, package it as one USDZ and read the package back."""
    path = Path(stage_file).expanduser().resolve()
    if not path.is_file():
        raise MeshyOpenUsdError(f"Stage file not found: {path}", "stage_not_found")
    target = writable_path(output_file or str(path.parent / "packages" / f"{path.stem}.usdz"), "output_file")
    require_pxr("Packaging a USDZ")

    validation = validate_stage(str(path), strict=strict)
    blocking = [
        issue for issue in validation["issues"] if issue["severity"] == "error" or issue["code"] in BLOCKING_CODES
    ]
    before = inspect_model(str(path))
    unresolved = before["problems"]["unresolved_textures"]
    if blocking or unresolved:
        raise MeshyOpenUsdError(
            "The stage is not ready to package: "
            + "; ".join(
                [f"{issue['code']}: {issue['message']}" for issue in blocking]
                + [f"texture {texture['file']} does not resolve" for texture in unresolved]
            ),
            "not_ready_to_package",
            ["Follow each issue's suggested_fix, then package again."],
            issues=blocking,
            unresolved_textures=unresolved,
        )

    packaged = package_usdz(str(path), str(target))
    after = inspect_model(str(target))
    if (
        after["mesh_count"] != before["mesh_count"]
        or after["texture_count"] != before["texture_count"]
        or after["problems"]["unresolved_textures"]
    ):
        target.unlink()
        raise MeshyOpenUsdError(
            f"The package at {target} did not read back like the stage",
            "package_readback_failed",
            readback=after,
        )
    return {
        "stage_file": str(path),
        "package_file": str(target),
        "validation": {
            "success": validation["success"],
            "summary": validation["summary"],
            "warnings": [issue for issue in validation["issues"] if issue["severity"] == "warning"],
        },
        "package": packaged,
        "readback": after,
        "runtime": "pxr",
    }


def _place_asset(source: Path, asset: Path) -> bool:
    """Put a self-contained USDZ of *source* at *asset*, reusing an identical copy.

    Returns whether a new file was written.
    """
    if source == asset:
        return False
    asset.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".import-", dir=str(asset.parent)) as directory:
        staged = Path(directory) / asset.name
        if source.suffix.lower() == ".usdz":
            staged.write_bytes(source.read_bytes())
        else:
            package_usdz(str(source), str(staged))
        if asset.exists():
            if filecmp.cmp(str(staged), str(asset), shallow=False):
                return False
            raise MeshyOpenUsdError(
                f"{asset} already holds a different model",
                "asset_exists",
                ["Rename the model file before importing it, or remove the old asset."],
            )
        os.replace(str(staged), str(asset))
    return True


def _place(prim: Any, translate: Any, rotate: Any, scale: Any) -> None:
    """Author translate / rotate (XYZ degrees) / scale, keeping ops the model already has."""
    from pxr import Gf, UsdGeom  # type: ignore

    xform = UsdGeom.Xformable(prim)
    if translate:
        _reuse_xform_op(xform, "Translate").Set(Gf.Vec3d(*[float(v) for v in translate]))
    if rotate:
        _reuse_xform_op(xform, "RotateXYZ").Set(Gf.Vec3f(*[float(v) for v in rotate]))
    if scale:
        _reuse_xform_op(xform, "Scale").Set(Gf.Vec3f(*[float(v) for v in scale]))


def _identifier(value: str) -> str:
    """A valid USD prim name from a file stem or a requested name."""
    name = re.sub(r"[^A-Za-z0-9_]", "_", value.strip()) or "Model"
    return "_" + name if name[0].isdigit() else name


def _uv_primvars(mesh: Any) -> List[str]:
    from pxr import Sdf, UsdGeom  # type: ignore

    names = []
    for primvar in UsdGeom.PrimvarsAPI(mesh).GetPrimvarsWithValues():
        type_name = primvar.GetTypeName()
        if type_name.role == Sdf.ValueRoleNames.TextureCoordinate or type_name in (
            Sdf.ValueTypeNames.Float2Array,
            Sdf.ValueTypeNames.Double2Array,
            Sdf.ValueTypeNames.Half2Array,
        ):
            names.append(str(primvar.GetPrimvarName()))
    return sorted(names)


def _read_material(material: Any) -> Dict[str, Any]:
    """The surface shader, its constant parameters and every texture under the material."""
    from pxr import Usd, UsdShade  # type: ignore

    surface, _, _ = material.ComputeSurfaceSource()
    surface_id = None
    parameters: Dict[str, Any] = {}
    feeds: Dict[str, List[Dict[str, str]]] = {}
    if surface:
        surface_id = surface.GetShaderId()
        for shader_input in surface.GetInputs():
            name = str(shader_input.GetBaseName())
            sources, _ = shader_input.GetConnectedSources()
            if not sources:
                value = shader_input.Get()
                if value is not None:
                    parameters[name] = _json_value(value)
            for source in sources:
                feeds.setdefault(str(source.source.GetPath()), []).append(
                    {"input": name, "output": str(source.sourceName)}
                )

    textures = []
    for prim in Usd.PrimRange(material.GetPrim()):
        shader = UsdShade.Shader(prim)
        if not shader or shader.GetShaderId() != "UsdUVTexture":
            continue
        file_input = shader.GetInput("file")
        asset = file_input.Get() if file_input else None
        resolved_path = asset.resolvedPath if asset is not None else ""
        connections = feeds.get(str(prim.GetPath()), [])
        textures.append(
            {
                "shader": str(prim.GetPath()),
                "file": asset.path if asset is not None else None,
                "resolved_path": resolved_path,
                "resolved": _readable(resolved_path),
                "color_space": _input_value(shader, "sourceColorSpace"),
                "inputs": [connection["input"] for connection in connections],
                "connections": connections,
                "material": str(material.GetPath()),
            }
        )
    return {
        "path": str(material.GetPath()),
        "surface": surface_id,
        "parameters": parameters,
        "textures": textures,
    }


def _readable(resolved_path: str) -> bool:
    """True when the resolver can open the asset, including inside a USDZ."""
    if not resolved_path:
        return False
    from pxr import Ar  # type: ignore

    try:
        return Ar.GetResolver().OpenAsset(Ar.ResolvedPath(resolved_path)) is not None
    except Exception:
        return False


def _input_value(shader: Any, name: str) -> Any:
    shader_input = shader.GetInput(name)
    value = shader_input.Get() if shader_input else None
    return None if value is None else _json_value(value)


def _json_value(value: Any) -> Any:
    if isinstance(value, (bool, int, float, str)) or value is None:
        return value
    if hasattr(value, "path") and hasattr(value, "resolvedPath"):
        return value.path
    # Gf vectors and matrices index and size like sequences but are not registered as Iterable.
    if isinstance(value, Iterable) or (hasattr(value, "__len__") and hasattr(value, "__getitem__")):
        return [_json_value(value[index]) for index in range(len(value))]
    return str(value)
