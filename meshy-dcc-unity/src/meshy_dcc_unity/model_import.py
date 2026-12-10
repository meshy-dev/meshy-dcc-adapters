"""Import a model file into the active scene of the connected Unity Editor.

``unity_scene__import_model`` takes either the older ``path`` (an FBX or OBJ
already below ``Assets/``) with an optional keyed texture set, or a standard
scene import request (``descriptor`` with file variants, ``material_mode``,
``extra`` ...). Both end in the Editor's ``meshy.model.instantiate`` command,
which imports the model and instantiates it in the active scene with Undo.

Unity only imports files that are inside the project, so for a standard
request the model and the files it reads (an OBJ's ``.mtl`` and the images it
names, an FBX's ``.fbm`` folder, the textures in ``descriptor.extra.textures``)
are first copied into a new folder ``Assets/Imports/<name>/``. The scene then
uses those copies, so it keeps working after the original files are deleted.
The new GameObject is named after the asset, with a number added when a root
object of the scene already has that name.
"""

from __future__ import annotations

import hashlib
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

from meshy_dcc_unity import bridge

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
_READY_WAIT_SECONDS = 10.0
# Characters Windows or Unity cannot use in a file or folder name.
_UNSAFE = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')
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
    """The preferred importable variant, else the first importable one."""
    for variant in variants:
        if variant.preferred and _importable(variant):
            return variant
    return next((variant for variant in variants if _importable(variant)), None)


