"""Import an asset descriptor into the current 3ds Max scene.

The caller may delete the imported file and its folder as soon as the import
returns, so every texture a new bitmap reads (including what the FBX importer
extracts into a ``.fbm`` folder) is copied into the project's images folder and
the bitmap repointed. Textures listed in ``descriptor.extra.textures`` become
one Physical Material on the imported nodes when ``material_mode`` is
``as_authored``.
"""

from __future__ import annotations

import contextlib
import filecmp
import importlib.util
import os
import re
import shutil
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from meshy_dcc_core.asset_import import (
    AssetDescriptor,
    AssetFileVariant,
    AssetImportValidationError,
    AxisHint,
    ImportToSceneRequest,
    ImportToSceneResult,
    ImportWarning,
    ImportWarningCode,
    MaterialMode,
)

from meshy_dcc_3dsmax._display_utils import assign_nodes_to_layer
from meshy_dcc_3dsmax._fbx_time import _frame_value, _set_scene_timeline, scene_time_settings
from meshy_dcc_3dsmax._fbx_upright import importer_up_axis, not_confirmed, read_fbx_scene, stand_up
from meshy_dcc_3dsmax._scene_utils import iter_scene_nodes
from meshy_dcc_3dsmax.api import get_runtime

_FORMAT_PRIORITY = ("fbx", "obj", "3ds")

#: 3ds Max cannot undo a file import. Undoing only the steps after it would lay the model down again and strip it.
RECORD_UNDO = False


