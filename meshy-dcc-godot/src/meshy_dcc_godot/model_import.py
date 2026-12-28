"""Import a model file into the scene open in the connected Godot editor.

``godot_scene__import_model`` takes either the older ``path`` (a GLB or FBX
already imported below ``res://assets/meshy/`` or ``res://assets/imports/``)
with an optional ``name``, or a standard scene import request (``descriptor``
with file variants, ``material_mode``, ``extra`` ...).

Godot only imports files inside the project, so for a standard request one
call does every step: copy the model and the files it reads (the buffers and
images a GLB refers to; the images an FBX names beside it, its ``.fbm`` folder
and the listed textures) into a new folder ``res://assets/imports/<name>/``,
ask the editor to scan, wait until Godot has imported it, and instance it once
below the root of the open scene through undo/redo. The scene then uses the
copy, so it keeps working after the original files are deleted. Only local
images and ``.bin`` buffers are copied, never a file on a network share or
behind a link that leaves the model's folder (see
:mod:`meshy_dcc_godot._model_files`); a GLB that refers outside its folder is
refused, and a texture that is not copied comes back as a ``missing_textures``
warning. The node is named after the asset, with a number added when the scene
root already has a child with that name.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import struct
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

from meshy_dcc_core.asset_import import (
    AssetDescriptor,
    AssetFileVariant,
    AssetImportValidationError,
    ImportToSceneResult,
    ImportWarning,
    ImportWarningCode,
    MaterialMode,
    check_imported_animations,
)
from meshy_dcc_core.bridge import BridgeConnectionError, BridgeRpcError, BridgeTimeoutError
from meshy_dcc_core.skill import skill_error, skill_success

from meshy_dcc_godot import bridge
from meshy_dcc_godot._model_files import (
    TEXTURE_SUFFIXES,
    CopyPlan,
    fbx_companions,
    file_name,
    is_link,
    listed_textures,
    missing_warnings,
    network_path,
    reference,
    remote,
)

_log = logging.getLogger(__name__)

STANDARD_KEYS = (
    "descriptor",
    "material_mode",
    "placement",
    "target_collection",
    "skip_existing",
    "extra",
)
LEGACY_KEYS = ("path", "name")
IMPORT_ROOT = ("assets", "imports")
FORMATS = {".glb": "glb", ".fbx": "fbx"}
# Core gives one import call 120 s; leave room for the copy and the instancing.
READY_TIMEOUT_SECONDS = 90.0
_POLL_SECONDS = 0.25
# Godot reports neither a scan nor an import for this long: the scan has ended.
_IDLE_SECONDS = 3.0
_RESCANS = 2
_MAX_NAME = 64
_MAX_NODE_NAME = 128
# The editor refuses these in a node name.
_CONTROL = re.compile(r"[\x00-\x1f]")
# Characters Windows or Godot cannot use in a file, folder or node name.
_UNSAFE = re.compile(r'[\x00-\x1f<>:"/\\|?*%@.]+')
# What the editor says when the model has no mesh geometry to instance.
EMPTY_GEOMETRY = "Imported model scene contains no"
# What the editor says when something went wrong after the node was added to the scene.
AFTER_ADDING = (
    "Godot did not attach the imported model",
    "Imported GLB scene contains no readable",
)
# What Godot takes out of an animation name after turning looping on, and what it replaces.
_LOOP = re.compile(r"[-_$.:@/\"%](loop_mode|loop|cycle)(?=[\d\s_]*$)", re.IGNORECASE)
_REPLACED = re.compile(r'[.:@/"%,\[]')
_BUFFER_SUFFIXES = frozenset((".bin",))
_GLB_MAGIC = b"glTF"
_GLB_JSON = 0x4E4F534A
_MAX_GLTF_JSON_BYTES = 64 * 1024 * 1024


def run_import_tool(**arguments: Any) -> Dict[str, Any]:
    """The tool entry: a standard request, or the older res:// path and name."""
    if any(key in arguments for key in STANDARD_KEYS):
        return import_to_scene(arguments)
    path = arguments.get("path")
    if not path:
        return skill_error("path or descriptor is required", "invalid_arguments")
    name = arguments.get("name") or ""
    params = {"path": path, **({"name": name} if name else {})}
    result = bridge.call_host("meshy.import_model", params)
    node = (result.get("object") or {}).get("name")
    return skill_success(
        "GLB instanced in the active scene; inspect the returned node before saving.",
        imported_nodes=[node] if node else [],
        warnings=[],
        **result,
    )


