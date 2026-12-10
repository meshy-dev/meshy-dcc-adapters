"""Import a model file into the open TouchDesigner project.

``touchdesigner_scripting__import_model`` takes either the older ``path``,
``parent_path`` and ``name``, or a standard scene import request
(``descriptor`` with file variants, ``material_mode``, ``placement``,
``extra`` ...). Both create TouchDesigner's own importer component (glTF In,
FBX or USD COMP) and pulse Import; see :mod:`meshy_dcc_touchdesigner.meshy_ops`.

The importer components keep reading the file their ``file`` parameter names,
so for a standard request the model is first copied into a folder of the
project (``<project folder>/imports/<name>/``) together with the files it
needs: the buffers and images of a glTF, the textures the request lists and an
FBX's ``.fbm`` folder. The component reads that copy, so the project keeps
working after the original file is deleted. A component name already taken
gets a numbered one. The project's cook rate, real-time mode and root
timeline are kept; an importer that changes them is undone and reported.
"""

from __future__ import annotations

import os
import re
import shutil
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
)
from meshy_dcc_core.skill import skill_error, skill_exception, skill_success

from meshy_dcc_touchdesigner.meshy_ops import (
    DEFAULT_PARENT,
    IMPORTERS,
    MeshyModelError,
    _check_model,
    _gltf_document,
    _inspect,
    _model_file,
    _operator,
    _par,
    _pulse_import,
    _td,
    import_meshy_model,
)
from meshy_dcc_touchdesigner.operations import operator_summary

STANDARD_KEYS = ("descriptor", "material_mode", "placement", "target_collection", "skip_existing", "extra")
LEGACY_KEYS = ("path", "parent_path", "name")
IMPORT_FOLDER = "imports"
INTEGRATION_ROOT_ENV = "MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT"
_MAX_NAME = 64
# The standard request copies the model into the project before importing it.
# A loose USD layer names its sublayers and textures by relative path, which
# that copy would not carry; a USDZ package holds its own.
_STANDARD_SUFFIXES = (".glb", ".gltf", ".fbx", ".usdz")
_TIMELINE = (("project", "cookRate"), ("project", "realTime"), ("time", "rate"), ("time", "start"), ("time", "end"))


def run_import_tool(**arguments: Any) -> Dict[str, Any]:
    """The tool entry: a standard request, or the older path, parent_path and name."""
    if any(key in arguments for key in STANDARD_KEYS):
        return import_to_scene(arguments)
    if not arguments.get("path"):
        return skill_error("Model import failed.", "path or descriptor is required", code="invalid_arguments")
    try:
        result = import_meshy_model(
            arguments.get("path"),
            parent_path=arguments.get("parent_path", DEFAULT_PARENT),
            name=arguments.get("name"),
        )
    except MeshyModelError as exc:
        return skill_error("Model import failed.", str(exc), code=exc.code, possible_solutions=exc.solutions or None)
    except Exception as exc:
        return skill_exception(exc, message="Model import failed.", include_traceback=False)
    return skill_success(
        f"Imported {result['format']} model as {result['operator']['path']}.",
        imported_nodes=[result["operator"]["path"]],
        warnings=[],
        **result,
    )


# ── the standard request ──────────────────────────────────────────────────────


def _failed(message: str, code: str, warnings: Optional[List[ImportWarning]] = None, **context: Any) -> Dict[str, Any]:
    result = ImportToSceneResult(success=False, warnings=list(warnings or []), error_message=message)
    return skill_error(message, code, **context, **result.to_dict())


def _importable(variant: AssetFileVariant) -> bool:
    suffix = Path(variant.local_path).suffix.lower()
    return suffix in _STANDARD_SUFFIXES and variant.format.lower() in ("unknown", IMPORTERS[suffix][0])


def _pick_variant(variants: List[AssetFileVariant]) -> Optional[AssetFileVariant]:
    """The preferred importable variant, else the first importable one."""
    for variant in variants:
        if variant.preferred and _importable(variant):
            return variant
    return next((variant for variant in variants if _importable(variant)), None)


def _unapplied(arguments: Dict[str, Any], extra: Dict[str, Any]) -> List[ImportWarning]:
    hints = {
        "material_mode": (
            arguments.get("material_mode") not in (None, MaterialMode.AS_AUTHORED),
            "TouchDesigner builds the materials the file has",
        ),
        "placement": (bool(arguments.get("placement")), "the component is created at its default place"),
        "target_collection": (bool(arguments.get("target_collection")), f"the component is created in {DEFAULT_PARENT}"),
        "skip_existing": (
            bool(arguments.get("skip_existing")),
            "TouchDesigner cannot tell whether the asset is already in the project",
        ),
    }
    warnings = [
        ImportWarning(code=ImportWarningCode.UNSUPPORTED_FEATURE, message=f"{name} was ignored: {reason}")
        for name, (given, reason) in hints.items()
        if given
    ]
    if extra.get("animation") is False:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNSUPPORTED_FEATURE,
                message="extra.animation false was ignored: the importer reads the animation the file has",
            )
        )
    return warnings