def main(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    # Ignore private request metadata, as the other Max actions do.
    try:
        return _import_to_scene(*args, **{key: value for key, value in kwargs.items() if not key.startswith("_")})
    except Exception as exc:  # noqa: BLE001 - pymxs raises host-specific errors
        return _envelope(
            ImportToSceneResult(success=False, error_message=str(exc)),
            message="Asset import failed",
            error="import_failed",
            exception_type=_exception_name(exc),
        )


def _import_to_scene(
    descriptor: Mapping[str, Any],
    material_mode: str = MaterialMode.AS_AUTHORED,
    placement: Optional[Mapping[str, Any]] = None,
    target_collection: Optional[str] = None,
    skip_existing: bool = False,
    extra: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Import one ImportToSceneRequest and return a serialized ImportToSceneResult.

    The scene's frame rate and animation range stay as they were unless
    ``extra.timeline_mode`` asks for the FBX file's timeline (``source`` or
    ``union``).
    """
    try:
        request = {
            "descriptor": descriptor,
            "material_mode": material_mode or MaterialMode.AS_AUTHORED,
            "placement": placement,
            "target_collection": target_collection,
            "skip_existing": skip_existing,
            "extra": dict(extra or {}),
        }
        request_obj = _coerce_request(request)
        request_obj.descriptor.validate()
        timeline_mode = str(request_obj.extra.get("timeline_mode") or "off").lower()
        if timeline_mode not in _TIMELINE_MODES:
            raise ValueError(
                "Unsupported extra.timeline_mode '{}'; use one of: {}".format(timeline_mode, ", ".join(_TIMELINE_MODES))
            )
    except (AssetImportValidationError, AttributeError, KeyError, TypeError, ValueError) as exc:
        return _envelope(
            ImportToSceneResult(success=False, error_message=str(exc)),
            message="Import request validation failed",
            error="invalid_descriptor",
            exception_type=_exception_name(exc),
        )

    runtime = get_runtime()
    if runtime is None:
        return _envelope(
            ImportToSceneResult(success=False, error_message="3ds Max is not available"),
            message="3ds Max is not available",
            error="host_unavailable",
        )
    before = _scene_keys(iter_scene_nodes(runtime))
    warnings: List[ImportWarning] = []

    existing = _existing_asset_nodes(runtime, request_obj.descriptor.asset_id) if request_obj.skip_existing else []
    if existing:
        result = ImportToSceneResult(
            success=True,
            imported_nodes=existing,
            warnings=[],
            extra={"asset_id": request_obj.descriptor.asset_id, "skipped": True},
        )
        return _envelope(result, message="Skipped already-imported asset")

    variant, format_name = _choose_variant(request_obj.descriptor.variants)
    if variant is None or format_name is None:
        return _envelope(
            ImportToSceneResult(success=False, error_message="No supported asset variant was found"),
            message="Import request validation failed",
            error="unsupported_format",
        )

    fbx_scene = read_fbx_scene(variant.local_path) if format_name == "fbx" else None
    animated = _include_animation(request_obj)
    up_axis = importer_up_axis(fbx_scene, adds_nodes=_fbx_mode(request_obj) == "create", animated=animated)
    selected = _selection(runtime)
    timeline_before = scene_time_settings(runtime)
    slider_before = _slider_frame(runtime)
    bitmaps_before = _bitmap_handles(runtime)
    restored: List[ImportWarning] = []
    try:
        dispatch_result = _dispatch_import(runtime, variant, format_name, request_obj, up_axis, warnings)
    finally:
        # Without an undo record 3ds Max may not see that the scene changed. A failed import may have changed it too.
        with contextlib.suppress(Exception):
            runtime.setSaveRequired(True)
        # Also when the importer raises after it changed the frame rate.
        if _timeline_mode(request_obj) == "off":
            restored = _restore_timeline(runtime, timeline_before)
        if format_name == "fbx":
            if _slider_frame(runtime) != slider_before:
                with contextlib.suppress(Exception):  # Moving the slider must not fail a finished import.
                    runtime.sliderTime = slider_before
            _restore_selection(runtime, selected)
    warnings.extend(restored)
    data = dispatch_result.get("data")
    dispatch_data = data if isinstance(data, Mapping) else {}
    if not dispatch_result.get("success"):
        return _envelope(
            ImportToSceneResult(
                success=False,
                warnings=warnings,
                error_message=str(dispatch_result.get("message") or "Asset import failed"),
                extra={"import_response": dict(dispatch_result)},
            ),
            message=str(dispatch_result.get("message") or "Asset import failed"),
            error="import_failed",
            # The native importer reports in data, while the action wrapper reports at the top level.
            exception_type=dispatch_data.get("exception_type") or dispatch_result.get("exception_type"),
        )

    dispatch_warnings = _warnings_from_result(dispatch_data)
    if restored:
        # The timeline was put back, so the importer's note that it was left changed no longer holds.
        dispatch_warnings = [w for w in dispatch_warnings if _TIMELINE_LEFT_CHANGED not in w.message]
    warnings.extend(dispatch_warnings)
    imported_nodes = _new_scene_nodes(runtime, before)
    if not imported_nodes and dispatch_data.get("created_nodes"):
        imported_nodes = _resolve_nodes_by_name(runtime, dispatch_data["created_nodes"])
    if not any(getattr(node, "name", "") for node in imported_nodes):
        # A finished importer that adds nothing (empty or unreadable file) is not an import.
        message = "Import finished but added no nodes from {}".format(variant.local_path)
        fbx_mode = _fbx_mode(request_obj)
        if format_name == "fbx" and fbx_mode in ("merge", "exmerge"):
            message += (
                "; in '{}' mode the FBX importer updates nodes with the same names already in the scene "
                "instead of adding them, so skip_existing finds an earlier import of this asset".format(fbx_mode)
            )
        return _envelope(
            ImportToSceneResult(success=False, warnings=warnings, error_message=message),
            message=message,
            error="nothing_imported",
        )

    asset_id = request_obj.descriptor.asset_id
    # The nodes are in the scene now: tag them first, so skip_existing finds
    # them whatever the steps below do. Those steps are best effort.
    _tag_nodes(runtime, imported_nodes, asset_id)
    if format_name == "fbx":
        try:
            tilt = stand_up(runtime, imported_nodes, fbx_scene, up_axis=up_axis, animated=animated)
        except Exception as exc:  # noqa: BLE001 - the nodes are already in the scene
            tilt = not_confirmed("{}: {}".format(type(exc).__name__, exc))
        warnings.extend([tilt] if tilt else [])
    warnings.extend(
        _apply_post_import_overrides(
            runtime,
            imported_nodes,
            request_obj,
            format_name,
        )
    )
    folder: List[str] = []

    def target_dir() -> str:
        if not folder:
            folder.append(_texture_dir(runtime, asset_id))
        return folder[0]

    warnings.extend(
        _best_effort(
            "The imported textures could not be copied into the project",
            ImportWarningCode.MISSING_TEXTURES,
            _keep_bitmap_textures,
            runtime,
            bitmaps_before,
            target_dir,
        )
    )
    textures = _channel_textures(request_obj.descriptor)
    if textures and str(request_obj.material_mode or MaterialMode.AS_AUTHORED) == MaterialMode.AS_AUTHORED:
        warnings.extend(
            _best_effort(
                "The textures in descriptor.extra.textures could not be applied",
                ImportWarningCode.MATERIAL_FALLBACK,
                _bind_texture_channels,
                runtime,
                imported_nodes,
                textures,
                asset_id,
                target_dir,
            )
        )

    result = ImportToSceneResult(
        success=True,
        imported_nodes=[str(getattr(node, "name", "")) for node in imported_nodes if getattr(node, "name", "")],
        warnings=warnings,
        extra={
            "asset_id": request_obj.descriptor.asset_id,
            "variant": _variant_summary(variant),
            "format": format_name,
            "material_mode": request_obj.material_mode,
            "target_collection": request_obj.target_collection,
            "skip_existing": bool(request_obj.skip_existing),
        },
    )
    return _envelope(result, message="Imported asset to scene")


def _coerce_request(request: Any) -> ImportToSceneRequest:
    if isinstance(request, ImportToSceneRequest):
        return request
    if isinstance(request, Mapping):
        return ImportToSceneRequest.from_dict(request)
    raise TypeError("request must be an ImportToSceneRequest or mapping")


def _dispatch_import(
    runtime: Any,
    variant: AssetFileVariant,
    format_name: str,
    request: ImportToSceneRequest,
    up_axis: str,
    warnings: List[ImportWarning],
) -> Dict[str, Any]:
    action_name = "action_import_fbx.py" if format_name == "fbx" else "action_import_geometry.py"
    module = _load_action_module(action_name)

    if format_name == "fbx":
        return module.main(
            file_path=str(variant.local_path),
            mode=_fbx_mode(request),
            up_axis=up_axis,
            include_animation=_include_animation(request),
            timeline_mode=_timeline_mode(request),
        )

    if request.descriptor.up_axis == AxisHint.Y:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNSUPPORTED_FEATURE,
                message="Applied a best-effort Y-up to Z-up remap after import",
                detail="format={}, source_up_axis=y".format(format_name),
            )
        )

    return module.main(
        file_path=str(variant.local_path),
        format=format_name,
        mode=str(request.extra.get("mode", "merge")),
    )


def _selection(runtime: Any) -> Optional[List[Any]]:
    try:
        return list(runtime.selection)
    except Exception:  # noqa: BLE001 - nothing to put back
        return None


def _restore_selection(runtime: Any, before: Optional[List[Any]]) -> None:
    after = _selection(runtime)
    if before is None or after is None or _scene_keys(after) == _scene_keys(before):
        return
    with contextlib.suppress(Exception):  # A selection must not fail a finished import.
        runtime.clearSelection()
        if before:
            runtime.select(before)


def _slider_frame(runtime: Any) -> float:
    return _frame_value(getattr(runtime, "sliderTime", None), 0)


def _include_animation(request: ImportToSceneRequest) -> bool:
    """``extra.animation`` (the standard hint) wins over the older ``include_animation``."""
    if "animation" in request.extra:
        return bool(request.extra["animation"])
    return bool(request.extra.get("include_animation", True))


def _apply_post_import_overrides(
    runtime: Any,
    imported_nodes: Sequence[Any],
    request: ImportToSceneRequest,
    format_name: str,
) -> List[ImportWarning]:
    warnings: List[ImportWarning] = []
    if not imported_nodes:
        return warnings

    scale = request.descriptor.scale_hint
    if scale is None and request.descriptor.meters_per_unit not in (None, 1.0):
        scale = float(request.descriptor.meters_per_unit)
    if scale is not None and scale != 1.0 and format_name != "fbx":
        _apply_uniform_scale(runtime, imported_nodes, scale)

    if request.descriptor.up_axis == AxisHint.Y and format_name != "fbx":
        _apply_rotation(runtime, imported_nodes, [90.0, 0.0, 0.0])

    placement = request.placement
    if placement is not None:
        if placement.translate is not None:
            _apply_translation(runtime, imported_nodes, placement.translate)
        if placement.rotate is not None:
            _apply_rotation(runtime, imported_nodes, placement.rotate)
        if placement.scale is not None:
            _apply_scale(runtime, imported_nodes, placement.scale)
        if placement.parent_name:
            _apply_parent(runtime, imported_nodes, placement.parent_name, warnings)

    if request.target_collection:
        try:
            layer_result = assign_nodes_to_layer(
                runtime,
                layer_name=request.target_collection,
                nodes=imported_nodes,
                create_if_missing=True,
            )
        except Exception as exc:  # noqa: BLE001
            warnings.append(
                ImportWarning(
                    code=ImportWarningCode.UNSUPPORTED_FEATURE,
                    message="Could not assign imported nodes to target_collection",
                    detail=str(exc),
                )
            )
        else:
            warnings.extend(_warnings_from_result(layer_result))

    warnings.extend(_material_mode_overrides(runtime, imported_nodes, request.material_mode))
    return warnings


def _material_mode_overrides(runtime: Any, nodes: Sequence[Any], material_mode: str) -> List[ImportWarning]:
    mode = str(material_mode or MaterialMode.AS_AUTHORED)
    if mode == MaterialMode.AS_AUTHORED:
        return []

    warnings: List[ImportWarning] = []
    if mode == MaterialMode.SKIP:
        for node in nodes:
            try:
                node.material = None
            except Exception:  # noqa: BLE001
                warnings.append(
                    ImportWarning(
                        code=ImportWarningCode.UNSUPPORTED_FEATURE,
                        message="Could not clear an imported material",
                        detail=str(getattr(node, "name", "")),
                    )
                )
        return warnings

    gray = _make_gray_material(runtime)
    if gray is None:
        return [
            ImportWarning(
                code=ImportWarningCode.MATERIAL_FALLBACK,
                message="Could not create a gray fallback material",
                detail=mode,
            )
        ]

    for node in nodes:
        try:
            node.material = gray
        except Exception:  # noqa: BLE001
            warnings.append(
                ImportWarning(
                    code=ImportWarningCode.UNSUPPORTED_FEATURE,
                    message="Could not assign a gray fallback material",
                    detail=str(getattr(node, "name", "")),
                )
            )
    return warnings


def _make_gray_material(runtime: Any) -> Any:
    for attr in ("StandardMaterial", "PhysicalMaterial"):
        factory = getattr(runtime, attr, None)
        if not callable(factory):
            continue
        try:
            material = factory()
        except Exception:  # noqa: BLE001
            continue
        for prop in ("diffuse", "base_color"):
            if hasattr(material, prop):
                try:
                    setattr(material, prop, [128.0, 128.0, 128.0])
                except Exception:  # noqa: BLE001
                    pass
        return material
    return None


def _apply_translation(runtime: Any, nodes: Sequence[Any], value: Sequence[float]) -> None:
    point = _point3(runtime, value)
    for node in nodes:
        try:
            node.pos = point
        except Exception:  # noqa: BLE001
            pass


def _apply_rotation(runtime: Any, nodes: Sequence[Any], value: Sequence[float]) -> None:
    rotation = _rotation_value(runtime, value)
    for node in nodes:
        try:
            node.rotation = rotation
        except Exception:  # noqa: BLE001
            pass


def _apply_uniform_scale(runtime: Any, nodes: Sequence[Any], factor: float) -> None:
    scale = _point3(runtime, [factor, factor, factor])
    for node in nodes:
        try:
            node.scale = scale
        except Exception:  # noqa: BLE001
            pass


def _apply_scale(runtime: Any, nodes: Sequence[Any], value: Sequence[float]) -> None:
    scale = _point3(runtime, value)
    for node in nodes:
        try:
            node.scale = scale
        except Exception:  # noqa: BLE001
            pass


def _apply_parent(runtime: Any, nodes: Sequence[Any], parent_name: str, warnings: List[ImportWarning]) -> None:
    parent = None
    try:
        parent = runtime.getNodeByName(parent_name)
    except Exception:  # noqa: BLE001
        parent = None
    if parent is None:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNKNOWN,
                message="Could not resolve parent_name for imported nodes",
                detail=parent_name,
            )
        )
        return
    for node in nodes:
        try:
            node.parent = parent
        except Exception:  # noqa: BLE001
            warnings.append(
                ImportWarning(
                    code=ImportWarningCode.UNSUPPORTED_FEATURE,
                    message="Could not parent imported node",
                    detail=str(getattr(node, "name", "")),
                )
            )


def _choose_variant(variants: Sequence[AssetFileVariant]) -> Tuple[Optional[AssetFileVariant], Optional[str]]:
    ranked = sorted(enumerate(variants), key=lambda item: _variant_sort_key(item[0], item[1]))
    for _index, variant in ranked:
        format_name = _variant_format(variant)
        if format_name is not None:
            return variant, format_name
    return None, None


def _variant_sort_key(index: int, variant: AssetFileVariant) -> Tuple[int, int, int]:
    format_name = _variant_format(variant)
    format_rank = _FORMAT_PRIORITY.index(format_name) if format_name in _FORMAT_PRIORITY else len(_FORMAT_PRIORITY)
    return (0 if variant.preferred else 1, format_rank, index)


def _variant_format(variant: AssetFileVariant) -> Optional[str]:
    format_name = str(getattr(variant, "format", "") or "").lower()
    if format_name in _FORMAT_PRIORITY:
        return format_name
    suffix = Path(str(variant.local_path)).suffix.lower().lstrip(".")
    return suffix if suffix in _FORMAT_PRIORITY else None


def _variant_summary(variant: AssetFileVariant) -> Dict[str, Any]:
    return {
        "local_path": str(variant.local_path),
        "format": _variant_format(variant),
        "preferred": bool(variant.preferred),
        "mime": variant.mime,
    }


def _point3(runtime: Any, value: Sequence[float]) -> Any:
    factory = getattr(runtime, "Point3", None) or getattr(runtime, "point3", None)
    if callable(factory):
        return factory(float(value[0]), float(value[1]), float(value[2]))
    return [float(value[0]), float(value[1]), float(value[2])]


def _rotation_value(runtime: Any, value: Sequence[float]) -> Any:
    factory = getattr(runtime, "eulerAngles", None) or getattr(runtime, "EulerAngles", None)
    if callable(factory):
        try:
            return factory(float(value[0]), float(value[1]), float(value[2]))
        except TypeError:
            return factory([float(value[0]), float(value[1]), float(value[2])])
    factory = getattr(runtime, "quat", None)
    if callable(factory):
        try:
            return factory(float(value[0]), float(value[1]), float(value[2]), 0.0)
        except TypeError:
            return factory([float(value[0]), float(value[1]), float(value[2]), 0.0])
    return [float(value[0]), float(value[1]), float(value[2])]


def _new_scene_nodes(runtime: Any, before: set) -> List[Any]:
    nodes = []
    for node in iter_scene_nodes(runtime):
        if _node_key(node) not in before:
            nodes.append(node)
    return nodes


def _resolve_nodes_by_name(runtime: Any, identities: Sequence[Mapping[str, Any]]) -> List[Any]:
    nodes = []
    seen = set()
    for identity in identities:
        name = str(identity.get("node_name", ""))
        if not name or name in seen:
            continue
        seen.add(name)
        try:
            node = runtime.getNodeByName(name)
        except Exception:  # noqa: BLE001
            node = None
        if node is not None:
            nodes.append(node)
    return nodes


def _scene_keys(nodes: Iterable[Any]) -> set:
    return {_node_key(node) for node in nodes}


def _node_key(node: Any) -> Tuple[Optional[int], str]:
    handle = getattr(node, "handle", None)
    try:
        object_id = int(handle) if handle is not None else None
    except (TypeError, ValueError):
        object_id = None
    return object_id, str(getattr(node, "name", ""))


#: User property an import writes on its nodes, so ``skip_existing`` can find them.
_ASSET_ID_PROP = "meshy_dcc_asset_id"


def _tag_nodes(runtime: Any, nodes: Sequence[Any], asset_id: str) -> None:
    setter = getattr(runtime, "setUserProp", None)
    if not callable(setter):
        return
    for node in nodes:
        try:
            setter(node, _ASSET_ID_PROP, asset_id)
        except Exception:  # noqa: BLE001 - an untagged node is only found by name
            pass


def _tagged_with(runtime: Any, node: Any, asset_id: str) -> bool:
    getter = getattr(runtime, "getUserProp", None)
    if not callable(getter):
        return False
    try:
        return str(getter(node, _ASSET_ID_PROP) or "") == asset_id
    except Exception:  # noqa: BLE001
        return False


def _existing_asset_nodes(runtime: Any, asset_id: str) -> List[str]:
    """Names of the scene nodes that already carry *asset_id*."""
    names = []
    for node in iter_scene_nodes(runtime):
        custom = getattr(node, "custom_properties", None) or getattr(node, "user_properties", None) or {}
        if (
            _tagged_with(runtime, node, asset_id)
            or str(getattr(node, "name", "")) == str(asset_id)
            or (
                isinstance(custom, Mapping)
                and str(custom.get("asset_id") or custom.get("dcc_asset_id") or "") == asset_id
            )
            or str(getattr(node, "asset_id", "")) == asset_id
        ):
            names.append(str(getattr(node, "name", "")))
    return [name for name in names if name]


#: How geometry-io words its note that the importer's timeline change was kept.
_TIMELINE_LEFT_CHANGED = "left it there"


_TIMELINE_MODES = ("off", "source", "union")


def _best_effort(message: str, code: str, step: Callable[..., List[ImportWarning]], *args: Any) -> List[ImportWarning]:
    """Run a step that follows a finished import; an error in it becomes a warning, not a failed import."""
    try:
        return list(step(*args))
    except Exception as exc:  # noqa: BLE001 - the nodes are already in the scene
        return [ImportWarning(code=code, message=message, detail="{}: {}".format(type(exc).__name__, exc))]


def _fbx_mode(request: ImportToSceneRequest) -> str:
    """``create`` unless the caller asks for another FBX import mode.

    In 3ds Max 2027 ``merge`` and ``exmerge`` add nothing when the file's node
    names are already in the scene, so a second import of the same asset, or of
    another asset with the same node names, would fail. ``create`` adds new
    nodes and leaves the existing ones alone.
    """
    return str(request.extra.get("fbx_mode", request.extra.get("mode", "create")))


def _timeline_mode(request: ImportToSceneRequest) -> str:
    """``off`` unless the caller explicitly asks for the FBX file's timeline."""
    mode = str(request.extra.get("timeline_mode") or "off").lower()
    return mode if mode in _TIMELINE_MODES else "off"


def _restore_timeline(runtime: Any, before: Mapping[str, Any]) -> List[ImportWarning]:
    """Put back the scene frame rate and animation range if the importer changed them."""
    after = scene_time_settings(runtime)
    if after == before:
        return []
    errors = _set_scene_timeline(runtime, before["frame_rate"], before["frame_start"], before["frame_end"])
    kept = "{:g} fps, {}-{}".format(before["frame_rate"], before["frame_start"], before["frame_end"])
    if errors:
        # Callers may drop ``detail``, so the message itself says it was not put back.
        message = "The importer changed the scene frame rate or animation range and it could not be put back to {}: {}"
        message = message.format(kept, "; ".join(errors))
    else:
        message = "The importer changed the scene frame rate or animation range; the scene keeps its own ({})".format(
            kept
        )
    return [
        ImportWarning(
            code=ImportWarningCode.UNSUPPORTED_FEATURE,
            message=message,
            detail="; ".join(errors) or None,
        )
    ]


# ── textures the scene keeps after the source folder is gone ───────────────

#: Physical Material map for each channel of ``descriptor.extra.textures``.
_CHANNEL_MAPS = {
    "base_color": "base_color_map",
    "metallic": "metalness_map",
    "roughness": "roughness_map",
    "normal": "bump_map",
    "emission": "emit_color_map",
    "height": "displacement_map",
}
_KNOWN_CHANNELS = set(_CHANNEL_MAPS) | {"metallic_roughness"}
#: Channels that hold data rather than colour.
_DATA_CHANNELS = {"metallic", "roughness", "normal", "height"}


def _texture_dir(runtime: Any, asset_id: str) -> str:
    """``<project>/sceneassets/images/<asset>``: where an import keeps its textures."""
    images = str(runtime.getDir(runtime.Name("image")))
    return os.path.join(images, re.sub(r"[^A-Za-z0-9_.-]", "_", asset_id))


def _copy_out(source: str, target_dir: str) -> str:
    """Copy *source* into *target_dir*, reusing an identical copy, and return the copy's path."""
    if not os.path.isfile(source):
        raise FileNotFoundError("no file at {}".format(source))
    os.makedirs(target_dir, exist_ok=True)
    stem, suffix = os.path.splitext(os.path.basename(source))
    target = os.path.join(target_dir, stem + suffix)
    index = 1
    while os.path.exists(target):
        if filecmp.cmp(source, target, shallow=False):
            return target
        target = os.path.join(target_dir, "{}_{}{}".format(stem, index, suffix))
        index += 1
    shutil.copy2(source, target)
    return target


def _missing_textures(problems: List[str]) -> List[ImportWarning]:
    if not problems:
        return []
    return [
        ImportWarning(
            code=ImportWarningCode.MISSING_TEXTURES,
            message="{} texture(s) could not be kept in the project".format(len(problems)),
            detail="; ".join(problems),
        )
    ]


def _bitmaps(runtime: Any) -> List[Any]:
    try:
        return list(runtime.getClassInstances(runtime.BitmapTexture))
    except Exception:  # noqa: BLE001
        return []


def _bitmap_handles(runtime: Any) -> set:
    return {runtime.getHandleByAnim(bitmap) for bitmap in _bitmaps(runtime)}


def _keep_bitmap_textures(runtime: Any, before: set, target_dir: Callable[[], str]) -> List[ImportWarning]:
    """Copy every texture a new bitmap reads into the project and repoint the bitmap."""
    problems = []
    for bitmap in _bitmaps(runtime):
        path = str(getattr(bitmap, "filename", "") or "")
        if runtime.getHandleByAnim(bitmap) in before or not path:
            continue
        try:
            bitmap.filename = _copy_out(path, target_dir())
        except Exception as exc:  # noqa: BLE001 - reported, the import itself succeeded
            problems.append("{}: {}".format(getattr(bitmap, "name", "bitmap"), exc))
    return _missing_textures(problems)


def _channel_textures(descriptor: AssetDescriptor) -> Dict[str, str]:
    textures = (descriptor.extra or {}).get("textures")
    if not isinstance(textures, Mapping):
        return {}
    return {str(channel): path for channel, path in textures.items() if isinstance(path, str) and path}


def _bind_texture_channels(
    runtime: Any, nodes: Sequence[Any], textures: Mapping[str, str], name: str, target_dir: Callable[[], str]
) -> List[ImportWarning]:
    """Build one Physical Material from the channel *textures* and assign it to *nodes*.

    It replaces the materials the file carried: the caller lists these
    textures because they are the asset's look.
    """
    warnings: List[ImportWarning] = []
    unused = sorted(set(textures) - _KNOWN_CHANNELS)
    if "metallic_roughness" in textures and not {"metallic", "roughness"} <= set(textures):
        unused.append("metallic_roughness (a Physical Material needs separate metallic and roughness maps)")
    if unused:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNSUPPORTED_FEATURE,
                message="Texture channel(s) not used: {}".format(", ".join(unused)),
            )
        )
    if not nodes:
        return warnings
    problems = []
    copies: Dict[str, str] = {}
    for channel in _CHANNEL_MAPS:
        if channel not in textures:
            continue
        try:
            copies[channel] = _copy_out(textures[channel], target_dir())
        except Exception as exc:  # noqa: BLE001 - reported, the import itself succeeded
            problems.append("{}: {}".format(channel, exc))
    warnings.extend(_missing_textures(problems))
    if not copies:
        # Nothing to build from: the file's own materials stay.
        return warnings

    material = runtime.PhysicalMaterial()
    material.name = "{}_material".format(re.sub(r"[^A-Za-z0-9_]", "_", name))
    as_colour = []
    for channel, path in copies.items():
        bitmap = runtime.BitmapTexture(filename=path)
        if channel in _DATA_CHANNELS:
            try:
                # Data, not colour: read the file with gamma 1.0 instead of the 8-bit sRGB default.
                bitmap.bitmap = runtime.openBitMap(path, gamma=1.0)
            except Exception as exc:  # noqa: BLE001 - still bound, read as colour
                as_colour.append("{}: {}".format(channel, exc))
        if channel == "normal":
            wrapper = runtime.Normal_Bump()
            wrapper.normal_map = bitmap
            material.bump_map = wrapper
            material.bump_map_amt = 1.0
            continue
        setattr(material, _CHANNEL_MAPS[channel], bitmap)
        if channel == "emission":
            material.emission = 1.0
    if as_colour:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNSUPPORTED_FEATURE,
                message="Data texture(s) are read as colour",
                detail="; ".join(as_colour),
            )
        )
    for node in nodes:
        try:
            node.material = material
        except Exception as exc:  # noqa: BLE001
            warnings.append(
                ImportWarning(
                    code=ImportWarningCode.MATERIAL_FALLBACK,
                    message="Could not assign the texture material to {}".format(getattr(node, "name", "a node")),
                    detail=str(exc),
                )
            )
    return warnings


