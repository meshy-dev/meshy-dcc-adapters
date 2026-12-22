"""The standard scene import request for ``sketchup_session__import_model``.

A caller that sends an ``ImportToSceneRequest`` (``descriptor`` with file
variants, ``material_mode``, ``placement``, ``extra`` ...) gets a GLB or text
USDZ imported into the active model and placed, and an ``ImportToSceneResult``
back: ``success``, the names of what was placed in ``imported_nodes`` and
``warnings`` as ``{code, message}``. The older ``path``/``options`` call goes
to SketchUp's importer as before.

The import goes through ``DefinitionList#import`` (SketchUp 2021.1+), which
reads the whole file into the model without the interactive placement tool,
and the definition is placed at the origin. SketchUp keeps the geometry and
the images in the model, so the model does not need the file afterwards, and
a definition whose name is taken gets a numbered one. Each placed component is
then named after ``descriptor.extra.display_name`` (else ``asset_id``), with a
number added when another component at the top of the model has that name.
Nothing model-wide (units, animation, styles) is changed.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional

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

from .bridge import BridgeError, get_bridge
from .meshy_import import MESHY_FORMATS, check_model_file
from .skill_tools import ToolInputError
from .write_contract import WriteVerificationError, require_verification

STANDARD_KEYS = (
    "descriptor",
    "material_mode",
    "placement",
    "target_collection",
    "skip_existing",
    "extra",
)
LEGACY_KEYS = ("path", "options")
# The Ruby command that imports a GLB or USDZ as a definition and places it.
IMPORT_METHOD = "meshy.import_model"
RENAME_METHOD = "entity.rename"
LIST_METHOD = "model.list_entities"
ERASE_METHOD = "entity.erase"


def is_standard_request(arguments: Dict[str, Any]) -> bool:
    return any(key in arguments for key in STANDARD_KEYS)


def _exception_name(exc: BaseException) -> str:
    """The class name of *exc*; a lower-case one gets its module: struct.error is StructError."""
    kind = type(exc)
    if kind.__module__ in ("struct", "zlib", "socket") and kind.__name__.islower():
        return kind.__module__.capitalize() + kind.__name__.capitalize()
    return kind.__name__


def _failed(
    message: str,
    error: str,
    warnings: Optional[List[ImportWarning]] = None,
    *,
    exc: Optional[Exception] = None,
    **context: Any,
):
    result = ImportToSceneResult(
        success=False, warnings=list(warnings or []), error_message=message
    )
    name = _exception_name(exc) if exc is not None else ""
    meta = {"dcc.error": {"type": name}} if re.fullmatch(r"[A-Z][A-Za-z0-9_]{1,47}", name) else None
    if not isinstance(error, str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,47}", error):
        error = "import_failed"
    return skill_error(message, error, _meta=meta, **context, **result.to_dict())


def _importable(variant: AssetFileVariant) -> bool:
    suffix = Path(variant.local_path).suffix.lower()
    return suffix in MESHY_FORMATS and variant.format.lower() in ("unknown", suffix.lstrip("."))


def _pick_variant(variants: List[AssetFileVariant]) -> Optional[AssetFileVariant]:
    """The preferred importable variant, else the first importable one."""
    for variant in variants:
        if variant.preferred and _importable(variant):
            return variant
    return next((variant for variant in variants if _importable(variant)), None)


def _unapplied(
    material_mode: Any,
    placement: Any,
    target_collection: Any,
    skip_existing: Any,
    extra: Dict[str, Any],
    textures: Any,
) -> List[ImportWarning]:
    """Warnings for request options SketchUp does not apply."""
    hints = {
        "material_mode": (
            material_mode not in (None, MaterialMode.AS_AUTHORED),
            "SketchUp keeps the materials in the file",
        ),
        "descriptor.extra.textures": (bool(textures), "SketchUp keeps the materials in the file"),
        "placement": (bool(placement), "the model is placed at the origin"),
        "target_collection": (
            bool(target_collection),
            "the model goes to the root of the active model",
        ),
        "skip_existing": (
            bool(skip_existing),
            "SketchUp cannot tell whether the asset is already in the model",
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
                message="SketchUp imports the geometry without its animation",
            )
        )
    return warnings


def _node_names(readback: Any) -> List[str]:
    """What was placed: each entity's name, else its definition's, else its type and id."""
    entities = readback.get("entities") if isinstance(readback, dict) else None
    names = []
    for entity in entities or []:
        if not isinstance(entity, dict):
            continue
        name = entity.get("name") or entity.get("definition_name")
        if not name:
            name = f"{entity.get('type') or 'Entity'} {entity.get('persistent_id')}"
        names.append(str(name))
    return names


def _taken_names(bridge: Any, own: set) -> Optional[set]:
    """Names of the other components at the top of the model (not the ids in *own*),
    or None when they cannot all be read."""
    try:
        listing = bridge.call(LIST_METHOD, kind="ComponentInstance", limit=500)
    except BridgeError:
        return None
    if not isinstance(listing, dict) or listing.get("truncated"):
        return None
    return {
        str(entity.get("name"))
        for entity in listing.get("entities") or []
        if isinstance(entity, dict)
        and entity.get("name")
        and entity.get("persistent_id") not in own
    }


def _name_placed(
    bridge: Any, readback: Any, label: str, model_ref: Any, warnings: List[ImportWarning]
) -> None:
    """Name each placed component *label*, numbered when the name is taken; update *readback*.

    *model_ref* names the model the import went into; SketchUp refuses the rename while
    another model window is focused.
    """
    entities = readback.get("entities") if isinstance(readback, dict) else None
    placed = [
        entity
        for entity in entities or []
        if isinstance(entity, dict)
        and entity.get("type") == "ComponentInstance"
        and isinstance(entity.get("persistent_id"), int)
    ]
    if not placed or not label:
        return
    taken = _taken_names(bridge, {entity["persistent_id"] for entity in placed})
    for entity in placed:
        if taken is None:
            # The other names are unknown; the id keeps this one apart.
            name = f"{label}_{entity['persistent_id']}"
        else:
            name, number = label, 1
            while name in taken:
                number += 1
                name = f"{label}_{number}"
        try:
            renamed = bridge.call(
                RENAME_METHOD, entity_id=entity["persistent_id"], name=name, model_ref=model_ref
            )
            require_verification(RENAME_METHOD, renamed)
        except (BridgeError, WriteVerificationError) as exc:
            warnings.append(
                ImportWarning(
                    code=ImportWarningCode.UNKNOWN,
                    message=f"The placed component could not be named {name}: {exc}",
                )
            )
            continue
        entity["name"] = name
        if taken is not None:
            taken.add(name)


def _empty(readback: Any) -> bool:
    """Whether what was placed has no faces and no edges (all of it was read)."""
    if not isinstance(readback, dict) or readback.get("truncated"):
        return False
    counts = (readback.get("face_count"), readback.get("edge_count"))
    return all(isinstance(count, int) and not isinstance(count, bool) for count in counts) and (
        counts == (0, 0)
    )


def _remove_empty(bridge: Any, readback: Dict[str, Any], model_ref: Any, file_name: str) -> str:
    """Erase the empty components just placed (in the model *model_ref* names); the failure
    message says what is left."""
    ids = [
        entity["persistent_id"]
        for entity in readback.get("entities") or []
        if isinstance(entity, dict) and isinstance(entity.get("persistent_id"), int)
    ]
    message = f"Import finished but {file_name} placed components with no faces or edges"
    try:
        erased = bridge.call(ERASE_METHOD, entity_ids=ids, model_ref=model_ref)
        require_verification(ERASE_METHOD, erased)
    except (BridgeError, WriteVerificationError) as exc:
        return f"{message}; they could not be removed ({exc}) and stay in the model."
    return f"{message}; they were removed, and the definitions they used stay in the model."


def import_to_scene(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Import the file an ImportToSceneRequest names and return an ImportToSceneResult."""
    try:
        return _import_to_scene(arguments)
    except Exception as exc:  # noqa: BLE001 - host errors outside the known failure paths
        return _failed("The model import failed unexpectedly", "import_failed", exc=exc)


