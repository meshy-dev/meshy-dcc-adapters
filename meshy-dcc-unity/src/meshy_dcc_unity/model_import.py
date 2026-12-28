"""Import a model file into the active scene of the connected Unity Editor.

``unity_scene__import_model`` takes either the older ``path`` (an FBX or OBJ
already below ``Assets/``) with an optional keyed texture set, or a standard
scene import request (``descriptor`` with file variants, ``material_mode``,
``extra`` ...). Both end in the Editor's ``meshy.model.instantiate`` command,
which imports the model and instantiates it in the active scene with Undo.

Unity only imports files that are inside the project, so for a standard
request the model and the files it reads (an OBJ's ``.mtl`` and the images it
names, the images an FBX names beside it and its ``.fbm`` folder, the textures
in ``descriptor.extra.textures``) are first copied into a new folder
``Assets/Imports/<name>/``. The scene then uses those copies, so it keeps
working after the original files are deleted. Only local images and ``.mtl``
files are copied, never a file on a network share or behind a link that leaves
the model's folder (see :mod:`meshy_dcc_unity._model_files`); a file the model
names that is not copied comes back as a ``missing_textures`` warning. The new
GameObject is named after the asset, with a number added when a root object of
the scene already has that name.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import time
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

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

from meshy_dcc_unity import bridge
from meshy_dcc_unity._model_files import (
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
LEGACY_KEYS = ("path", "material_root", "material_textures")
IMPORT_ROOT = ("Assets", "Imports")
FORMATS = {".fbx": "fbx", ".obj": "obj"}
# The texture roles the Editor's material delivery wires into one Standard or URP Lit material.
WIRED_ROLES = ("base_color", "normal", "metallic", "roughness")
_MAX_NAME = 64
_MAX_OBJECT_NAME = 120
# The Editor refuses these in an object name; Unity would cut the name at a NUL.
_CONTROL = re.compile(r"[\x00-\x1f]")
_READY_WAIT_SECONDS = 10.0
# What the Editor says when the model has no vertices to instantiate.
EMPTY_GEOMETRY = "Imported asset contains no geometry"
# What the Editor says while it compiles, updates or plays.
EDITOR_BUSY = "Wait for the Editor to be idle in Edit Mode"
# The JSON-RPC error the Editor sends instead of an answer too large to send; the command ran.
_RESPONSE_TOO_LARGE = -32003
_MTL = frozenset((".mtl",))
_MAX_MTL_BYTES = 16 * 1024 * 1024
_OBJ_MAPS = (
    "map_ka",
    "map_kd",
    "map_ks",
    "map_ke",
    "map_ns",
    "map_d",
    "map_bump",
    "bump",
    "disp",
    "decal",
    "norm",
    "map_pr",
    "map_pm",
    "refl",
)


def run_import_tool(**arguments: Any) -> Dict[str, Any]:
    """The tool entry: a standard request, or the older path with an optional texture set."""
    if any(key in arguments for key in STANDARD_KEYS):
        return import_to_scene(arguments)
    if not arguments.get("path"):
        return skill_error("path or descriptor is required", "invalid_arguments")
    parameters = {key: arguments[key] for key in LEGACY_KEYS if arguments.get(key) is not None}
    result = bridge.call_host("meshy.model.instantiate", parameters)
    name = result.get("name")
    return skill_success(
        "Unity model instantiated.",
        imported_nodes=[name] if name else [],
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
    """The preferred importable variant, else the first importable one."""
    for variant in variants:
        if variant.preferred and _importable(variant):
            return variant
    return next((variant for variant in variants if _importable(variant)), None)


def _unapplied(arguments: Dict[str, Any], material_mode: str) -> List[ImportWarning]:
    hints = {
        f"material_mode {material_mode}": (
            material_mode != MaterialMode.AS_AUTHORED,
            "Unity keeps the materials the model file defines and applies no listed textures",
        ),
        "placement": (
            bool(arguments.get("placement")),
            "the model is instantiated at its own origin",
        ),
        "target_collection": (
            bool(arguments.get("target_collection")),
            "the model is instantiated at the root of the active scene",
        ),
        "skip_existing": (
            bool(arguments.get("skip_existing")),
            "Unity cannot tell whether the asset is already in the scene",
        ),
    }
    return [
        _warning(ImportWarningCode.UNSUPPORTED_FEATURE, f"{name} was ignored: {reason}")
        for name, (given, reason) in hints.items()
        if given
    ]


def safe_name(text: str, fallback: str = "model") -> str:
    """A folder name Unity and every OS accept, keeping Unicode letters."""
    return file_name(file_name(text, fallback)[:_MAX_NAME], fallback)


def _printable(value: Any) -> str:
    return _CONTROL.sub("", str(value or "")).strip()


def _object_name(text: str) -> str:
    name = _CONTROL.sub("", text).replace("/", "_").strip()
    return name[:_MAX_OBJECT_NAME].strip() or "model"


def _asset_path(relative: Path) -> str:
    return "/".join(relative.parts)


def _map_file(library: Path, tokens: List[str], plan: CopyPlan) -> bool:
    """Plan the image a .mtl map statement names: the rest of the line after its options.

    Options such as ``-bm 1`` or ``-o 0 0 0`` come first and a file name may
    contain spaces, so the longest tail that is a file wins.
    """
    for start in range(len(tokens)):
        written = reference(" ".join(tokens[start:]))
        if written is not None and plan.add(library.parent / written, TEXTURE_SUFFIXES):
            return True
    return False


def _obj_companions(model: Path, plan: CopyPlan) -> List[str]:
    """Plan the .mtl files an OBJ names and the images they name; the names left out."""
    folder = model.parent
    missing: List[str] = []
    libraries: List[Path] = []
    with model.open("rb") as handle:
        for raw in handle:
            words = raw.split(None, 1)
            if len(words) < 2 or words[0].lower() != b"mtllib":
                continue
            text = words[1].decode("utf-8", "replace").strip()
            whole = reference(text)
            if whole is not None and plan.add(folder / whole, _MTL):
                libraries.append(folder / whole)
                continue
            for name in text.split():
                written = reference(name)
                if written is not None and plan.add(folder / written, _MTL):
                    libraries.append(folder / written)
                else:
                    missing.append(name)
    for library in libraries:
        with library.open("rb") as handle:
            content = handle.read(_MAX_MTL_BYTES).decode("utf-8", "replace")
        for line in content.splitlines():
            parts = line.strip().split()
            if len(parts) < 2 or parts[0].lower() not in _OBJ_MAPS:
                continue
            if not _map_file(library, parts[1:], plan):
                missing.append(parts[-1])
    return list(dict.fromkeys(missing))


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
            "unsupported_format", f"{given.name} leads to {real.name}, not an fbx or obj model"
        )
    return given


def _import_root(workspace: str) -> Path:
    """``<project>/Assets/Imports``, refusing links that would lead outside the project."""
    project = Path(workspace)
    if not project.is_absolute() or not project.is_dir():
        raise ModelImportError("import_failed", "Unity did not report its project folder")
    current = project
    for part in IMPORT_ROOT:
        current = current / part
        if is_link(current):
            raise ModelImportError(
                "copy_failed",
                f"{_asset_path(current.relative_to(project))} is a link; refusing to copy into it",
            )
        if current.exists() and not current.is_dir():
            raise ModelImportError(
                "copy_failed", f"{_asset_path(current.relative_to(project))} is not a folder"
            )
    current.mkdir(parents=True, exist_ok=True)
    return current


def _new_folder(base: Path, name: str) -> Path:
    number, target = 1, base / name
    while True:
        # A dangling link still holds the name.
        if not os.path.lexists(f"{target}.meta"):
            try:
                target.mkdir()
                return target
            except FileExistsError:
                pass
        number += 1
        target = base / f"{name}_{number}"


def _remove_folder(folder: Path) -> None:
    """Remove a copy folder Unity did not use; say so in the log when it cannot be removed."""
    shutil.rmtree(folder, ignore_errors=True)
    if os.path.lexists(folder):
        _log.warning("Could not remove %s from the project", folder)
    try:
        Path(f"{folder}.meta").unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        _log.warning("Could not remove %s.meta from the project: %s", folder, exc)


def _file_record(path: Path) -> Tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def _material_request(
    textures: Dict[str, PurePosixPath],
    folder: Path,
    folder_asset: str,
    model_format: str,
    material_mode: str,
) -> Tuple[Optional[Dict[str, Any]], List[ImportWarning]]:
    """The keyed texture set for the Editor's material delivery, and why some maps stay unwired."""
    if not textures or material_mode != MaterialMode.AS_AUTHORED:
        # Another material_mode is reported once, with the other unused options.
        return None, []
    if model_format != "fbx":
        return None, [
            _warning(
                ImportWarningCode.MATERIAL_FALLBACK,
                "The textures were copied next to the OBJ; "
                "Unity's OBJ importer builds materials from its .mtl",
            )
        ]
    usable = {
        role: relative
        for role, relative in textures.items()
        if role in WIRED_ROLES and relative.suffix.lower() == ".png"
    }
    if ("metallic" in usable) != ("roughness" in usable):
        usable.pop("metallic", None)
        usable.pop("roughness", None)
    unwired = sorted(role for role in textures if role not in usable)
    warnings: List[ImportWarning] = []
    if "base_color" not in usable:
        return None, [
            _warning(
                ImportWarningCode.MATERIAL_FALLBACK,
                "No PNG base_color texture was given, so Unity keeps the FBX's own materials; "
                f"these maps were copied but not wired: {', '.join(sorted(textures))}",
            )
        ]
    if unwired:
        warnings.append(
            _warning(
                ImportWarningCode.UNSUPPORTED_FEATURE,
                "Unity wires PNG base_color, normal and a metallic/roughness pair; "
                f"these maps were copied but not wired: {', '.join(unwired)}",
            )
        )
    mapping: Dict[str, Any] = {"set": 0}
    for role, relative in usable.items():
        size, sha256 = _file_record(folder / relative)
        mapping[role] = {
            "key": f"texture_0_{role}",
            "path": f"{folder_asset}/{_asset_path(relative)}",
            "bytes": size,
            "sha256": sha256,
        }
    return mapping, warnings


