"""Best-effort material extraction/authoring for ``import_to_scene``.

The File-SOP import path used by :mod:`import_to_scene` carries geometry only:
Houdini does not rebuild the shading networks that live inside an interchange
carrier.  This module closes that gap for the carriers that can be decoded
without a third-party dependency (glTF/GLB, OBJ+MTL) and, when Houdini's
bundled USD bindings are importable, for USD carriers as well.

Everything here degrades gracefully: a decoder that cannot run simply reports
``supported=False`` so the caller can raise an explicit
``ImportWarningCode.MATERIAL_FALLBACK`` warning instead of silently dropping
the look of the asset.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shlex
import struct
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import unquote

# Material assignment parm on OBJ nodes.  ``houdini-lookdev`` reads exactly
# these two names when listing assignments, so binding through them keeps the
# import observable by ``list_assignments``.
MATERIAL_ASSIGN_PARMS = ("shop_materialpath", "shop_materialpath1")

# Shader node types to try, in priority order.
SHADER_TYPE_CANDIDATES = ("principledshader::2.0", "principledshader")

# Parm candidates per material channel.  The first name that exists on the
# created shader wins; unknown parms are reported instead of raising.
_BASE_COLOR_PARMS = ("basecolor", "baseColor", "basecolorr")
_METALLIC_PARMS = ("metallic", "metalness")
_ROUGHNESS_PARMS = ("rough", "roughness")
_EMISSIVE_PARMS = ("emitcolor", "emissivecolor", "emit")
_OPACITY_PARMS = ("opacity", "opac")
_BASE_COLOR_TEXTURE_PARMS = ("basecolor_texture",)
_BASE_COLOR_TEXTURE_ENABLE_PARMS = ("basecolor_useTexture",)

# Principled shader parms for the texture channels other than base colour:
# (texture parms, enable parms, further settings as (parms, value) pairs).
CHANNEL_TEXTURE_PARMS: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...], Tuple[Tuple[Tuple[str, ...], Any], ...]]] = {
    "metallic": (("metallic_texture",), ("metallic_useTexture",), ()),
    "roughness": (("rough_texture",), ("rough_useTexture",), ()),
    "normal": (("baseNormal_texture",), ("baseBumpAndNormal_enable",), ((("baseBumpAndNormal_type",), "normal"),)),
    "bump": (("baseBump_bumpTexture",), ("baseBumpAndNormal_enable",), ((("baseBumpAndNormal_type",), "bump"),)),
    # The shader multiplies the texture by emitcolor, so it is set to white
    # rather than left to the node default, which a user can change.
    "emission": (
        ("emitcolor_texture",),
        ("emitcolor_useTexture",),
        ((("emitint",), 1.0), (("emitcolor",), (1.0, 1.0, 1.0))),
    ),
    # Occlusion maps hold linear data; the shader would read an 8-bit one as sRGB.
    "occlusion": (("occlusion_texture",), ("occlusion_useTexture",), ((("occlusion_textureColorSpace",), "linear"),)),
    "height": (("dispTex_texture",), ("dispTex_enable",), ()),
}

# A scalar map can read one component of a packed image: the shader's channel
# menu is 0 luminance, 1 red, 2 green, 3 blue.
_MONO_CHANNEL_PARMS = {"metallic": ("metallic_monoChannel",), "roughness": ("rough_monoChannel",)}
_COMPONENTS = {"red": 1, "green": 2, "blue": 3}

# Suffix -> decoder key, longest first so ``.usda`` beats ``.usd``.
_MATERIAL_SUFFIXES = (".gltf", ".glb", ".obj", ".usd", ".usda", ".usdc", ".usdz")

_GLB_MAGIC = 0x46546C67
_GLB_JSON_CHUNK = 0x4E4F534A
_GLB_BIN_CHUNK = 0x004E4942


class CarrierUnreadableError(Exception):
    """Raised when a carrier declares materials that cannot be read.

    Distinct from "this carrier has no materials": the caller must warn when a
    declared look is lost, and stay quiet when there was nothing to carry.

    *partial* holds the specs that were readable before the decoder gave up, so a
    carrier that only partly decodes keeps them. *declared* is how many materials
    the carrier declares in all, readable or not; 0 when that is not known (a
    truncated file does not say).
    """

    def __init__(self, message: str, partial: Optional[List[Dict[str, Any]]] = None, declared: int = 0) -> None:
        super().__init__(message)
        self.partial = list(partial or [])
        self.declared = declared


def _clamp01(value: Any, default: float = 0.0) -> float:
    """Coerce *value* to a float in [0, 1], falling back to *default*."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number:  # NaN
        return default
    return min(1.0, max(0.0, number))


def _rgb(value: Any, default: Optional[List[float]] = None) -> List[float]:
    """Coerce a 3- or 4-component colour to a clamped RGB triple.

    Accepts anything sequence-like: USD hands back ``Gf.Vec3f`` (iterable but
    not a ``list``/``tuple``), glTF hands back a plain JSON list.
    """
    components = _colour_components(value)
    if components is None or len(components) < 3:
        return list(default) if default else [1.0, 1.0, 1.0]
    # Round away float32 noise (USD stores colours as ``float`` triples).
    return [round(_clamp01(channel), 6) for channel in components[:3]]


