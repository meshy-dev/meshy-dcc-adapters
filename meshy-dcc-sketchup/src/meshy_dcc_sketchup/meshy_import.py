"""Sidecar-side checks for the files a Meshy import hands to SketchUp.

SketchUp's own importer reads whatever a model file points at, so the sidecar
decides first which files may reach it:

* only absolute paths to existing local files; the real path (after links) has
  to be a ``.glb`` or ``.usdz`` for the Meshy import;
* a GLB may embed its data or name files inside its own folder, never an
  absolute path, a parent folder, another drive or a URL, and a contained name
  that is a link out of the folder counts as outside;
* a USDZ archive may hold only relative entries without ``..`` and no entries
  stored as links, and asset paths in its text layers must stay inside the
  archive. This also applies to nested packages. Only text USDZ is supported;
* PBR texture files must be existing local images.

Nothing here runs or evaluates anything inside a model file.
"""

from __future__ import annotations

import io
import json
import re
import stat
import struct
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Dict, Iterable
from urllib.parse import unquote, urlsplit

from .skill_tools import ToolInputError

MESHY_FORMATS = (".glb", ".usdz")
FORMAT_HINTS = {
    ".obj": "SketchUp has no built-in OBJ importer.",
    ".fbx": "SketchUp has no built-in FBX importer.",
    ".gltf": "SketchUp imports glTF only as a single binary .glb file.",
}
IMPORT_ROUTE = "Download the model from Meshy as GLB (recommended) or text USDZ and import it."
_BINARY_USD_ROUTE = "Download GLB (recommended) and import it instead."
TEXTURE_EXTENSIONS = (".bmp", ".jpg", ".jpeg", ".png", ".tif", ".tiff")
PBR_TEXTURE_CHANNELS = ("basecolor", "metallic", "roughness", "normal", "ao")
_GLB_MAGIC = b"glTF"
_GLB_JSON_CHUNK = 0x4E4F534A
_MAX_GLB_JSON_BYTES = 64 * 1024 * 1024
_MAX_USDA_LAYER_BYTES = 64 * 1024 * 1024
_MAX_NESTED_USDZ_BYTES = 64 * 1024 * 1024
_MAX_USDZ_NESTING = 4
_USD_CRATE_MAGIC = b"PXR-USDC"
# USD asset paths: @path@, or @@@path@@@ when the path itself holds an @.
_USD_ASSET_PATH = re.compile(r"@@@(.*?)@@@|@([^@\n]*)@")
_IMPORT_KEYS = {"path", "pbr_textures", "material", "place"}


def _route() -> list:
    return [IMPORT_ROUTE]


