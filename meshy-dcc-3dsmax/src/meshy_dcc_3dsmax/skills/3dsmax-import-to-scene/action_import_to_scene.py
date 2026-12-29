"""Import an asset descriptor into the current 3ds Max scene.

The caller may delete the imported file and its folder as soon as the import
returns, so every texture a new bitmap reads (including what the FBX importer
extracts into a ``.fbm`` folder) is copied into the project's images folder and
the bitmap repointed. Textures listed in ``descriptor.extra.textures`` become
one Physical Material on the imported nodes when ``material_mode`` is
``as_authored``.

An FBX with several animations gets one animation layer for each
(``_animation_layers``). Users choose the names of animations: they go into the
scene and the result, never into a log or an error message.
"""

from __future__ import annotations

import contextlib
import filecmp
import importlib.util
import logging
import os
import re
import shutil
import tempfile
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
    check_imported_animations,
)
from meshy_dcc_core.fbx_takes import FbxParseError, FbxTake, list_takes, split_takes

from meshy_dcc_3dsmax._animation_layers import (
    LayeredRig,
    LayerError,
    add_animations,
    delete_nodes,
    movement,
    pose,
    remove_new_layers,
    sample_frames,
    scene_layers,
    top_nodes,
)
from meshy_dcc_3dsmax._display_utils import assign_nodes_to_layer, make_bones_small
from meshy_dcc_3dsmax._fbx_time import _frame_value, _set_scene_timeline, apply_source_timeline, scene_time_settings
from meshy_dcc_3dsmax._fbx_upright import (
    fbx_moves,
    importer_up_axis,
    not_confirmed,
    read_fbx_scene,
    stand_up,
)
from meshy_dcc_3dsmax._renderer_materials import create_texture_bitmap
from meshy_dcc_3dsmax._scene_utils import iter_scene_nodes
from meshy_dcc_3dsmax.api import get_runtime

logger = logging.getLogger(__name__)

_FORMAT_PRIORITY = ("fbx", "obj", "3ds")

#: 3ds Max cannot undo a file import and empties the undo history. Undoing only the steps after it would lay the
#: model down again and strip it.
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

    takes = _file_takes(variant.local_path) if format_name == "fbx" else []
    if len(takes or ()) > 1 and _wants_all_animations(request_obj):
        return _import_all_animations(runtime, request_obj, variant, takes or [])
    return _import_variant(runtime, request_obj, variant, format_name, takes, _include_animation(request_obj))


def _import_all_animations(
    runtime: Any, request: ImportToSceneRequest, variant: AssetFileVariant, takes: List[FbxTake]
) -> Dict[str, Any]:
    """Import an FBX with one animation layer for each of its *takes*, or leave the scene as it was."""
    scene: Optional[_SceneBefore] = None
    try:
        scene = _SceneBefore(runtime, request)
        try:
            result = _import_variant(runtime, request, variant, "fbx", takes, False, layered=True)
        except _NoAnimationArrived as exc:
            # The model alone is still of use, and the result says what is missing.
            scene.restore()
            result = _import_variant(runtime, request, variant, "fbx", takes, False)
            result["data"]["extra"]["animation_problems"] = exc.problems
    except Exception as exc:  # noqa: BLE001 - pymxs raises host-specific errors
        # What 3ds Max says may quote an animation, or the layer named after it, so only the kind of error is kept.
        problem = str(exc) if isinstance(exc, LayerError) else "{} while importing".format(_exception_name(exc))
        result = _envelope(
            ImportToSceneResult(success=False, error_message=problem),
            message="Asset import failed",
            error="import_failed",
            exception_type=_exception_name(exc),
        )
    if not result["success"] and scene is not None:
        left = scene.restore()
        if left:
            result["message"] += "; {} of the new nodes could not be removed from the scene".format(left)
    return result


class _NoAnimationArrived(Exception):
    def __init__(self, problems: List[str]) -> None:
        super().__init__("no animation could be imported")
        self.problems = problems


