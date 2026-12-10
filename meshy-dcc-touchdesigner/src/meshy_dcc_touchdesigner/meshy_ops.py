"""Import a Meshy model into TouchDesigner and read back what the importer built.

Runs on TouchDesigner's main thread. ``import_meshy_model`` takes one local
model file, creates TouchDesigner's own importer component for it (glTF In,
FBX or USD COMP) and pulses its Import parameter; nothing in the model is
executed. ``inspect_meshy_model`` walks the component and reports geometry,
materials with their texture-map bindings, and the texture TOPs with their
resolutions.

Before TouchDesigner sees a glTF/GLB, the file's own JSON is checked: every
buffer or image it names must be embedded or sit in the model's folder, so a
model cannot make TouchDesigner read files from elsewhere. A USDZ must not
carry entries outside the package. An FBX must not give a texture path on a
network share or another host, which TouchDesigner would open; otherwise FBX
and loose USD files are passed as they are, and TouchDesigner resolves their
texture paths itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any, BinaryIO, Iterator, List, Optional, Tuple

from meshy_dcc_touchdesigner.operations import (
    _bounded_text,
    exact_operator_path,
    lookup_exact_operator,
    operator_summary,
)

IMPORTERS = {
    ".glb": ("glb", "gltfinCOMP"),
    ".gltf": ("gltf", "gltfinCOMP"),
    ".fbx": ("fbx", "fbxCOMP"),
    ".usdz": ("usdz", "usdCOMP"),
    ".usd": ("usd", "usdCOMP"),
    ".usda": ("usda", "usdCOMP"),
    ".usdc": ("usdc", "usdCOMP"),
}
# The Import pulse on glTF In, FBX and USD COMPs is ``imp``; the others are
# fallbacks for builds that name it differently.
IMPORT_PULSES = ("imp", "import", "reimport")
DEFAULT_PARENT = "/project1"
MAX_GLTF_JSON_BYTES = 64 * 1024 * 1024
MAX_WALK = 5_000
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_GLB_MAGIC = b"glTF"
_GLB_JSON = 0x4E4F534A
# Where an FBX keeps a path TouchDesigner opens: the FileName, Filename and
# RelativeFilename of a texture or video, a KString property flagged XRefUrl
# (FBX 7, such as a video's Path) and the charptr Path or RelPath of FBX 6.
# Comments and embedded image data are not paths.
_FBX_PATH_KEY = re.compile(rb"RelativeFilename|FileName|Filename|XRefUrl|charptr")
_FBX_ASCII_PATH = re.compile(
    rb'(?<![\w|])(?:RelativeFilename|FileName|Filename)\s*:\s*"([^"]*)"'
    rb'|"[^"]*",\s*"KString",\s*"XRefUrl",\s*"[^"]*",\s*"([^"]*)"'
    rb'|"(?:Rel)?Path",\s*"charptr",\s*"[^"]*",\s*"([^"]*)"'
)
# What comes before the key in a binary FBX property: the type before XRefUrl,
# the name before charptr (each a string property: S, a 4-byte length, bytes).
_FBX_BINARY_BEFORE = {b"XRefUrl": (b"KStringS\x07\x00\x00\x00",), b"charptr": (b"PathS\x07\x00\x00\x00",)}
_FBX_CHUNK = 8 * 1024 * 1024
_MAX_PATH_BYTES = 4096
_CONTROL = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_MAX_FBX_PATHS = 100_000


class MeshyModelError(RuntimeError):
    """A refused or failed request; ``code`` is stable, ``solutions`` are for the user."""

    def __init__(self, code: str, message: str, solutions: Optional[list[str]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.solutions = solutions or []


def _td() -> Any:
    import td

    return td


# ── the model file ────────────────────────────────────────────────────────────


def _remote_drive(path: str) -> bool:
    """On Windows, whether ``path``'s drive letter is mapped to a network share (no file is opened)."""
    match = re.match(r"^([A-Za-z]:)[\\/]", path)
    if os.name != "nt" or match is None:
        return False
    import ctypes

    drive_remote = 4
    return ctypes.windll.kernel32.GetDriveTypeW(match.group(1) + "\\") == drive_remote


