"""Import an OBJ asset into ZBrush using the asset_import contract."""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional

from meshy_dcc_core.asset_import import (
    AssetDescriptor,
    AssetFileVariant,
    AssetFormat,
    AssetImportValidationError,
    ImportToSceneResult,
    ImportWarning,
    ImportWarningCode,
    MaterialMode,
)
from meshy_dcc_core.skill import skill_entry

from meshy_dcc_zbrush._obj_preflight import (
    obj_preflight_error,
    obj_preflight_unverifiable_error,
    scan_obj_oversized_faces,
)
from meshy_dcc_zbrush._skill_host import run_quiet_ui, subtool_name_from_path
from meshy_dcc_zbrush.api import ZBrushNotAvailableError, zb_error, zb_success
from meshy_dcc_zbrush.bridge import ZBrushBlockedError, ZBrushBridgeError

_SUPPORTED_FORMATS = {AssetFormat.OBJ, AssetFormat.UNKNOWN}


def _is_supported_variant(variant: AssetFileVariant) -> bool:
    return variant.format in _SUPPORTED_FORMATS and os.path.splitext(variant.local_path)[1].lower() == ".obj"


def _pick_variant(variants: List[AssetFileVariant]) -> Optional[AssetFileVariant]:
    """Return the preferred variant, or the first supported one, or the first available."""
    for v in variants:
        if v.preferred and _is_supported_variant(v):
            return v
    for v in variants:
        if _is_supported_variant(v):
            return v
    return variants[0] if variants else None


def _face_count(zbc: Any) -> Optional[int]:
    """Faces of the active subtool, or ``None`` when ZBrush cannot say."""
    try:
        return int(zbc.query_mesh3d(1)[0])
    except Exception:  # noqa: BLE001
        return None


def _could_be_file_faces(faces: int, preflight: Dict[str, Any]) -> bool:
    """Whether *faces* could be the OBJ's own count: every polygon, quads kept or split in two."""
    polygons = preflight.get("polygon_faces", preflight["faces_checked"])
    return faces == preflight["faces_checked"] or polygons <= faces <= polygons + preflight.get("quad_faces", 0)


def _import(zbc: Any, file_path: str) -> Dict[str, Any]:
    abs_path = os.path.abspath(file_path)
    if not os.path.isfile(abs_path):
        return {
            "success": False,
            "message": f"File does not exist: {abs_path}",
            "error": "FILE_NOT_FOUND",
            "imported_nodes": [],
        }
    # A face with more than four vertices makes ZBrush's OBJ importer raise a
    # blocking Note. While it is open the main thread holds the GIL and the
    # bridge cannot answer, so refuse before pressing Tool:Import.
    preflight = scan_obj_oversized_faces(abs_path)
    if not preflight["ok"]:
        return obj_preflight_unverifiable_error(preflight)
    if preflight["oversized"]:
        return obj_preflight_error(preflight)
    if preflight["faces_checked"] == 0:
        # Tool:Import does nothing with it and leaves the active subtool in place.
        return {
            "success": False,
            "message": f"{abs_path} has no faces to import",
            "error": "NOTHING_IMPORTED",
            "imported_nodes": [],
        }
    subtool_count_before = int(zbc.get_subtool_count())
    duplicate_failed = False
    faces_before: Optional[int] = None

    def import_obj() -> None:
        nonlocal duplicate_failed, faces_before
        if zbc.exists("Tool:SubTool:Duplicate") and zbc.is_enabled("Tool:SubTool:Duplicate"):
            zbc.press("Tool:SubTool:Duplicate")
            if int(zbc.get_subtool_count()) != subtool_count_before + 1:
                duplicate_failed = True
                return
            while zbc.exists("Tool:Geometry:Lower Res") and zbc.is_enabled("Tool:Geometry:Lower Res"):
                zbc.press("Tool:Geometry:Lower Res")
            if zbc.exists("Tool:Geometry:Del Higher") and zbc.is_enabled("Tool:Geometry:Del Higher"):
                zbc.press("Tool:Geometry:Del Higher")
        faces_before = _face_count(zbc)
        zbc.set_next_filename(abs_path)
        zbc.press("Tool:Import")

    run_quiet_ui(zbc, import_obj)
    if duplicate_failed:
        return {
            "success": False,
            "message": "ZBrush did not create an import target subtool",
            "error": "SUBTOOL_CREATE_FAILED",
            "imported_nodes": [],
        }
    subtool_count_after = int(zbc.get_subtool_count())
    active_path = str(zbc.get_active_tool_path() or "")
    subtool_name = subtool_name_from_path(active_path)
    faces_after = _face_count(zbc)
    # A file ZBrush could not read leaves the import target as it was: still the
    # copy of the subtool that was active, which is not what the file holds.
    if faces_after is not None and (
        faces_after <= 0 or (faces_after == faces_before and not _could_be_file_faces(faces_after, preflight))
    ):
        if subtool_count_after > subtool_count_before:
            # Deleting it would open ZBrush's confirmation Note, which blocks the bridge.
            left = f"the copy of the active subtool made as the import target is still in the tool ({active_path})"
        else:
            left = "the active subtool was left as it was"
        return {
            "success": False,
            "message": f"ZBrush did not read {abs_path}; {left}",
            "error": "NOTHING_IMPORTED",
            "imported_nodes": [],
            "active_tool_path": active_path,
        }
    return {
        "success": True,
        "file_path": abs_path,
        "imported_nodes": [subtool_name] if subtool_name else [],
        "subtool_count_before": subtool_count_before,
        "subtool_count_after": subtool_count_after,
        "active_tool_path": active_path,
    }