class _SceneBefore:
    """What an import has to leave behind when it fails halfway."""

    def __init__(self, runtime: Any, request: ImportToSceneRequest) -> None:
        self.runtime = runtime
        self.nodes = _scene_keys(iter_scene_nodes(runtime))
        self.animation_layers = scene_layers(runtime)
        self.timeline, self.slider = scene_time_settings(runtime), _slider_frame(runtime)
        self.selection = _selection(runtime)
        self.collection = request.target_collection
        if self.collection and runtime.LayerManager.getLayerFromName(self.collection) is not None:
            self.collection = None  # It is the user's.
        self.textures: Optional[str] = None
        with contextlib.suppress(Exception):
            folder = _texture_dir(runtime, request.descriptor.asset_id)
            self.textures = None if os.path.exists(folder) else folder

    def restore(self) -> int:
        """Remove everything new; returns how many new nodes are still there."""
        runtime = self.runtime
        nodes = _new_scene_nodes(runtime, self.nodes)
        with contextlib.suppress(Exception):
            remove_new_layers(runtime, self.animation_layers, nodes)
        delete_nodes(runtime, nodes)
        with contextlib.suppress(Exception):
            # The scene keeps listing the materials of deleted nodes until it is told to look again.
            runtime.updateSceneMaterialLib()
        with contextlib.suppress(Exception):
            if self.collection:
                runtime.LayerManager.deleteLayerByName(self.collection)
        if self.textures:
            shutil.rmtree(self.textures, ignore_errors=True)
        with contextlib.suppress(Exception):
            _restore_timeline(runtime, self.timeline)
            _restore_slider(runtime, self.slider)
        _restore_selection(runtime, self.selection)
        return len(_new_scene_nodes(runtime, self.nodes))


def _import_variant(
    runtime: Any,
    request_obj: ImportToSceneRequest,
    variant: AssetFileVariant,
    format_name: str,
    takes: Optional[List[FbxTake]],
    animated: bool,
    layered: bool = False,
) -> Dict[str, Any]:
    """Import the file and finish the model.

    *layered* brings in each of the *takes* as an animation layer. *animated*
    leaves the animation to the importer, which knows one take.
    """
    before = _scene_keys(iter_scene_nodes(runtime))
    warnings: List[ImportWarning] = []
    fbx_scene = read_fbx_scene(variant.local_path) if format_name == "fbx" else None
    up_axis = importer_up_axis(fbx_scene, adds_nodes=_fbx_mode(request_obj) == "create", animated=animated)
    selected = _selection(runtime)
    timeline_mode = _timeline_mode(request_obj)
    if layered and timeline_mode != "off":
        # The importer sees no animation, so the file's timeline is taken over here.
        options = {"timeline_mode": timeline_mode, "include_animation": True}
        # Every animation is moved to frame 0, wherever the file has it.
        longest = max(take.stop - take.start for take in takes or ())
        report = apply_source_timeline(runtime, variant.local_path, options, fbx_moves, seconds=longest)
        warnings.extend(_warnings_from_result(report))
        timeline_mode = "off"
    timeline_before = scene_time_settings(runtime)
    slider_before = _slider_frame(runtime)
    bitmaps_before = _bitmap_handles(runtime)
    restored: List[ImportWarning] = []
    try:
        dispatch_result = _dispatch_import(
            runtime, variant, format_name, request_obj, up_axis, animated, timeline_mode, warnings
        )
    finally:
        # Also when the importer raises after it changed the frame rate.
        if timeline_mode == "off":
            restored = _restore_timeline(runtime, timeline_before)
        if format_name == "fbx":
            _restore_slider(runtime, slider_before)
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
    if not animated and _include_animation(request_obj):
        dispatch_warnings = [w for w in dispatch_warnings if _ANIMATION_LEFT_OUT not in w.message]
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
    tilt: Optional[ImportWarning] = None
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
            # Moving every bone to one place would leave nothing for the animations to move.
            top_nodes(imported_nodes) if layered else imported_nodes,
        )
    )
    if format_name == "fbx":
        try:
            make_bones_small(runtime, imported_nodes)
        except Exception as exc:  # noqa: BLE001 - the nodes are already in the scene
            message = "The display of the bones could not be changed ({})".format(_exception_name(exc))
            warnings.append(ImportWarning(code=ImportWarningCode.UNSUPPORTED_FEATURE, message=message))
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

    # Last, since the steps above would write into the layer that is on.
    if layered:
        fields, problems, partial = _add_layers(runtime, imported_nodes, variant, request_obj, tilt is None)
        if partial:
            message = (
                "{} of {} animations also change more than the position, rotation and scale of nodes, for example "
                "morph targets; that part was not imported".format(partial, len(takes or ()))
            )
            warnings.append(ImportWarning(code=ImportWarningCode.ANIMATION_STRIPPED, message=message))
        if len(fields["imported_animations"]) < len(takes or ()):
            fields["animation_problems"] = problems
        warnings.extend(_restore_timeline(runtime, timeline_before))
    else:
        fields = {
            "imported_animations": _arrived_animations(runtime, imported_nodes, variant.local_path, takes, animated)
        }
    fields, animation_warnings = _check_animations(request_obj, takes, fields)
    warnings.extend(animation_warnings)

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
            **fields,
        },
    )
    return _envelope(result, message="Imported asset to scene")


# ── animations ─────────────────────────────────────────────────────────────


def _file_takes(path: Any) -> Optional[List[FbxTake]]:
    """The takes of the FBX file at *path*; ``None`` when it is a kind only 3ds Max can read."""
    try:
        return list_takes(path)
    except FbxParseError as exc:
        logger.warning("Could not list the animations of the FBX file: %s", exc.reason)
    except OSError:
        pass  # The importer says what is wrong with the file.
    return None