def _local_path(value: Any, name: str, error: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ToolInputError(error, f"{name} must be a non-empty string")
    text = value.strip()
    if "\x00" in text:
        raise ToolInputError(error, f"{name} must not contain a null byte")
    if "://" in text or text.lower().startswith("file:"):
        raise ToolInputError(error, f"{name} must be a local file path, not a URL: {text}")
    path = Path(text)
    if not path.is_absolute():
        raise ToolInputError(error, f"{name} must be an absolute path: {text}")
    return path


def check_model_file(value: Any, formats: Iterable[str] = MESHY_FORMATS) -> Path:
    """Return the resolved path of an importable model, or raise ToolInputError."""
    formats = tuple(formats)
    path = _local_path(value, "path", "invalid_path")
    if path.suffix.lower() in FORMAT_HINTS:
        hint = FORMAT_HINTS[path.suffix.lower()]
        raise ToolInputError("unsupported_format", f"{hint} {IMPORT_ROUTE}", _route())
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ToolInputError("file_not_found", f"model file does not exist: {path}") from None
    if not resolved.is_file():
        raise ToolInputError("file_not_found", f"model path is not a file: {path}")
    # The real file decides: a model.glb that links to a script is not a GLB.
    for suffix in {path.suffix.lower(), resolved.suffix.lower()}:
        if suffix in FORMAT_HINTS:
            raise ToolInputError(
                "unsupported_format", f"{FORMAT_HINTS[suffix]} {IMPORT_ROUTE}", _route()
            )
        if suffix not in formats:
            raise ToolInputError(
                "unsupported_format",
                f"the Meshy import accepts {' or '.join(formats)} files, "
                f"not {suffix or 'files without an extension'}. {IMPORT_ROUTE}",
                _route(),
            )
    if resolved.suffix.lower() == ".glb":
        check_glb(resolved)
    elif resolved.suffix.lower() == ".usdz":
        check_usdz(resolved)
    return resolved


def _unreadable(path: Path, reason: str) -> ToolInputError:
    return ToolInputError(
        "model_unreadable", f"{path.name} is not a readable model: {reason}", _route()
    )


def check_glb(path: Path) -> None:
    """Refuse a GLB whose buffers or images point outside its own folder."""
    try:
        with path.open("rb") as stream:
            header = stream.read(20)
            if len(header) < 20 or header[:4] != _GLB_MAGIC:
                raise _unreadable(path, "not a binary glTF (GLB) file")
            version, _length, chunk_length, chunk_type = struct.unpack("<IIII", header[4:20])
            if version != 2:
                raise _unreadable(path, f"glTF version {version}; SketchUp reads glTF 2.0")
            if chunk_type != _GLB_JSON_CHUNK or not 0 < chunk_length <= _MAX_GLB_JSON_BYTES:
                raise _unreadable(path, "the first chunk is not a bounded JSON chunk")
            raw = stream.read(chunk_length)
    except OSError as exc:
        raise _unreadable(path, str(exc)) from None
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _unreadable(path, "the JSON chunk is not valid JSON") from None
    if not isinstance(document, dict):
        raise _unreadable(path, "the JSON chunk is not an object")
    folder = path.parent
    for key in ("buffers", "images"):
        items = document.get(key) or []
        if not isinstance(items, list):
            raise _unreadable(path, f"{key} is not a list")
        for item in items:
            uri = item.get("uri") if isinstance(item, dict) else None
            if uri is None:
                continue
            if not isinstance(uri, str):
                raise _unreadable(path, f"a {key} uri is not a string")
            if uri.startswith("data:"):
                continue
            _check_contained_reference(path, folder, key, uri)


def _external(path: Path, what: str) -> ToolInputError:
    return ToolInputError(
        "external_reference",
        f"{path.name} refers to {what} outside its own folder; SketchUp would read it. "
        "Use the GLB or USDZ exactly as Meshy produced it.",
        _route(),
    )


def _check_contained_reference(model: Path, folder: Path, key: str, uri: str) -> None:
    parts = urlsplit(uri)
    decoded = unquote(parts.path)
    windows = PureWindowsPath(decoded)
    if (
        parts.scheme
        or parts.netloc
        or decoded.startswith(("/", "\\"))
        or windows.drive
        or ".." in PurePosixPath(decoded.replace("\\", "/")).parts
    ):
        raise _external(model, f"a {key} entry '{uri}'")
    try:
        target = (folder / decoded).resolve()
        target.relative_to(folder.resolve())
    except (OSError, RuntimeError, ValueError):
        raise _external(model, f"a {key} entry '{uri}'") from None


def check_usdz(path: Path) -> None:
    """Validate a text USDZ archive before import."""
    try:
        with zipfile.ZipFile(path) as archive:
            _check_usdz_archive(path, archive, "", 0)
    except (OSError, zipfile.BadZipFile) as exc:
        raise _unreadable(path, f"not a USDZ (zip) archive: {exc}") from None


def _check_usdz_archive(model: Path, archive: zipfile.ZipFile, prefix: str, depth: int) -> None:
    infos = archive.infolist()
    for info in infos:
        name = info.filename
        posix = PurePosixPath(name.replace("\\", "/"))
        if posix.is_absolute() or ".." in posix.parts or PureWindowsPath(name).drive:
            raise _external(model, f"an archive entry '{prefix}{name}'")
        # A zip entry can carry a Unix symbolic link; extracted, it points anywhere.
        if stat.S_ISLNK(info.external_attr >> 16):
            raise _external(model, f"an archive entry '{prefix}{name}' stored as a link")
    for info in infos:
        if info.is_dir():
            continue
        lower = info.filename.lower()
        shown = prefix + info.filename
        with archive.open(info) as stream:
            header = stream.read(len(_USD_CRATE_MAGIC))
        if header == _USD_CRATE_MAGIC:
            raise ToolInputError(
                "unsupported_format",
                f"Binary USDZ is not supported. {_BINARY_USD_ROUTE}",
                [_BINARY_USD_ROUTE],
            )
        if lower.endswith(".usdz"):
            _check_nested_usdz(model, archive, info, shown, depth)
        elif lower.endswith((".usda", ".usd")) or header.startswith(b"#usda"):
            if info.file_size > _MAX_USDA_LAYER_BYTES:
                raise _unreadable(model, f"the layer {shown} is too large to check")
            text = archive.read(info).decode("utf-8", errors="replace")
            for match in _USD_ASSET_PATH.finditer(text):
                reference = match.group(1) if match.group(1) is not None else match.group(2)
                _check_archive_reference(model, info.filename, reference, shown)


def _check_nested_usdz(
    model: Path, archive: zipfile.ZipFile, info: zipfile.ZipInfo, shown: str, depth: int
) -> None:
    if depth >= _MAX_USDZ_NESTING:
        raise _unreadable(model, f"{shown} nests packages too deeply to check")
    if info.file_size > _MAX_NESTED_USDZ_BYTES:
        raise _unreadable(model, f"the package {shown} is too large to check")
    try:
        with zipfile.ZipFile(io.BytesIO(archive.read(info))) as nested:
            _check_usdz_archive(model, nested, shown + "/", depth + 1)
    except zipfile.BadZipFile as exc:
        raise _unreadable(model, f"{shown} is not a USDZ (zip) archive: {exc}") from None


def _check_archive_reference(model: Path, layer: str, reference: str, shown: str = "") -> None:
    """An asset path in a USDZ layer must resolve to a place inside its archive."""
    if not reference:
        return
    where = f"an asset path '{reference}' in {shown or layer}"
    parts = urlsplit(reference)
    decoded = reference.replace("\\", "/")
    if parts.scheme or parts.netloc or decoded.startswith("/") or PureWindowsPath(reference).drive:
        raise _external(model, where)
    depth = len(PurePosixPath(layer).parent.parts)
    for part in PurePosixPath(decoded).parts:
        if part == "..":
            depth -= 1
            if depth < 0:
                raise _external(model, where)
        elif part != ".":
            depth += 1


def check_texture_files(value: Any) -> Dict[str, str]:
    """Return ``{channel: resolved path}`` for PBR texture files, or raise."""
    if not isinstance(value, dict):
        raise ToolInputError("invalid_texture", "pbr_textures must be an object of channel: path")
    files = {}
    for channel, file_value in value.items():
        if channel not in PBR_TEXTURE_CHANNELS:
            raise ToolInputError(
                "invalid_texture",
                f"pbr_textures channel must be one of: {', '.join(PBR_TEXTURE_CHANNELS)}",
            )
        path = _local_path(file_value, f"pbr_textures.{channel}", "invalid_texture")
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            raise ToolInputError(
                "invalid_texture", f"texture file does not exist: {path}"
            ) from None
        if not resolved.is_file() or resolved.suffix.lower() not in TEXTURE_EXTENSIONS:
            raise ToolInputError(
                "invalid_texture",
                f"pbr_textures.{channel} must be an image file "
                f"({', '.join(TEXTURE_EXTENSIONS)}): {path}",
            )
        files[channel] = str(resolved)
    return files


def prepare_import(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Check the meshy-sketchup import_model arguments; pass resolved paths on."""
    unexpected = set(arguments) - _IMPORT_KEYS
    if unexpected:
        raise ToolInputError(
            "invalid_arguments", f"unexpected parameters: {', '.join(sorted(unexpected))}"
        )
    arguments["path"] = str(check_model_file(arguments.get("path")))
    if "pbr_textures" in arguments:
        arguments["pbr_textures"] = check_texture_files(arguments["pbr_textures"])
    return arguments


def prepare_session_import(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """The sketchup-session import: the same checks for GLB and USDZ files.

    Other formats go to SketchUp unchanged; the Ruby side validates them. The
    import summary stays off: it is a modal dialog that blocks SketchUp.
    """
    options = arguments.get("options")
    if isinstance(options, dict) and options.get("show_summary", False) is not False:
        raise ToolInputError(
            "invalid_options",
            "show_summary must be false: the import summary dialog would block SketchUp "
            "until someone closes it",
        )
    value = arguments.get("path")
    if isinstance(value, str):
        suffix = Path(value.strip()).suffix.lower()
        if suffix in FORMAT_HINTS:
            raise ToolInputError(
                "unsupported_format", f"{FORMAT_HINTS[suffix]} {IMPORT_ROUTE}", _route()
            )
        if suffix in MESHY_FORMATS:
            arguments["path"] = str(check_model_file(value, (suffix,)))
    return arguments