def _wait_until_dispatching() -> bool:
    """Wait until Unity's main thread dispatches (it does not while a new project opens, during a
    domain reload or under a modal dialog); False when it still does not after a few seconds."""
    deadline = time.monotonic() + _READY_WAIT_SECONDS
    while not bridge.is_host_dispatch_ready():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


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
        return _failed(f"Unity imports fbx, obj, not {', '.join(formats)}", "unsupported_format")
    try:
        model = _model_file(variant)
    except ModelImportError as exc:
        return _failed(str(exc), exc.code, exc=exc)
    model_format = FORMATS[model.suffix.lower()]

    warnings = _unapplied(arguments, material_mode)
    # A new project or a domain reload keeps the main thread busy for a few seconds after
    # the Editor connects; every call is refused until it dispatches.
    if not _wait_until_dispatching():
        return _failed(
            "Unity is not connected or its main thread is not dispatching; nothing was imported",
            "host_unavailable",
            warnings,
        )
    try:
        session = bridge.call_host("meshy.session")
    except (BridgeConnectionError, BridgeTimeoutError, BridgeRpcError) as exc:
        return _failed(
            f"Unity did not answer: {_reason(exc)}", "host_unavailable", warnings, exc=exc
        )
    if session.get("is_playing") or session.get("is_compiling") or session.get("is_updating"):
        return _failed(
            "Unity is compiling, updating or in Play Mode; "
            "wait for the Editor to be idle in Edit Mode",
            "editor_busy",
            warnings,
        )

    descriptor_extra = desc.extra if isinstance(desc.extra, dict) else {}
    label = (
        _printable(descriptor_extra.get("display_name")) or _printable(desc.asset_id) or model.stem
    )
    copy_stem = safe_name(model.stem)
    copy_name = f"{copy_stem}{model.suffix.lower()}"
    plan = CopyPlan(model.parent, [copy_name], {f"{model.stem}.fbm": f"{copy_stem}.fbm"})
    try:
        skipped: List[str] = []
        if model_format == "obj":
            missing = _obj_companions(model, plan)
        else:
            missing, skipped = fbx_companions(model, plan)
        textures, refused = listed_textures(descriptor_extra.get("textures"), plan)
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
    folder_asset = _asset_path(folder.relative_to(project))

    copied = plan.entries()
    try:
        for source, relative in copied:
            destination = folder / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
        shutil.copyfile(model, folder / copy_name)
        material_textures, material_warnings = _material_request(
            textures, folder, folder_asset, model_format, material_mode
        )
    except OSError as exc:
        _remove_folder(folder)
        return _failed(
            f"Could not copy {model.name} into the project: {exc}", "copy_failed", warnings, exc=exc
        )
    warnings.extend(missing_warnings(model.name, missing, refused, skipped))
    warnings.extend(material_warnings)

    parameters: Dict[str, Any] = {
        "path": f"{folder_asset}/{copy_name}",
        "name": _object_name(label),
        "companion_paths": [f"{folder_asset}/{relative}" for _source, relative in copied],
        "material_fallback": True,
        "import_animation": extra.get("animation") is not False,
    }
    if material_textures is not None:
        parameters["material_root"] = folder_asset
        parameters["material_textures"] = material_textures
    # A modal dialog may have opened while the files were copied.
    if not _wait_until_dispatching():
        _remove_folder(folder)
        return _failed(
            "Unity is not connected or its main thread is not dispatching; nothing was imported",
            "host_unavailable",
            warnings,
        )
    try:
        result = bridge.call_host("meshy.model.instantiate", parameters)
    except BridgeRpcError as exc:
        if exc.code == _RESPONSE_TOO_LARGE:
            # The Editor imported and instantiated the model, then could not send the answer.
            return _failed(
                f"Unity imported {model.name} but its answer was too large to send; "
                "inspect the scene before trying again",
                "outcome_unknown",
                warnings,
                folder=folder_asset,
                exc=exc,
            )
        # Every other refusal comes before the model is added to the scene.
        _remove_folder(folder)
        if _reason(exc).startswith(EMPTY_GEOMETRY):
            return _failed(
                f"{model.name} has no geometry; nothing was imported",
                "nothing_imported",
                warnings,
                exc=exc,
            )
        return _failed(
            f"Unity could not import {model.name}: {_reason(exc)}",
            "editor_busy" if _reason(exc).startswith(EDITOR_BUSY) else "import_failed",
            warnings,
            exc=exc,
        )
    except (BridgeConnectionError, BridgeTimeoutError) as exc:
        if getattr(exc, "outcome", "unknown") == "not_dispatched":
            _remove_folder(folder)
            return _failed(
                f"Unity did not receive the import: {exc}", "host_unavailable", warnings, exc=exc
            )
        return _failed(
            f"Unity did not answer the import of {model.name} ({exc}); "
            "inspect the scene before trying again",
            "outcome_unknown",
            warnings,
            folder=folder_asset,
            exc=exc,
        )

    name = str(result.get("name") or "")
    if not name:
        return _failed(
            "Unity instantiated nothing", "nothing_imported", warnings, folder=folder_asset
        )
    if name != parameters["name"]:
        warnings.append(
            _warning(
                ImportWarningCode.NAMES_COLLIDED,
                f"The scene already has a root object named {parameters['name']}, "
                f"so the model is named {name}",
            )
        )
    delivery = result.get("material_delivery") or {}
    if material_textures is not None and delivery.get("status") != "verified":
        warnings.append(
            _warning(
                ImportWarningCode.MATERIAL_FALLBACK,
                "Unity kept the model's own materials: "
                + str(delivery.get("reason") or "the textures could not be wired"),
            )
        )
    animations = list(result.get("animations") or [])
    if extra.get("animation") is False and animations:
        warnings.append(
            _warning(
                ImportWarningCode.UNSUPPORTED_FEATURE,
                "extra.animation false was ignored: Unity imports the animation clips the file has",
            )
        )
    names = extra.get("animation_names")
    if not isinstance(names, list) or not all(isinstance(given, str) for given in names):
        # Anything but a list of names counts as not given.
        extra = {**extra, "animation_names": None}
    animation_fields, animation_warnings = check_imported_animations(animations, extra)
    warnings.extend(animation_warnings)
    outcome = ImportToSceneResult(
        success=True,
        imported_nodes=[name],
        warnings=warnings,
        extra={
            "asset_id": desc.asset_id,
            "format": model_format,
            "folder": folder_asset,
            "copied_files": 1 + len(copied),
            "instance_id": result.get("instance_id"),
            "asset_path": result.get("path"),
            "meshes": result.get("meshes"),
            "vertices": result.get("vertices"),
            "renderers": result.get("renderers"),
            "materials": result.get("materials"),
            "animations": animations,
            "material_delivery": delivery,
            **animation_fields,
        },
    )
    return skill_success(
        f"Imported {model_format} model as {name}.",
        prompt="Read it back with unity_scene__inspect_scene or meshy_unity__inspect_object; "
        "the scene is not saved.",
        **outcome.to_dict(),
    )


__all__ = ["STANDARD_KEYS", "import_to_scene", "run_import_tool", "safe_name"]