def _component_name(text: str, taken: set) -> str:
    """A TouchDesigner operator name from *text*, numbered when it is taken."""
    base = re.sub(r"[^A-Za-z0-9_]+", "_", text).strip("_") or "model"
    if base[0].isdigit():
        base = "model_" + base
    base = base[: _MAX_NAME - 4]
    name, number = base, 1
    while name in taken:
        number += 1
        name = f"{base}_{number}"
    return name


def _project_folder() -> Tuple[Path, Optional[ImportWarning]]:
    """Where the copies go: the project's folder, else the adapter's own folder."""
    try:
        folder = str(getattr(_td().project, "folder", "") or "")
    except Exception:
        folder = ""
    if folder and os.path.isabs(folder) and os.path.isdir(folder) and os.access(folder, os.W_OK):
        return Path(folder) / IMPORT_FOLDER, None
    root = os.environ.get(INTEGRATION_ROOT_ENV, "").strip()
    fallback = (Path(root) if root else Path.home() / ".meshy-dcc" / "touchdesigner") / IMPORT_FOLDER
    return fallback, ImportWarning(
        code=ImportWarningCode.UNKNOWN,
        message="The project has no folder it can write to, so the model was copied to the "
        "TouchDesigner adapter's imports folder; save the project to keep it with the project.",
    )


def _contained(folder: Path, target: Path) -> Optional[Path]:
    """*target* relative to *folder*, or None when it is outside."""
    try:
        return target.resolve().relative_to(folder.resolve())
    except (OSError, ValueError):
        return None


def _companion_files(model: Path, textures: Any) -> List[Tuple[Path, Path]]:
    """(source, path inside the copy folder) for the files the importer reads next to the model."""
    folder = model.parent
    found: Dict[Path, Path] = {}
    suffix = model.suffix.lower()
    if suffix == ".gltf":
        document = _gltf_document(model)
        for section in ("buffers", "images"):
            for item in document.get(section) or []:
                uri = item.get("uri") if isinstance(item, dict) else None
                if isinstance(uri, str) and not uri.startswith("data:"):
                    source = folder / unquote(uri)
                    relative = _contained(folder, source)
                    if relative is not None and source.is_file():
                        found[source.resolve()] = relative
    if suffix == ".fbx":
        fbm = folder / f"{model.stem}.fbm"
        if fbm.is_dir():
            for source in fbm.rglob("*"):
                relative = _contained(folder, source)
                if source.is_file() and relative is not None:
                    found[source.resolve()] = relative
    if isinstance(textures, dict):
        taken = {str(relative).lower() for relative in found.values()} | {model.name.lower()}
        for value in textures.values():
            if not isinstance(value, str) or not value:
                continue
            source = Path(value)
            if not source.is_absolute() or not source.is_file() or source.resolve() in found:
                continue
            relative = _contained(folder, source) or Path(source.name)
            if str(relative).lower() in taken:
                # Never overwrite a file the model itself reads.
                continue
            taken.add(str(relative).lower())
            found[source.resolve()] = relative
    return sorted(found.items(), key=lambda item: str(item[1]))


def _copy_folder(base: Path, name: str) -> Path:
    number, target = 1, base / name
    while target.exists():
        number += 1
        target = base / f"{name}_{number}"
    target.mkdir(parents=True)
    return target


def _copy_model(model: Path, textures: Any, base: Path, name: str) -> Tuple[Path, Path, int]:
    """Copy the model and its companion files into a new folder; return (folder, model copy, files copied)."""
    target = _copy_folder(base, name)
    companions = _companion_files(model, textures)
    try:
        copy = target / model.name
        shutil.copy2(model, copy)
        for source, relative in companions:
            destination = target / relative
            if destination.resolve() == copy.resolve():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return target, copy, 1 + len(companions)


def _timeline_owners() -> Dict[str, Any]:
    owners: Dict[str, Any] = {}
    try:
        td = _td()
        owners["project"] = getattr(td, "project", None)
        root = td.op("/")
        owners["time"] = getattr(root, "time", None) if root is not None else None
    except Exception:
        pass
    return owners