def _warnings_from_result(result: Mapping[str, Any]) -> List[ImportWarning]:
    warnings: List[ImportWarning] = []
    for entry in result.get("warnings", []) or []:
        if isinstance(entry, Mapping):
            warnings.append(
                ImportWarning(
                    code=str(entry.get("code", ImportWarningCode.UNKNOWN)),
                    message=str(entry.get("message", "")),
                    detail=entry.get("detail"),
                )
            )
        else:
            warnings.append(ImportWarning(code=ImportWarningCode.UNKNOWN, message=str(entry)))
    return warnings


def _exception_name(exc: BaseException) -> str:
    """The class name of *exc*; a lower-case one gets its module: struct.error is StructError."""
    kind = type(exc)
    if kind.__module__ in ("struct", "zlib", "socket") and kind.__name__.islower():
        return kind.__module__.capitalize() + kind.__name__.capitalize()
    return kind.__name__


def _envelope(
    result: ImportToSceneResult, *, message: str, error: str = "import_failed", exception_type: Optional[str] = None
) -> Dict[str, Any]:
    status = "success" if result.success else "error"
    envelope: Dict[str, Any] = {
        "success": result.success,
        "status": status,
        "message": message if result.success else (result.error_message or message),
        "data": result.to_dict(),
    }
    if not result.success:
        envelope["error"] = error
        if isinstance(exception_type, str) and re.fullmatch(r"[A-Z][A-Za-z0-9_]{1,47}", exception_type):
            envelope["_meta"] = {"dcc.error": {"type": exception_type}}
    return envelope


@lru_cache(maxsize=None)
def _load_action_module(script_name: str):
    # The FBX and geometry import actions belong to the sibling geometry-io skill.
    path = Path(__file__).resolve().parent.parent / "3dsmax-geometry-io" / script_name
    module_name = "_meshy_dcc_3dsmax_{}".format(path.stem)
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError("Could not load {}".format(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