def _animation_names(request: ImportToSceneRequest) -> Optional[List[str]]:
    """``extra.animation_names``, the file's animations as the caller knows them; ``None`` when it does not say."""
    names = request.extra.get("animation_names")
    return names if isinstance(names, list) and all(isinstance(name, str) for name in names) else None


def _wants_all_animations(request: ImportToSceneRequest) -> bool:
    """Whether the caller knows of the file's animations. A request that says nothing gets what it always got."""
    if not _include_animation(request) or _fbx_mode(request) != "create":
        return False
    return bool(request.extra.get("animation") or _animation_names(request))


def _add_layers(
    runtime: Any,
    nodes: Sequence[Any],
    variant: AssetFileVariant,
    request: ImportToSceneRequest,
    upright: bool,
) -> Tuple[Dict[str, Any], List[str], int]:
    """Bring every take into a layer of its own.

    Returns fields for the result, what went wrong on the way, and how many
    of the animations a layer holds only in part.
    """
    timeline, slider, selected = scene_time_settings(runtime), _slider_frame(runtime), _selection(runtime)
    problems: List[str] = []

    def failed(exc: Exception) -> None:
        # What 3ds Max says may quote the animation, so only the kind of its errors is kept.
        problem = str(exc) if isinstance(exc, LayerError) else _exception_name(exc)
        logger.warning("An animation could not be imported: %s", problem)
        if problem not in problems:
            problems.append(problem)

    def load(path: str) -> List[Any]:
        return _import_take(runtime, path, request, timeline, upright)

    rig = LayeredRig(runtime, nodes)
    folder = tempfile.mkdtemp(prefix="meshy_dcc_takes_")
    try:
        rig.prepare()
        # An empty list of takes is what 3ds Max was measured with.
        with split_takes(str(variant.local_path), folder, fill_takes=False) as copies:
            add_animations(rig, copies, load, failed)
    except LayerError as exc:
        failed(exc)
        rig.layers = []
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        with contextlib.suppress(Exception):  # A take that was imported whole brought materials along.
            runtime.updateSceneMaterialLib()
        _restore_slider(runtime, slider)
        _restore_selection(runtime, selected)
    if not rig.layers:
        raise _NoAnimationArrived(problems)
    rig.remember(nodes)
    layers = scene_layers(runtime)
    arrived = [known for known in rig.layers if known.layer in layers]
    fields = {
        "imported_animations": [known.animation for known in arrived],
        "animation_layers": [{"animation": known.animation, "layer": known.layer} for known in arrived],
    }
    return fields, problems, rig.partial


def _import_take(
    runtime: Any, path: str, request: ImportToSceneRequest, timeline: Mapping[str, Any], upright: bool
) -> List[Any]:
    """Import a file with one take beside the model, placed as the model is, and return its nodes."""
    scene = read_fbx_scene(path)
    before = _scene_keys(iter_scene_nodes(runtime))
    up_axis = importer_up_axis(scene, adds_nodes=True, animated=True)
    try:
        try:
            result = _load_action_module("action_import_fbx.py").main(
                file_path=path, mode="create", up_axis=up_axis, include_animation=True, timeline_mode="off"
            )
        finally:
            _restore_timeline(runtime, timeline)
        nodes = _new_scene_nodes(runtime, before)
        if not result.get("success") or not nodes:
            raise LayerError("3ds Max did not import the animation")
        if stand_up(runtime, nodes, scene, up_axis=up_axis, animated=True) and upright:
            raise LayerError("the bones of the animation are not where the file has them")
        _place(runtime, top_nodes(nodes), request, [])
    except Exception:
        delete_nodes(runtime, _new_scene_nodes(runtime, before))
        raise
    return nodes


def _arrived_animations(
    runtime: Any, nodes: Sequence[Any], path: Any, takes: Optional[List[FbxTake]], animated: bool
) -> Optional[List[str]]:
    """The animation 3ds Max imported by itself; ``None`` when there is one whose name is not known."""
    if not animated or takes == []:
        return []
    moments: Optional[List[float]] = None
    with contextlib.suppress(Exception):  # Then the usual frames have to do.
        moments = movement(str(path)).moments
    # The importer may leave the animation out without a word. One that moves no nodes, but changes a face, shows
    # nothing here and counts as imported.
    if moments != []:
        rate = float(runtime.frameRate)
        end = int(round(takes[-1].stop * rate)) if takes else 100
        poses: List[Any] = []
        with contextlib.suppress(Exception):  # Not being able to look must not fail a finished import.
            poses = [pose(runtime, nodes, frame) for frame in sample_frames(max(end, 1), moments or (), rate)]
        if poses and all(other == poses[0] for other in poses[1:]):
            return []
    # Of several takes 3ds Max reads the last.
    return [takes[-1].name] if takes else None