def _timeline_snapshot(owners: Dict[str, Any]) -> Dict[Tuple[str, str], Any]:
    snapshot = {}
    for owner, attribute in _TIMELINE:
        target = owners.get(owner)
        if target is None:
            continue
        try:
            snapshot[(owner, attribute)] = getattr(target, attribute)
        except Exception:
            continue
    return snapshot


def _restore_timeline(owners: Dict[str, Any], before: Dict[Tuple[str, str], Any]) -> List[ImportWarning]:
    """Put back the cook rate, real-time mode and root timeline an importer changed."""
    changed = []
    for (owner, attribute), value in before.items():
        target = owners[owner]
        try:
            now = getattr(target, attribute)
        except Exception:
            continue
        if now == value:
            continue
        try:
            setattr(target, attribute, value)
            changed.append(f"{owner}.{attribute} {now} -> {value} (restored)")
        except Exception:
            changed.append(f"{owner}.{attribute} {value} -> {now} (could not restore)")
    if not changed:
        return []
    return [
        ImportWarning(
            code=ImportWarningCode.UNSUPPORTED_FEATURE,
            message="The importer changed project timing: " + "; ".join(changed),
        )
    ]


def import_to_scene(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Import the file an ImportToSceneRequest names and return an ImportToSceneResult."""
    mixed = sorted(key for key in LEGACY_KEYS if key in arguments)
    if mixed:
        return _failed(f"Pass either descriptor or {' and '.join(mixed)}, not both", "invalid_arguments")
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
        supported = ", ".join(sorted(IMPORTERS[suffix][0] for suffix in _STANDARD_SUFFIXES))
        return _failed(f"TouchDesigner imports {supported}, not {', '.join(formats)}", "unsupported_format")

    warnings = _unapplied(arguments, extra)
    try:
        model = _model_file(variant.local_path)
        model_format, op_type = IMPORTERS[model.suffix.lower()]
        _check_model(model)
        parent = _operator(DEFAULT_PARENT, code="parent_not_found")
        if not callable(getattr(parent, "create", None)):
            raise MeshyModelError("parent_not_found", f"{DEFAULT_PARENT} is not a component that can hold operators")
    except MeshyModelError as exc:
        return _failed(str(exc), exc.code, warnings)

    label = str((desc.extra or {}).get("display_name") or desc.asset_id or model.stem)
    name = _component_name(label, {str(getattr(child, "name", "")) for child in getattr(parent, "children", ())})
    base, folder_warning = _project_folder()
    if folder_warning is not None:
        warnings.append(folder_warning)
    try:
        folder, copy, copied = _copy_model(model, (desc.extra or {}).get("textures"), base, name)
    except (OSError, MeshyModelError) as exc:
        return _failed(f"Could not copy {model.name} into the project: {exc}", "copy_failed", warnings)

    owners = _timeline_owners()
    before = _timeline_snapshot(owners)
    comp = None
    try:
        comp = parent.create(op_type, name)
        file_parameter = _par(comp, "file")
        if file_parameter is None:
            raise MeshyModelError("importer_unavailable", f"{op_type} has no file parameter")
        file_parameter.val = str(copy)
        pulse = _pulse_import(comp)
        readback = _inspect(comp)
    except Exception as exc:
        warnings.extend(_restore_timeline(owners, before))
        if comp is not None:
            try:
                comp.destroy()
            except Exception:
                pass
        shutil.rmtree(folder, ignore_errors=True)
        code = exc.code if isinstance(exc, MeshyModelError) else "import_failed"
        return _failed(f"TouchDesigner could not import {model.name}: {exc}", code, warnings)
    warnings.extend(_restore_timeline(owners, before))

    if not readback["counts"]["meshes"]:
        try:
            comp.destroy()
        except Exception:
            pass
        shutil.rmtree(folder, ignore_errors=True)
        return _failed(f"Import finished but {op_type} built no geometry from {model.name}", "nothing_imported", warnings)
    if readback["unresolved"]:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message=f"{len(readback['unresolved'])} material map(s) did not resolve to a texture",
            )
        )
    path = str(comp.path)
    result = ImportToSceneResult(
        success=True,
        imported_nodes=[path],
        warnings=warnings,
        extra={
            "asset_id": desc.asset_id,
            "operator": operator_summary(comp),
            "file": str(copy),
            "copied_files": copied,
            "format": model_format,
            "importer": {"type": op_type, "pulse": pulse},
            "readback": readback,
        },
    )
    return skill_success(
        f"Imported {model_format} model as {path}.",
        prompt="Use touchdesigner_scripting__inspect_operator or meshy_touchdesigner__inspect_model to read it back.",
        **result.to_dict(),
    )


__all__ = ["STANDARD_KEYS", "import_to_scene", "run_import_tool"]