def _colour_components(value: Any) -> Optional[List[float]]:
    """Return *value* as a list of floats, or ``None`` when it is not a colour."""
    if value is None or isinstance(value, (str, bytes)):
        return None
    if isinstance(value, (list, tuple)):
        return list(value)
    try:
        return list(value)  # Gf.Vec3f / VtArray / other iterable colour types
    except TypeError:
        return None


def detect_material_format(file_path: str, declared_format: Optional[str] = None) -> str:
    """Return the material carrier format for *file_path*.

    Prefers the file suffix (that is what the decoder has to read anyway) and
    falls back to the format declared on the ``AssetFileVariant``.
    """
    lowered = (file_path or "").lower()
    for suffix in sorted(_MATERIAL_SUFFIXES, key=len, reverse=True):
        if lowered.endswith(suffix):
            return suffix.lstrip(".")
    declared = (declared_format or "").lower()
    if declared in {suffix.lstrip(".") for suffix in _MATERIAL_SUFFIXES}:
        return declared
    return ""


# ---------------------------------------------------------------------------
# Decoders: each returns a list of material specs (plain dicts).
# ---------------------------------------------------------------------------


def _material_spec(
    name: str,
    base_color: Optional[List[float]] = None,
    metallic: float = 0.0,
    roughness: float = 0.5,
    emissive: Optional[List[float]] = None,
    opacity: float = 1.0,
) -> Dict[str, Any]:
    return {
        "name": name,
        "base_color": list(base_color) if base_color else [0.8, 0.8, 0.8],
        "metallic": _clamp01(metallic),
        "roughness": _clamp01(roughness, 0.5),
        "emissive": list(emissive) if emissive else None,
        "opacity": _clamp01(opacity, 1.0),
    }


def _read_gltf(file_path: str) -> Tuple[Any, Optional[Tuple[int, int]]]:
    """Return the glTF JSON document of a ``.gltf`` or ``.glb`` file and where its binary chunk lies.

    The chunk is ``(file offset, length)``, or ``None`` when there is none.
    Raises :class:`CarrierUnreadableError` for a truncated binary container: a
    file cut short would otherwise read as "no materials", the one quiet outcome.
    """
    with open(file_path, "rb") as handle:
        blob = handle.read()
    if len(blob) < 4:
        raise CarrierUnreadableError("glTF carrier is truncated: {0} byte(s), too short for a header".format(len(blob)))
    if struct.unpack_from("<I", blob, 0)[0] != _GLB_MAGIC:
        return json.loads(blob.decode("utf-8", "replace")), None

    # Binary container: header (magic, version, length) then chunks.
    if len(blob) < 20:
        raise CarrierUnreadableError(
            "GLB carrier is truncated: {0} byte(s), too short for a header and a JSON chunk".format(len(blob))
        )
    document = None
    bin_chunk = None
    offset = 12
    while offset + 8 <= len(blob):
        chunk_length, chunk_type = struct.unpack_from("<II", blob, offset)
        if offset + 8 + chunk_length > len(blob):
            raise CarrierUnreadableError(
                "GLB chunk at byte {0} claims {1} byte(s) but the file holds {2}".format(
                    offset, chunk_length, len(blob) - offset - 8
                )
            )
        if chunk_type == _GLB_JSON_CHUNK and document is None:
            payload = blob[offset + 8 : offset + 8 + chunk_length]
            document = json.loads(payload.decode("utf-8", "replace"))
        elif chunk_type == _GLB_BIN_CHUNK and bin_chunk is None:
            bin_chunk = (offset + 8, chunk_length)
        offset += 8 + chunk_length
    if document is None:
        raise CarrierUnreadableError("GLB carrier holds no JSON chunk")
    return document, bin_chunk


class EmbeddedImage:
    """An image stored inside a carrier: *length* bytes at *offset* of *path*, or *data* itself.

    The import writes it out beside the scene under *name* before a shader
    points at it.
    """

    def __init__(self, name: str, path: str = "", offset: int = 0, length: int = 0, data: Optional[bytes] = None):
        self.name = name
        self.path = path
        self.offset = offset
        self.length = length
        self.data = data

    def read(self) -> bytes:
        if self.data is not None:
            return self.data
        with open(self.path, "rb") as handle:
            handle.seek(self.offset)
            data = handle.read(self.length)
        if len(data) != self.length:
            raise OSError("{0} ends before its image does".format(self.path))
        return data


# The image types the glTF core allows; extensions such as KTX2 or WebP point
# at their image through the texture's extension, not its ``source``.
_GLTF_IMAGE_SUFFIXES = {"image/png": ".png", "image/jpeg": ".jpg"}