def _network_path(path: str) -> bool:
    """UNC (``\\\\server\\share``, ``//server/share``, ``\\\\?\\UNC\\``), device paths, or a mapped network drive.

    Mapped drives are recognised on Windows only; a share mounted under a POSIX folder is not.
    """
    text = os.path.expanduser(path.strip())
    # The extended form of a local drive path (\\?\C:\...) is still local.
    extended = re.match(r"^[\\/]{2}[?.][\\/]([A-Za-z]:[\\/].*)$", text, re.DOTALL)
    if extended:
        text = extended.group(1)
    if text[:2] in ("\\\\", "//", "\\/", "/\\"):
        return True
    return _remote_drive(text)


def _link_reaches_network(path: str) -> bool:
    """Whether a link on the way to ``path`` points at a network path, read without opening any target.

    ``os.readlink`` reads a link (or Windows junction) itself; ``is_file()`` and ``realpath()`` would
    open what it points at, which for a UNC target already contacts the remote host.
    """
    pending = list(Path(path).parts)
    current = Path(pending.pop(0)) if pending else Path(path)
    hops = 0
    while pending:
        current = current / pending.pop(0)
        try:
            target = os.readlink(current)
        except (OSError, ValueError):
            continue
        hops += 1
        if hops > 40 or _network_path(target):
            return True
        target_path = Path(target) if Path(target).is_absolute() else current.parent / target
        parts = list(target_path.parts)
        current = Path(parts[0])
        pending = parts[1:] + pending
    return False


def _model_file(path: Any) -> Path:
    if not isinstance(path, str) or not path.strip():
        raise MeshyModelError("invalid_path", "path must be the absolute path of a local model file")
    if "://" in path:
        raise MeshyModelError(
            "invalid_path",
            "path must be a local file, not a URL",
            ["Download the model from Meshy first, then pass the downloaded file's absolute path."],
        )
    # Before any file system access: opening a network path can authenticate to the remote host.
    if _network_path(path):
        raise MeshyModelError(
            "network_path",
            f"path must be on a local drive, not a network share: {path}",
            ["Copy the model to a local folder first, then pass that file's absolute path."],
        )
    given = Path(path).expanduser()
    if not given.is_absolute():
        raise MeshyModelError("invalid_path", f"path must be absolute: {path}")
    if _link_reaches_network(str(given)):
        raise MeshyModelError(
            "network_path",
            f"{given} is a link to a network share",
            ["Copy the model to a local folder first, then pass that file's absolute path."],
        )
    if not given.is_file():
        raise MeshyModelError("file_not_found", f"no model file at {given}")
    real = Path(os.path.realpath(given))
    if _network_path(str(real)):
        raise MeshyModelError("network_path", f"{given} leads to a network share: {real}")
    for candidate in (given, real):
        if candidate.suffix.lower() not in IMPORTERS:
            raise MeshyModelError(
                "unsupported_format",
                f"{candidate.name} is not a model TouchDesigner can import here",
                ["Download the model from Meshy as GLB (preferred), FBX or USDZ and import that file."],
            )
    return real


def _inside(folder: Path, target: str) -> bool:
    real = os.path.realpath(target)
    return real == str(folder) or real.startswith(str(folder) + os.sep)


def _check_uris(document: Any, model: Path) -> None:
    if not isinstance(document, dict):
        raise MeshyModelError("model_unreadable", f"{model.name} has no glTF JSON document")
    folder = Path(os.path.realpath(model.parent))
    for section in ("buffers", "images"):
        items = document.get(section) or []
        if not isinstance(items, list):
            raise MeshyModelError("model_unreadable", f"{model.name}: '{section}' is not a list")
        for item in items:
            uri = item.get("uri") if isinstance(item, dict) else None
            if uri is None:
                continue
            if not isinstance(uri, str):
                raise MeshyModelError("model_unreadable", f"{model.name}: a {section} uri is not a string")
            if uri.startswith("data:"):
                continue
            relative = urllib.parse.unquote(uri)
            if (
                urllib.parse.urlsplit(uri).scheme
                # A loader may treat a backslash as a separator; glTF URIs use "/" only.
                or "\\" in relative
                or "\x00" in relative
                or relative.startswith("/")
                or re.match(r"^[A-Za-z]:", relative)
                # Before following any link: opening a network path can authenticate to the remote host.
                or _link_reaches_network(str(folder / relative))
                or not _inside(folder, str(folder / relative))
            ):
                raise MeshyModelError(
                    "external_reference",
                    f"{model.name} refers to {uri!r}, outside the model's folder",
                    ["Import the GLB Meshy produced, which embeds its textures."],
                )