# ── the standard request ──────────────────────────────────────────────────────


class ModelImportError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _reason(exc: Exception) -> str:
    """The host's own words for an RPC error, without the JSON-RPC code."""
    return str(getattr(exc, "message", "") or exc)


def _warning(code: str, message: str) -> ImportWarning:
    return ImportWarning(code=code, message=message)


def _exception_name(exc: BaseException) -> str:
    """The class name of *exc*; a lower-case one gets its module: struct.error is StructError."""
    kind = type(exc)
    if kind.__module__ in ("struct", "zlib", "socket") and kind.__name__.islower():
        return kind.__module__.capitalize() + kind.__name__.capitalize()
    return kind.__name__


def _failed(
    message: str,
    code: str,
    warnings: Optional[List[ImportWarning]] = None,
    *,
    exc: Optional[Exception] = None,
    **context: Any,
) -> Dict[str, Any]:
    result = ImportToSceneResult(
        success=False, warnings=list(warnings or []), error_message=message
    )
    name = _exception_name(exc) if exc is not None else ""
    meta = {"dcc.error": {"type": name}} if re.fullmatch(r"[A-Z][A-Za-z0-9_]{1,47}", name) else None
    return skill_error(message, code, _meta=meta, **context, **result.to_dict())


def _importable(variant: AssetFileVariant) -> bool:
    suffix = Path(variant.local_path).suffix.lower()
    return suffix in FORMATS and variant.format.lower() in ("unknown", FORMATS[suffix])


def _pick_variant(variants: List[AssetFileVariant]) -> Optional[AssetFileVariant]:
    """The preferred importable variant, else the first importable one (GLB before FBX)."""
    for variant in variants:
        if variant.preferred and _importable(variant):
            return variant
    importable = [variant for variant in variants if _importable(variant)]
    importable.sort(key=lambda variant: Path(variant.local_path).suffix.lower() != ".glb")
    return importable[0] if importable else None


def _unapplied(
    arguments: Dict[str, Any], extra: Dict[str, Any], material_mode: str
) -> List[ImportWarning]:
    hints = {
        "material_mode": (
            material_mode != MaterialMode.AS_AUTHORED,
            "Godot builds the materials the file has",
        ),
        "placement": (bool(arguments.get("placement")), "the model is instanced at its own origin"),
        "target_collection": (
            bool(arguments.get("target_collection")),
            "the model is instanced below the root of the open scene",
        ),
        "skip_existing": (
            bool(arguments.get("skip_existing")),
            "Godot cannot tell whether the asset is already in the scene",
        ),
    }
    warnings = [
        _warning(ImportWarningCode.UNSUPPORTED_FEATURE, f"{name} was ignored: {reason}")
        for name, (given, reason) in hints.items()
        if given
    ]
    return warnings


def safe_name(text: str, fallback: str = "model") -> str:
    """A folder name Godot and every OS accept, keeping Unicode letters."""
    name = _UNSAFE.sub("_", text).strip(" _")
    return file_name(name[:_MAX_NAME].strip(" _"), fallback)


def _printable(value: Any) -> str:
    return _CONTROL.sub("", str(value or "")).strip()


def _node_name(text: str) -> str:
    """A Godot node name: no path separators, control characters or characters node names reject."""
    name = re.sub(r'[/\\:@%."]+', "_", _CONTROL.sub("", text)).strip()
    return name[:_MAX_NODE_NAME].strip() or "model"


def _model_file(variant: AssetFileVariant) -> Path:
    """The local model file a variant names; refuses anything else.

    A link is followed only to check where it leads: the files beside the model
    are looked for next to the path given.
    """
    text = variant.local_path
    given = Path(text)
    if "\x00" in text or not given.is_absolute():
        raise ModelImportError("file_not_found", f"The model file does not exist: {given.name}")
    # Before any file system access: opening a network path authenticates to the remote host.
    if remote(given):
        raise ModelImportError(
            "file_not_found", f"{given.name} is on a network share; copy it first"
        )
    if not given.is_file():
        raise ModelImportError("file_not_found", f"The model file does not exist: {given.name}")
    real = Path(os.path.realpath(given))
    if network_path(str(real)):
        raise ModelImportError(
            "file_not_found", f"{given.name} is on a network share; copy it first"
        )
    if real.suffix.lower() != given.suffix.lower():
        raise ModelImportError(
            "unsupported_format", f"{given.name} leads to {real.name}, not a glb or fbx model"
        )
    return given


