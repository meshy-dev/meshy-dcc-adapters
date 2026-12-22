"""Import a GLB into the open place: the ``roblox_scene__import_model`` tool.

It takes either the older ``path``, ``name``, ``parent``, ``position`` ...
arguments, or a standard scene import request (``descriptor`` with file
variants, ``material_mode``, ``placement``, ``extra`` ...). Both decode the GLB
in the sidecar and have the Studio plugin rebuild it (see
:mod:`meshy_dcc_roblox.meshy_import`), so Studio holds everything in memory and
does not need the file afterwards.

A standard request builds the model under Workspace, named after
``descriptor.extra.display_name`` or ``asset_id`` with a number added when the
name is taken, never uploads anything, and returns an ``ImportToSceneResult``:
``success``, ``imported_nodes`` (the model's path in the place) and
``warnings`` as ``{code, message}``. Nothing place-wide is changed.
"""

from __future__ import annotations

import math
import re
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from meshy_dcc_core.asset_import import (
    AssetDescriptor,
    AssetFileVariant,
    AssetImportValidationError,
    ImportToSceneResult,
    ImportWarning,
    ImportWarningCode,
    MaterialMode,
)
from meshy_dcc_core.bridge import BridgeError, BridgeRpcError
from meshy_dcc_core.skill import skill_error, skill_success

from .bridge import call_host
from .meshy_import import MAX_FILE_BYTES, MAX_TEXTURE, STUDS_PER_METER, prepare, send

STANDARD_KEYS = (
    "descriptor",
    "material_mode",
    "placement",
    "target_collection",
    "skip_existing",
    "extra",
)
LEGACY_KEYS = (
    "path",
    "name",
    "parent",
    "position",
    "scale",
    "flip_v",
    "max_texture_size",
    "publish",
)
DEFAULT_PARENT = "Workspace"
MAX_NAME = 100
SESSION_ONLY = (
    "Model built in this Studio session only; Roblox does not save editable meshes "
    "with the place. Publish (with the user's consent) to keep it."
)
SESSION_ONLY_WARNING = (
    "The imported meshes and textures exist in this Studio session only: until they "
    "are published, they are not saved with the place (.rbxl) and are gone once the "
    "place is closed."
)
PUBLISHED = "Model built from uploaded assets; it persists with the place."
_NAME_LIMIT = 5000


def _warning(text: str) -> ImportWarning:
    """A {code, message} warning for one of the GLB reader's notes."""
    if "several materials" in text:
        code = ImportWarningCode.MATERIAL_FALLBACK
    elif "Textures were skipped" in text:
        code = ImportWarningCode.MISSING_TEXTURES
    elif "was skipped" in text:
        code = ImportWarningCode.DEGENERATE_GEOMETRY_SKIPPED
    else:
        code = ImportWarningCode.UNKNOWN
    return ImportWarning(code=code, message=text)


def _session_only() -> ImportWarning:
    """Editable meshes are not saved with the place until they are uploaded."""
    return ImportWarning(code=ImportWarningCode.UNSUPPORTED_FEATURE, message=SESSION_ONLY_WARNING)


def _build(
    path: Path,
    options: Dict[str, Any],
    *,
    scale: float,
    flip_v: bool,
    max_texture: int,
    textures: bool,
    host: Optional[Callable[[str, dict], dict]] = None,
) -> Dict[str, Any]:
    # Textures left out on purpose are neither decoded nor reported missing.
    payload = prepare(path, scale=scale, flip_v=flip_v, max_texture=max_texture, textures=textures)
    return send(host or call_host, payload, options)


def run_import_tool(**arguments: Any) -> Dict[str, Any]:
    """The tool entry: a standard request, or the older path and options."""
    if any(key in arguments for key in STANDARD_KEYS):
        return import_to_scene(arguments)
    if not arguments.get("path"):
        return skill_error("Pass path or descriptor.", "invalid_arguments")
    return import_path(**arguments)


