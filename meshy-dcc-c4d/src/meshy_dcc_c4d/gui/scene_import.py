"""Import a model into the scene open in the Cinema 4D GUI.

``import_model`` takes Core's standard ``ImportToSceneRequest`` (``descriptor``,
``material_mode``, ``placement``, ``target_collection``, ``skip_existing``,
``extra``) and returns an ``ImportToSceneResult``.

The file a caller passes may sit in a download folder that is deleted as soon
as the import returns, and Cinema 4D's FBX and OBJ importers keep texture
paths rather than the pictures. So before anything reaches Cinema 4D the model
is copied to a folder that stays:

* next to a saved document: ``<document folder>/tex/meshy_imports/<asset>-<id>/``
  (``tex`` is where Cinema 4D looks for a document's textures);
* for an unsaved document: the connector's data folder
  (``MESHY_DCC_C4D_IMPORT_DIR``, else ``<Meshy DCC data folder>/c4d/imports``),
  with a warning, since such a document has no folder of its own yet.

What is copied: the model and every picture in ``descriptor.extra.textures``;
for FBX and OBJ also the pictures and material files beside the model (and in
a ``textures``/``tex``/``images``/``maps``/``<name>.fbm`` folder next to it)
and the pictures an OBJ's MTL names. A GLB carries its own textures. Earlier
copies under the destination folder are never copied again.
Cinema 4D then merges the copy, so nothing in the scene points into the
download folder.

Only files inside the model's folder are taken from what the model and its MTL
name: a reference that leaves the folder (an absolute path elsewhere, ``..``
past the folder, a symbolic link out of it) or that is not a picture is never
read or copied. A file never overwrites another in the copy.
"""

from __future__ import annotations

import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any, Mapping, Optional

from meshy_dcc_core.asset_import import (
    AssetDescriptor,
    AssetFileVariant,
    AssetImportValidationError,
    ImportToSceneResult,
    ImportWarning,
    ImportWarningCode,
    MaterialMode,
)
from meshy_dcc_core.skill import skill_error, skill_success

from .transport import SceneTransport, TransportError

#: Formats this connector declares, most preferred first.
FORMATS = ("glb", "fbx", "obj")
MAX_FILE_SIZE_MB = 1024
MODEL_EXTENSIONS = {".glb": "glb", ".fbx": "fbx", ".obj": "obj"}
TEXTURE_EXTENSIONS = {
    ".bmp",
    ".dds",
    ".exr",
    ".gif",
    ".hdr",
    ".jpeg",
    ".jpg",
    ".png",
    ".psd",
    ".tga",
    ".tif",
    ".tiff",
    ".webp",
}
SIDECAR_EXTENSIONS = TEXTURE_EXTENSIONS | {".mtl"}
TEXTURE_FOLDERS = {"images", "maps", "tex", "texture", "textures"}
MAX_COPY_FILES = 512
MAX_COPY_BYTES = 4 * 1024**3
MAX_MTL_BYTES = 16 * 1024 * 1024
MAX_MTL_LIBRARIES = 16
MAX_EXTRA_TEXTURES = 32
IMPORT_DIR_ENV = "MESHY_DCC_C4D_IMPORT_DIR"
DOCUMENT_SUBFOLDER = Path("tex") / "meshy_imports"
# Detail of the standard ``unknown`` warning for a model kept outside the document.
UNSAVED_DOCUMENT = "unsaved_document"
# Meshy DCC Core gives a scene import call 120 s. The tool finishes inside this
# (health, copy and merge), leaving the transport's reply grace inside Core's.
IMPORT_BUDGET_SECS = 110.0
# Less than this left for the merge after the copy: give up before asking Cinema 4D.
MIN_MERGE_SECS = 5.0
# A texture statement, its options (on/off, channel and type arguments included)
# and the file name.
_MTL_MAP = re.compile(
    r"^(\s*(?:map_\w+|bump|disp|decal|refl|norm)\b"
    r"(?:\s+-(?:blendu|blendv|cc|clamp)\s+(?:on|off)\b"
    r"|\s+-(?:imfchan|type)\s+\S+"
    r"|\s+-\S+(?:\s+[-+]?[\d.]+)*)*\s+)(.+?)\s*$",
    re.I,
)