def _import_to_scene(arguments: Dict[str, Any]) -> Dict[str, Any]:
    mixed = sorted(key for key in LEGACY_KEYS if key in arguments)
    if mixed:
        message = f"Pass either descriptor or {' and '.join(mixed)}, not both"
        return _failed(message, "invalid_arguments")
    descriptor = arguments.get("descriptor")
    if descriptor is None:
        return _failed("descriptor is required", "invalid_descriptor")
    try:
        desc = AssetDescriptor.from_dict(descriptor)
        desc.validate()
    except (AssetImportValidationError, AttributeError, KeyError, TypeError, ValueError) as exc:
        return _failed(f"Invalid AssetDescriptor: {exc}", "invalid_descriptor", exc=exc)
    variant = _pick_variant(list(desc.variants))
    if variant is None:
        formats = sorted({variant.format for variant in desc.variants})
        return _failed(
            f"SketchUp imports glb or text usdz, not {', '.join(formats)}",
            "unsupported_format",
        )

    extra = {} if arguments.get("extra") is None else arguments["extra"]
    if not isinstance(extra, dict):
        return _failed("extra must be an object", "invalid_arguments")
    warnings = _unapplied(
        arguments.get("material_mode"),
        arguments.get("placement"),
        arguments.get("target_collection"),
        arguments.get("skip_existing"),
        extra,
        (desc.extra or {}).get("textures"),
    )
    try:
        path = check_model_file(variant.local_path)
    except ToolInputError as exc:
        return _failed(
            exc.message,
            exc.error,
            warnings,
            possible_solutions=exc.solutions or None,
            exc=exc,
            **exc.context,
        )

    try:
        bridge = get_bridge()
    except BridgeError as exc:
        return _failed(f"SketchUp is not reachable: {exc}", "bridge_unavailable", warnings, exc=exc)
    try:
        result = bridge.call(IMPORT_METHOD, path=str(path), place=True)
        verification = require_verification(IMPORT_METHOD, result)
    except WriteVerificationError as exc:
        return _failed(
            f"SketchUp imported {path.name} but its read-back did not match ({exc}); "
            "read the model back before importing again.",
            "import_failed",
            warnings,
            exc=exc,
        )
    except BridgeError as exc:
        if exc.code is None and exc.sent is False:
            return _failed(
                f"SketchUp could not be reached to import {path.name} ({exc}); nothing was "
                "imported.",
                "bridge_unavailable",
                warnings,
                exc=exc,
            )
        if exc.code is None:
            # No answer from SketchUp: the import may have run all the same, and
            # a retry would add a second copy.
            return _failed(
                f"SketchUp did not confirm the import of {path.name} ({exc}). It may "
                "already be in the model; read the model back before importing again.",
                "outcome_unknown",
                warnings,
                exc=exc,
            )
        return _failed(f"SketchUp could not import {path.name}: {exc}", exc.code, warnings, exc=exc)

    readback = result.get("readback")
    model_ref = result.get("model_ref")
    if _node_names(readback) and _empty(readback):
        return _failed(
            _remove_empty(bridge, readback, model_ref, path.name), "nothing_imported", warnings
        )
    if _node_names(readback):
        label = str((desc.extra or {}).get("display_name") or "").strip() or desc.asset_id.strip()
        _name_placed(bridge, readback, label, model_ref, warnings)
    nodes = _node_names(readback)
    if not nodes:
        return _failed(
            f"Import finished but placed nothing from {path.name}; the component "
            "definitions and materials it loaded stay in the model.",
            "nothing_imported",
            warnings,
        )
    unplaced = result.get("unplaced_definitions") or []
    if unplaced:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNKNOWN,
                message=f"{len(unplaced)} imported definition(s) were left unplaced: "
                + ", ".join(map(str, unplaced)),
            )
        )
    details = {
        key: value
        for key, value in result.items()
        if key not in ("verification", "path", "model_ref")
    }
    outcome = ImportToSceneResult(
        success=True,
        imported_nodes=nodes,
        warnings=warnings,
        extra={"asset_id": desc.asset_id, **details},
    )
    return skill_success(
        f"Imported {', '.join(nodes)} into SketchUp.",
        prompt="Use meshy_sketchup__inspect_model to read the model back, and save it to keep it.",
        verification=verification,
        **outcome.to_dict(),
    )