def import_path(
    path: str,
    name: str = "",
    parent: str = DEFAULT_PARENT,
    position: Optional[list] = None,
    scale: float = STUDS_PER_METER,
    flip_v: bool = False,
    max_texture_size: int = MAX_TEXTURE,
    publish: bool = False,
    **_kwargs: Any,
) -> Dict[str, Any]:
    """The older call: build ``path`` under ``parent`` as ``name`` (default the file name).

    The result keeps its older shape (``warnings`` are the GLB reader's notes as
    text) and adds ``imported_nodes`` and ``import_warnings`` as ``{code, message}``.
    """
    source = Path(path)
    options: Dict[str, Any] = {"name": name or source.stem, "parent": parent, "publish": publish}
    if position:
        options["position"] = position
    result = _build(
        source, options, scale=scale, flip_v=flip_v, max_texture=max_texture_size, textures=True
    )
    coded = [_warning(text).to_dict() for text in result.get("warnings", [])]
    if not publish:
        coded.append(_session_only().to_dict())
    return skill_success(
        PUBLISHED if publish else SESSION_ONLY,
        **result,
        imported_nodes=[result["path"]] if result.get("path") else [],
        import_warnings=coded,
    )


# ── the standard request ──────────────────────────────────────────────────────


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
) -> Dict[str, Any]:
    result = ImportToSceneResult(
        success=False, warnings=list(warnings or []), error_message=message
    )
    name = _exception_name(exc) if exc is not None else ""
    meta = {"dcc.error": {"type": name}} if re.fullmatch(r"[A-Z][A-Za-z0-9_]{1,47}", name) else None
    return skill_error(message, code, _meta=meta, **result.to_dict())


def _importable(variant: AssetFileVariant) -> bool:
    return Path(variant.local_path).suffix.lower() == ".glb" and variant.format.lower() in (
        "glb",
        "unknown",
    )


def _pick_variant(variants: List[AssetFileVariant]) -> Optional[AssetFileVariant]:
    """The preferred GLB variant, else the first GLB variant."""
    for variant in variants:
        if variant.preferred and _importable(variant):
            return variant
    return next((variant for variant in variants if _importable(variant)), None)


def _free_name(text: str) -> str:
    """*text* as an instance name, numbered when Workspace already has a child of that name."""
    base = re.sub(r"[/\x00-\x1f]+", "_", text).strip() or "Model"
    base = base[: MAX_NAME - 6]
    tree = call_host(
        "get_scene_tree", {"root": DEFAULT_PARENT, "depth": 1, "max_nodes": _NAME_LIMIT}
    )
    if tree.get("truncated"):
        return f"{base}_{uuid.uuid4().hex[:4]}"
    taken = {str(node.get("name")) for node in tree.get("nodes") or [] if isinstance(node, dict)}
    name, number = base, 1
    while name in taken:
        number += 1
        name = f"{base}_{number}"
    return name


def _position(placement: Any, warnings: List[ImportWarning]) -> Optional[list]:
    """placement.translate in studs; the rest of placement is reported."""
    if not isinstance(placement, dict):
        return None
    ignored = [key for key in ("rotate", "scale", "parent_name") if placement.get(key) is not None]
    if ignored:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNSUPPORTED_FEATURE,
                message=f"placement {', '.join(ignored)} was ignored: "
                "only translate (in studs) is applied",
            )
        )
    translate = placement.get("translate")
    if translate is None:
        return None
    if (
        isinstance(translate, (list, tuple))
        and len(translate) == 3
        and all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            for v in translate
        )
    ):
        return [float(v) for v in translate]
    warnings.append(
        ImportWarning(
            code=ImportWarningCode.UNSUPPORTED_FEATURE,
            message="placement translate was ignored: it must be three finite numbers (studs)",
        )
    )
    return None


def _unapplied(
    arguments: Dict[str, Any], extra: Dict[str, Any], textures: Any
) -> List[ImportWarning]:
    hints = {
        "descriptor.extra.textures": (bool(textures), "the textures inside the GLB are used"),
        "target_collection": (
            bool(arguments.get("target_collection")),
            f"the model is built under {DEFAULT_PARENT}",
        ),
        "skip_existing": (
            bool(arguments.get("skip_existing")),
            "Studio cannot tell whether the asset is already in the place",
        ),
    }
    warnings = [
        ImportWarning(
            code=ImportWarningCode.UNSUPPORTED_FEATURE, message=f"{name} was ignored: {reason}"
        )
        for name, (given, reason) in hints.items()
        if given
    ]
    if extra.get("animation") is True:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.ANIMATION_STRIPPED,
                message="Studio rebuilds the meshes without their animation",
            )
        )
    return warnings