def _gltf_document(model: Path) -> Any:
    try:
        if model.suffix.lower() == ".gltf":
            if model.stat().st_size > MAX_GLTF_JSON_BYTES:
                raise MeshyModelError("model_unreadable", f"{model.name} is larger than a glTF JSON file can be here")
            return json.loads(model.read_text(encoding="utf-8"))
        with model.open("rb") as stream:
            header = stream.read(20)
            if len(header) < 20:
                raise MeshyModelError("model_unreadable", f"{model.name} is not a GLB file")
            magic, version, _length, chunk_length, chunk_type = struct.unpack("<4sIIII", header)
            if magic != _GLB_MAGIC or version != 2 or chunk_type != _GLB_JSON:
                raise MeshyModelError("model_unreadable", f"{model.name} is not a glTF 2.0 binary (GLB) file")
            if chunk_length > MAX_GLTF_JSON_BYTES:
                raise MeshyModelError("model_unreadable", f"{model.name} has an oversized JSON chunk")
            chunk = stream.read(chunk_length)
            if len(chunk) != chunk_length:
                raise MeshyModelError("model_unreadable", f"{model.name} is truncated")
            return json.loads(chunk.decode("utf-8"))
    except MeshyModelError:
        raise
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise MeshyModelError("model_unreadable", f"{model.name} could not be read as glTF: {exc}") from None


def _check_usdz(model: Path) -> None:
    try:
        with zipfile.ZipFile(model) as bundle:
            names = bundle.namelist()
    except (OSError, zipfile.BadZipFile) as exc:
        raise MeshyModelError("model_unreadable", f"{model.name} is not a USDZ package: {exc}") from None
    for name in names:
        parts = name.replace("\\", "/").split("/")
        if name.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", name) or ".." in parts:
            raise MeshyModelError("external_reference", f"{model.name} has an entry outside the package: {name!r}")


def _read_at(stream: BinaryIO, at: int, size: int) -> bytes:
    stream.seek(at)
    return stream.read(size)


def _binary_string(stream: BinaryIO, at: int) -> Optional[Tuple[bytes, int]]:
    """The binary FBX string property at *at* (``S``, a 4-byte length, the bytes) and the offset after it."""
    head = _read_at(stream, at, 5)
    if len(head) < 5 or head[:1] != b"S":
        return None
    length = int.from_bytes(head[1:], "little")
    return stream.read(min(length, _MAX_PATH_BYTES)), at + 5 + length


def _uncommented(line: bytes) -> bytes:
    """An ASCII FBX line up to its ``;`` comment, if it has one outside quotes."""
    if b";" not in line:
        return line
    quoted = False
    for index, byte in enumerate(line):
        if byte == 0x22:
            quoted = not quoted
        elif byte == 0x3B and not quoted:
            return line[:index]
    return line


