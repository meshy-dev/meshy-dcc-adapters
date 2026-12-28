"""Import an asset into the current Maya scene.

Takes the standard ``ImportToSceneRequest`` (``descriptor`` from
``meshy_dcc_core.asset_import``) and returns an ``ImportToSceneResult``. The
older ``asset`` payload (``{path, format, ...}``) is still accepted for one
release and keeps its own result fields.

Handles FBX, OBJ, USD (usda/usdc), Maya ASCII/Binary formats. The scene's time
unit and playback range are never changed by an import.
A rigged FBX goes in beside a rig with the same names, and each of several
takes becomes a Time Editor clip; see ``meshy_dcc_maya._fbx_rig``.
Post-import operations:
  - Axis conversion   (y_to_z / z_to_y via cmds.xform)
  - Unit scale        (uniform cmds.xform scale)
  - MaterialMode      (preserve / assign_lambert / skip)
  - PlacementHint     (origin / selection / custom)
  - target_collection (add top-level nodes to an existing set or group)

A standard request leaves the scene independent of the imported file, which
the caller may delete once the import returns: every texture a new ``file``
node reads (including what the FBX importer extracts into a ``.fbm`` folder)
is copied into the project's sourceimages folder and the node repointed.
Textures listed in ``descriptor.extra.textures`` become one standardSurface
material on the imported meshes when ``material_mode`` is ``as_authored``.
"""

# Import future modules
from __future__ import annotations

# Import built-in modules
import filecmp
import logging
import math
import os
import re
import shutil
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

# Import third-party modules
from meshy_dcc_core.asset_import import (
    AssetDescriptor,
    AssetFileVariant,
    ImportToSceneResult,
    ImportWarning,
    ImportWarningCode,
    MaterialMode,
    PlacementHint,
    check_imported_animations,
)
from meshy_dcc_core.skill import skill_entry, skill_error, skill_success

# Import local modules
from meshy_dcc_maya._fbx_rig import (
    SceneSnapshot,
    TakeSelectionError,
    delete_animation,
    fbx_import_settings,
    file_takes,
    has_animation_keys,
    import_rig,
    set_data_texture_spaces,
    without_animation_names,
)
from meshy_dcc_maya.meshy_import import node_name

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Format → Maya file type string + required plugin
# ---------------------------------------------------------------------------
_FORMAT_TYPE: Dict[str, str] = {
    "fbx": "FBX",
    "obj": "OBJ",
    "usd": "USD Import",
    "usda": "USD Import",
    "usdc": "USD Import",
    "ma": "mayaAscii",
    "mb": "mayaBinary",
}

_FORMAT_PLUGIN: Dict[str, str] = {
    "fbx": "fbxmaya",
    "obj": "objExport",
    "usd": "mayaUsdPlugin",
    "usda": "mayaUsdPlugin",
    "usdc": "mayaUsdPlugin",
}

# Axis conversion: rotation around X in degrees
_AXIS_ROTATION: Dict[str, float] = {
    "y_to_z": 90.0,
    "z_to_y": -90.0,
}

# ---------------------------------------------------------------------------
# Unit / up-axis semantics
# ---------------------------------------------------------------------------

#: Linear units Maya reports from ``currentUnit``, expressed in centimetres
#: (Maya's internal linear unit). Converting a declared source unit into the
#: target scene's unit is a ratio of these two values.
_UNIT_TO_CM: Dict[str, float] = {
    "mm": 0.1,
    "cm": 1.0,
    "m": 100.0,
    "km": 100000.0,
    "in": 2.54,
    "ft": 30.48,
    "yd": 91.44,
    "mi": 160934.4,
}

#: Up-axis values understood by ``upAxis``.
_UP_AXES = ("y", "z")

#: File formats that carry **no** unit and **no** up-axis metadata.
#:
#: These are the dangerous ones: the numbers arrive as bare floats, so Maya
#: silently reads them in the target scene's unit and orientation. An OBJ
#: authored in metres lands 100x too small in a centimetre scene, and a Z-up
#: file lies down in a Y-up scene -- with geometry fully intact, so nothing
#: looks broken. These formats must warn when the caller does not declare
#: semantics; formats that carry their own metadata (FBX, USD, MA, MB) do not.
_FORMAT_WITHOUT_SEMANTICS = frozenset({"obj"})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _normalize_path(path: str) -> str:
    expanded = os.path.expandvars(os.path.expanduser(path))
    return expanded.replace("\\", "/")


def _ensure_plugin(cmds: Any, plugin_name: str) -> None:
    if not cmds.pluginInfo(plugin_name, query=True, loaded=True):
        cmds.loadPlugin(plugin_name)


def _short_name(node: str) -> str:
    return node.rsplit("|", 1)[-1] if "|" in node else node


def _select_difference(before: Sequence[str], after: Sequence[str]) -> List[str]:
    before_set = set(before)
    return [n for n in after if n not in before_set]


def _top_level_transforms(new_long: List[str], cmds: Any) -> List[str]:
    """Return world-root transform nodes from newly imported nodes."""
    result = []
    for n in new_long:
        if n.count("|") == 1:
            try:
                if cmds.objectType(n) == "transform":
                    result.append(n)
            except Exception:  # noqa: BLE001
                pass
    return result


def _scene_linear_unit(cmds: Any) -> str:
    """Return the target scene's linear unit (``cm``, ``m``, ...) or ``""``."""
    try:
        unit = cmds.currentUnit(query=True, linear=True)
    except Exception:  # noqa: BLE001
        return ""
    return str(unit).strip().lower() if unit else ""


def _scene_up_axis(cmds: Any) -> str:
    """Return the target scene's up axis (``y`` or ``z``) or ``""``."""
    try:
        axis = cmds.upAxis(query=True, axis=True)
    except Exception:  # noqa: BLE001
        return ""
    return str(axis).strip().lower() if axis else ""