def _data_uri(uri: str) -> Tuple[str, bytes]:
    """Decode a base64 ``data:`` URI into ``(mime type, bytes)``."""
    header, _, payload = uri.partition(",")
    if not header.endswith(";base64"):
        raise ValueError("only base64 data URIs are read")
    return header[len("data:") : -len(";base64")], base64.b64decode(payload)


def _gltf_image_name(image: Mapping[str, Any], carrier: str, index: int) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.splitext(str(image.get("name") or ""))[0]).strip("._")
    return name or "{0}_image{1}".format(os.path.splitext(os.path.basename(carrier))[0], index)


def _gltf_texture_source(
    document: Mapping[str, Any], info: Any, carrier: str, bin_chunk: Optional[Tuple[int, int]]
) -> Tuple[Any, Optional[str], Optional[int]]:
    """Resolve a glTF texture reference to ``(source, issue, image index)``.

    *source* is a local file path or an :class:`EmbeddedImage`; *issue* says
    why there is none. External images must lie in the carrier's folder.
    """
    if not isinstance(info, Mapping) or not isinstance(info.get("index"), int):
        return None, "the texture reference names no texture", None
    if info.get("texCoord", 0) != 0:
        return None, "it reads texture coordinate set {0}; the shader reads the first".format(info["texCoord"]), None
    textures = document.get("textures") or []
    images = document.get("images") or []
    texture = textures[info["index"]] if 0 <= info["index"] < len(textures) else {}
    index = texture.get("source") if isinstance(texture, Mapping) else None
    if not isinstance(index, int) or not 0 <= index < len(images) or not isinstance(images[index], Mapping):
        return None, "texture {0} has no PNG or JPEG image".format(info["index"]), None
    try:
        source, issue = _gltf_image(document, index, carrier, bin_chunk)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:  # a malformed image entry
        source, issue = None, "image {0} could not be read: {1}".format(index, exc)
    return source, issue, (index if issue is None else None)


def _gltf_image(
    document: Mapping[str, Any], index: int, carrier: str, bin_chunk: Optional[Tuple[int, int]]
) -> Tuple[Any, Optional[str]]:
    """Locate glTF image *index*: a file beside the carrier, a data URI, or a slice of the GLB's binary chunk."""
    image = document["images"][index]
    name = _gltf_image_name(image, carrier, index)
    uri = image.get("uri")
    if isinstance(uri, str) and not uri.startswith("data:"):
        folder = os.path.dirname(os.path.abspath(carrier))
        path = _local_file_path(folder, unquote(uri), folder)
        if path is None:
            return None, "image {0} is not an existing local file in the asset folder: {1}".format(index, uri)
        if not path.lower().endswith((".png", ".jpg", ".jpeg")):
            return None, "image {0} is not PNG or JPEG: {1}".format(index, uri)
        return path, None
    mime, data = _data_uri(uri) if isinstance(uri, str) else (image.get("mimeType"), None)
    suffix = _GLTF_IMAGE_SUFFIXES.get(mime)
    if suffix is None:
        return None, "image {0} is {1}, not PNG or JPEG".format(index, mime or "of an unknown type")
    if data is not None:
        return EmbeddedImage(name + suffix, data=data), None
    views = document.get("bufferViews") or []
    view = views[image["bufferView"]] if 0 <= image.get("bufferView", -1) < len(views) else None
    buffers = document.get("buffers") or []
    if view is None or view.get("buffer") != 0 or not buffers or "uri" in buffers[0] or bin_chunk is None:
        return None, "image {0} is not in the GLB's binary chunk".format(index)
    offset, length = int(view.get("byteOffset", 0)), int(view["byteLength"])
    start, size = bin_chunk
    if offset < 0 or length <= 0 or offset + length > size:
        return None, "image {0} runs past the GLB's binary chunk".format(index)
    return EmbeddedImage(name + suffix, path=carrier, offset=start + offset, length=length), None


def _gltf_material_textures(
    spec: Dict[str, Any],
    material: Mapping[str, Any],
    document: Mapping[str, Any],
    carrier: str,
    bin_chunk: Optional[Tuple[int, int]],
) -> None:
    """Add the textures of a glTF *material* that the principled shader can take to *spec*."""
    pbr = material.get("pbrMetallicRoughness") or {}
    slots = {
        "base_color": pbr.get("baseColorTexture"),
        "metallic_roughness": pbr.get("metallicRoughnessTexture"),
        "normal": material.get("normalTexture"),
        "occlusion": material.get("occlusionTexture"),
        # glTF multiplies the emissive texture by emissiveFactor, which is
        # black when absent: under a black factor it is not part of the look.
        "emission": material.get("emissiveTexture") if spec.get("emissive") else None,
    }
    textures: Dict[str, Any] = {}
    issues: Dict[str, str] = {}
    images: Dict[str, Optional[int]] = {}
    for slot, info in slots.items():
        if info is None:
            continue
        source, issue, image = _gltf_texture_source(document, info, carrier, bin_chunk)
        if issue:
            issues[slot] = issue
        else:
            textures[slot], images[slot] = source, image
    if "occlusion" in textures and images["occlusion"] == images.get("metallic_roughness"):
        del textures["occlusion"]
        issues["occlusion"] = "it is packed into the metallic-roughness image, and the shader reads all of its channels"
    if "base_color" in textures:
        spec["base_color_texture"] = textures.pop("base_color")
    if "base_color" in issues:
        spec["base_color_texture_issue"] = issues.pop("base_color")
    packed = textures.pop("metallic_roughness", None)
    if packed is not None:
        # glTF packs roughness in green and metallic in blue.
        textures["metallic"] = textures["roughness"] = packed
        spec["channel_components"] = {"metallic": "blue", "roughness": "green"}
    spec["channel_textures"] = textures
    spec["channel_texture_issues"] = issues