def _fbx_paths_at(stream: BinaryIO, at: int, key: bytes) -> List[bytes]:
    """The paths the FBX gives where *key* starts at *at*, read as binary and as ASCII.

    In a binary FBX a node name follows its length byte and comes before its string property, and a
    property is a run of string properties (name, type, flag, label, value). In an ASCII FBX the line
    is read without its comment, and a line of text longer than what is read is refused rather than
    left unchecked.
    """
    begin = max(0, at - _MAX_PATH_BYTES)
    before = _read_at(stream, begin, at - begin)
    end = at + len(key)
    if key in _FBX_BINARY_BEFORE:
        binary = before.endswith(_FBX_BINARY_BEFORE[key])
        label = _binary_string(stream, end) if binary else None
        value = _binary_string(stream, label[1]) if label is not None else None
    else:
        value = _binary_string(stream, end) if before[-1:] == bytes([len(key)]) else None
    paths = [] if value is None else [value[0]]
    after = _read_at(stream, at, 2 * _MAX_PATH_BYTES)
    window = before + after
    line_start = window.rfind(b"\n", 0, len(before)) + 1
    line_end = window.find(b"\n", len(before))
    line = window[line_start : len(window) if line_end < 0 else line_end]
    cut = (begin > 0 and not line_start) or (line_end < 0 and len(after) == 2 * _MAX_PATH_BYTES)
    if value is None and cut and not _CONTROL.search(line):
        raise MeshyModelError("model_unreadable", "a line of the FBX is too long to check for texture paths")
    for match in _FBX_ASCII_PATH.finditer(_uncommented(line)):
        paths.append(next(group for group in match.groups() if group is not None))
    return paths


def _fbx_paths(stream: BinaryIO) -> Iterator[bytes]:
    """Each path an FBX (binary or ASCII) gives TouchDesigner to open, as written; read in pieces.

    The file is read, never memory mapped: an exporter can cut it short meanwhile, and reading a
    mapping past the new end crashes the process instead of raising.
    """
    offset, tail, keys = 0, b"", 0
    while True:
        stream.seek(offset + len(tail))
        chunk = stream.read(_FBX_CHUNK)
        if not chunk:
            return
        data = tail + chunk
        for match in _FBX_PATH_KEY.finditer(data):
            # A key that ends inside the tail was found with the previous piece.
            if match.end() <= len(tail):
                continue
            keys += 1
            if keys > _MAX_FBX_PATHS:
                raise MeshyModelError("model_unreadable", f"the FBX gives more than {_MAX_FBX_PATHS} paths to check")
            yield from _fbx_paths_at(stream, offset + match.start(), match.group())
        # A key cut by the end of this piece is found whole with the next one.
        keep = min(len(data), len(b"RelativeFilename") - 1)
        offset, tail = offset + len(data) - keep, data[len(data) - keep :]


def _other_host(name: str) -> bool:
    """Whether a texture name is on a network share or names a host (a URL such as file://server/...)."""
    if _network_path(name):
        return True
    try:
        return bool(urllib.parse.urlsplit(name).netloc)
    except ValueError:
        return True


def _check_fbx(model: Path) -> None:
    """Refuse an FBX that gives a texture path on another host: TouchDesigner would open it, and opening
    a network path can authenticate to the remote host. Every path in the file is read."""
    try:
        with model.open("rb") as stream:
            for raw in _fbx_paths(stream):
                # A path that is not UTF-8 still reaches the host.
                name = raw.decode("utf-8", "replace")
                if _other_host(name):
                    raise MeshyModelError(
                        "external_reference",
                        f"{model.name} names a texture on another host: {name[:200]!r}",
                        [
                            "Import the GLB Meshy produced, which embeds its textures, or copy the textures "
                            "next to the FBX and name them there."
                        ],
                    )
    except MeshyModelError as exc:
        if exc.code == "model_unreadable":
            raise MeshyModelError("model_unreadable", f"{model.name}: {exc}") from None
        raise
    except OSError as exc:
        raise MeshyModelError("model_unreadable", f"{model.name} could not be read: {exc}") from None


def _check_model(model: Path) -> None:
    suffix = model.suffix.lower()
    if suffix in (".glb", ".gltf"):
        _check_uris(_gltf_document(model), model)
    elif suffix == ".usdz":
        _check_usdz(model)
    elif suffix == ".fbx":
        _check_fbx(model)


def _default_name(model: Path) -> str:
    base = re.sub(r"[^A-Za-z0-9_]+", "_", model.stem).strip("_")[:48]
    if not base:
        return "meshy_model_" + hashlib.sha256(str(model).encode("utf-8")).hexdigest()[:8]
    if base[0].isdigit():
        base = "meshy_" + base
    return base


# ── TouchDesigner side ────────────────────────────────────────────────────────