def _resolve_import_semantics(  # noqa: PLR0912
    cmds: Any,
    fmt: str,
    source_unit: Optional[str],
    source_up_axis: Optional[str],
    axis_conversion: str,
) -> Dict[str, Any]:
    """Decide how -- and whether -- to convert units and up-axis.

    The caller may declare what the *file* is authored in. When they do, the
    values are converted into the target scene. When they do not and the format
    cannot carry that metadata either, the import is still performed but the
    assumption is reported instead of being swallowed.

    Formats without unit metadata are read by Maya in its internal unit, which
    is always centimetres, so a declared source unit converts straight to
    centimetres -- the target scene's unit does not enter into it.

    Declarative conversion is only applied to formats that cannot carry the
    metadata themselves (see ``_FORMAT_WITHOUT_SEMANTICS``). FBX, USD and the
    Maya formats describe their own units and up axis, and Maya's importers
    apply that on import -- measured on Maya 2026, a metres-authored FBX lands
    at 100 cm in a centimetre scene, and a Y-up file lands height-on-Z in a
    Z-up scene. Scaling or rotating again would double-apply, which is the
    very class of silent error this tool exists to prevent. A declaration on
    such a format is reported as ignored rather than applied.

    Returns a dict with ``errors`` (fatal), ``warnings`` (non-fatal),
    ``blocking_warnings`` (the subset that ``require_semantics`` refuses on),
    ``unit_factor``, ``axis_conversion``, plus the resolved source/target
    values so the result can be audited after the fact.
    """
    errors: List[str] = []
    warnings: List[str] = []
    # Assumptions the caller did not authorise. Kept separate from ``warnings``
    # so an advisory "your declaration was ignored" note never trips
    # ``require_semantics``: that flag refuses *undeclared* imports, and a
    # self-describing format is not importing under an assumption.
    blocking_warnings: List[str] = []
    # Does the format carry its own unit / up-axis metadata?
    self_describing = fmt not in _FORMAT_WITHOUT_SEMANTICS

    target_unit = _scene_linear_unit(cmds)
    target_up_axis = _scene_up_axis(cmds)
    declared_unit = (source_unit or "").strip().lower() or None
    declared_axis = (source_up_axis or "").strip().lower() or None

    if declared_unit is not None and declared_unit not in _UNIT_TO_CM:
        errors.append("Unknown source_unit '{}'. Supported: {}".format(declared_unit, ", ".join(sorted(_UNIT_TO_CM))))
        declared_unit = None

    if declared_axis is not None and declared_axis not in _UP_AXES:
        errors.append("Unknown source_up_axis '{}'. Supported: y, z".format(declared_axis))
        declared_axis = None

    # -- Unit ---------------------------------------------------------------
    # Maya reads a format without unit metadata in its INTERNAL unit, which is
    # always centimetres -- currentUnit only changes how those centimetres are
    # displayed, not how they are read. Measured on Maya 2026: one hand-written
    # OBJ imported into cm / mm / m / km / in scenes measures [1, 2, 3] cm in
    # every one of them. So converting a declared source unit is a straight
    # unit -> centimetres conversion; dividing by the target scene unit (as an
    # earlier version did) is only correct when that unit happens to be cm,
    # and silently under-scales by up to 1e5 otherwise.
    unit_factor = 1.0
    if declared_unit and self_describing:
        # The importer already converted the file's own units into the scene
        # unit. Applying the declared factor on top would scale twice.
        warnings.append(
            "source_unit='{}' was ignored: {} files carry their own units and Maya's importer "
            "already converted them into the scene unit ('{}'). Use unit_scale for a manual "
            "override.".format(declared_unit, fmt.upper(), target_unit or "unknown")
        )
    elif declared_unit:
        unit_factor = _UNIT_TO_CM[declared_unit]
    elif fmt in _FORMAT_WITHOUT_SEMANTICS:
        # Neither the file nor the caller knows. Maya has already read the bare
        # numbers as centimetres, so state that assumption out loud rather than
        # letting a 100x error pass as a clean import. This one is an
        # unauthorised assumption, so require_semantics refuses on it.
        blocking_warnings.append(
            "Source file declares no unit and source_unit was not given; values were "
            "interpreted as centimetres (Maya's internal unit, whatever the scene unit is). "
            "Pass source_unit to convert."
        )

    # -- Up axis ------------------------------------------------------------
    resolved_axis = axis_conversion or "none"
    if declared_axis and self_describing:
        # Same reasoning as units: the importer aligned the up axis already.
        warnings.append(
            "source_up_axis='{}' was ignored: {} files carry their own up axis and Maya's "
            "importer already aligned it to the scene ('{}'). Use axis_conversion for a "
            "manual override.".format(declared_axis, fmt.upper(), target_up_axis or "unknown")
        )
    elif declared_axis and not target_up_axis:
        warnings.append(
            "Cannot determine the target scene up-axis, so source_up_axis='{}' was ignored.".format(declared_axis)
        )
    elif resolved_axis == "none" and declared_axis and declared_axis != target_up_axis:
        resolved_axis = "z_to_y" if declared_axis == "z" else "y_to_z"

    if not declared_axis and fmt in _FORMAT_WITHOUT_SEMANTICS:
        blocking_warnings.append(
            "Source file declares no up-axis and source_up_axis was not given; the geometry "
            "was imported as authored, which is {}-up in this scene. Pass source_up_axis "
            "('y' or 'z') to convert.".format(target_up_axis or "unknown")
        )

    warnings = warnings + blocking_warnings
    return {
        "errors": errors,
        "warnings": warnings,
        "blocking_warnings": blocking_warnings,
        "unit_factor": unit_factor,
        "axis_conversion": resolved_axis,
        "source_unit": declared_unit,
        "source_up_axis": declared_axis,
        "target_unit": target_unit,
        "target_up_axis": target_up_axis,
    }


def _announce_warnings(cmds: Any, warnings: List[str]) -> None:
    """Mirror warnings into Maya's Script Editor so they reach the operator."""
    for message in warnings:
        logger.warning("%s", message)
        try:
            cmds.warning("[import_to_scene] {}".format(message))
        except Exception:  # noqa: BLE001
            pass