def _decode_gltf(file_path: str) -> Optional[List[Dict[str, Any]]]:
    """Extract PBR material specs from a glTF/GLB carrier, with the textures the shader can take.

    Returns ``None`` when the carrier simply declares no materials, and raises
    :class:`CarrierUnreadableError` when it references materials that are not
    there (a mesh pointing at an out-of-range material index).
    """
    document, bin_chunk = _read_gltf(file_path)
    if not isinstance(document, dict):
        raise CarrierUnreadableError("glTF carrier holds a JSON document that is not an object")

    # Only keep materials that are actually referenced by a mesh primitive:
    # unreferenced definitions are not part of the imported look.
    used_indexes = set()
    for mesh in document.get("meshes") or []:
        for primitive in mesh.get("primitives") or []:
            material_index = primitive.get("material")
            if isinstance(material_index, int) and material_index >= 0:
                used_indexes.add(material_index)

    raw_materials = document.get("materials") or []
    if not raw_materials:
        return None

    dangling = sorted(index for index in used_indexes if index >= len(raw_materials))
    if dangling:
        raise CarrierUnreadableError(
            "glTF mesh references material index(es) {0} but the carrier defines only {1} material(s)".format(
                ", ".join(str(i) for i in dangling), len(raw_materials)
            ),
            declared=len(used_indexes),
        )

    specs: List[Dict[str, Any]] = []
    for index, raw in enumerate(raw_materials):
        if used_indexes and index not in used_indexes:
            continue
        pbr = raw.get("pbrMetallicRoughness") or {}
        name = str(raw.get("name") or "material_{0}".format(index))
        base_color_factor = pbr.get("baseColorFactor")
        alpha = None
        if isinstance(base_color_factor, (list, tuple)) and len(base_color_factor) > 3:
            alpha = _clamp01(base_color_factor[3], 1.0)
        opacity = alpha if alpha is not None else (1.0 if raw.get("alphaMode", "OPAQUE") == "OPAQUE" else 0.5)
        emissive = _rgb(raw.get("emissiveFactor"), [0.0, 0.0, 0.0]) if raw.get("emissiveFactor") else None
        spec = _material_spec(
            name=name,
            base_color=_rgb(base_color_factor, [1.0, 1.0, 1.0]),
            # glTF's defaults; each factor multiplies its texture.
            metallic=pbr.get("metallicFactor", 1.0),
            roughness=pbr.get("roughnessFactor", 1.0),
            emissive=emissive if emissive and any(emissive) else None,
            opacity=opacity,
        )
        _gltf_material_textures(spec, raw, document, file_path, bin_chunk)
        specs.append(spec)
    return specs


def _wavefront_tokens(line: str) -> List[str]:
    """Split a Wavefront line, honouring quoted names; backslashes stay literal (Windows paths)."""
    lexer = shlex.shlex(line, posix=True)
    lexer.whitespace_split = True
    lexer.escape = ""
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:  # unterminated quote
        return line.split()


def _local_file_path(base_dir: str, reference: str, root: str) -> Optional[str]:
    """Resolve an existing sidecar file that stays inside the asset folder *root*.

    URL and UNC references, ``..`` escapes and symlinks that leave *root* give
    ``None``; a rejected reference is never opened.
    """
    if not reference or reference.startswith(("\\\\", "//")):
        return None
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", reference) and not re.match(r"^[a-zA-Z]:[\\/]", reference):
        return None
    path = os.path.realpath(os.path.join(base_dir, reference.replace("\\", os.sep)))
    real_root = os.path.realpath(root)
    try:
        inside = os.path.commonpath([real_root, path]) == real_root
    except ValueError:  # another drive
        inside = False
    return path if inside and os.path.isfile(path) else None