def _operator(path: Any, *, code: str = "operator_not_found") -> Any:
    if not isinstance(path, str):
        raise MeshyModelError("invalid_path", "an operator path must be an absolute TouchDesigner path")
    exact = exact_operator_path(path)
    if exact is None or exact == "/":
        raise MeshyModelError(
            "invalid_path", f"not one absolute TouchDesigner path without pattern characters: {path!r}"
        )
    operator = lookup_exact_operator(exact)
    if operator is None:
        raise MeshyModelError(code, f"no operator at {exact}")
    return operator


def _par(operator: Any, name: str) -> Any:
    """One parameter by name, or None when the operator has no such parameter."""
    collection = getattr(operator, "par", None)
    if collection is None:
        return None
    try:
        return collection[name]
    except Exception:
        return getattr(collection, name, None)


def _pulse_import(comp: Any) -> str:
    for name in IMPORT_PULSES:
        parameter = _par(comp, name)
        if parameter is not None and callable(getattr(parameter, "pulse", None)):
            parameter.pulse()
            return name
    raise MeshyModelError(
        "importer_unavailable",
        f"{comp.OPType} at {comp.path} has no Import pulse ({', '.join(IMPORT_PULSES)})",
        ["Check that this TouchDesigner build includes the importer, then retry."],
    )


def import_meshy_model(path: Any, parent_path: str = DEFAULT_PARENT, name: Optional[str] = None) -> dict[str, Any]:
    """Create the importer component for ``path`` under ``parent_path`` and import the file."""
    model = _model_file(path)
    model_format, op_type = IMPORTERS[model.suffix.lower()]
    _check_model(model)
    if name is not None and (not isinstance(name, str) or not _NAME.match(name)):
        raise MeshyModelError(
            "invalid_name",
            "name must start with a letter or underscore and use only letters, digits and underscores (64 at most)",
        )
    node_name = name or _default_name(model)
    parent = _operator(parent_path, code="parent_not_found")
    if not callable(getattr(parent, "create", None)):
        raise MeshyModelError("parent_not_found", f"{parent_path} is not a component that can hold operators")
    if any(str(getattr(child, "name", "")) == node_name for child in getattr(parent, "children", ())):
        raise MeshyModelError(
            "operator_exists",
            f"{parent_path} already has an operator named {node_name}",
            ["Pass another name, or delete the existing operator first."],
        )
    try:
        comp = parent.create(op_type, node_name)
    except Exception as exc:
        raise MeshyModelError("importer_unavailable", f"TouchDesigner could not create a {op_type}: {exc}") from None
    try:
        file_parameter = _par(comp, "file")
        if file_parameter is None:
            raise MeshyModelError("importer_unavailable", f"{op_type} has no file parameter")
        file_parameter.val = str(model)
        pulse = _pulse_import(comp)
    except MeshyModelError:
        comp.destroy()
        raise
    except Exception as exc:
        comp.destroy()
        raise MeshyModelError("import_failed", f"TouchDesigner could not import {model.name}: {exc}") from None
    return {
        "operator": operator_summary(comp),
        "file": str(model),
        "format": model_format,
        "importer": {"type": op_type, "pulse": pulse},
        "readback": _inspect(comp),
    }


def _number(operator: Any, *names: str) -> Optional[int]:
    for name in names:
        try:
            value = getattr(operator, name)
            if callable(value):
                value = value()
        except Exception:
            continue
        if isinstance(value, (int, float)):
            return int(value)
    return None


def _descendants(root: Any) -> tuple[list[Any], bool]:
    found: list[Any] = []
    stack = list(reversed(list(getattr(root, "children", ()))))
    while stack:
        if len(found) >= MAX_WALK:
            return found, True
        operator = stack.pop()
        found.append(operator)
        stack.extend(reversed(list(getattr(operator, "children", ()))))
    return found, False


def _family(operator: Any) -> str:
    return str(getattr(operator, "family", "")).upper()


def _referenced(owner: Any, parameter: Any) -> Any:
    """The operator a reference parameter points at, or None."""
    try:
        value = parameter.eval()
    except Exception:
        value = None
    if value is None or value == "":
        return None
    if hasattr(value, "path"):
        return value
    if isinstance(value, str):
        try:
            return owner.op(value)
        except Exception:
            return None
    return None


