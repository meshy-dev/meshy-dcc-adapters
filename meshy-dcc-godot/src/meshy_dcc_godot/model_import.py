"""Import a model file into the scene open in the connected Godot editor.

``godot_scene__import_model`` takes either the older ``path`` (a GLB or FBX
already imported below ``res://assets/meshy/`` or ``res://assets/imports/``)
with an optional ``name``, or a standard scene import request (``descriptor``
with file variants, ``material_mode``, ``extra`` ...).

Godot only imports files inside the project, so for a standard request one
call does every step: copy the model (an FBX with its textures and ``.fbm``
folder) into a new folder ``res://assets/imports/<name>/``, ask the editor to
scan, wait until Godot has imported it, and instance it once below the root of
the open scene through undo/redo. The scene then uses the copy, so it keeps
working after the original files are deleted. The node is named after the
asset, with a number added when the scene root already has a child with that
name.
"""

from __future__ import annotations

import re
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from meshy_dcc_core.asset_import import (
    AssetDescriptor,
    AssetFileVariant,
    AssetImportValidationError,
    ImportToSceneResult,
    ImportWarning,
    ImportWarningCode,
    MaterialMode,
)
from meshy_dcc_core.bridge import BridgeConnectionError, BridgeRpcError, BridgeTimeoutError
from meshy_dcc_core.skill import skill_error, skill_success

from meshy_dcc_godot import bridge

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
# Characters Windows or Godot cannot use in a file, folder or node name.
_UNSAFE = re.compile(r'[\x00-\x1f<>:"/\\|?*%@.]+')
_UNSAFE_FILE = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')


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


class _ImportError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _reason(exc: Exception) -> str:
    """The host's own words for an RPC error, without the JSON-RPC code."""
    return str(getattr(exc, "message", "") or exc)


def _warning(code: str, message: str) -> ImportWarning:
    return ImportWarning(code=code, message=message)


def _failed(
    message: str, code: str, warnings: Optional[List[ImportWarning]] = None, **context: Any
) -> Dict[str, Any]:
    result = ImportToSceneResult(
        success=False, warnings=list(warnings or []), error_message=message
    )
    return skill_error(message, code, **context, **result.to_dict())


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