def _parse_mtl(mtl_path: str, root: str) -> Dict[str, Dict[str, Any]]:
    """Parse a Wavefront ``.mtl`` file into raw material records; textures must lie inside *root*."""
    materials: Dict[str, Dict[str, Any]] = {}
    current: Optional[Dict[str, Any]] = None
    try:
        with open(mtl_path, "r", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return materials

    for line in lines:
        tokens = _wavefront_tokens(line)
        if not tokens or tokens[0].startswith("#"):
            continue
        # Exact keyword match: ``mtllibX`` / an indented ``usemtl`` must not be
        # mistaken for the real thing.
        keyword, values = tokens[0].lower(), tokens[1:]
        if keyword == "newmtl" and values:
            name = " ".join(values)
            current = {"name": name, "Kd": [0.8, 0.8, 0.8], "Ks": [0.0, 0.0, 0.0], "Ns": 10.0, "d": 1.0}
            materials[name] = current
        elif current is None:
            continue
        elif keyword in ("kd", "ks") and len(values) >= 3:
            current["Kd" if keyword == "kd" else "Ks"] = [_clamp01(v, 0.0) for v in values[:3]]
        elif keyword == "ns" and values:
            try:
                current["Ns"] = min(1000.0, max(0.0, float(values[0])))
            except ValueError:
                current["Ns"] = 10.0
        elif keyword in ("d", "tr") and values:
            try:
                alpha = float(values[0])
            except ValueError:
                alpha = 1.0
            current["d"] = alpha if keyword == "d" else 1.0 - alpha
        elif keyword == "map_kd":
            current["map_Kd"], current["map_Kd_issue"] = _mtl_texture("map_Kd", values, mtl_path, root)
        elif keyword in _MTL_CHANNEL_MAPS:
            channel = _MTL_CHANNEL_MAPS[keyword]
            # A bump multiplier is accepted; the shader keeps its own bump scale.
            options = ("-bm",) if channel in ("bump", "normal") else ()
            current.setdefault("maps", {})[channel] = _mtl_texture(tokens[0], values, mtl_path, root, options)
    return materials


# MTL texture statements beyond ``map_Kd`` and the shader channel each one binds.
# ``bump``/``map_Bump`` hold a bump (height) map; ``norm`` holds a normal map.
_MTL_CHANNEL_MAPS = {"map_ke": "emission", "map_bump": "bump", "bump": "bump", "norm": "normal"}


def _mtl_texture(
    statement: str, values: List[str], mtl_path: str, root: str, options: Tuple[str, ...] = ()
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve an MTL texture statement to ``(path, issue)``.

    *options* are the one-value flags that may come before the file name; any
    other flag is an issue, since the shader could not honour it.
    """
    while len(values) > 2 and values[0].lower() in options:
        values = values[2:]
    if not values or values[0].startswith("-"):
        return None, "{0} has no filename or uses unsupported texture options".format(statement)
    reference = " ".join(values)
    texture = _local_file_path(os.path.dirname(mtl_path), reference, root)
    return texture, None if texture else "{0} is not an existing local file in the asset folder: {1}".format(
        statement, reference
    )


def _phong_to_roughness(shininess: float) -> float:
    """Convert a Phong ``Ns`` exponent into a perceptual roughness."""
    exponent = max(2.0, float(shininess))
    return _clamp01((2.0 / (exponent + 2.0)) ** 0.5, 1.0)


def _decode_obj(obj_path: str) -> Optional[List[Dict[str, Any]]]:
    """Extract material specs from an OBJ + MTL pair.

    Returns ``None`` when the OBJ declares no ``mtllib`` (nothing to carry).
    Raises :class:`CarrierUnreadableError` when it declares materials that
    cannot be read: an unreadable OBJ, a missing/unparsable ``.mtl`` sidecar,
    or a ``usemtl`` name with no matching definition.
    """
    try:
        with open(obj_path, "r", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError as exc:
        raise CarrierUnreadableError("OBJ carrier could not be read: {0}".format(exc)) from exc

    mtl_names: List[str] = []
    used: List[str] = []
    for line in lines:
        fields = line.strip().split(None, 1)
        if len(fields) < 2:
            continue
        keyword = fields[0].lower()
        if keyword == "mtllib":
            mtl_names.extend(_wavefront_tokens(fields[1]))
        elif keyword == "usemtl":
            name = " ".join(_wavefront_tokens(fields[1]))
            if name not in used:
                used.append(name)
    if not mtl_names:
        return None

    base_dir = os.path.dirname(os.path.abspath(obj_path))
    records: Dict[str, Dict[str, Any]] = {}
    missing: List[str] = []
    for mtl_name in mtl_names:
        # A nested path is read in place; otherwise fall back to the bare file
        # name beside the OBJ (an absolute path written on another machine).
        mtl_path = _local_file_path(base_dir, mtl_name, base_dir) or _local_file_path(
            base_dir, os.path.basename(mtl_name.replace("\\", "/")), base_dir
        )
        if mtl_path is None:
            missing.append(mtl_name)
            continue
        parsed = _parse_mtl(mtl_path, base_dir)
        if not parsed:
            missing.append(mtl_name)
            continue
        records.update(parsed)

    if not records:
        detail = (
            "mtllib sidecar(s) not found: {0}".format(", ".join(missing))
            if missing
            else "the sidecar defines no material"
        )
        raise CarrierUnreadableError(
            "OBJ declares mtllib {0} but {1}".format(", ".join(mtl_names), detail), declared=len(used)
        )

    unknown = [name for name in used if name not in records]
    if unknown:
        raise CarrierUnreadableError(
            "usemtl {0} has no matching definition in {1}".format(", ".join(unknown), ", ".join(mtl_names)),
            declared=len(used),
        )

    ordered = used or sorted(records)
    specs: List[Dict[str, Any]] = []
    for name in ordered:
        record = records.get(name)
        if not record:
            continue
        specular = record.get("Ks") or [0.0, 0.0, 0.0]
        metallic = _clamp01(max(specular) * 0.9)
        spec = _material_spec(
            name=str(record.get("name") or name),
            base_color=_rgb(record.get("Kd"), [0.8, 0.8, 0.8]),
            metallic=metallic,
            roughness=_phong_to_roughness(record.get("Ns", 10.0)),
            opacity=record.get("d", 1.0),
        )
        if "map_Kd" in record:
            spec["base_color_texture"] = record["map_Kd"]
            spec["base_color_texture_issue"] = record["map_Kd_issue"]
        maps = dict(record.get("maps") or {})
        if "normal" in maps and "bump" in maps:
            maps["bump"] = (None, "the shader takes a bump or a normal map, and the norm map is used")
        spec["channel_textures"] = {channel: path for channel, (path, issue) in maps.items() if not issue}
        spec["channel_texture_issues"] = {channel: issue for channel, (_path, issue) in maps.items() if issue}
        specs.append(spec)
    return specs


def _surface_shader(material: Any, UsdShade: Any) -> Optional[Any]:
    """Return the surface :class:`UsdShade.Shader` bound to *material*.

    ``ComputeSurfaceSource()`` is version-fragile: modern USD returns the
    3-tuple ``(shader, sourceName, attributeType)`` while older builds return
    the shader (or its prim) directly.  Handle every shape instead of letting
    the difference swallow every material in the stage.
    """
    try:
        source = material.ComputeSurfaceSource()
    except TypeError:
        try:
            source = material.ComputeSurfaceSource("universal")
        except Exception:  # noqa: BLE001
            return None
    except Exception:  # noqa: BLE001
        return None

    if isinstance(source, (tuple, list)):
        source = source[0] if source else None
    if source is None:
        return None
    if hasattr(source, "GetInput"):
        return source
    try:
        return UsdShade.Shader(source.GetPrim() if hasattr(source, "GetPrim") else source)
    except Exception:  # noqa: BLE001
        return None


def _shader_spec(shader: Any, name: str) -> Optional[Dict[str, Any]]:
    """Translate a UsdPreviewSurface-style *shader* into a material spec.

    Returns ``None`` when the shader authors no ``diffuseColor``. An Arnold or
    MaterialX surface resolves through ``UsdShade`` but carries none of these
    inputs, and one that only has ``metallic``/``roughness`` keeps a base colour
    this adapter cannot read: either way the defaults below would pass a neutral
    grey off as the authored look.

    Kept free of ``pxr`` imports so it can be exercised with plain doubles:
    USD hands back ``Gf.Vec3f`` colours and ``UsdShade.Input`` objects whose
    ``Get()`` returns ``None`` for inputs that are not authored.
    """

    def _input(input_name: str, default: Any = None) -> Any:
        try:
            shader_input = shader.GetInput(input_name)
            if shader_input is None:
                return default
            value = shader_input.Get()
            return default if value is None else value
        except Exception:  # noqa: BLE001
            return default

    base_color = _input("diffuseColor")
    if base_color is None:
        return None
    emissive = _input("emissiveColor")
    return _material_spec(
        name=name,
        base_color=_rgb(base_color, [0.8, 0.8, 0.8]),
        metallic=_input("metallic", 0.0),
        roughness=_input("roughness", 0.5),
        emissive=_rgb(emissive, [0.0, 0.0, 0.0]) if emissive else None,
        opacity=_input("opacity", 1.0),
    )


def _decode_usd(file_path: str) -> Optional[List[Dict[str, Any]]]:
    """Extract UsdPreviewSurface material specs from a USD carrier.

    Uses Houdini's bundled ``pxr`` bindings when available.  Returns ``None``
    when there is no USD binding to inspect it with, and raises
    :class:`CarrierUnreadableError` when the stage cannot be opened or some of
    its materials cannot be translated.
    """
    try:
        from pxr import Usd, UsdShade  # type: ignore[import-not-found]  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - pxr is optional and version-fragile
        return None

    try:
        stage = Usd.Stage.Open(file_path)
    except Exception as exc:  # noqa: BLE001 - USD raises Tf.ErrorException on a bad layer
        raise CarrierUnreadableError("USD stage could not be opened: {0}".format(exc)) from exc
    if stage is None:
        raise CarrierUnreadableError("USD stage could not be opened")

    specs: List[Dict[str, Any]] = []
    unresolved: List[str] = []
    for prim in stage.Traverse():
        try:
            if not prim.IsA(UsdShade.Material):
                continue
            name = str(prim.GetName() or "material")
            shader = _surface_shader(UsdShade.Material(prim), UsdShade)
            if shader is None:
                unresolved.append(name)
                continue
            spec = _shader_spec(shader, name)
            if spec is None:
                unresolved.append(name)
                continue
            specs.append(spec)
        except Exception:  # noqa: BLE001 - skip prims we cannot interpret
            try:
                unresolved.append(str(prim.GetName() or "material"))
            except Exception:  # noqa: BLE001
                unresolved.append("<unnamed>")

    if unresolved:
        # The stage declares materials whose shading we could not translate: a lost
        # look, not an asset without materials. The readable ones travel with the error.
        raise CarrierUnreadableError(
            "USD material(s) {0} have no readable UsdPreviewSurface (no surface shader, or none "
            "that authors diffuseColor)".format(", ".join(unresolved)),
            partial=specs,
            declared=len(specs) + len(unresolved),
        )
    return specs


_DECODERS = {
    "gltf": _decode_gltf,
    "glb": _decode_gltf,
    "obj": _decode_obj,
    "usd": _decode_usd,
    "usda": _decode_usd,
    "usdc": _decode_usd,
    "usdz": _decode_usd,
}


def decode_materials_report(
    file_path: str, material_format: str
) -> Tuple[Optional[List[Dict[str, Any]]], str, str, int]:
    """Decode the materials carried by *file_path*.

    Returns ``(specs, status, detail, declared)`` where ``status`` is one of:

    ``"decoded"``
        Materials were found and decoded.
    ``"no_materials"``
        The carrier was read and simply carries no materials (no warning).
    ``"carrier_unreadable"``
        The carrier declares materials that could not be read — the caller
        must warn, this is a lost look. ``specs`` holds the ones that *were*
        readable (``None`` when none were).
    ``"decode_failed"``
        The carrier could not be decoded at all.
    ``"unsupported_format"``
        This adapter has no material path for the format.

    ``detail`` carries the decoder's own explanation (empty when there is
    nothing more to say) so warnings can name the actual cause. ``declared`` is
    how many materials the carrier declares, readable or not (0 when unknown).
    """
    decoder = _DECODERS.get(material_format)
    if decoder is None:
        return None, "unsupported_format", "", 0
    try:
        specs = decoder(file_path)
    except CarrierUnreadableError as exc:
        return (exc.partial or None), "carrier_unreadable", str(exc), exc.declared
    except Exception as exc:  # noqa: BLE001 - a broken carrier must not fail the import
        return None, "decode_failed", "{0}: {1}".format(type(exc).__name__, exc), 0
    if not specs:
        return None, "no_materials", "", 0
    return specs, "decoded", "", len(specs)


def decode_materials(file_path: str, material_format: str) -> Tuple[Optional[List[Dict[str, Any]]], str]:
    """Decode the materials carried by *file_path*.

    Returns ``(specs, status)``; see :func:`decode_materials_report` for the
    status vocabulary.
    """
    specs, status, _detail, _declared = decode_materials_report(file_path, material_format)
    return specs, status


# ---------------------------------------------------------------------------
# Houdini authoring
# ---------------------------------------------------------------------------


def _set_first_parm(node: Any, names: Any, value: Any) -> Optional[str]:
    """Set the first existing parm (scalar or tuple) in *names*."""
    # Houdini gives a scalar parm a one-component parm tuple too, so a scalar
    # value goes in as a 1-tuple; tuple(0.5) would raise and skip the parm.
    values = tuple(value) if isinstance(value, (list, tuple)) else (value,)
    for name in names:
        parm_tuple = node.parmTuple(name) if hasattr(node, "parmTuple") else None
        if parm_tuple is not None:
            try:
                parm_tuple.set(values)
                return name
            except Exception:  # noqa: BLE001
                continue
        parm = node.parm(name) if hasattr(node, "parm") else None
        if parm is None:
            continue
        try:
            parm.set(value[0] if isinstance(value, (list, tuple)) and len(value) == 1 else value)
            return name
        except Exception:  # noqa: BLE001
            continue
    return None


def _safe_name(name: str, fallback: str) -> str:
    """Return a Houdini-safe node name."""
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", str(name or "").strip()) or fallback
    if cleaned[0].isdigit():
        cleaned = "m_" + cleaned
    return cleaned


def _ensure_material_network(hou: Any, parent_path: str) -> Optional[Any]:
    """Return the material network at *parent_path*, creating it when needed."""
    network = hou.node(parent_path)
    if network is not None:
        return network
    try:
        root = hou.node("/") if hou.node("/") is not None else None
        if root is None:
            return None
        network = root.createNode("matnet", parent_path.strip("/") or "mat")
    except Exception:  # noqa: BLE001
        return None
    return network


def _create_shader(network: Any, spec: Dict[str, Any], node_name: str) -> Tuple[Optional[Any], List[str], List[str]]:
    """Create one shader node for *spec*.

    Returns ``(node, unapplied_required, unapplied_optional)``.  Required
    channels are the ones that define the base look; when one of them cannot be
    applied the material is materially wrong and the caller must warn.
    """
    material = None
    for shader_type in SHADER_TYPE_CANDIDATES:
        try:
            material = network.createNode(shader_type, node_name=node_name)
        except Exception:  # noqa: BLE001
            material = None
        if material is not None:
            break
    if material is None:
        return None, [], []

    unapplied_required: List[str] = []
    unapplied_optional: List[str] = []
    channels = (
        ("base_color", _BASE_COLOR_PARMS, spec.get("base_color"), True),
        ("metallic", _METALLIC_PARMS, spec.get("metallic"), True),
        ("roughness", _ROUGHNESS_PARMS, spec.get("roughness"), True),
        ("opacity", _OPACITY_PARMS, spec.get("opacity"), False),
    )
    for channel, parm_names, value, required in channels:
        if value is None:
            continue
        if _set_first_parm(material, parm_names, value) is None:
            (unapplied_required if required else unapplied_optional).append(channel)

    texture = spec.get("base_color_texture")
    if spec.get("base_color_texture_issue"):
        unapplied_required.append("base_color_texture ({0})".format(spec["base_color_texture_issue"]))
    elif texture and (
        _set_first_parm(material, _BASE_COLOR_TEXTURE_PARMS, texture) is None
        or _set_first_parm(material, _BASE_COLOR_TEXTURE_ENABLE_PARMS, 1) is None
    ):
        unapplied_required.append("base_color_texture")

    components = spec.get("channel_components") or {}
    for channel, path in (spec.get("channel_textures") or {}).items():
        texture_parms, enable_parms, settings = CHANNEL_TEXTURE_PARMS[channel]
        if channel in components:
            settings = settings + ((_MONO_CHANNEL_PARMS[channel], _COMPONENTS[components[channel]]),)
        applied = (
            _set_first_parm(material, texture_parms, path) is not None
            and _set_first_parm(material, enable_parms, 1) is not None
        )
        for names, value in settings:
            applied = applied and _set_first_parm(material, names, value) is not None
        if not applied:
            unapplied_required.append("{0}_texture".format(channel))
    for channel, issue in (spec.get("channel_texture_issues") or {}).items():
        unapplied_required.append("{0}_texture ({1})".format(channel, issue))

    # After the emission texture's white emitcolor: a glTF emissiveFactor scales the texture.
    emissive = spec.get("emissive")
    if emissive and any(emissive):
        if _set_first_parm(material, _EMISSIVE_PARMS, emissive) is None:
            unapplied_optional.append("emissive")

    try:
        material.setComment("meshy_dcc_source_material: {0}".format(spec.get("name", "")))
    except Exception:  # noqa: BLE001
        pass
    return material, unapplied_required, unapplied_optional


def _assign_material(container: Any, material_path: str) -> Optional[str]:
    """Bind *material_path* to the geometry container; return the parm used."""
    for parm_name in MATERIAL_ASSIGN_PARMS:
        parm = container.parm(parm_name) if hasattr(container, "parm") else None
        if parm is None:
            continue
        try:
            parm.set(material_path)
            return parm_name
        except Exception:  # noqa: BLE001
            continue
    return None


def build_materials(
    hou: Any,
    specs: List[Dict[str, Any]],
    container: Any,
    parent_path: str = "/mat",
    name_prefix: str = "",
) -> Dict[str, Any]:  # noqa: PLR0913 - explicit report/knobs beat a kwargs blob
    """Create Houdini material nodes for *specs* and bind them to *container*.

    Returns a report dict with ``created`` (list of node paths), ``assigned``
    (list of ``{object, material}`` pairs), ``unapplied`` (every channel the
    shader did not expose, as ``"<material path>:<channel>"``) and
    ``unapplied_required`` (the subset that changes the base look) and
    ``skipped`` (the names of specs no node was created for).
    """
    report: Dict[str, Any] = {"created": [], "assigned": [], "unapplied": [], "unapplied_required": [], "skipped": []}
    if not specs or container is None:
        return report

    network = _ensure_material_network(hou, parent_path)
    if network is None:
        report["skipped"] = [str(spec.get("name") or "material_{0}".format(i)) for i, spec in enumerate(specs)]
        return report

    used_names = set()
    for index, spec in enumerate(specs):
        node_name = _safe_name("{0}{1}".format(name_prefix, spec.get("name") or ""), "material_{0}".format(index))
        while node_name in used_names:
            node_name = node_name + "_1"
        used_names.add(node_name)

        material, unapplied_required, unapplied_optional = _create_shader(network, spec, node_name)
        if material is None:
            report["skipped"].append(str(spec.get("name") or node_name))
            continue
        material_path = material.path()
        report["created"].append(material_path)
        for channel in list(unapplied_required) + list(unapplied_optional):
            report["unapplied"].append("{0}:{1}".format(material_path, channel))
        for channel in unapplied_required:
            report["unapplied_required"].append("{0}:{1}".format(material_path, channel))

    if report["created"] and container is not None:
        parm_name = _assign_material(container, report["created"][0])
        if parm_name:
            report["assigned"].append({"object": container.path(), "material": report["created"][0], "parm": parm_name})
    return report