def _unapplied(arguments: Dict[str, Any]) -> List[ImportWarning]:
    material_mode = arguments.get("material_mode")
    hints = {
        f"material_mode {material_mode}": (
            material_mode not in (None, MaterialMode.AS_AUTHORED),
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
    """A file or folder name Unity and every OS accept, keeping Unicode letters."""
    name = _UNSAFE.sub("_", text).strip(" .~")
    name = name[:_MAX_NAME].strip(" .~")
    return name or fallback


def _file_name(text: str, fallback: str) -> str:
    """A file name Unity and every OS accept, with its extension and full length kept."""
    name = _UNSAFE.sub("_", text).strip(" .~")
    return name or fallback


def _object_name(text: str) -> str:
    name = text.replace("/", "_").strip()
    return name[:_MAX_OBJECT_NAME].strip() or "model"


def _asset_path(relative: Path) -> str:
    return "/".join(relative.parts)


def _contained(folder: Path, target: Path) -> Optional[Path]:
    """*target* relative to *folder*, or None when it is outside."""
    try:
        return target.resolve().relative_to(folder.resolve())
    except (OSError, ValueError):
        return None


def _map_file(library: Path, tokens: List[str]) -> Optional[Path]:
    """The image a .mtl map statement names: the rest of the line after its options.

    Options such as ``-bm 1`` or ``-o 0 0 0`` come first and a file name may
    contain spaces, so the longest tail that is an existing file wins.
    """
    for start in range(len(tokens)):
        candidate = library.parent / " ".join(tokens[start:])
        if candidate.is_file():
            return candidate
    return None


def _obj_companions(model: Path) -> List[Path]:
    """The .mtl files an OBJ names and the images those materials name, inside the OBJ's folder."""
    folder = model.parent
    found: List[Path] = []
    libraries: List[Path] = []
    with model.open("rb") as handle:
        for raw in handle:
            if not raw.lstrip().lower().startswith(b"mtllib"):
                continue
            text = raw.decode("utf-8", "replace").strip()[len("mtllib") :].strip()
            whole = folder / text
            names = [text] if whole.is_file() else text.split()
            libraries.extend(folder / name for name in names)
    for library in libraries:
        if _contained(folder, library) is None or not library.is_file():
            continue
        found.append(library)
        for raw in library.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = raw.strip().split()
            if len(parts) < 2 or parts[0].lower() not in _OBJ_MAPS:
                continue
            image = _map_file(library, parts[1:])
            if image is not None and _contained(folder, image) is not None:
                found.append(image)
    return found


def _companions(model: Path, copy_stem: str) -> List[Tuple[Path, Path]]:
    """(source, path inside the copy folder) for the files the importer reads next to the model."""
    folder = model.parent
    found: Dict[Path, Path] = {}
    suffix = model.suffix.lower()
    if suffix == ".obj":
        for source in _obj_companions(model):
            relative = _contained(folder, source)
            if relative is not None:
                found[source.resolve()] = relative
    if suffix == ".fbx":
        # The FBX importer looks for embedded media in <model name>.fbm beside the model.
        fbm = folder / f"{model.stem}.fbm"
        if fbm.is_dir():
            for source in fbm.rglob("*"):
                relative = _contained(fbm, source)
                if source.is_file() and relative is not None:
                    found[source.resolve()] = Path(f"{copy_stem}.fbm") / relative
    return sorted(found.items(), key=lambda item: str(item[1]))


def _texture_files(
    textures: Any, model: Path, copy_name: str, companions: List[Tuple[Path, Path]]
) -> Dict[str, Tuple[Path, Path]]:
    """role -> (source, path in the copy folder) for the textures the request lists.

    A texture the model already brings along keeps that copy. Another file
    whose name is taken gets the role added to its name, so no copy replaces
    a file the model reads or another texture.
    """
    picked: Dict[str, Tuple[Path, Path]] = {}
    by_source: Dict[Path, Path] = dict(companions)
    taken = {copy_name.lower()} | {str(relative).lower() for relative in by_source.values()}
    if not isinstance(textures, dict):
        return picked
    for role, value in textures.items():
        if not isinstance(value, str) or not value:
            continue
        source = Path(value)
        if not source.is_absolute() or not source.is_file():
            continue
        resolved = source.resolve()
        if resolved in by_source:
            picked[str(role)] = (source, by_source[resolved])
            continue
        relative = _contained(model.parent, source) or Path(source.name)
        relative = Path(*[_file_name(part, "texture") for part in relative.parts])
        number, candidate = 1, relative
        while str(candidate).lower() in taken:
            tag = f"{role}" if number == 1 else f"{role}_{number}"
            candidate = relative.with_name(f"{relative.stem}_{tag}{relative.suffix}")
            number += 1
        taken.add(str(candidate).lower())
        by_source[resolved] = candidate
        picked[str(role)] = (source, candidate)
    return picked


def _import_root(workspace: str) -> Path:
    """``<project>/Assets/Imports``, refusing links that would lead outside the project."""
    project = Path(workspace)
    if not project.is_absolute() or not project.is_dir():
        raise _ImportError("import_failed", "Unity did not report its project folder")
    current = project
    for part in IMPORT_ROOT:
        current = current / part
        if current.is_symlink():
            raise _ImportError(
                "copy_failed",
                f"{_asset_path(current.relative_to(project))} is a link; refusing to copy into it",
            )
        if current.exists() and not current.is_dir():
            raise _ImportError(
                "copy_failed", f"{_asset_path(current.relative_to(project))} is not a folder"
            )
    current.mkdir(parents=True, exist_ok=True)
    return current


def _new_folder(base: Path, name: str) -> Path:
    number, target = 1, base / name
    while True:
        if not Path(f"{target}.meta").exists():
            try:
                target.mkdir()
                return target
            except FileExistsError:
                pass
        number += 1
        target = base / f"{name}_{number}"


def _remove_folder(folder: Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)
    try:
        Path(f"{folder}.meta").unlink()
    except OSError:
        pass


def _file_record(path: Path) -> Tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def _material_request(
    textures: Dict[str, Tuple[Path, Path]],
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
        role: entry
        for role, entry in textures.items()
        if role in WIRED_ROLES and entry[1].suffix.lower() == ".png"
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
    for role, (_source, relative) in usable.items():
        size, sha256 = _file_record(folder / relative)
        mapping[role] = {
            "key": f"texture_0_{role}",
            "path": f"{folder_asset}/{_asset_path(relative)}",
            "bytes": size,
            "sha256": sha256,
        }
    return mapping, warnings


def _wait_until_dispatching() -> bool:
    deadline = time.monotonic() + _READY_WAIT_SECONDS
    while not bridge.is_host_dispatch_ready():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def import_to_scene(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Import the file an ImportToSceneRequest names and return an ImportToSceneResult."""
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
        return _failed(f"Invalid AssetDescriptor: {exc}", "invalid_descriptor")
    extra = arguments.get("extra") or {}
    if not isinstance(extra, dict):
        return _failed("extra must be an object", "invalid_arguments")
    material_mode = arguments.get("material_mode") or MaterialMode.AS_AUTHORED
    variant = _pick_variant(list(desc.variants))
    if variant is None:
        formats = sorted({variant.format for variant in desc.variants})
        return _failed(f"Unity imports fbx, obj, not {', '.join(formats)}", "unsupported_format")
    model = Path(variant.local_path)
    if not model.is_absolute() or not model.is_file():
        return _failed(f"The model file does not exist: {model.name}", "file_not_found")
    model_format = FORMATS[model.suffix.lower()]

    warnings = _unapplied(arguments)
    try:
        session = bridge.call_host("meshy.session")
    except (BridgeConnectionError, BridgeTimeoutError, BridgeRpcError) as exc:
        return _failed(f"Unity did not answer: {_reason(exc)}", "host_unavailable", warnings)
    if session.get("is_playing") or session.get("is_compiling") or session.get("is_updating"):
        return _failed(
            "Unity is compiling, updating or in Play Mode; "
            "wait for the Editor to be idle in Edit Mode",
            "editor_busy",
            warnings,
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
    folder_asset = _asset_path(folder.relative_to(project))

    copy_stem = safe_name(model.stem)
    copy_name = f"{copy_stem}{model.suffix.lower()}"
    try:
        companions = _companions(model, copy_stem)
        textures = _texture_files((desc.extra or {}).get("textures"), model, copy_name, companions)
        copied: List[Path] = []
        for source, relative in companions + list(textures.values()):
            destination = folder / relative
            if destination.exists():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            copied.append(relative)
        shutil.copyfile(model, folder / copy_name)
        material_textures, material_warnings = _material_request(
            textures, folder, folder_asset, model_format, material_mode
        )
    except OSError as exc:
        _remove_folder(folder)
        return _failed(
            f"Could not copy {model.name} into the project: {exc}", "copy_failed", warnings
        )
    warnings.extend(material_warnings)

    parameters: Dict[str, Any] = {
        "path": f"{folder_asset}/{copy_name}",
        "name": _object_name(label),
        "companion_paths": [f"{folder_asset}/{_asset_path(path)}" for path in copied],
        "material_fallback": True,
    }
    if material_textures is not None:
        parameters["material_root"] = folder_asset
        parameters["material_textures"] = material_textures
    if not _wait_until_dispatching():
        _remove_folder(folder)
        return _failed(
            "Unity's main thread is not responding; nothing was imported",
            "host_unavailable",
            warnings,
        )
    try:
        result = bridge.call_host("meshy.model.instantiate", parameters)
    except BridgeRpcError as exc:
        _remove_folder(folder)
        return _failed(
            f"Unity could not import {model.name}: {_reason(exc)}", "import_failed", warnings
        )
    except (BridgeConnectionError, BridgeTimeoutError) as exc:
        if getattr(exc, "outcome", "unknown") == "not_dispatched":
            _remove_folder(folder)
            return _failed(f"Unity did not receive the import: {exc}", "host_unavailable", warnings)
        return _failed(
            f"Unity did not answer the import of {model.name} ({exc}); "
            "inspect the scene before trying again",
            "outcome_unknown",
            warnings,
            folder=folder_asset,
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
        },
    )
    return skill_success(
        f"Imported {model_format} model as {name}.",
        prompt="Read it back with unity_scene__inspect_scene or meshy_unity__inspect_object; "
        "the scene is not saved.",
        **outcome.to_dict(),
    )


__all__ = ["STANDARD_KEYS", "import_to_scene", "run_import_tool", "safe_name"]
