"""Build a small textured model the way a Meshy USDZ download is laid out.

One mesh with ``primvars:st`` UVs, bound to a UsdPreviewSurface material whose
base color, normal, roughness and metallic inputs read PNG textures through
UsdUVTexture nodes. Needs ``pxr``; the PNGs are written with the standard
library only.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

#: Texture name -> (surface input, texture output, input type name).
CHANNELS = {
    "base_color": ("diffuseColor", "rgb", "Color3f"),
    "normal": ("normal", "rgb", "Normal3f"),
    "roughness": ("roughness", "g", "Float"),
    "metallic": ("metallic", "b", "Float"),
}


def write_png(path: Path, rgb=(200, 80, 60), size: int = 4) -> None:
    rows = b"".join(b"\x00" + bytes(rgb) * size for _ in range(size))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
    )


def write_model_layer(folder: Path, name: str = "model", missing_texture: bool = False, textured: bool = True) -> Path:
    """Write ``<folder>/<name>.usda`` and its ``textures/`` and return the layer.

    ``textured=False`` writes the mesh alone: no UVs and no material.
    """
    from pxr import Sdf, Usd, UsdGeom, UsdShade

    folder.mkdir(parents=True, exist_ok=True)
    for index, texture in enumerate(CHANNELS):
        if missing_texture and texture == "roughness":
            continue
        write_png(folder / "textures" / f"{texture}.png", rgb=(40 * index, 128, 255 - 40 * index))

    layer = folder / f"{name}.usda"
    stage = Usd.Stage.CreateNew(str(layer))
    UsdGeom.SetStageUpAxis(stage, "Y")
    UsdGeom.SetStageMetersPerUnit(stage, 1.0)
    root = UsdGeom.Xform.Define(stage, "/Model")
    stage.SetDefaultPrim(root.GetPrim())

    mesh = UsdGeom.Mesh.Define(stage, "/Model/Geometry/Body")
    mesh.CreatePointsAttr([(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (0.5, 0.5, 1)])
    mesh.CreateFaceVertexCountsAttr([4, 3])
    mesh.CreateFaceVertexIndicesAttr([0, 1, 2, 3, 0, 1, 4])
    if not textured:
        stage.GetRootLayer().Save()
        return layer
    st = UsdGeom.PrimvarsAPI(mesh).CreatePrimvar("st", Sdf.ValueTypeNames.TexCoord2fArray, UsdGeom.Tokens.faceVarying)
    st.Set([(0, 0), (1, 0), (1, 1), (0, 1), (0, 0), (1, 0), (0.5, 1)])

    material = UsdShade.Material.Define(stage, "/Model/Materials/Body")
    surface = UsdShade.Shader.Define(stage, "/Model/Materials/Body/PreviewSurface")
    surface.CreateIdAttr("UsdPreviewSurface")
    surface.CreateInput("opacity", Sdf.ValueTypeNames.Float).Set(1.0)
    surface.CreateInput("emissiveColor", Sdf.ValueTypeNames.Color3f).Set((0.25, 0.5, 0.75))
    material.CreateSurfaceOutput().ConnectToSource(surface.ConnectableAPI(), "surface")
    reader = UsdShade.Shader.Define(stage, "/Model/Materials/Body/TexCoord")
    reader.CreateIdAttr("UsdPrimvarReader_float2")
    reader.CreateInput("varname", Sdf.ValueTypeNames.String).Set("st")
    for texture, (surface_input, output, type_name) in CHANNELS.items():
        node = UsdShade.Shader.Define(stage, f"/Model/Materials/Body/{texture}")
        node.CreateIdAttr("UsdUVTexture")
        node.CreateInput("file", Sdf.ValueTypeNames.Asset).Set(f"./textures/{texture}.png")
        node.CreateInput("st", Sdf.ValueTypeNames.Float2).ConnectToSource(reader.ConnectableAPI(), "result")
        source = node.CreateOutput(output, Sdf.ValueTypeNames.Float3 if output == "rgb" else Sdf.ValueTypeNames.Float)
        surface.CreateInput(surface_input, getattr(Sdf.ValueTypeNames, type_name)).ConnectToSource(source)
    UsdShade.MaterialBindingAPI.Apply(mesh.GetPrim()).Bind(material)
    stage.GetRootLayer().Save()
    return layer


def write_model_usdz(folder: Path, name: str = "meshy_robot") -> Path:
    """Write a self-contained ``<folder>/<name>.usdz`` like a Meshy download."""
    from pxr import UsdUtils

    layer = write_model_layer(folder / f"{name}-src", name)
    package = folder / f"{name}.usdz"
    assert UsdUtils.CreateNewUsdzPackage(str(layer), str(package))
    return package