def _apply_axis_conversion(cmds: Any, nodes: List[str], axis_conversion: str) -> None:
    """Rotate each top-level transform to correct axis orientation."""
    rotation_x = _AXIS_ROTATION.get(axis_conversion)
    if rotation_x is None:
        return
    for node in nodes:
        try:
            current = cmds.xform(node, query=True, rotation=True, worldSpace=True) or [0.0, 0.0, 0.0]
            cmds.xform(node, rotation=[current[0] + rotation_x, current[1], current[2]], worldSpace=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("axis_conversion xform failed on %s: %s", node, exc)


def _apply_unit_scale(cmds: Any, nodes: List[str], unit_scale: float) -> None:
    """Apply a uniform scale factor to each top-level transform."""
    if unit_scale == 1.0:
        return
    for node in nodes:
        try:
            current = cmds.xform(node, query=True, scale=True, worldSpace=True) or [1.0, 1.0, 1.0]
            cmds.xform(
                node,
                scale=[current[0] * unit_scale, current[1] * unit_scale, current[2] * unit_scale],
                worldSpace=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("unit_scale xform failed on %s: %s", node, exc)


def _get_mesh_shapes(cmds: Any, new_long: List[str]) -> List[str]:
    """Collect all mesh shape nodes from newly imported nodes."""
    shapes = []
    for n in new_long:
        try:
            if cmds.objectType(n) == "mesh":
                shapes.append(n)
        except Exception:  # noqa: BLE001
            pass
    return shapes


def _apply_material_mode(cmds: Any, new_long: List[str], material_mode: str) -> None:
    """Apply material mode to newly imported mesh shapes."""
    if material_mode == "preserve":
        return

    shapes = _get_mesh_shapes(cmds, new_long)
    if not shapes:
        return

    if material_mode == "assign_lambert":
        try:
            lambert = cmds.shadingNode("lambert", asShader=True, name="meshy_dcc_import_lambert")
            shading_group = cmds.sets(
                renderable=True, noSurfaceShader=True, empty=True, name="meshy_dcc_import_lambertSG"
            )
            cmds.connectAttr("{}.outColor".format(lambert), "{}.surfaceShader".format(shading_group), force=True)
            for shape in shapes:
                cmds.sets(shape, edit=True, forceElement=shading_group)
        except Exception as exc:  # noqa: BLE001
            logger.warning("assign_lambert failed: %s", exc)

    elif material_mode == "skip":
        try:
            default_sg = "initialShadingGroup"
            for shape in shapes:
                try:
                    cmds.sets(shape, edit=True, forceElement=default_sg)
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            logger.warning("skip material mode failed: %s", exc)


def _apply_placement_hint(
    cmds: Any,
    top_nodes: List[str],
    placement_hint: str,
    custom_position: Optional[List[float]],
) -> None:
    """Move top-level transforms according to the placement hint."""
    if placement_hint == "origin" or not top_nodes:
        return

    if placement_hint == "selection":
        selection = cmds.ls(selection=True) or []
        if not selection:
            logger.warning("placement_hint=selection but nothing is selected; skipping placement")
            return
        try:
            pivot = cmds.xform(selection[0], query=True, worldSpace=True, rotatePivot=True) or [0.0, 0.0, 0.0]
        except Exception:  # noqa: BLE001
            logger.warning("Could not get selection pivot; skipping placement")
            return
        target_pos = pivot[:3]

    elif placement_hint == "custom":
        if not custom_position or len(custom_position) < 3:
            logger.warning("placement_hint=custom but custom_position not provided; skipping placement")
            return
        target_pos = list(custom_position[:3])
    else:
        return

    # Move each top-level node
    for node in top_nodes:
        try:
            cmds.xform(node, translation=target_pos, worldSpace=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("placement xform failed on %s: %s", node, exc)


def _apply_target_collection(cmds: Any, top_nodes: List[str], target_collection: str) -> List[str]:
    """Add top-level transforms to an existing Maya set or group; return their paths afterwards."""
    if not target_collection or not top_nodes:
        return list(top_nodes)
    try:
        if cmds.objExists(target_collection):
            node_type = cmds.objectType(target_collection)
            if node_type == "objectSet":
                cmds.sets(top_nodes, edit=True, addElement=target_collection)
            elif node_type == "transform":
                return _reparent(cmds, top_nodes, target_collection)
            else:
                logger.warning(
                    "target_collection '%s' has type '%s'; expected objectSet or transform",
                    target_collection,
                    node_type,
                )
        else:
            logger.warning("target_collection '%s' does not exist in the scene", target_collection)
    except Exception as exc:  # noqa: BLE001
        logger.warning("target_collection failed: %s", exc)
    return list(top_nodes)


def _reparent(cmds: Any, nodes: List[str], parent: str) -> List[str]:
    """Parent *nodes* under *parent* and return their new long paths."""
    moved: List[str] = []
    for node in nodes:
        moved.extend(cmds.parent(node, parent) or [])
    return list(cmds.ls(moved, long=True) or moved)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _import_asset(  # noqa: PLR0913
    asset: Dict[str, Any],
    namespace: Optional[str] = None,
    group_name: Optional[str] = None,
    axis_conversion: str = "none",
    unit_scale: float = 1.0,
    material_mode: str = "preserve",
    placement_hint: str = "origin",
    custom_position: Optional[List[float]] = None,
    target_collection: Optional[str] = None,
    merge_namespaces: bool = False,
    source_unit: Optional[str] = None,
    source_up_axis: Optional[str] = None,
    require_semantics: bool = False,
    after_import: Optional[Callable[[Any, List[str], List[str]], List[ImportWarning]]] = None,
    animation: Optional[bool] = None,
    skeletal: bool = False,
    animation_names: Sequence[str] = (),
    finish: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Import *asset* (the older ``{path, format}`` payload) into the current Maya scene.

    Parameters
    ----------
    asset
        Asset dict from maya-asset-source.  Requires at minimum
        ``path`` and ``format`` keys.
    namespace
        Optional namespace prefix to keep imported nodes separable.
    group_name
        Optional wrapper transform name for all imported top-level nodes.
    axis_conversion
        Post-import axis correction: ``none``, ``y_to_z``, or ``z_to_y``.
    unit_scale
        Uniform scale applied to top-level transforms after import.
        ``1.0`` means no change.
    material_mode
        ``preserve`` (default), ``assign_lambert``, or ``skip``.
    placement_hint
        ``origin`` (default), ``selection``, or ``custom``.
    custom_position
        [x, y, z] world-space translation when ``placement_hint == "custom"``.
    target_collection
        Name of an existing objectSet or group transform to add imported
        top-level nodes to.
    merge_namespaces
        Reuse an existing namespace rather than appending a numeric suffix.
    source_unit
        Linear unit the *file* is authored in (``mm``, ``cm``, ``m``, ``km``,
        ``in``, ``ft``, ``yd``, ``mi``). When given, values are scaled so they
        become centimetres -- Maya's internal unit, which is how a format
        without unit metadata is read regardless of ``currentUnit``. When
        omitted, no conversion happens -- and for formats that cannot carry
        unit metadata (OBJ) a warning records the assumption instead of
        failing silently. Only applies to formats without their own unit
        metadata; on FBX / USD / MA / MB the importer has already converted,
        so the declaration is reported as ignored.
    source_up_axis
        Up axis the *file* is authored in (``y`` or ``z``). When it differs
        from the target scene's up axis the import is rotated to match. Only
        applies to formats without their own up-axis metadata; on FBX / USD /
        MA / MB the importer has already aligned the axis, so the declaration
        is reported as ignored rather than applied.
    require_semantics
        Refuse to import (instead of warning) when the source unit or up axis
        is undeclared for a format that cannot carry that metadata.
    after_import
        Called with ``cmds``, the new nodes and their file nodes before anything is grouped or
        moved; its warnings land in ``import_warnings``.
    animation
        Whether an FBX file has animation to import. ``None`` when the caller
        does not know: Maya then brings in the last take the file has.
    skeletal
        Whether an FBX file holds a rig, animated or not.
    animation_names
        The names the caller has for the animations, to keep them out of errors.
    finish
        Called with the result as the last step; what it returns is returned
        instead. When it raises, the import is undone like after any other error.

    Returns
    -------
    dict
        Success envelope with ``context`` holding an ``ImportToSceneResult``.
    """
    snapshot: Optional[SceneSnapshot] = None
    try:
        import maya.cmds as cmds  # noqa: PLC0415

        # ------------------------------------------------------------------
        # Validate asset descriptor
        # ------------------------------------------------------------------
        if not asset:
            return skill_error("Missing asset", "invalid_descriptor")

        path = asset.get("path", "")
        fmt = (asset.get("format") or "").lower()

        if not path:
            return skill_error("Missing asset.path", "invalid_descriptor")
        if not fmt:
            return skill_error("Missing asset.format", "invalid_descriptor")
        if fmt not in _FORMAT_TYPE:
            return skill_error(
                "Unsupported format",
                "unsupported_format",
                format=fmt,
            )

        normalized = _normalize_path(path)
        if not os.path.isfile(normalized):
            return skill_error(
                "Asset file not found",
                "file_not_found",
                path=normalized,
                possible_solutions=["Verify the path in the AssetDescriptor"],
            )

        # ------------------------------------------------------------------
        # Load required plugin
        # ------------------------------------------------------------------
        plugin = _FORMAT_PLUGIN.get(fmt)
        if plugin:
            try:
                _ensure_plugin(cmds, plugin)
            except Exception as exc:  # noqa: BLE001
                return skill_error(
                    "Plugin unavailable",
                    "plugin_unavailable",
                    _meta=_error_meta(exc),
                    host_message=str(exc),
                    format=fmt,
                    plugin=plugin,
                )

        if fmt == "fbx":
            import maya.mel as mel  # noqa: PLC0415

        # ------------------------------------------------------------------
        # Resolve unit / up-axis semantics before touching the scene
        # ------------------------------------------------------------------
        semantics = _resolve_import_semantics(cmds, fmt, source_unit, source_up_axis, axis_conversion)

        if semantics["errors"]:
            return skill_error(
                " ".join(semantics["errors"]),
                "invalid_import_semantics",
                errors=semantics["errors"],
                possible_solutions=[
                    "source_unit accepts: {}".format(", ".join(sorted(_UNIT_TO_CM))),
                    "source_up_axis accepts: y, z",
                ],
            )

        # Only *unauthorised* assumptions block. A note that a declaration was
        # ignored on a self-describing format is advisory, not an assumption.
        if require_semantics and semantics["blocking_warnings"]:
            return skill_error(
                "Refusing to import with an assumption: {}".format(" ".join(semantics["blocking_warnings"])),
                "undeclared_import_semantics",
                warnings=semantics["blocking_warnings"],
                possible_solutions=[
                    "Pass source_unit and source_up_axis so the values can be converted, "
                    "or set require_semantics=False to import with the stated assumption."
                ],
            )

        _announce_warnings(cmds, semantics["warnings"])
        resolved_axis_conversion = semantics["axis_conversion"]
        resolved_unit_scale = unit_scale * semantics["unit_factor"]

        # ------------------------------------------------------------------
        # Snapshot scene before import
        # ------------------------------------------------------------------
        before = cmds.ls(long=True) or []
        time_before = _scene_time_settings(cmds)
        snapshot = SceneSnapshot(cmds)

        # ------------------------------------------------------------------
        # Run import
        # ------------------------------------------------------------------
        file_type = _FORMAT_TYPE[fmt]
        import_kwargs: Dict[str, Any] = {
            "i": True,
            "type": file_type,
            "ignoreVersion": True,
            "preserveReferences": True,
            "prompt": False,
        }
        if namespace:
            import_kwargs["namespace"] = namespace
            import_kwargs["mergeNamespacesOnClash"] = bool(merge_namespaces)

        time_warnings: List[str] = []

        def read_file(file_path: str, **options: Any) -> None:
            try:
                cmds.file(file_path, **dict(import_kwargs, **options))
            finally:
                time_warnings.append(_restore_scene_time_settings(cmds, time_before) or "")

        takes = file_takes(normalized) if fmt == "fbx" and animation else []
        animations: Optional[List[str]] = []
        renamed_bones = 0
        if fmt != "fbx":
            read_file(normalized)
        else:
            with fbx_import_settings(mel, animation is not False):
                if animation or skeletal:
                    animations, renamed_bones = import_rig(
                        cmds,
                        mel,
                        normalized,
                        read_file,
                        snapshot=snapshot,
                        animation=animation is not False,
                        takes=takes,
                        name=node_name("Meshy_" + (asset.get("name") or "model")),
                        namespace=_free_namespace(cmds, namespace, merge_namespaces) if namespace else "",
                    )
                else:
                    read_file(normalized)
            if animation is False and not delete_animation(cmds, snapshot.new_nodes()):
                semantics["warnings"].append("Maya could not remove all imported animation curves.")
        # The Time Editor steps come after the last file is read.
        time_warnings.append(_restore_scene_time_settings(cmds, time_before) or "")
        semantics["warnings"].extend([warning for warning in time_warnings if warning][:1])

        # ------------------------------------------------------------------
        # Compute new nodes
        # ------------------------------------------------------------------
        after = cmds.ls(long=True) or []
        new_long = _select_difference(before, after)
        if not new_long:
            # A finished import that adds nothing (empty or unreadable file) is not an import.
            return skill_error(
                "Import added nothing",
                "nothing_imported",
                path=normalized,
                format=fmt,
            )
        new_short = sorted({_short_name(n) for n in new_long})
        top_nodes = _top_level_transforms(new_long, cmds)
        # Before grouping or parenting moves the new nodes away from these paths.
        new_files = snapshot.new_files(new_long)
        import_warnings = after_import(cmds, new_long, new_files or []) if after_import is not None else []
        if new_files is None:
            import_warnings.append(
                ImportWarning(
                    code=ImportWarningCode.MISSING_TEXTURES, message="Maya could not list the imported textures"
                )
            )
        elif fmt == "fbx":
            set_data_texture_spaces(cmds, new_files)
        if renamed_bones:
            import_warnings.append(
                ImportWarning(
                    code=ImportWarningCode.UNKNOWN,
                    message="Maya changed the name of {} imported bone(s)".format(renamed_bones),
                )
            )

        # ------------------------------------------------------------------
        # Optional post-import grouping
        # ------------------------------------------------------------------
        top_level_groups: List[str] = []
        if group_name and top_nodes:
            try:
                created_group = cmds.group(top_nodes, name=group_name, world=True)
                top_nodes = [created_group]
                top_level_groups = [created_group]
            except Exception as exc:  # noqa: BLE001
                logger.warning("group creation failed: %s", exc)
                top_level_groups = top_nodes[:]
        else:
            top_level_groups = top_nodes[:]

        # ------------------------------------------------------------------
        # Post-import transforms
        # ------------------------------------------------------------------
        _apply_axis_conversion(cmds, top_nodes, resolved_axis_conversion)
        _apply_unit_scale(cmds, top_nodes, resolved_unit_scale)

        # ------------------------------------------------------------------
        # Material mode
        # ------------------------------------------------------------------
        _apply_material_mode(cmds, new_long, material_mode)

        # ------------------------------------------------------------------
        # Placement hint
        # ------------------------------------------------------------------
        _apply_placement_hint(cmds, top_nodes, placement_hint, custom_position)

        # ------------------------------------------------------------------
        # Target collection
        # ------------------------------------------------------------------
        if target_collection:
            top_nodes = _apply_target_collection(cmds, top_nodes, target_collection)
            top_level_groups = top_nodes[:]

        # ------------------------------------------------------------------
        # Build result
        # ------------------------------------------------------------------
        result: Dict[str, Any] = {
            "asset_id": asset.get("id", ""),
            "asset_name": asset.get("name", os.path.splitext(os.path.basename(normalized))[0]),
            "path": normalized,
            "format": fmt,
            "imported_short_names": new_short,
            "imported_long_names": new_long,
            "top_level_groups": top_level_groups,
            "size_bytes": os.path.getsize(normalized),
            "axis_conversion": resolved_axis_conversion,
            "unit_scale": resolved_unit_scale,
            "material_mode": material_mode,
            "placement_hint": placement_hint,
            "target_collection": target_collection,
            "source_unit": semantics["source_unit"],
            "source_up_axis": semantics["source_up_axis"],
            "target_unit": semantics["target_unit"],
            "target_up_axis": semantics["target_up_axis"],
            "unit_conversion_factor": semantics["unit_factor"],
            "warnings": semantics["warnings"],
        }
        if after_import is not None:
            result["import_warnings"] = [w.to_dict() for w in import_warnings]
            result["imported_animations"] = animations
            result["file_animation_count"] = len(takes)
        if finish is not None:
            return finish(result)

        message = "Imported '{}' ({} node(s))".format(result["asset_name"], len(new_short))
        if result["warnings"]:
            message = "{} -- {}".format(message, " ".join(result["warnings"]))

        return skill_success(
            message,
            **result,
            prompt=(
                "Use maya_scene__get_selection or maya_scene__get_scene_info to "
                "inspect the imported hierarchy. top_level_groups lists the "
                "world-root transforms. Check the 'warnings' field: when source "
                "semantics were undeclared it records the assumption that was applied."
            ),
        )

    except Exception as exc:  # noqa: BLE001
        if snapshot is not None:
            snapshot.remove_new()
            _restore_scene_time_settings(cmds, time_before)
            reason = str(exc)
            return skill_error(
                reason
                if isinstance(exc, TakeSelectionError)
                else "The file could not be imported, so nothing was added to the scene",
                "import_failed",
                _meta=_error_meta(exc),
                host_message=without_animation_names(reason, normalized, animation_names) if fmt == "fbx" else reason,
                path=normalized,
                format=fmt,
            )
        if isinstance(exc, ImportError):
            return skill_error(
                "Maya not available",
                "host_unavailable",
                _meta=_error_meta(exc),
                possible_solutions=["Run inside Maya or mayapy"],
            )
        return skill_error("Failed to import asset to scene", "import_failed", _meta=_error_meta(exc))


def _free_namespace(cmds: Any, namespace: str, merge: bool) -> str:
    """*namespace*, with a number when the scene has it and the caller does not want to share it."""
    name, index = namespace, 1
    while not merge and cmds.namespace(exists=":" + name):
        name = "{}{}".format(namespace, index)
        index += 1
    return name


# ---------------------------------------------------------------------------
# Scene time settings
# ---------------------------------------------------------------------------

#: Start of the warning that says the scene's time settings were put back.
_TIME_WARNING_PREFIX = "The importer changed the scene frame rate or playback range"

#: ``currentUnit`` flags and ``playbackOptions`` flags an import must not change.
_TIME_UNIT_FLAGS = ("time",)
_PLAYBACK_FLAGS = ("minTime", "maxTime", "animationStartTime", "animationEndTime")


def _scene_time_settings(cmds: Any) -> Dict[str, Any]:
    settings: Dict[str, Any] = {}
    for flag in _TIME_UNIT_FLAGS:
        try:
            settings[flag] = cmds.currentUnit(query=True, **{flag: True})
        except Exception:  # noqa: BLE001
            pass
    for flag in _PLAYBACK_FLAGS:
        try:
            settings[flag] = cmds.playbackOptions(query=True, **{flag: True})
        except Exception:  # noqa: BLE001
            pass
    return settings


def _restore_scene_time_settings(cmds: Any, before: Dict[str, Any]) -> Optional[str]:
    """Put back the time unit and playback range if the importer changed them."""
    after = _scene_time_settings(cmds)
    changed = [flag for flag, value in before.items() if after.get(flag) != value]
    if not changed:
        return None
    for flag in changed:
        try:
            if flag in _TIME_UNIT_FLAGS:
                # updateAnimation=False: the default rescales every key in the scene.
                cmds.currentUnit(updateAnimation=False, **{flag: before[flag]})
            else:
                cmds.playbackOptions(**{flag: before[flag]})
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not restore %s: %s", flag, exc)
    return _TIME_WARNING_PREFIX + " ({}); the scene keeps its own.".format(
        ", ".join("{} {} -> {}".format(flag, after.get(flag), before[flag]) for flag in changed)
    )


# ---------------------------------------------------------------------------
# Standard ImportToSceneRequest
# ---------------------------------------------------------------------------

#: Standard material modes and the Maya mode each one maps to.
_MATERIAL_MODES: Dict[str, str] = {
    MaterialMode.AS_AUTHORED: "preserve",
    MaterialMode.DEFAULT_GRAY: "assign_lambert",
    MaterialMode.SKIP: "skip",
    "preserve": "preserve",
    "assign_lambert": "assign_lambert",
}

#: Descriptor unit hints, as ``source_unit`` values for formats without unit metadata.
_UNIT_HINTS: Dict[str, str] = {"meter": "m", "centimeter": "cm", "inch": "in"}

#: Host hints a caller may pass in ``extra``.
_EXTRA_OPTIONS = (
    "namespace",
    "group_name",
    "axis_conversion",
    "unit_scale",
    "merge_namespaces",
    "source_unit",
    "source_up_axis",
    "require_semantics",
)

#: String attribute that records which asset a top-level node came from.
_ASSET_ID_ATTR = "meshy_dcc_asset_id"


# ---------------------------------------------------------------------------
# Textures the scene keeps after the source folder is gone
# ---------------------------------------------------------------------------

#: Channels of ``descriptor.extra.textures`` and whether each holds colour (sRGB) data.
_TEXTURE_CHANNELS: Dict[str, bool] = {
    "base_color": True,
    "metallic": False,
    "roughness": False,
    "metallic_roughness": False,
    "normal": False,
    "emission": True,
    "height": False,
}


def _texture_dir(cmds: Any, asset_id: str) -> str:
    """``<project>/sourceimages/<asset>``: where an import keeps its textures."""
    root = cmds.workspace(query=True, rootDirectory=True) or ""
    rule = cmds.workspace(fileRuleEntry="sourceImages") or "sourceimages"
    return os.path.join(root, rule, re.sub(r"[^A-Za-z0-9_.-]", "_", asset_id))


def _copy_out(source: str, target_dir: str) -> str:
    """Copy *source* into *target_dir*, reusing an identical copy, and return the copy's path."""
    if not os.path.isfile(source):
        raise FileNotFoundError("no file at {}".format(source))
    if not os.path.isdir(target_dir):
        os.makedirs(target_dir)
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


def _keep_file_textures(cmds: Any, files: List[str], target_dir: Callable[[], str]) -> List[ImportWarning]:
    """Copy every texture a new ``file`` node reads into the project and repoint the node."""
    problems = []
    for node in files:
        plug = "{}.fileTextureName".format(node)
        path = cmds.getAttr(plug)
        if not path:
            continue
        try:
            cmds.setAttr(plug, _copy_out(path, target_dir()), type="string")
        except Exception as exc:  # noqa: BLE001 - reported, the import itself succeeded
            problems.append("{}: {}".format(_short_name(node), exc))
    return _missing_textures(problems)


def _bind_texture_channels(
    cmds: Any, shapes: List[str], textures: Dict[str, str], name: str, target_dir: Callable[[], str]
) -> List[ImportWarning]:
    """Build one standardSurface from the channel *textures* and assign it to *shapes*.

    It replaces the materials the file carried: the caller lists these
    textures because they are the asset's look.
    """
    warnings: List[ImportWarning] = []
    unknown = sorted(set(textures) - set(_TEXTURE_CHANNELS))
    if unknown:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNSUPPORTED_FEATURE,
                message="Texture channel(s) not used: {}".format(", ".join(unknown)),
            )
        )
    if not shapes:
        return warnings

    problems: List[str] = []
    copies: Dict[str, str] = {}
    for channel in _TEXTURE_CHANNELS:
        if channel not in textures:
            continue
        if channel == "metallic_roughness" and {"metallic", "roughness"} <= set(textures):
            continue
        try:
            copies[channel] = _copy_out(textures[channel], target_dir())
        except Exception as exc:  # noqa: BLE001 - reported, the import itself succeeded
            problems.append("{}: {}".format(channel, exc))
    warnings.extend(_missing_textures(problems))
    if not copies:
        # Nothing to build from: the file's own materials stay.
        return warnings

    base = node_name(name)
    shader = cmds.shadingNode("standardSurface", asShader=True, name="{}_material".format(base))
    group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name="{}SG".format(shader))
    cmds.connectAttr("{}.outColor".format(shader), "{}.surfaceShader".format(group), force=True)

    def texture(channel: str) -> Optional[str]:
        if channel not in copies:
            return None
        node = cmds.shadingNode("file", asTexture=True, isColorManaged=True, name="{}_{}".format(base, channel))
        place = cmds.shadingNode("place2dTexture", asUtility=True, name="{}_{}_place2d".format(base, channel))
        cmds.connectAttr("{}.outUV".format(place), "{}.uvCoord".format(node), force=True)
        cmds.connectAttr("{}.outUvFilterSize".format(place), "{}.uvFilterSize".format(node), force=True)
        if not _TEXTURE_CHANNELS[channel]:
            cmds.setAttr("{}.ignoreColorSpaceFileRules".format(node), 1)
        cmds.setAttr("{}.fileTextureName".format(node), copies[channel], type="string")
        cmds.setAttr("{}.colorSpace".format(node), "sRGB" if _TEXTURE_CHANNELS[channel] else "Raw", type="string")
        return node

    def connect(source: str, target: str) -> None:
        cmds.connectAttr(source, target, force=True)

    node = texture("base_color")
    if node:
        connect("{}.outColor".format(node), "{}.baseColor".format(shader))
    for channel, attr in (("metallic", "metalness"), ("roughness", "specularRoughness")):
        node = texture(channel)
        if node:
            connect("{}.outColorR".format(node), "{}.{}".format(shader, attr))
    node = texture("metallic_roughness")
    if node:
        # glTF packing: roughness in green, metallic in blue.
        if "roughness" not in copies:
            connect("{}.outColorG".format(node), "{}.specularRoughness".format(shader))
        if "metallic" not in copies:
            connect("{}.outColorB".format(node), "{}.metalness".format(shader))
    node = texture("normal")
    if node:
        bump = cmds.shadingNode("bump2d", asUtility=True, name="{}_normal_bump".format(base))
        cmds.setAttr("{}.bumpInterp".format(bump), 1)  # tangent-space normals
        connect("{}.outAlpha".format(node), "{}.bumpValue".format(bump))
        connect("{}.outNormal".format(bump), "{}.normalCamera".format(shader))
    node = texture("emission")
    if node:
        connect("{}.outColor".format(node), "{}.emissionColor".format(shader))
        cmds.setAttr("{}.emission".format(shader), 1.0)
    node = texture("height")
    if node:
        displacement = cmds.shadingNode("displacementShader", asShader=True, name="{}_height".format(base))
        connect("{}.outColorR".format(node), "{}.displacement".format(displacement))
        connect("{}.displacement".format(displacement), "{}.displacementShader".format(group))

    for shape in shapes:
        cmds.sets(shape, edit=True, forceElement=group)
    return warnings


def _channel_textures(desc: AssetDescriptor) -> Dict[str, str]:
    textures = (desc.extra or {}).get("textures")
    if not isinstance(textures, dict):
        return {}
    return {str(channel): path for channel, path in textures.items() if isinstance(path, str) and path}


def _error_meta(exc: BaseException) -> dict:
    name = type(exc).__name__
    return {"dcc.error": {"type": name}} if re.fullmatch(r"[A-Z][A-Za-z0-9_]{1,47}", name) else {}


def _failed(message: str) -> Dict[str, Any]:
    """A failed ImportToSceneResult for an error envelope's context, so callers get error_message."""
    return ImportToSceneResult(success=False, error_message=message).to_dict()


def _variant_format(variant: AssetFileVariant) -> str:
    fmt = (variant.format or "").lower()
    if fmt in _FORMAT_TYPE:
        return fmt
    suffix = os.path.splitext(variant.local_path)[1].lower().lstrip(".")
    return suffix if suffix in _FORMAT_TYPE else fmt


def _pick_variant(descriptor: AssetDescriptor) -> AssetFileVariant:
    supported = [v for v in descriptor.variants if _variant_format(v) in _FORMAT_TYPE]
    for variant in supported:
        if variant.preferred:
            return variant
    return (supported or list(descriptor.variants))[0]


def _nodes_with_asset_id(cmds: Any, asset_id: str) -> List[str]:
    try:
        nodes = cmds.ls("*.{}".format(_ASSET_ID_ATTR), objectsOnly=True, long=True, recursive=True) or []
    except Exception:  # noqa: BLE001
        return []
    found = []
    for node in nodes:
        try:
            if cmds.getAttr("{}.{}".format(node, _ASSET_ID_ATTR)) == asset_id:
                found.append(node)
        except Exception:  # noqa: BLE001
            continue
    return found


def _tag_nodes(cmds: Any, nodes: List[str], asset_id: str) -> None:
    for node in nodes:
        try:
            if not cmds.attributeQuery(_ASSET_ID_ATTR, node=node, exists=True):
                cmds.addAttr(node, longName=_ASSET_ID_ATTR, dataType="string")
            cmds.setAttr("{}.{}".format(node, _ASSET_ID_ATTR), asset_id, type="string")
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not tag %s with its asset id: %s", node, exc)


def _hint_matrix(placement: PlacementHint) -> List[float]:
    """The hint as a Maya matrix (row vectors, row-major): scale, then rotate X, Y, Z, then translate."""
    tx, ty, tz = (list(placement.translate or []) + [0.0, 0.0, 0.0])[:3]
    rx, ry, rz = [math.radians(float(v)) for v in (list(placement.rotate or []) + [0.0, 0.0, 0.0])[:3]]
    sx, sy, sz = (list(placement.scale or []) + [1.0, 1.0, 1.0])[:3]
    cx, snx, cy, sny, cz, snz = math.cos(rx), math.sin(rx), math.cos(ry), math.sin(ry), math.cos(rz), math.sin(rz)
    matrix = [
        [float(sx), 0.0, 0.0, 0.0],
        [0.0, float(sy), 0.0, 0.0],
        [0.0, 0.0, float(sz), 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]
    for rotation in (
        [[1.0, 0.0, 0.0, 0.0], [0.0, cx, snx, 0.0], [0.0, -snx, cx, 0.0], [0.0, 0.0, 0.0, 1.0]],
        [[cy, 0.0, -sny, 0.0], [0.0, 1.0, 0.0, 0.0], [sny, 0.0, cy, 0.0], [0.0, 0.0, 0.0, 1.0]],
        [[cz, snz, 0.0, 0.0], [-snz, cz, 0.0, 0.0], [0.0, 0.0, 1.0, 0.0], [0.0, 0.0, 0.0, 1.0]],
        [[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0], [0.0, 0.0, 1.0, 0.0], [float(tx), float(ty), float(tz), 1.0]],
    ):
        matrix = [[sum(matrix[i][k] * rotation[k][j] for k in range(4)) for j in range(4)] for i in range(4)]
    return [value for row in matrix for value in row]


def _then(first: Sequence[float], second: Sequence[float]) -> List[float]:
    """Row-vector matrices: *first* applied, then *second*."""
    return [sum(first[i * 4 + k] * second[k * 4 + j] for k in range(4)) for i in range(4) for j in range(4)]


def _apply_standard_placement(
    cmds: Any, nodes: List[str], placement: PlacementHint
) -> Tuple[List[str], List[ImportWarning]]:
    """Place *nodes*; return their paths afterwards (parenting moves them) and any warnings.

    The hint goes on top of each node's world transform, so the unit and axis
    conversion the import applied stay in place.
    """
    warnings: List[ImportWarning] = []
    hint = _hint_matrix(placement) if (placement.translate or placement.rotate or placement.scale) else None
    for node in nodes if hint is not None else []:
        try:
            world = cmds.xform(node, query=True, matrix=True, worldSpace=True)
            cmds.xform(node, matrix=_then(world, hint), worldSpace=True)
        except Exception as exc:  # noqa: BLE001
            warnings.append(
                ImportWarning(
                    code=ImportWarningCode.UNKNOWN, message="Could not place {}".format(node), detail=str(exc)
                )
            )
    placed: List[str] = list(nodes)
    if placement.parent_name:
        if cmds.objExists(placement.parent_name):
            placed = []
            for node in nodes:
                try:
                    placed.extend(_reparent(cmds, [node], placement.parent_name))
                except Exception as exc:  # noqa: BLE001
                    placed.append(node)
                    warnings.append(
                        ImportWarning(
                            code=ImportWarningCode.UNKNOWN,
                            message="Could not parent {}".format(node),
                            detail=str(exc),
                        )
                    )
        else:
            warnings.append(
                ImportWarning(
                    code=ImportWarningCode.UNKNOWN,
                    message="Parent node '{}' not found".format(placement.parent_name),
                )
            )
    return placed, warnings


def _missing_animations(found: int, expected: int) -> ImportWarning:
    message = "{} of {} animations were imported".format(found, expected)
    return ImportWarning(code=ImportWarningCode.MISSING_ANIMATIONS, message=message)


def _check_animations(
    imported: Optional[List[str]], in_file: int, hints: Dict[str, Any]
) -> Tuple[Dict[str, Any], List[ImportWarning]]:
    """Result fields and warnings for the animations that arrived; *in_file* is how many the file has."""
    if imported is None:
        # The importer brought in one take, whose name nobody can tell.
        names = hints.get("animation_names")
        if not isinstance(names, list) or not names:
            return {}, []
        fields, warnings = {"imported_animation_count": 1, "expected_animation_count": len(set(names))}, []
        if len(set(names)) > 1:
            warnings.append(_missing_animations(1, len(set(names))))
        return fields, warnings
    fields, warnings = check_imported_animations(imported, hints)
    if hints.get("animation") is True and "expected_animation_count" not in fields:
        # The caller expects animation without saying which.
        if len(imported) < in_file:
            warnings.append(_missing_animations(len(imported), in_file))
    return fields, warnings


def _import_descriptor(  # noqa: PLR0913
    descriptor: Dict[str, Any],
    material_mode: Optional[str],
    placement: Optional[Dict[str, Any]],
    target_collection: Optional[str],
    skip_existing: bool,
    extra: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Import a standard ``ImportToSceneRequest`` and return an ``ImportToSceneResult``."""
    try:
        desc = AssetDescriptor.from_dict(descriptor)
        desc.validate()
        placement_hint = PlacementHint.from_dict(placement) if placement else None
    except Exception as exc:  # noqa: BLE001
        message = "Invalid AssetDescriptor: {}".format(exc)
        return skill_error(message, "invalid_descriptor", _meta=_error_meta(exc), **_failed(message))

    mode = material_mode or MaterialMode.AS_AUTHORED
    if mode not in _MATERIAL_MODES:
        message = "Unsupported material_mode '{}'".format(mode)
        return skill_error(message, "invalid_material_mode", **_failed(message))

    try:
        import maya.cmds as cmds  # noqa: PLC0415
    except ImportError as exc:
        return skill_error(
            "Maya not available", "host_unavailable", _meta=_error_meta(exc), **_failed("Maya not available")
        )

    if skip_existing:
        existing = _nodes_with_asset_id(cmds, desc.asset_id)
        if existing:
            skipped = ImportToSceneResult(
                success=True, imported_nodes=existing, extra={"asset_id": desc.asset_id, "skipped": True}
            )
            return skill_success(
                "Asset '{}' already present in scene (skipped)".format(desc.asset_id), **skipped.to_dict()
            )

    variant = _pick_variant(desc)
    fmt = _variant_format(variant)
    hints = dict(extra or {})
    names = hints.pop("animation_names", None)
    if isinstance(names, list) and all(isinstance(name, str) for name in names):
        hints["animation_names"] = names
    else:
        names = None
    animation = hints["animation"] if isinstance(hints.get("animation"), bool) else None
    if animation is None and names:
        # The list holds the animations of the file, so the file has some.
        animation = True
    skeletal = hints.get("skeletal") is True
    options = {key: value for key, value in hints.items() if key in _EXTRA_OPTIONS}
    if fmt in _FORMAT_WITHOUT_SEMANTICS:
        # Only a format without unit / up-axis metadata takes the descriptor's hints.
        if desc.unit_hint in _UNIT_HINTS:
            options.setdefault("source_unit", _UNIT_HINTS[desc.unit_hint])
        if "up_axis" in descriptor:
            # from_dict fills in "y"; only a stated axis counts as declared.
            options.setdefault("source_up_axis", desc.up_axis)

    textures = _channel_textures(desc) if _MATERIAL_MODES[mode] == "preserve" else {}
    folder: List[str] = []

    def target_dir() -> str:
        if not folder:
            folder.append(_texture_dir(cmds, desc.asset_id))
        return folder[0]

    def check_import(cmds: Any, new_long: List[str], files: List[str]) -> List[ImportWarning]:
        # The nodes are in the scene by now, so an error here is a warning, not a failed import.
        try:
            warnings = _keep_file_textures(cmds, files, target_dir)
        except Exception as exc:  # noqa: BLE001
            warnings = [
                ImportWarning(
                    code=ImportWarningCode.MISSING_TEXTURES,
                    message="The imported textures could not be copied into the project",
                    detail="{}: {}".format(type(exc).__name__, exc),
                )
            ]
        if textures:
            try:
                shapes = _get_mesh_shapes(cmds, new_long)
                warnings.extend(_bind_texture_channels(cmds, shapes, textures, desc.asset_id, target_dir))
            except Exception as exc:  # noqa: BLE001
                warnings.append(
                    ImportWarning(
                        code=ImportWarningCode.MATERIAL_FALLBACK,
                        message="The textures in descriptor.extra.textures could not be applied",
                        detail="{}: {}".format(type(exc).__name__, exc),
                    )
                )
        if fmt == "fbx" and animation is True:
            try:
                curves = cmds.ls(new_long, type="animCurve")
            except RuntimeError:
                warnings.append(
                    ImportWarning(
                        code=ImportWarningCode.UNKNOWN, message="Maya could not check the imported animation."
                    )
                )
                return warnings
            if not curves and has_animation_keys(_normalize_path(variant.local_path)):
                warnings.append(
                    ImportWarning(
                        code=ImportWarningCode.ANIMATION_STRIPPED,
                        message="The FBX file contains animation keys, but Maya imported no animation curves.",
                    )
                )
        return warnings

    def finish(context: Dict[str, Any]) -> Dict[str, Any]:
        top_nodes = list(context["top_level_groups"])
        warnings = [
            ImportWarning(
                code=(
                    ImportWarningCode.UNSUPPORTED_FEATURE
                    if str(w).startswith(_TIME_WARNING_PREFIX)
                    else ImportWarningCode.UNKNOWN
                ),
                message=str(w),
            )
            for w in context["warnings"]
        ]
        warnings.extend(ImportWarning.from_dict(w) for w in context["import_warnings"])
        _tag_nodes(cmds, top_nodes, desc.asset_id)
        if placement_hint is not None:
            top_nodes, placement_warnings = _apply_standard_placement(cmds, top_nodes, placement_hint)
            warnings.extend(placement_warnings)
        nodes = top_nodes or list(context["imported_short_names"])

        details = {
            key: context.get(key)
            for key in ("format", "axis_conversion", "unit_scale", "material_mode", "target_unit", "target_up_axis")
        }
        details["asset_id"] = desc.asset_id
        if animation or skeletal or (animation is False and names is not None):
            fields, animation_warnings = _check_animations(
                context["imported_animations"], context["file_animation_count"], hints
            )
            details.update(fields)
            warnings.extend(animation_warnings)
        result = ImportToSceneResult(success=True, imported_nodes=nodes, warnings=warnings, extra=details)
        return skill_success(
            "Imported '{}' ({} node(s))".format(desc.asset_id, len(nodes)),
            **result.to_dict(),
            prompt="Use maya_scene__get_scene_info to inspect the imported hierarchy.",
        )

    imported = _import_asset(
        {"id": desc.asset_id, "name": desc.asset_id, "path": variant.local_path, "format": fmt},
        material_mode=_MATERIAL_MODES[mode],
        target_collection=target_collection,
        after_import=check_import,
        animation=animation,
        skeletal=skeletal,
        animation_names=names or (),
        finish=finish,
        **options,
    )
    if imported.get("success"):
        return imported
    context = dict(imported.get("context") or {})
    context.update(_failed(str(imported.get("message") or "Import failed")))
    return dict(imported, context=context)


def import_to_scene(  # noqa: PLR0913
    descriptor: Optional[Dict[str, Any]] = None,
    material_mode: Optional[str] = None,
    placement: Optional[Dict[str, Any]] = None,
    target_collection: Optional[str] = None,
    skip_existing: bool = False,
    extra: Optional[Dict[str, Any]] = None,
    asset: Optional[Dict[str, Any]] = None,
    **legacy_options: Any,
) -> Dict[str, Any]:
    """Import an asset into the current Maya scene.

    Pass ``descriptor`` (the standard ``ImportToSceneRequest``) to get an
    ``ImportToSceneResult`` back. Host hints such as ``namespace`` or
    ``source_unit`` go in ``extra``. The older ``asset`` payload, with its
    options as top-level arguments, still works for one release.
    """
    mixed = "Pass either descriptor (with host hints in extra) or the older asset payload, not both"
    if descriptor is not None:
        if asset is not None or legacy_options:
            return skill_error(
                "Mixed request shapes", "invalid_arguments", prompt=mixed, **_failed("Mixed request shapes")
            )
        return _import_descriptor(descriptor, material_mode, placement, target_collection, skip_existing, extra)
    if asset is None:
        message = "Missing descriptor"
        return skill_error(message, "invalid_descriptor", **_failed(message))
    if placement is not None or skip_existing or extra is not None:
        # The older payload has no placement, skip_existing or extra; dropping them would be silent.
        return skill_error("Mixed request shapes", "invalid_arguments", prompt=mixed, **_failed("Mixed request shapes"))
    legacy_mode = _MATERIAL_MODES.get(material_mode or "preserve", material_mode)
    return _import_asset(asset, material_mode=legacy_mode, target_collection=target_collection, **legacy_options)


@skill_entry
def main(**kwargs: Any) -> Dict[str, Any]:
    """Keep unexpected host exceptions in the scene import result format."""
    try:
        return import_to_scene(**kwargs)
    except Exception as exc:  # noqa: BLE001 - host errors outside the known failure paths
        message = "The model import failed unexpectedly"
        return skill_error(message, "import_failed", _meta=_error_meta(exc), **_failed(message))


if __name__ == "__main__":
    from meshy_dcc_core.skill import run_main

    run_main(main)