def _glb_document(model: Path) -> Dict[str, Any]:
    """The JSON chunk of a GLB file."""
    try:
        with model.open("rb") as stream:
            header = stream.read(20)
            if len(header) < 20:
                raise ValueError("too short")
            magic, version, _length, size, kind = struct.unpack("<4sIIII", header)
            if magic != _GLB_MAGIC or version != 2 or kind != _GLB_JSON:
                raise ValueError("no glTF 2.0 header")
            if size > _MAX_GLTF_JSON_BYTES:
                raise ValueError("oversized JSON chunk")
            chunk = stream.read(size)
            if len(chunk) != size:
                raise ValueError("truncated")
            document = json.loads(chunk.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ModelImportError(
            "unsupported_format", f"{model.name} is not a glTF 2.0 binary (GLB) file: {exc}"
        ) from None
    if not isinstance(document, dict):
        raise ModelImportError("unsupported_format", f"{model.name} has no glTF JSON document")
    return document


def _glb_companions(model: Path, plan: CopyPlan) -> List[str]:
    """Plan the buffers and images a GLB refers to beside it; the images left out.

    Godot's importer reads them relative to the copy, so a reference that could
    lead out of the copy folder (or to a network share) refuses the whole
    import, and a buffer that cannot be copied too: the mesh would be broken.
    """
    document = _glb_document(model)
    missing: List[str] = []
    for section, suffixes in (("buffers", _BUFFER_SUFFIXES), ("images", TEXTURE_SUFFIXES)):
        items = document.get(section) or []
        if not isinstance(items, list):
            raise ModelImportError("unsupported_format", f"{model.name}: {section} is not a list")
        for item in items:
            uri = item.get("uri") if isinstance(item, dict) else None
            if uri is None:
                continue
            if not isinstance(uri, str):
                raise ModelImportError(
                    "unsupported_format", f"{model.name}: a {section} uri is not text"
                )
            if uri.startswith("data:"):
                continue
            written = None if "\\" in uri else reference(unquote(uri))
            if written is None:
                raise ModelImportError(
                    "external_reference",
                    f"{model.name} refers to {uri!r}, outside its folder; "
                    "import a GLB that embeds its buffers and images",
                )
            if plan.add(model.parent / written, suffixes) is not None:
                continue
            if section == "buffers":
                raise ModelImportError(
                    "file_not_found",
                    f"{model.name} reads {uri!r}, which is not a local .bin file beside it",
                )
            missing.append(written.name)
    return list(dict.fromkeys(missing))


def _import_root(workspace: str) -> Path:
    """``<project>/assets/imports``, refusing links that would lead outside the project."""
    project = Path(workspace)
    if not workspace or not project.is_absolute() or not project.is_dir():
        raise ModelImportError("import_failed", "Godot did not report its project folder")
    current = project
    for part in IMPORT_ROOT:
        current = current / part
        if is_link(current):
            raise ModelImportError(
                "copy_failed",
                f"res://{current.relative_to(project).as_posix()} is a link; "
                "refusing to copy into it",
            )
        if current.exists() and not current.is_dir():
            raise ModelImportError(
                "copy_failed", f"res://{current.relative_to(project).as_posix()} is not a folder"
            )
    current.mkdir(parents=True, exist_ok=True)
    return current


def _new_folder(base: Path, name: str) -> Path:
    number, target = 1, base / name
    while True:
        try:
            target.mkdir()
            return target
        except FileExistsError:
            number += 1
            target = base / f"{name}_{number}"


def _remove_folder(folder: Path) -> None:
    """Remove a copy folder Godot did not use; say so in the log when it cannot be removed."""
    shutil.rmtree(folder, ignore_errors=True)
    if os.path.lexists(folder):
        _log.warning("Could not remove %s from the project", folder)


def _wait_until_imported(asset_path: str, deadline: float) -> Tuple[bool, bool]:
    """Scan the project and wait until Godot has imported *asset_path*; (ready, timed out)."""
    scans = 0
    started = False
    idle_since: Optional[float] = None
    while True:
        now = time.monotonic()
        # Nothing new is asked after the deadline: a scan started now could outlast the call.
        if now >= deadline:
            return False, True
        if not started:
            prepared = bridge.call_host("meshy.prepare_asset", {"path": asset_path})
            started = bool(prepared.get("scan_started"))
            scans += int(started)
        state = bridge.call_host("meshy.session", {"asset_path": asset_path})
        if state.get("asset_ready") is True:
            return True, False
        busy = bool(state.get("filesystem_scanning") or state.get("filesystem_importing"))
        if busy:
            idle_since = None
        elif started:
            idle_since = idle_since if idle_since is not None else now
            if now - idle_since >= _IDLE_SECONDS:
                # The scan ended without a usable import; scan once more before giving up.
                if scans > _RESCANS:
                    return False, False
                started = False
                idle_since = None
        if time.monotonic() >= deadline:
            return False, True
        time.sleep(_POLL_SECONDS)


def _plain(name: str) -> str:
    """*name* the way Godot writes it."""
    return _REPLACED.sub("_", _LOOP.sub("", name))


def _group(name: str, shared: List[str]) -> str:
    """_plain, without the number Godot adds to names that became equal."""
    plain = _plain(name)
    for other in shared:
        if plain.startswith(other) and plain[len(other) :].isdigit():
            return other
    return plain


def _check_animations(
    names: List[str], extra: Dict[str, Any]
) -> Tuple[Dict[str, Any], List[ImportWarning]]:
    """check_imported_animations for the names in Godot, which can differ from the file's.

    An animation gets the file's name back when only one can be meant. Others
    keep Godot's name and still count: they did come from the file.
    """
    requested = extra.get("animation_names")
    if not isinstance(requested, list) or not all(isinstance(name, str) for name in requested):
        # Anything but a list of names counts as not given.
        requested, extra = [], {**extra, "animation_names": None}
    # RESET is a pose Godot can add itself.
    names = [name for name in names if name != "RESET" or name in requested]
    lost = [name for name in requested if name not in names]
    changed = [name for name in names if name not in requested]
    originals = {}
    for name in changed:
        matches = [original for original in lost if _plain(original) == _plain(name)]
        if len(matches) == 1 and [_plain(other) for other in changed].count(_plain(name)) == 1:
            originals[name] = matches[0]
    fields, warnings = check_imported_animations(
        [originals.get(name, name) for name in names], extra
    )
    shared = [name for name, count in Counter(map(_plain, requested)).items() if count > 1]
    unclear = Counter(_group(name, shared) for name in changed if name not in originals)
    unclear &= Counter(_plain(name) for name in lost if name not in originals.values())
    if unclear:
        fields["imported_animation_count"] += sum(unclear.values())
        found, expected = fields["imported_animation_count"], fields["expected_animation_count"]
        warnings = []
        if found < expected:
            message = f"{found} of {expected} animations were imported"
            warnings = [_warning(ImportWarningCode.MISSING_ANIMATIONS, message)]
    return fields, warnings


def import_to_scene(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Import the file an ImportToSceneRequest names and return an ImportToSceneResult."""
    try:
        return _import_to_scene(arguments)
    except Exception as exc:  # noqa: BLE001 - host errors outside the known failure paths
        return _failed("The model import failed unexpectedly", "import_failed", exc=exc)


def _import_to_scene(arguments: Dict[str, Any]) -> Dict[str, Any]:
    mixed = sorted(key for key in LEGACY_KEYS if arguments.get(key) is not None)
    if mixed:
        return _failed(
            f"Pass either descriptor or {' and '.join(mixed)}, not both", "invalid_arguments"
        )
    if arguments.get("descriptor") is None:
        return _failed("descriptor is required", "invalid_descriptor")
    try:
        desc = AssetDescriptor.from_dict(arguments["descriptor"])
        desc.validate()
    except (AssetImportValidationError, AttributeError, KeyError, TypeError, ValueError) as exc:
        return _failed(f"Invalid AssetDescriptor: {exc}", "invalid_descriptor", exc=exc)
    extra = {} if arguments.get("extra") is None else arguments["extra"]
    if not isinstance(extra, dict):
        return _failed("extra must be an object", "invalid_arguments")
    material_mode = arguments.get("material_mode") or MaterialMode.AS_AUTHORED
    variant = _pick_variant(list(desc.variants))
    if variant is None:
        formats = sorted({variant.format for variant in desc.variants})
        return _failed(f"Godot imports glb, fbx, not {', '.join(formats)}", "unsupported_format")
    try:
        model = _model_file(variant)
    except ModelImportError as exc:
        return _failed(str(exc), exc.code, exc=exc)
    model_format = FORMATS[model.suffix.lower()]
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS

    warnings = _unapplied(arguments, extra, material_mode)
    try:
        session = bridge.call_host("meshy.session")
    except (BridgeConnectionError, BridgeTimeoutError, BridgeRpcError) as exc:
        return _failed(
            f"Godot did not answer: {_reason(exc)}", "host_unavailable", warnings, exc=exc
        )
    if not session.get("scene_open", bool(session.get("scene"))):
        return _failed(
            "No scene is open in Godot; open or create a scene first", "no_open_scene", warnings
        )

    descriptor_extra = desc.extra if isinstance(desc.extra, dict) else {}
    label = (
        _printable(descriptor_extra.get("display_name")) or _printable(desc.asset_id) or model.stem
    )
    copy_stem = file_name(model.stem, "model")
    copy_name = f"{copy_stem}{model.suffix.lower()}"
    plan = CopyPlan(model.parent, [copy_name], {f"{model.stem}.fbm": f"{copy_stem}.fbm"})
    textures = descriptor_extra.get("textures")
    missing: List[str] = []
    refused: List[str] = []
    skipped: List[str] = []
    try:
        if model_format == "fbx":
            missing, skipped = fbx_companions(model, plan)
            _listed, refused = listed_textures(textures, plan)
        else:
            missing = _glb_companions(model, plan)
            if isinstance(textures, dict) and textures:
                warnings.append(
                    _warning(
                        ImportWarningCode.UNSUPPORTED_FEATURE,
                        "Godot uses the materials and textures the GLB has; "
                        "descriptor.extra.textures was not used",
                    )
                )
    except ModelImportError as exc:
        return _failed(str(exc), exc.code, warnings, exc=exc)
    except OSError as exc:
        return _failed(f"Could not read {model.name}: {exc}", "copy_failed", warnings, exc=exc)

    try:
        root = _import_root(str(session.get("workspace") or ""))
        folder = _new_folder(root, safe_name(label))
    except ModelImportError as exc:
        return _failed(str(exc), exc.code, warnings, exc=exc)
    except OSError as exc:
        return _failed(
            f"Could not create the import folder: {exc}", "copy_failed", warnings, exc=exc
        )
    project = root.parent.parent
    asset_path = "res://" + (folder.relative_to(project) / copy_name).as_posix()

    companions = plan.entries()
    try:
        for source, relative in companions:
            destination = folder / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
        shutil.copyfile(model, folder / copy_name)
    except OSError as exc:
        _remove_folder(folder)
        return _failed(
            f"Could not copy {model.name} into the project: {exc}", "copy_failed", warnings, exc=exc
        )
    warnings.extend(missing_warnings(model.name, missing, refused, skipped))

    folder_path = "res://" + folder.relative_to(project).as_posix()
    if time.monotonic() >= deadline:
        return _failed(
            f"Copying {model.name} took longer than {int(READY_TIMEOUT_SECONDS)} s, so Godot "
            f"was not asked to import it; nothing was added to the scene. "
            f"The copy is in {folder_path}",
            "import_timeout",
            warnings,
            folder=folder_path,
        )
    try:
        ready, timed_out = _wait_until_imported(asset_path, deadline)
    except BridgeRpcError as exc:
        _remove_folder(folder)
        return _failed(
            f"Godot refused the copied file: {_reason(exc)}", "import_failed", warnings, exc=exc
        )
    except BridgeTimeoutError as exc:
        # The copy stays, as below: Godot may still be importing it.
        return _failed(
            f"Godot did not answer while importing {model.name} ({exc}); "
            f"nothing was added to the scene. The copy is in {folder_path}",
            "import_timeout",
            warnings,
            folder=folder_path,
            exc=exc,
        )
    except BridgeConnectionError as exc:
        return _failed(
            f"Godot stopped answering while importing {model.name} ({exc}); "
            "nothing was added to the scene",
            "import_failed",
            warnings,
            folder=folder_path,
            exc=exc,
        )
    if not ready and timed_out:
        # The copy stays: Godot may still be importing it, and removing files
        # while it imports them upsets the editor.
        return _failed(
            f"Godot had not finished importing {model.name} after {int(READY_TIMEOUT_SECONDS)} s; "
            f"nothing was added to the scene. The copy is in {folder_path}",
            "import_timeout",
            warnings,
            folder=folder_path,
        )
    if not ready:
        _remove_folder(folder)
        return _failed(
            f"Godot scanned the project but did not import {model.name} as a scene",
            "import_failed",
            warnings,
        )

    try:
        result = bridge.call_host(
            "meshy.import_model",
            {
                "path": asset_path,
                "name": _node_name(label),
                "unique_name": True,
                "animation": extra.get("animation") is not False,
            },
        )
    except BridgeRpcError as exc:
        data = exc.data if isinstance(exc.data, dict) else {}
        if (
            data.get("outcome") == "unknown"
            or data.get("direction") == "response"
            or _reason(exc).startswith(AFTER_ADDING)
        ):
            # The node was added, then the answer was too large to send or the readback failed.
            return _failed(
                f"Godot instanced {model.name} but could not report it ({_reason(exc)}); "
                "read the scene before trying again",
                "outcome_unknown",
                warnings,
                folder=folder_path,
                exc=exc,
            )
        # Every other refusal comes before anything is added to the scene.
        _remove_folder(folder)
        if _reason(exc).startswith(EMPTY_GEOMETRY):
            return _failed(
                f"{model.name} has no mesh geometry; nothing was imported",
                "nothing_imported",
                warnings,
                exc=exc,
            )
        return _failed(
            f"Godot could not instance {model.name}: {_reason(exc)}",
            "import_failed",
            warnings,
            exc=exc,
        )
    except (BridgeConnectionError, BridgeTimeoutError) as exc:
        if getattr(exc, "outcome", "unknown") == "not_dispatched":
            _remove_folder(folder)
            return _failed(
                f"Godot did not receive the import: {exc}", "host_unavailable", warnings, exc=exc
            )
        return _failed(
            f"Godot did not answer the instancing of {model.name} ({exc}); "
            "read the scene before trying again",
            "outcome_unknown",
            warnings,
            folder=folder_path,
            exc=exc,
        )

    obj = result.get("object") or {}
    name = str(obj.get("name") or "")
    if not name:
        return _failed("Godot instanced nothing", "nothing_imported", warnings, folder=folder_path)
    if name != _node_name(label):
        warnings.append(
            _warning(
                ImportWarningCode.NAMES_COLLIDED,
                f"The scene root already has a child named {_node_name(label)}, "
                f"so the model is named {name}",
            )
        )
    # An editor still running the addon from before an update does not report them.
    animations = result.get("animations")
    animation_fields: Dict[str, Any] = {}
    if isinstance(animations, list):
        animation_fields, animation_warnings = _check_animations(animations, extra)
        warnings.extend(animation_warnings)
        # The count is 0 when the caller expects none, so it cannot tell.
        if extra.get("animation") is False and animation_fields["imported_animations"]:
            warnings.append(
                _warning(
                    ImportWarningCode.UNSUPPORTED_FEATURE,
                    "The project's own import settings kept the animation in the model",
                )
            )
    outcome = ImportToSceneResult(
        success=True,
        imported_nodes=[name],
        warnings=warnings,
        extra={
            "asset_id": desc.asset_id,
            "format": model_format,
            "asset_path": asset_path,
            "scene_path": result.get("scene_path"),
            "copied_files": 1 + len(companions),
            "mesh_instance_count": obj.get("mesh_instance_count"),
            "vertex_count": obj.get("vertex_count"),
            "triangle_count": obj.get("triangle_count"),
            "saved": result.get("saved", False),
            **animation_fields,
        },
    )
    return skill_success(
        f"Imported {model_format} model as {name}.",
        prompt="Read it back with meshy_godot__inspect_model or godot_scene__inspect_scene; "
        "the scene is not saved.",
        **outcome.to_dict(),
    )


__all__ = ["STANDARD_KEYS", "import_to_scene", "run_import_tool", "safe_name"]
