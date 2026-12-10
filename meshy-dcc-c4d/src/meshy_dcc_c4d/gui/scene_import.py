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

What is copied: the model and every file in ``descriptor.extra.textures``; for
FBX and OBJ also the texture and material files beside the model (and in a
``textures``/``tex``/``images``/``maps``/``<name>.fbm`` folder next to it) and
the files an OBJ's MTL names. A GLB carries its own textures. Earlier copies
under the destination folder are never copied again.
Cinema 4D then merges the copy, so nothing in the scene points into the
download folder.
"""

from __future__ import annotations

import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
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
SIDECAR_EXTENSIONS = {
    ".bmp",
    ".dds",
    ".exr",
    ".gif",
    ".hdr",
    ".jpeg",
    ".jpg",
    ".mtl",
    ".png",
    ".psd",
    ".tga",
    ".tif",
    ".tiff",
    ".webp",
}
TEXTURE_FOLDERS = {"images", "maps", "tex", "texture", "textures"}
MAX_COPY_FILES = 512
MAX_COPY_BYTES = 4 * 1024**3
IMPORT_DIR_ENV = "MESHY_DCC_C4D_IMPORT_DIR"
DOCUMENT_SUBFOLDER = Path("tex") / "meshy_imports"
UNSAVED_DOCUMENT = "unsaved_document"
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
        code=UNSAVED_DOCUMENT,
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


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _obj_references(model: Path) -> list[str]:
    """Files an OBJ's MTL libraries name (relative entries only)."""
    names: list[str] = []
    libraries: list[str] = []
    try:
        with model.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                parts = line.split(None, 1)
                if len(parts) != 2 or parts[0] != "mtllib":
                    continue
                rest = parts[1].strip()
                # One name with spaces, else several names.
                libraries.extend([rest] if (model.parent / rest).is_file() else rest.split())
    except OSError:
        return names
    for library in libraries[:16]:
        names.append(library)
        mtl = model.parent / library
        if not mtl.is_file():
            continue
        try:
            text = mtl.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            match = _MTL_MAP.match(line)
            if match:
                names.append(match.group(2).strip().strip('"'))
    return names


def _rewrite_mtl(copied: Path, source_dir: Path) -> None:
    """Make map paths that pointed into the source folder relative to the copy."""
    try:
        text = copied.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return
    changed = False
    lines = []
    for line in text.splitlines(keepends=True):
        match = _MTL_MAP.match(line.rstrip("\r\n"))
        if match:
            target = Path(match.group(2).strip().strip('"'))
            if target.is_absolute() and _within(target, source_dir):
                ending = line[len(line.rstrip("\r\n")) :]
                line = match.group(1) + target.relative_to(source_dir).as_posix() + ending
                changed = True
        lines.append(line)
    if changed:
        copied.write_text("".join(lines), encoding="utf-8")


def persist_sources(
    model: Path,
    textures: Mapping[str, str],
    root: Path,
    asset_id: str,
) -> PersistedSources:
    """Copy the model and the files it needs into a new folder under *root*."""
    source_dir = model.parent
    stamp = time.strftime("%Y%m%d-%H%M%S")
    folder = root / ("%s-%s-%s" % (_slug(asset_id), stamp, uuid.uuid4().hex[:6]))
    folder.mkdir(parents=True)
    persisted = PersistedSources(folder=folder, model=folder / model.name)

    planned: dict[Path, Path] = {}

    def plan(source: Path, relative: Path) -> bool:
        key = source.absolute()
        if key in planned:
            return True
        if ".." in relative.parts or relative.is_absolute():
            return False
        planned[key] = relative
        return True

    plan(model, Path(model.name))
    for channel, value in textures.items():
        source = Path(value)
        if not source.is_absolute() or not source.is_file():
            persisted.warnings.append(
                ImportWarning(
                    code=ImportWarningCode.MISSING_TEXTURES,
                    message="The %s texture is not a file and was skipped" % channel,
                )
            )
            continue
        if _within(source.absolute(), source_dir.absolute()):
            relative = source.absolute().relative_to(source_dir.absolute())
        else:
            relative = Path("textures") / ("%s_%s" % (_slug(channel), source.name))
        plan(source, relative)
        persisted.textures[channel] = folder / planned[source.absolute()]

    extras: list[tuple[Path, Path]] = []
    entries: list[Path] = []
    if model.suffix.lower() != ".glb":
        try:
            entries = sorted(source_dir.iterdir())
        except OSError:
            entries = []
    kept_root = root.absolute()
    for entry in entries:
        if entry.is_symlink() or entry == model or _within(entry.absolute(), kept_root):
            continue
        if entry.is_file() and entry.suffix.lower() in SIDECAR_EXTENSIONS:
            extras.append((entry, Path(entry.name)))
        elif entry.is_dir() and (
            entry.name.lower() in TEXTURE_FOLDERS
            or entry.name.lower() == model.stem.lower() + ".fbm"
        ):
            for item in sorted(entry.rglob("*")):
                if (
                    item.is_file()
                    and not item.is_symlink()
                    and not _within(item.absolute(), kept_root)
                ):
                    extras.append((item, item.relative_to(source_dir)))
    if model.suffix.lower() == ".obj":
        for name in _obj_references(model):
            reference = Path(name)
            if reference.is_absolute():
                continue
            candidate = source_dir / reference
            if candidate.is_file() and not candidate.is_symlink():
                extras.append((candidate, reference))

    total = sum(source.stat().st_size for source in planned)
    limited = False
    for source, relative in extras:
        if source.absolute() in planned:
            continue
        size = source.stat().st_size
        if len(planned) >= MAX_COPY_FILES or total + size > MAX_COPY_BYTES:
            limited = True
            continue
        if plan(source, relative):
            total += size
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

    for source, relative in planned.items():
        target = folder / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(source), str(target))
        if target.suffix.lower() == ".mtl":
            _rewrite_mtl(target, source_dir.absolute())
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
        and _within(Path(str(item["resolved"])).absolute(), source_dir.absolute())
        and not _within(Path(str(item["resolved"])).absolute(), kept.absolute())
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
    **_ignored: Any,
) -> dict[str, Any]:
    """Run one standard import against *transport* and return the tool's result.

    *host_health* is a ``bridge.health`` answer the caller already has.
    """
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

    try:
        result = transport.import_file(
            str(persisted.model), materials=mode == MaterialMode.AS_AUTHORED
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
    nodes = [str(item.get("name") or "") for item in objects]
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
    if not nodes:
        if not details["materials"] and not details["layers"]:
            shutil.rmtree(persisted.folder, ignore_errors=True)
            details.pop("import_folder")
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