def _unapplied(arguments: Dict[str, Any], extra: Dict[str, Any]) -> List[ImportWarning]:
    material_mode = arguments.get("material_mode")
    hints = {
        "material_mode": (
            material_mode not in (None, MaterialMode.AS_AUTHORED),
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
    if extra.get("animation") is False:
        warnings.append(
            _warning(
                ImportWarningCode.UNSUPPORTED_FEATURE,
                "extra.animation false was ignored: Godot imports the animation the file has",
            )
        )
    return warnings


def safe_name(text: str, fallback: str = "model") -> str:
    """A folder name Godot and every OS accept, keeping Unicode letters."""
    name = _UNSAFE.sub("_", text).strip(" _")
    return name[:_MAX_NAME].strip(" _") or fallback


def _file_name(text: str, fallback: str) -> str:
    name = _UNSAFE_FILE.sub("_", text).strip(" .")
    return name or fallback


def _node_name(text: str) -> str:
    """A Godot node name: no path separators or the characters node names reject."""
    name = re.sub(r'[/\\:@%."]+', "_", text).strip()
    return name[:_MAX_NODE_NAME].strip() or "model"


def _contained(folder: Path, target: Path) -> Optional[Path]:
    """*target* relative to *folder*, or None when it is outside."""
    try:
        return target.resolve().relative_to(folder.resolve())
    except (OSError, ValueError):
        return None


def _fbx_files(
    model: Path, copy_stem: str, copy_name: str, textures: Any
) -> List[Tuple[Path, Path]]:
    """(source, path in the copy folder) for an FBX's .fbm media and the listed textures.

    A listed texture whose name is already taken by another file gets its role
    added to its name, so no copy replaces a file the model reads.
    """
    folder = model.parent
    found: Dict[Path, Path] = {}
    fbm = folder / f"{model.stem}.fbm"
    if fbm.is_dir():
        for source in fbm.rglob("*"):
            relative = _contained(fbm, source)
            if source.is_file() and relative is not None:
                found[source.resolve()] = Path(f"{copy_stem}.fbm") / relative
    if isinstance(textures, dict):
        taken = {copy_name.lower()} | {str(relative).lower() for relative in found.values()}
        for role, value in textures.items():
            if not isinstance(value, str) or not value:
                continue
            source = Path(value)
            if not source.is_absolute() or not source.is_file():
                continue
            if source.resolve() in found:
                continue
            # Keep the place the FBX names the texture by: beside it, or in a subfolder.
            relative = _contained(folder, source) or Path(source.name)
            relative = Path(*[_file_name(part, "texture") for part in relative.parts])
            number, candidate = 1, relative
            while str(candidate).lower() in taken:
                tag = f"{role}" if number == 1 else f"{role}_{number}"
                candidate = relative.with_name(f"{relative.stem}_{tag}{relative.suffix}")
                number += 1
            taken.add(str(candidate).lower())
            found[source.resolve()] = candidate
    return sorted(found.items(), key=lambda item: str(item[1]))


def _import_root(workspace: str) -> Path:
    """``<project>/assets/imports``, refusing links that would lead outside the project."""
    project = Path(workspace)
    if not workspace or not project.is_absolute() or not project.is_dir():
        raise _ImportError("import_failed", "Godot did not report its project folder")
    current = project
    for part in IMPORT_ROOT:
        current = current / part
        if current.is_symlink():
            raise _ImportError(
                "copy_failed",
                f"res://{current.relative_to(project).as_posix()} is a link; "
                "refusing to copy into it",
            )
        if current.exists() and not current.is_dir():
            raise _ImportError(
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


def _wait_until_imported(asset_path: str, deadline: float) -> Tuple[bool, bool]:
    """Scan the project and wait until Godot has imported *asset_path*; (ready, timed out)."""
    scans = 0
    started = False
    idle_since: Optional[float] = None
    while True:
        now = time.monotonic()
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


def import_to_scene(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Import the file an ImportToSceneRequest names and return an ImportToSceneResult."""
    mixed = sorted(key for key in LEGACY_KEYS if arguments.get(key))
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
        return _failed(f"Invalid AssetDescriptor: {exc}", "invalid_descriptor")
    extra = arguments.get("extra") or {}
    if not isinstance(extra, dict):
        return _failed("extra must be an object", "invalid_arguments")
    variant = _pick_variant(list(desc.variants))
    if variant is None:
        formats = sorted({variant.format for variant in desc.variants})
        return _failed(f"Godot imports glb, fbx, not {', '.join(formats)}", "unsupported_format")
    model = Path(variant.local_path)
    if not model.is_absolute() or not model.is_file():
        return _failed(f"The model file does not exist: {model.name}", "file_not_found")
    model_format = FORMATS[model.suffix.lower()]
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS

    warnings = _unapplied(arguments, extra)
    try:
        session = bridge.call_host("meshy.session")
    except (BridgeConnectionError, BridgeTimeoutError, BridgeRpcError) as exc:
        return _failed(f"Godot did not answer: {_reason(exc)}", "host_unavailable", warnings)
    if not session.get("scene_open", bool(session.get("scene"))):
        return _failed(
            "No scene is open in Godot; open or create a scene first", "no_open_scene", warnings
        )

    label = str((desc.extra or {}).get("display_name") or desc.asset_id or model.stem)
    try:
        root = _import_root(str(session.get("workspace") or ""))
        folder = _new_folder(root, safe_name(label))
    except _ImportError as exc:
        return _failed(str(exc), exc.code, warnings)
    except OSError as exc:
        return _failed(f"Could not create the import folder: {exc}", "copy_failed", warnings)
    project = root.parent.parent
    copy_stem = _file_name(model.stem, "model")
    copy_name = f"{copy_stem}{model.suffix.lower()}"
    asset_path = "res://" + (folder.relative_to(project) / copy_name).as_posix()

    textures = (desc.extra or {}).get("textures")
    try:
        companions: List[Tuple[Path, Path]] = []
        if model_format == "fbx":
            companions = _fbx_files(model, copy_stem, copy_name, textures)
        elif isinstance(textures, dict) and textures:
            warnings.append(
                _warning(
                    ImportWarningCode.UNSUPPORTED_FEATURE,
                    "Godot uses the materials and textures embedded in the GLB; "
                    "descriptor.extra.textures was not used",
                )
            )
        for source, relative in companions:
            destination = folder / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
        shutil.copyfile(model, folder / copy_name)
    except OSError as exc:
        shutil.rmtree(folder, ignore_errors=True)
        return _failed(
            f"Could not copy {model.name} into the project: {exc}", "copy_failed", warnings
        )

    folder_path = "res://" + folder.relative_to(project).as_posix()
    try:
        ready, timed_out = _wait_until_imported(asset_path, deadline)
    except BridgeRpcError as exc:
        shutil.rmtree(folder, ignore_errors=True)
        return _failed(f"Godot refused the copied file: {_reason(exc)}", "import_failed", warnings)
    except (BridgeConnectionError, BridgeTimeoutError) as exc:
        return _failed(
            f"Godot stopped answering while importing {model.name} ({exc}); "
            "nothing was added to the scene",
            "import_failed",
            warnings,
            folder=folder_path,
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
        shutil.rmtree(folder, ignore_errors=True)
        return _failed(
            f"Godot scanned the project but did not import {model.name} as a scene",
            "import_failed",
            warnings,
        )

    try:
        result = bridge.call_host(
            "meshy.import_model",
            {"path": asset_path, "name": _node_name(label), "unique_name": True},
        )
    except BridgeRpcError as exc:
        # The editor refuses before it adds anything to the scene, so the copy is not needed.
        shutil.rmtree(folder, ignore_errors=True)
        return _failed(
            f"Godot could not instance {model.name}: {_reason(exc)}", "import_failed", warnings
        )
    except (BridgeConnectionError, BridgeTimeoutError) as exc:
        return _failed(
            f"Godot did not answer the instancing of {model.name} ({exc}); "
            "read the scene before trying again",
            "outcome_unknown",
            warnings,
            folder=folder_path,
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
        },
    )
    return skill_success(
        f"Imported {model_format} model as {name}.",
        prompt="Read it back with meshy_godot__inspect_model or godot_scene__inspect_scene; "
        "the scene is not saved.",
        **outcome.to_dict(),
    )


__all__ = ["STANDARD_KEYS", "import_to_scene", "run_import_tool", "safe_name"]