def _exception_name(exc: BaseException) -> str:
    """The class name of *exc*; a lower-case one gets its module: struct.error is StructError."""
    kind = type(exc)
    if kind.__module__ in ("struct", "zlib", "socket") and kind.__name__.islower():
        return kind.__module__.capitalize() + kind.__name__.capitalize()
    return kind.__name__


def _error_meta(exc: BaseException) -> dict:
    name = _exception_name(exc)
    return {"dcc.error": {"type": name}} if re.fullmatch(r"[A-Z][A-Za-z0-9_]{1,47}", name) else {}


def _import_code(error: Any) -> str:
    # Both the socket plugin and the embedded importer use upper-case identifiers.
    if error in (
        "FILE_PATH_MISSING",
        "FILE_NOT_FOUND",
        "UNSUPPORTED_FORMAT",
        "OBJ_FACE_TOO_LARGE",
        "OBJ_PREFLIGHT_FAILED",
        "NOTHING_IMPORTED",
        "SUBTOOL_CREATE_FAILED",
    ):
        return error.lower()
    return "import_failed"


def _failed(message: str) -> Dict[str, Any]:
    """A failed ImportToSceneResult for an error envelope's context, so callers get error_message."""
    return ImportToSceneResult(success=False, error_message=message).to_dict()


def _unapplied_hints(
    placement: Optional[Dict[str, Any]],
    target_collection: Optional[str],
    skip_existing: bool,
    textures: Any = None,
) -> List[ImportWarning]:
    """Warnings for request options ZBrush has no equivalent for."""
    hints = {
        "descriptor.extra.textures": (textures, "ZBrush imports the OBJ's geometry only"),
        "placement": (placement, "ZBrush has no scene placement"),
        "target_collection": (target_collection, "ZBrush has no layers or collections"),
        # Subtools carry no asset id, so an asset already in the tool cannot be told apart.
        "skip_existing": (skip_existing, "ZBrush cannot tell whether the asset is already a subtool"),
    }
    return [
        ImportWarning(
            code=ImportWarningCode.UNSUPPORTED_FEATURE,
            message=f"{name} was ignored: {reason}",
        )
        for name, (given, reason) in hints.items()
        if given
    ]