def _check_animations(
    request: ImportToSceneRequest, takes: Optional[List[FbxTake]], fields: Dict[str, Any]
) -> Tuple[Dict[str, Any], List[ImportWarning]]:
    """Compare the animations in the scene with those the file holds, for callers that ask about animation."""
    names = _animation_names(request)
    if names is None and "animation" not in request.extra:
        return {}, []
    if names is None and takes and _include_animation(request):
        names = [take.name for take in takes]
    imported = fields["imported_animations"]
    if imported is None:
        # One animation, and which one it is cannot be told when the caller knows of several.
        imported = (names or [])[:1]
    # Core compares the names as a set. With their numbers, two animations of one name are two here.
    checked, warnings = check_imported_animations(
        _numbered(imported), {} if names is None else {"animation_names": _numbered(names)}
    )
    return {**fields, **checked, "imported_animations": list(imported)}, warnings


def _numbered(names: Sequence[str]) -> List[str]:
    seen: Dict[str, int] = {}
    numbered = []
    for name in names:
        seen[name] = seen.get(name, 0) + 1
        numbered.append("{} {}".format(seen[name], name))
    return numbered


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
    animated: bool,
    timeline_mode: str,
    warnings: List[ImportWarning],
) -> Dict[str, Any]:
    action_name = "action_import_fbx.py" if format_name == "fbx" else "action_import_geometry.py"
    module = _load_action_module(action_name)

    if format_name == "fbx":
        return module.main(
            file_path=str(variant.local_path),
            mode=_fbx_mode(request),
            up_axis=up_axis,
            include_animation=animated,
            timeline_mode=timeline_mode,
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


def _restore_slider(runtime: Any, before: float) -> None:
    if _slider_frame(runtime) != before:
        with contextlib.suppress(Exception):  # Moving the slider must not fail a finished import.
            runtime.sliderTime = before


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
    placed_nodes: Sequence[Any],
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

    _place(runtime, placed_nodes, request, warnings)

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


def _place(runtime: Any, nodes: Sequence[Any], request: ImportToSceneRequest, warnings: List[ImportWarning]) -> None:
    placement = request.placement
    if placement is None:
        return
    if placement.translate is not None:
        _apply_translation(runtime, nodes, placement.translate)
    if placement.rotate is not None:
        _apply_rotation(runtime, nodes, placement.rotate)
    if placement.scale is not None:
        _apply_scale(runtime, nodes, placement.scale)
    if placement.parent_name:
        _apply_parent(runtime, nodes, placement.parent_name, warnings)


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
#: And its note that it was told to leave the animation out.
_ANIMATION_LEFT_OUT = "FBX animation is not imported"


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


#: How image files begin, with the endings they may have.
_IMAGE_TYPES = (
    (b"\x89PNG\r\n\x1a\n", (".png",)),
    (b"\xff\xd8\xff", (".jpg", ".jpeg", ".jpe")),
    (b"GIF8", (".gif",)),
    (b"II*\0", (".tif", ".tiff")),
    (b"MM\0*", (".tif", ".tiff")),
    (b"\x76\x2f\x31\x01", (".exr",)),
    (b"BM", (".bmp",)),
)
_IMAGE_ENDINGS = {ending for _start, endings in _IMAGE_TYPES for ending in endings}


def _image_name(source: str) -> Tuple[str, str]:
    """The name of the image *source* and the ending it should have: 3ds Max opens nothing when that is wrong."""
    stem, suffix = os.path.splitext(os.path.basename(source))
    with open(source, "rb") as image:
        start = image.read(8)
    for signature, endings in _IMAGE_TYPES:
        if start.startswith(signature) and suffix.lower() not in endings:
            return (stem if suffix.lower() in _IMAGE_ENDINGS else stem + suffix), endings[0]
    return stem, suffix


def _copy_out(source: str, target_dir: str) -> str:
    """Copy *source* into *target_dir*, reusing an identical copy, and return the copy's path."""
    if not os.path.isfile(source):
        raise FileNotFoundError("no file at {}".format(source))
    os.makedirs(target_dir, exist_ok=True)
    stem, suffix = _image_name(source)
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
            # 3ds Max keeps the first reading of a file. Data gets its own copy, since the
            # model's materials may read the same texture as colour.
            folder = os.path.join(target_dir(), "data") if channel in _DATA_CHANNELS else target_dir()
            copies[channel] = _copy_out(textures[channel], folder)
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
        try:
            bitmap = create_texture_bitmap(runtime, path, channel)
        except Exception as exc:  # noqa: BLE001 - still bound, read as colour
            bitmap = runtime.BitmapTexture(filename=path)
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