class ImportRefused(Exception):
    def __init__(self, code: str, message: str, prompt: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.prompt = prompt


@dataclass
class PersistedSources:
    folder: Path
    model: Path
    files: list[Path] = field(default_factory=list)
    textures: dict[str, Path] = field(default_factory=dict)
    warnings: list[ImportWarning] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------


def variant_format(variant: AssetFileVariant) -> Optional[str]:
    """The format of a variant: its file extension when that names a model, else ``format``."""
    by_extension = MODEL_EXTENSIONS.get(Path(variant.local_path).suffix.lower())
    if by_extension:
        return by_extension
    declared = str(variant.format or "").strip().lower()
    return declared if declared in FORMATS else None


def pick_variant(variants: list[AssetFileVariant]) -> tuple[AssetFileVariant, str]:
    usable = [(variant, variant_format(variant)) for variant in variants]
    usable = [(variant, fmt) for variant, fmt in usable if fmt is not None]
    if not usable:
        given = sorted({Path(v.local_path).suffix.lower() or str(v.format) for v in variants})
        raise ImportRefused(
            "unsupported_format",
            "Cinema 4D imports %s here; the request has %s"
            % (", ".join(FORMATS), ", ".join(given) or "no file"),
            "Download the model as GLB (recommended), FBX or OBJ.",
        )
    for variant, fmt in usable:
        if variant.preferred:
            return variant, fmt
    return min(usable, key=lambda item: FORMATS.index(item[1]))


def _parse_descriptor(descriptor: Any) -> AssetDescriptor:
    if not isinstance(descriptor, Mapping):
        raise ImportRefused(
            "invalid_descriptor",
            "descriptor is required",
            "Send descriptor with asset_id and at least one variant with a local_path.",
        )
    try:
        parsed = AssetDescriptor.from_dict(descriptor)
        parsed.validate()
    except (AssetImportValidationError, AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ImportRefused(
            "invalid_descriptor",
            "Invalid descriptor: %s" % exc,
            "Send descriptor with asset_id and at least one variant with a local_path.",
        ) from exc
    return parsed


def _model_file(variant: AssetFileVariant) -> Path:
    path = Path(variant.local_path)
    if not path.is_absolute():
        raise ImportRefused("invalid_path", "local_path must be absolute: %s" % path)
    if not path.is_file():
        raise ImportRefused("file_not_found", "The model file does not exist: %s" % path)
    if path.stat().st_size > MAX_FILE_SIZE_MB * 1024 * 1024:
        raise ImportRefused(
            "file_too_large", "The model is larger than %d MB: %s" % (MAX_FILE_SIZE_MB, path)
        )
    return path


def _texture_paths(extra: Mapping[str, Any]) -> dict[str, str]:
    textures = extra.get("textures")
    if not isinstance(textures, Mapping):
        return {}
    return {
        str(channel): value
        for channel, value in textures.items()
        if isinstance(value, str) and value.strip()
    }


# ---------------------------------------------------------------------------
# Persistent copy
# ---------------------------------------------------------------------------


def import_data_dir(environ: Optional[Mapping[str, str]] = None) -> Path:
    """Where models for unsaved documents are kept."""
    source = os.environ if environ is None else environ
    configured = source.get(IMPORT_DIR_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().absolute()
    data = source.get("MESHY_DCC_DATA_DIR", "").strip()
    base = Path(data).expanduser() if data else Path.home() / ".meshy-dcc"
    return (base / "c4d" / "imports").absolute()


def destination_root(
    document: Optional[Mapping[str, Any]], environ: Optional[Mapping[str, str]] = None
) -> tuple[Path, str, list[ImportWarning]]:
    """The folder that keeps imported files, where it is, and why when it is not the document's."""
    folder = str((document or {}).get("folder") or "").strip()
    if folder and Path(folder).is_dir():
        root = Path(folder) / DOCUMENT_SUBFOLDER
        try:
            root.mkdir(parents=True, exist_ok=True)
            return root, "document_folder", []
        except OSError as exc:
            reason = "the document folder is not writable (%s)" % type(exc).__name__
    else:
        reason = "the document is not saved yet"
    warning = ImportWarning(
        code=ImportWarningCode.UNKNOWN,
        detail=UNSAVED_DOCUMENT,
        message=(
            "The model and its textures were kept in the connector's data folder because %s. "
            "Save the document with File > Save Project with Assets to keep them with it."
            % reason
        ),
    )
    root = import_data_dir(environ)
    root.mkdir(parents=True, exist_ok=True)
    return root, "connector_data", [warning]


def _slug(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_-]+", "_", value).strip("_")[:48]
    return text or "asset"


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path.absolute()


def _within(path: Path, root: Path) -> bool:
    """Whether *path* is *root* or below it once symbolic links are followed."""
    try:
        _resolved(path).relative_to(_resolved(root))
    except ValueError:
        return False
    return True


def _normalized(path: Path) -> Path:
    return Path(os.path.normpath(str(path.absolute())))


def _inside(reference: str, base: Path, source_dir: Path) -> Optional[tuple[Path, Path]]:
    """``(file, path relative to source_dir)`` for a file reference that stays inside *source_dir*.

    A relative *reference* is read from *base*. Backslashes count as
    separators. ``None`` for a reference that leaves the folder: an absolute
    path elsewhere, ``..`` past the folder, a symbolic link out of it, a
    Windows drive path on another system or a drive-relative one (``D:x.png``).
    """
    text = reference.strip().strip('"').replace("\\", "/")
    if not text or (os.name != "nt" and PureWindowsPath(text).drive):
        return None
    candidate = Path(text)
    if candidate.drive and not candidate.root:
        return None
    root = _resolved(source_dir)
    if candidate.is_absolute():
        source = _resolved(candidate)
        try:
            relative = source.relative_to(root)
        except ValueError:
            return None
    else:
        source = _normalized(base / candidate)
        try:
            relative = source.relative_to(_normalized(source_dir))
        except ValueError:
            return None
        if not _within(source, root):
            return None
    if not relative.parts or ".." in relative.parts:
        return None
    return source, relative


@dataclass
class _ObjFiles:
    #: ``(file, path relative to the model's folder)`` to copy.
    files: list[tuple[Path, Path]] = field(default_factory=list)
    #: Relative names the OBJ or its MTL use that cannot be kept with the copy.
    missing: list[str] = field(default_factory=list)
    #: Per MTL (relative path in the copy): written map name -> name that works in the copy.
    rewrites: dict[Path, dict[str, str]] = field(default_factory=dict)


def _mtl_libraries(model: Path) -> list[str]:
    libraries: list[str] = []
    try:
        with model.open("r", encoding="utf-8", errors="surrogateescape") as stream:
            for line in stream:
                parts = line.split(None, 1)
                if len(parts) != 2 or parts[0] != "mtllib":
                    continue
                rest = parts[1].strip()
                # One name with spaces, else several names.
                whole = _inside(rest, model.parent, model.parent)
                libraries.extend([rest] if whole and whole[0].is_file() else rest.split())
                if len(libraries) >= MAX_MTL_LIBRARIES:
                    break
    except OSError:
        pass
    return libraries[:MAX_MTL_LIBRARIES]


def _obj_references(model: Path) -> _ObjFiles:
    """The MTL libraries an OBJ names and the pictures they name, inside the model's folder.

    Nothing outside that folder is opened: a library or map that leaves it, or
    a library that is not ``.mtl`` or a map that is not a picture, is skipped.
    A map name is read from the MTL's own folder, then from the OBJ's.
    Cinema 4D's OBJ importer reads map names from the OBJ's folder, so a map
    of an MTL in a subfolder is rewritten relative to the OBJ's folder.
    """
    source_dir = model.parent
    found = _ObjFiles()

    def note_missing(name: str) -> None:
        if name not in found.missing:
            found.missing.append(name)

    for library in _mtl_libraries(model):
        place = _inside(library, source_dir, source_dir)
        # The copied OBJ keeps its mtllib lines, so only a relative library works from the copy.
        absolute = Path(library.replace("\\", "/")).is_absolute() or bool(
            PureWindowsPath(library).drive
        )
        if (
            absolute
            or place is None
            or place[1].suffix.lower() != ".mtl"
            or not place[0].is_file()
        ):
            # An absolute library outside the download folder still works once it is gone.
            if not absolute or place is not None:
                note_missing(library)
            continue
        mtl, mtl_relative = place
        found.files.append(place)
        try:
            if mtl.stat().st_size > MAX_MTL_BYTES:
                continue
            # The same decoding as _rewrite_mtl, so the names match in the copy.
            text = mtl.read_text(encoding="utf-8", errors="surrogateescape")
        except OSError:
            continue
        rewrites: dict[str, str] = {}
        for line in text.splitlines():
            match = _MTL_MAP.match(line)
            if not match:
                continue
            name = match.group(2).strip().strip('"')
            texture = _inside(name, mtl.parent, source_dir)
            if (texture is None or not texture[0].is_file()) and mtl.parent != source_dir:
                texture = _inside(name, source_dir, source_dir) or texture
            absolute = Path(name.replace("\\", "/")).is_absolute()
            if texture is None or texture[1].suffix.lower() not in TEXTURE_EXTENSIONS:
                # An absolute path elsewhere still works once the download is gone.
                if not absolute or texture is not None:
                    note_missing(name)
                continue
            if not texture[0].is_file():
                note_missing(name)
                continue
            found.files.append(texture)
            usable = texture[1].as_posix()
            if usable != name:
                rewrites[name] = usable
        if rewrites:
            found.rewrites[mtl_relative] = rewrites
    return found


def _rewrite_mtl(copied: Path, rewrites: Mapping[str, str]) -> None:
    """Point the copied MTL's maps at the copied pictures, from the OBJ's folder."""
    try:
        # Bytes that are not UTF-8 (a Latin-1 material name) go back out unchanged.
        text = copied.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return
    changed = False
    lines = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        match = _MTL_MAP.match(body)
        if match:
            usable = rewrites.get(match.group(2).strip().strip('"'))
            if usable is not None:
                line = match.group(1) + usable + line[len(body) :]
                changed = True
        lines.append(line)
    if changed:
        copied.write_text("".join(lines), encoding="utf-8", errors="surrogateescape")


def persist_sources(
    model: Path,
    textures: Mapping[str, str],
    root: Path,
    asset_id: str,
) -> PersistedSources:
    """Copy the model and the files it needs into a new folder under *root*.

    A copy that fails part of the way removes the folder again.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    folder = root / ("%s-%s-%s" % (_slug(asset_id), stamp, uuid.uuid4().hex[:6]))
    folder.mkdir(parents=True)
    try:
        return _persist_into(folder, model, textures, root)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def _persist_into(
    folder: Path, model: Path, textures: Mapping[str, str], root: Path
) -> PersistedSources:
    source_dir = model.parent
    persisted = PersistedSources(folder=folder, model=folder / model.name)
    source_root = _resolved(source_dir)

    planned: dict[Path, Path] = {}
    # Case-folded name in the copy -> the file bound for it.
    used: dict[str, Path] = {}

    def plan(source: Path, relative: Path) -> Optional[Path]:
        """Book *relative* in the copy for *source*; the name it has there, or ``None``."""
        key = _normalized(source)
        if key in planned:
            return planned[key]
        if relative.is_absolute() or relative.drive or ".." in relative.parts:
            return None
        if not _within(folder / relative, folder):
            return None
        name = relative.as_posix().casefold()
        if name in used:
            # The same file reached another way keeps its place; another file
            # never overwrites it.
            return relative if used[name] == _resolved(source) else None
        planned[key] = relative
        used[name] = _resolved(source)
        return relative

    def plan_unique(source: Path, relative: Path) -> Optional[Path]:
        for index in range(1, 100):
            name = relative if index == 1 else relative.with_name(
                "%s_%d%s" % (relative.stem, index, relative.suffix)
            )
            booked = plan(source, name)
            if booked is not None:
                return booked
        return None

    plan(model, Path(model.name))

    inside: list[tuple[str, Path, Path]] = []
    outside: list[tuple[str, Path]] = []
    for channel, value in list(textures.items())[:MAX_EXTRA_TEXTURES]:
        source = Path(value)
        if (
            not source.is_absolute()
            or source.suffix.lower() not in TEXTURE_EXTENSIONS
            or not source.is_file()
        ):
            persisted.warnings.append(
                ImportWarning(
                    code=ImportWarningCode.MISSING_TEXTURES,
                    message="The %s texture is not a picture file and was skipped" % channel,
                )
            )
            continue
        resolved = _resolved(source)
        try:
            inside.append((channel, source, resolved.relative_to(source_root)))
        except ValueError:
            outside.append((channel, source))

    extras: list[tuple[Path, Path]] = []
    entries: list[Path] = []
    if model.suffix.lower() != ".glb":
        try:
            entries = sorted(source_dir.iterdir())
        except OSError:
            entries = []
    for entry in entries:
        if entry.is_symlink() or entry == model or _within(entry, root):
            continue
        if entry.is_file() and entry.suffix.lower() in SIDECAR_EXTENSIONS:
            extras.append((entry, Path(entry.name)))
        elif entry.is_dir() and (
            entry.name.lower() in TEXTURE_FOLDERS
            or entry.name.lower() == model.stem.lower() + ".fbm"
        ):
            for item in sorted(entry.rglob("*")):
                if (
                    item.suffix.lower() in SIDECAR_EXTENSIONS
                    and item.is_file()
                    and not item.is_symlink()
                    and _within(item, source_root)
                    and not _within(item, root)
                ):
                    extras.append((item, item.relative_to(source_dir)))
    references = _obj_references(model) if model.suffix.lower() == ".obj" else _ObjFiles()
    extras.extend(references.files)
    missing = list(references.missing)

    for channel, source, relative in inside:
        booked = plan(source, relative)
        if booked is not None:
            persisted.textures[channel] = folder / booked

    total = sum(source.stat().st_size for source in planned)
    limited = False
    for source, relative in extras:
        if _normalized(source) in planned:
            continue
        size = source.stat().st_size
        if len(planned) >= MAX_COPY_FILES or total + size > MAX_COPY_BYTES:
            limited = True
            continue
        if plan(source, relative) is not None:
            total += size
        elif relative.as_posix() not in missing:
            missing.append(relative.as_posix())

    for channel, source in outside:
        booked = plan_unique(source, Path("textures") / ("%s_%s" % (_slug(channel), source.name)))
        if booked is not None:
            persisted.textures[channel] = folder / booked

    if limited:
        persisted.warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message=(
                    "Only the first %d files beside the model were kept; textures beyond that "
                    "may be missing once the source folder is gone" % MAX_COPY_FILES
                ),
            )
        )
    if missing:
        shown = ", ".join(Path(name.replace("\\", "/")).name for name in missing[:5])
        persisted.warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message="%d file(s) the model names were not kept with it: %s"
                % (len(missing), shown),
            )
        )

    for source, relative in planned.items():
        target = folder / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(source), str(target))
        rewrites = references.rewrites.get(relative)
        if rewrites:
            _rewrite_mtl(target, rewrites)
        persisted.files.append(target)
    return persisted


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------


def _unapplied(placement: Any, target_collection: Any, skip_existing: Any) -> list[ImportWarning]:
    hints = (
        ("placement", placement, "the model keeps the position its file gives it"),
        ("target_collection", target_collection, "the model is added at the top of the scene"),
        ("skip_existing", skip_existing, "the model is imported again"),
    )
    return [
        ImportWarning(
            code=ImportWarningCode.UNSUPPORTED_FEATURE,
            message="%s was ignored: %s" % (name, reason),
        )
        for name, given, reason in hints
        if given
    ]


def _settings_warnings(restored: Any) -> list[ImportWarning]:
    warnings = []
    for item in restored if isinstance(restored, list) else []:
        if not isinstance(item, Mapping):
            continue
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNSUPPORTED_FEATURE,
                message="The importer changed the document's %s (%s); it was set back to %s"
                % (item.get("setting"), item.get("importer_set"), item.get("kept")),
            )
        )
    return warnings


def _texture_warnings(
    result: Mapping[str, Any], source_dir: Path, kept: Path
) -> list[ImportWarning]:
    warnings = []
    missing = [
        str(item.get("file"))
        for item in result.get("missing_textures") or []
        if isinstance(item, Mapping)
    ]
    if missing:
        shown = ", ".join(Path(name).name for name in missing[:5])
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message="Cinema 4D cannot find %d texture file(s): %s" % (len(missing), shown),
            )
        )
    outside = [
        str(item.get("resolved"))
        for item in result.get("textures") or []
        if isinstance(item, Mapping)
        and item.get("resolved")
        and "://" not in str(item["resolved"])
        and _within(Path(str(item["resolved"])), source_dir)
        and not _within(Path(str(item["resolved"])), kept)
    ]
    if outside:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message="%d texture(s) still point at the download folder and will be missing "
                "once it is removed" % len(outside),
            )
        )
    return warnings


def _failure(
    code: str,
    message: str,
    prompt: str = "",
    warnings: Optional[list[ImportWarning]] = None,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    result = ImportToSceneResult(
        success=False, warnings=list(warnings or []), error_message=message, extra=extra or {}
    )
    return skill_error(message, code, prompt=prompt or None, **result.to_dict())


def import_model(
    transport: SceneTransport,
    descriptor: Any = None,
    material_mode: Optional[str] = MaterialMode.AS_AUTHORED,
    placement: Any = None,
    target_collection: Any = None,
    skip_existing: Any = False,
    extra: Any = None,
    environ: Optional[Mapping[str, str]] = None,
    host_health: Optional[Mapping[str, Any]] = None,
    deadline: Optional[float] = None,
    **_ignored: Any,
) -> dict[str, Any]:
    """Run one standard import against *transport* and return the tool's result.

    *host_health* is a ``bridge.health`` answer the caller already has.
    *deadline* (``time.monotonic()``) is when the whole call must be answered,
    by default ``IMPORT_BUDGET_SECS`` from now; Cinema 4D gets what is left of
    it for the merge.
    """
    if deadline is None:
        deadline = time.monotonic() + IMPORT_BUDGET_SECS
    warnings = _unapplied(placement, target_collection, skip_existing)
    try:
        parsed = _parse_descriptor(descriptor)
        variant, fmt = pick_variant(list(parsed.variants))
        model = _model_file(variant)
        mode = material_mode or MaterialMode.AS_AUTHORED
        if mode not in (MaterialMode.AS_AUTHORED, MaterialMode.DEFAULT_GRAY, MaterialMode.SKIP):
            raise ImportRefused("invalid_material_mode", "Unknown material_mode: %s" % mode)
    except ImportRefused as exc:
        return _failure(exc.code, exc.message, exc.prompt, warnings)

    try:
        document = (host_health or transport.health()).get("document")
    except TransportError as exc:
        return _failure(
            "host_unavailable",
            "Cinema 4D is not reachable: %s" % exc,
            "Check that Cinema 4D is running with the Meshy DCC plugin loaded.",
            warnings,
        )
    if not document:
        return _failure("no_document", "Cinema 4D has no active document", "", warnings)

    try:
        root, stored_in, where_warnings = destination_root(document, environ)
        textures = _texture_paths(parsed.extra or {})
        persisted = persist_sources(model, textures, root, parsed.asset_id)
    except OSError as exc:
        return _failure(
            "copy_failed",
            "Could not keep a copy of the model for the scene: %s" % exc,
            "Free disk space or save the document in a writable folder, then import again.",
            warnings,
        )
    warnings.extend(where_warnings)
    warnings.extend(persisted.warnings)
    if persisted.textures:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNSUPPORTED_FEATURE,
                message="The extra textures (%s) were kept in the import folder but not assigned "
                "to materials; the materials use the textures the model file names"
                % ", ".join(sorted(persisted.textures)),
            )
        )
    details: dict[str, Any] = {
        "asset_id": parsed.asset_id,
        "format": fmt,
        "file": model.name,
        "stored_in": stored_in,
        "import_folder": str(persisted.folder),
        "copied_files": len(persisted.files),
        "transport": transport.kind,
    }

    remaining = deadline - time.monotonic()
    if remaining < MIN_MERGE_SECS:
        shutil.rmtree(persisted.folder, ignore_errors=True)
        details.pop("import_folder")
        return _failure(
            "timeout",
            "The import ran out of time before Cinema 4D could merge %s" % model.name,
            "Import again; if the model is very large, save the document on a faster disk.",
            warnings,
            details,
        )
    try:
        result = transport.import_file(
            str(persisted.model), materials=mode == MaterialMode.AS_AUTHORED, timeout=remaining
        )
    except TransportError as exc:
        if not exc.outcome_unknown:
            shutil.rmtree(persisted.folder, ignore_errors=True)
            details.pop("import_folder")
        message = "Cinema 4D did not import %s: %s" % (model.name, exc)
        if exc.outcome_unknown:
            message += (
                ". The import may still finish in Cinema 4D; check the scene before importing "
                "again"
            )
        return _failure(
            exc.code if exc.code != "host_error" else "import_failed",
            message,
            "Check the Cinema 4D console, then import again.",
            warnings + _settings_warnings(exc.data.get("restored_settings")),
            details,
        )

    objects = [item for item in result.get("objects") or [] if isinstance(item, Mapping)]
    nodes = [
        str(item.get("name") or "").strip() or str(item.get("type") or "Object")
        for item in objects
    ]
    warnings.extend(_settings_warnings(result.get("restored_settings")))
    warnings.extend(_texture_warnings(result, model.parent, root))
    details.update(
        {
            "objects": objects,
            "materials": list(result.get("materials") or []),
            "layers": list(result.get("layers") or []),
            "undo_step": bool(result.get("undo_step")),
            "merge_secs": result.get("merge_secs"),
            "document": result.get("document"),
        }
    )
    failed = result.get("merged") is False
    if failed or not nodes:
        # The plugin takes a failed or empty merge back out; keep the copy only
        # when another transport says it left something that may use it.
        if not objects and not details["materials"] and not details["layers"]:
            shutil.rmtree(persisted.folder, ignore_errors=True)
            details.pop("import_folder")
        if failed:
            return _failure(
                "merge_failed",
                "Cinema 4D could not merge %s" % model.name,
                "Check the Cinema 4D console and the scene, then import again.",
                warnings,
                details,
            )
        return _failure(
            "nothing_imported",
            "Cinema 4D merged %s but no object was added to the scene" % model.name,
            "Check that the file holds geometry Cinema 4D can read.",
            warnings,
            details,
        )
    imported = ImportToSceneResult(
        success=True, imported_nodes=nodes, warnings=warnings, extra=details
    )
    return skill_success(
        "Imported %s into Cinema 4D: %s" % (model.name, ", ".join(nodes[:10])),
        prompt="Use cinema4d_scene__get_scene to read the scene back.",
        **imported.to_dict(),
    )