def import_to_scene(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Build the GLB an ImportToSceneRequest names and return an ImportToSceneResult."""
    try:
        return _import_to_scene(arguments)
    except Exception as exc:  # noqa: BLE001 - host errors outside the known failure paths
        return _failed("The model import failed unexpectedly", "import_failed", exc=exc)


def _import_to_scene(arguments: Dict[str, Any]) -> Dict[str, Any]:
    mixed = sorted(key for key in LEGACY_KEYS if key in arguments)
    if mixed:
        return _failed(
            f"Pass either descriptor or {', '.join(mixed)}, not both", "invalid_arguments"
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
    variant = _pick_variant(list(desc.variants))
    if variant is None:
        formats = sorted({variant.format for variant in desc.variants})
        return _failed(f"Roblox Studio imports glb, not {', '.join(formats)}", "unsupported_format")

    material_mode = arguments.get("material_mode") or MaterialMode.AS_AUTHORED
    warnings = _unapplied(arguments, extra, (desc.extra or {}).get("textures"))
    position = _position(arguments.get("placement"), warnings)
    path = Path(variant.local_path)
    finishing: List[str] = []

    def host(method: str, params: dict) -> dict:
        if method == "meshy.import_finish":
            finishing.append(str(params.get("meta", {}).get("name", "")))
        return call_host(method, params)

    try:
        if not path.is_file():
            raise ValueError(f"no file at {path}")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ValueError(f"{path.name} is larger than {MAX_FILE_BYTES // 2**20} MB")
        label = str((desc.extra or {}).get("display_name") or desc.asset_id or path.stem)
        options: Dict[str, Any] = {
            "name": _free_name(label),
            "parent": DEFAULT_PARENT,
            "publish": False,
        }
        if position is not None:
            options["position"] = position
        result = _build(
            path,
            options,
            scale=STUDS_PER_METER,
            flip_v=False,
            max_texture=MAX_TEXTURE,
            textures=material_mode == MaterialMode.AS_AUTHORED,
            host=host,
        )
    except BridgeError as exc:
        if finishing and exc.outcome == "unknown" and not isinstance(exc, BridgeRpcError):
            # Studio may have built the model before the answer was lost; a
            # retry would add a second copy under the next free name.
            return _failed(
                f"Studio did not confirm the import of {path.name} ({exc}). It may already "
                f"be in the place as {DEFAULT_PARENT}/{finishing[-1]}; read {DEFAULT_PARENT} "
                "back before importing again.",
                "outcome_unknown",
                warnings,
                exc=exc,
            )
        return _failed(
            f"Roblox Studio could not import {path.name}: {exc}", "import_failed", warnings, exc=exc
        )
    except Exception as exc:  # noqa: BLE001 - a failed import is a result, not a crash
        return _failed(
            f"Roblox Studio could not import {path.name}: {exc}", "import_failed", warnings, exc=exc
        )

    warnings.extend(_warning(text) for text in result.pop("warnings", []))
    if not result.get("mesh_parts") or not result.get("path"):
        message = f"Import finished but Studio built no MeshPart from {path.name}"
        if result.get("path"):
            try:
                call_host("delete_instance", {"path": result["path"]})
            except Exception as exc:  # noqa: BLE001 - report what is left behind
                message += f"; the empty {result['path']} could not be removed ({exc})"
        return _failed(message, "nothing_imported", warnings)
    warnings.append(_session_only())
    outcome = ImportToSceneResult(
        success=True,
        imported_nodes=[result["path"]],
        warnings=warnings,
        extra={"asset_id": desc.asset_id, **result},
    )
    return skill_success(
        f"Imported {result['path']} into the place.",
        prompt="Use roblox_scene__get_scene_tree or meshy_roblox__inspect_model to read it back; "
        "ask the user to save the place.",
        **outcome.to_dict(),
    )


__all__ = ["STANDARD_KEYS", "import_path", "import_to_scene", "run_import_tool"]