def import_to_scene(
    descriptor: Optional[Dict[str, Any]] = None,
    material_mode: str = MaterialMode.AS_AUTHORED,
    placement: Optional[Dict[str, Any]] = None,
    target_collection: Optional[str] = None,
    skip_existing: bool = False,
    extra: Optional[Dict[str, Any]] = None,
    asset_id: Optional[str] = None,
    variants: Optional[List[Dict[str, Any]]] = None,
    unit_hint: str = "unitless",
    up_axis: str = "y",
    **kwargs: Any,
) -> dict:
    """Import an OBJ from a standard ImportToSceneRequest and return an ImportToSceneResult.

    The older flat payload (``asset_id`` and ``variants`` at the top level) is
    still accepted for one release. ZBrush has no scene placement, layers or
    asset tags, so ``placement``, ``target_collection`` and ``skip_existing``
    are reported as warnings, and no ZBrush-wide setting is touched.
    """
    from meshy_dcc_zbrush._skill_host import run_in_zbrush  # noqa: PLC0415

    if descriptor is not None and (asset_id is not None or variants is not None):
        return zb_error(
            "Pass either descriptor or the older asset_id and variants, not both",
            "invalid_descriptor",
            prompt="Send the standard request: descriptor, material_mode and extra.",
            **_failed("Pass either descriptor or the older asset_id and variants, not both"),
        )
    if descriptor is None:
        if asset_id is None and variants is None:
            return zb_error(
                "descriptor is required",
                "invalid_descriptor",
                prompt="Provide descriptor with asset_id and at least one variant with a local_path.",
                **_failed("descriptor is required"),
            )
        if not asset_id or variants is None:
            # from_dict would turn a missing asset_id into the string "None".
            message = "The older flat payload needs both asset_id and variants"
            return zb_error(
                message,
                "invalid_descriptor",
                prompt="Send the standard request: descriptor, material_mode and extra.",
                **_failed(message),
            )
        descriptor = {"asset_id": asset_id, "variants": variants, "unit_hint": unit_hint, "up_axis": up_axis}

    try:
        desc = AssetDescriptor.from_dict(descriptor)
        desc.validate()
    except (AssetImportValidationError, AttributeError, KeyError, TypeError, ValueError) as exc:
        return zb_error(
            f"Invalid AssetDescriptor: {exc}",
            "invalid_descriptor",
            prompt="Provide asset_id and at least one variant with a local_path.",
            _meta=_error_meta(exc),
            **_failed(f"Invalid AssetDescriptor: {exc}"),
        )

    variant = _pick_variant(list(desc.variants))
    if variant is None:
        return zb_error(
            "No usable variant found in AssetDescriptor",
            "no_variant",
            prompt="Add at least one variant with a non-empty local_path.",
            **_failed("No usable variant found in AssetDescriptor"),
        )

    if not _is_supported_variant(variant):
        return zb_error(
            "Only OBJ files can be imported without opening an interactive ZBrush dialog.",
            "unsupported_format",
            prompt="Convert the asset to OBJ, then call import_to_scene again.",
            **_failed("Only OBJ files can be imported without opening an interactive ZBrush dialog."),
        )

    asset_id = desc.asset_id
    warnings = _unapplied_hints(placement, target_collection, skip_existing, (desc.extra or {}).get("textures"))
    try:
        payload = run_in_zbrush(
            lambda zbc: _import(zbc, variant.local_path),
            "import_to_scene",
            allow_domain_failure=True,
            file_path=variant.local_path,
        )
    except ZBrushNotAvailableError as exc:
        message = "ZBrush is not available in this environment"
        return zb_error(
            message,
            "host_unavailable",
            prompt="Start ZBrush with the connector before importing.",
            _meta=_error_meta(exc),
            **_failed(message),
        )
    except ZBrushBlockedError as exc:
        return zb_error(
            str(exc),
            "zbrush_blocked",
            prompt="Do not retry automatically. ZBrush may be showing a dialog that needs a human.",
            blocked=exc.detail,
            _meta=_error_meta(exc),
            **_failed(str(exc)),
        )
    except ZBrushBridgeError as exc:
        # Preserve the bridge's retry guidance and execution state.
        codes: Dict[Optional[int], str] = {
            -32001: "zbrush_busy",
            -32002: "zbrush_timeout_still_running",
            -32004: "zbrush_request_expired",
        }
        return zb_error(
            str(exc),
            codes.get(exc.code, "zbrush_bridge_error"),
            prompt=(
                "The outcome is unknown. Inspect ZBrush before retrying; the operation may have side effects."
                if exc.code == -32002
                else "Wait for the active ZBrush operation to finish before retrying."
            ),
            bridge_code=exc.code,
            _meta=_error_meta(exc),
            **{**exc.data, **_failed(str(exc))},
        )
    except Exception as exc:  # noqa: BLE001 - the embedded SDK raises host-specific errors
        message = "ZBrush could not import the model"
        return zb_error(message, "import_failed", _meta=_error_meta(exc), **_failed(message))

    if not payload.get("success", True):
        result = ImportToSceneResult(
            success=False,
            imported_nodes=[],
            warnings=warnings,
            error_message=payload.get("message", "Import failed"),
            extra={"preflight": payload["preflight"]} if "preflight" in payload else {},
        )
        return zb_error(
            result.error_message or "Import failed",
            _import_code(payload.get("error")),
            prompt=(
                "Fix the reported faces, then call import_to_scene again."
                if payload.get("error") == "OBJ_FACE_TOO_LARGE"
                else "Check that the file path is correct and ZBrush is running."
            ),
            **result.to_dict(),
        )

    imported_nodes = payload.get("imported_nodes", [])
    if not imported_nodes:
        # ZBrush reported no subtool for the import: nothing landed in the scene.
        return zb_error(
            f"Import finished but ZBrush reported no subtool for {variant.local_path}",
            "nothing_imported",
            prompt="Use zbrush_scene__list_subtools to inspect the tool before retrying.",
            **ImportToSceneResult(success=False, warnings=warnings, error_message="No subtool was imported").to_dict(),
        )
    result = ImportToSceneResult(
        success=True,
        imported_nodes=imported_nodes,
        warnings=warnings,
        extra={
            "asset_id": asset_id,
            "file_path": payload.get("file_path", variant.local_path),
            "active_tool_path": payload.get("active_tool_path", ""),
            "subtool_count_before": payload.get("subtool_count_before"),
            "subtool_count_after": payload.get("subtool_count_after"),
        },
    )
    return zb_success(
        f"Imported '{asset_id}' → {imported_nodes}",
        prompt="Use zbrush_scene__list_subtools to confirm the new subtool.",
        **result.to_dict(),
    )


@skill_entry
def main(**kwargs: Any) -> dict:
    try:
        return import_to_scene(**kwargs)
    except Exception as exc:  # noqa: BLE001 - host errors outside the known failure paths
        message = "The model import failed unexpectedly"
        return zb_error(message, "import_failed", _meta=_error_meta(exc), **_failed(message))


if __name__ == "__main__":
    from meshy_dcc_core.skill import run_main

    run_main(main)