def _map_source(parameter: Any) -> Any:
    mode = str(getattr(parameter, "mode", "")).rsplit(".", 1)[-1]
    attribute = {"EXPRESSION": "expr", "BIND": "bindExpr"}.get(mode, "val")
    value = getattr(parameter, attribute, None)
    return value.strip() if isinstance(value, str) else value


def _map_parameters(material: Any) -> list[Any]:
    pars = getattr(material, "pars", None)
    if not callable(pars):
        return []
    return [
        parameter
        for parameter in pars()
        if str(getattr(parameter, "name", "")).endswith("map")
        and (getattr(parameter, "isOP", False) or str(getattr(parameter, "style", "")).upper() in {"TOP", "OP"})
    ]


def _top_size(top: Any) -> tuple[int, int]:
    return _number(top, "width") or 0, _number(top, "height") or 0


def _inspect(comp: Any) -> dict[str, Any]:
    operators, truncated = _descendants(comp)
    textures = []
    materials = []
    geometry = []
    unresolved = []
    for operator in operators:
        family = _family(operator)
        if family == "TOP":
            width, height = _top_size(operator)
            textures.append({**_short(operator), "width": width, "height": height})
        elif family == "MAT":
            maps: dict[str, Any] = {}
            empty = []
            for parameter in _map_parameters(operator):
                name = str(parameter.name)
                target = _referenced(operator, parameter)
                source = _map_source(parameter)
                if target is None and source in (None, ""):
                    empty.append(name)
                    continue
                if target is None or _family(target) != "TOP":
                    maps[name] = {"top": _bounded_text(source or ""), "resolved": False}
                else:
                    width, height = _top_size(target)
                    maps[name] = {
                        "top": str(target.path),
                        "width": width,
                        "height": height,
                        "resolved": width > 0 and height > 0,
                    }
                if not maps[name]["resolved"]:
                    unresolved.append({"material": str(operator.path), "map": name, "value": maps[name]["top"]})
            materials.append({**_short(operator), "maps": maps, "empty_maps": sorted(empty), "used_by": []})
        elif family == "COMP" and _par(operator, "material") is not None:
            meshes = [
                {
                    **_short(child),
                    "family": _family(child),
                    "points": _number(child, "numPoints"),
                    "primitives": _number(child, "numPrims", "numPrimitives"),
                }
                for child in getattr(operator, "children", ())
                if _family(child) in {"SOP", "POP"}
            ]
            material = _referenced(operator, _par(operator, "material"))
            geometry.append(
                {
                    "path": str(operator.path),
                    "type": str(getattr(operator, "OPType", "")),
                    "material": str(material.path) if material is not None else None,
                    "meshes": meshes,
                }
            )
    by_path = {material["path"]: material for material in materials}
    for item in geometry:
        if item["material"] in by_path:
            by_path[item["material"]]["used_by"].append(item["path"])
    mesh_count = sum(len(item["meshes"]) for item in geometry)
    complete = bool(
        mesh_count
        and materials
        and not unresolved
        and not truncated
        and all(item["material"] for item in geometry if item["meshes"])
    )
    file_parameter = _par(comp, "file")
    return {
        "operator": operator_summary(comp),
        "file": str(file_parameter.eval()) if file_parameter is not None else None,
        "counts": {
            "geometry": len(geometry),
            "meshes": mesh_count,
            "materials": len(materials),
            "textures": len(textures),
        },
        "geometry": geometry,
        "materials": materials,
        "textures": textures,
        "unresolved": unresolved,
        "truncated": truncated,
        "complete": complete,
    }


def _short(operator: Any) -> dict[str, Any]:
    return {"path": str(operator.path), "type": str(getattr(operator, "OPType", ""))}


def inspect_meshy_model(path: Any) -> dict[str, Any]:
    """Read back the geometry, materials and textures inside an importer component."""
    return _inspect(_operator(path))


__all__ = ["IMPORTERS", "MeshyModelError", "import_meshy_model", "inspect_meshy_model"]
