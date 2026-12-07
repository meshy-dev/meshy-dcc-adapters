"""Shared implementations for Blender interchange, export preset, and shot export tools."""

from __future__ import annotations

import json
import re
from itertools import chain
from pathlib import Path
from typing import Any, Mapping, Sequence

from meshy_dcc_core.skill import skill_error, skill_exception, skill_success

from ._animation_ops import action_fcurves
from ._modeling_common import operator_finished

_USD_MATERIAL_OPTIONS = ("export_materials", "generate_preview_surface")
_USDA_MATERIAL = re.compile(rb"^\s*def\s+Material\s+\"")
_PRESET_STORE_KEY = "meshy_dcc_export_presets"
_IMPORT_FORMATS = {"fbx", "obj", "gltf", "usd", "alembic"}
_EXPORT_FORMATS = {"fbx", "obj", "gltf", "usd", "alembic"}
_FORMAT_EXTENSIONS = {
    ".fbx": "fbx",
    ".obj": "obj",
    ".gltf": "gltf",
    ".glb": "gltf",
    ".usd": "usd",
    ".usda": "usd",
    ".usdc": "usd",
    ".usdz": "usd",
    ".abc": "alembic",
}


def _mapping(value: Mapping[str, Any] | None, label: str) -> tuple[dict[str, Any] | None, dict | None]:
    if value is None:
        return {}, None
    if not isinstance(value, Mapping):
        return None, skill_error(f"Invalid {label}", f"{label} must be an object.")
    return dict(value), None


def _path(path: str, *, must_exist: bool = False, create_parent: bool = False) -> tuple[Path | None, dict | None]:
    if not path or not str(path).strip():
        return None, skill_error("Invalid path", "path must be a non-empty file path.")
    target = Path(path).expanduser()
    if not target.is_absolute():
        target = target.resolve()
    if must_exist and not target.is_file():
        return None, skill_error(f"File not found: {target}", f"No file exists at '{target}'.")
    if create_parent:
        target.parent.mkdir(parents=True, exist_ok=True)
    return target, None


def _format_from_path(path: Path, format: str | None = None) -> tuple[str | None, dict | None]:  # noqa: A002
    if format:
        key = format.lower()
    else:
        key = _FORMAT_EXTENSIONS.get(path.suffix.lower())
    if key is None:
        return None, skill_error("Unsupported format", f"Could not infer format from extension '{path.suffix}'.")
    if key not in _IMPORT_FORMATS | _EXPORT_FORMATS:
        return None, skill_error("Unsupported format", f"Format '{key}' is not supported.")
    return key, None


def _object_names(bpy: Any) -> set[str]:
    return {obj.name for obj in bpy.data.objects}


def _objects_by_name(bpy: Any, object_names: Sequence[str] | None) -> tuple[list[Any], list[str], dict | None]:
    if object_names is None:
        return [], [], None
    if isinstance(object_names, (str, bytes)) or not object_names:
        return [], [], skill_error("Invalid object_names", "object_names must be a non-empty list when provided.")
    objects = []
    missing = []
    for name in object_names:
        obj = bpy.data.objects.get(name)
        if obj is None:
            missing.append(name)
        else:
            objects.append(obj)
    return objects, missing, None


def _select_objects(bpy: Any, object_names: Sequence[str] | None) -> tuple[bool, list[str], dict | None]:
    objects, missing, error = _objects_by_name(bpy, object_names)
    if error:
        return False, [], error
    if missing:
        return False, [], skill_error("Object not found", f"Missing object(s): {', '.join(missing)}")
    if not objects:
        return False, [], None
    try:
        bpy.ops.object.mode_set(mode="OBJECT")
    except Exception:
        pass
    bpy.ops.object.select_all(action="DESELECT")
    for obj in objects:
        obj.select_set(True)
    bpy.context.view_layer.objects.active = objects[0]
    return True, [obj.name for obj in objects], None


def _operator_properties(operator: Any) -> dict[str, Any] | None:
    """Return Blender RNA option properties by name when the operator exposes them."""
    get_rna_type = getattr(operator, "get_rna_type", None)
    if not callable(get_rna_type):
        return None
    try:
        properties = {}
        for prop in get_rna_type().properties:
            identifier = getattr(prop, "identifier", None)
            if identifier and identifier != "rna_type":
                properties[identifier] = prop
    except Exception:
        return None
    return properties or None


def _call_with_options(operator: Any, base: dict[str, Any], options: dict[str, Any], warnings: list[str]) -> None:
    """Call ``operator`` with the options it declares; an invalid value or a non-FINISHED result fails the call.

    It used to retry without every option on any TypeError, so one bad value
    (a JSON list for an enum-flag option such as FBX ``object_types``) silently
    exported with defaults.
    """
    supported = _operator_properties(operator)
    if supported is not None:
        ignored = sorted(set(options) - set(supported))
        if ignored:
            warnings.append(f"Ignored unsupported options: {ignored}")
        options = {
            key: set(value)
            if isinstance(value, (list, tuple)) and getattr(supported[key], "is_enum_flag", False)
            else value
            for key, value in options.items()
            if key in supported
        }
    status = operator(**{**base, **options})
    if not operator_finished(status):
        # A cancelled import or export writes nothing but used to look like success.
        raise RuntimeError(f"Operator did not finish: {status!r}")


def _has_nonempty_file(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def _iter_mesh_objects(bpy: Any, object_names: Sequence[str] | None = None):
    allowed = set(object_names) if object_names else None
    for obj in bpy.data.objects:
        if allowed is not None and obj.name not in allowed:
            continue
        if getattr(obj, "type", None) == "MESH" and getattr(obj, "data", None) is not None:
            yield obj


def _coordinate(obj: Any, vertex: Any) -> tuple[float, float, float]:
    co = getattr(vertex, "co", vertex)
    matrix = getattr(obj, "matrix_world", None)
    if matrix is not None:
        try:
            co = matrix @ co
        except Exception:
            pass
    return (float(co[0]), float(co[1]), float(co[2]))


def _write_basic_obj(bpy: Any, path: Path, object_names: Sequence[str] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    vertex_offset = 1
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("# Exported by meshy-dcc-blender\n")
        for obj in _iter_mesh_objects(bpy, object_names):
            mesh = obj.data
            vertices = list(getattr(mesh, "vertices", []))
            polygons = list(getattr(mesh, "polygons", []))
            handle.write(f"o {getattr(obj, 'name', 'Object')}\n")
            for vertex in vertices:
                x, y, z = _coordinate(obj, vertex)
                handle.write(f"v {x:.9g} {y:.9g} {z:.9g}\n")
            for polygon in polygons:
                indices = [str(vertex_offset + int(index)) for index in getattr(polygon, "vertices", [])]
                if len(indices) >= 3:
                    handle.write(f"f {' '.join(indices)}\n")
            vertex_offset += len(vertices)


def _object_key(obj: Any) -> str:
    # Linked-library objects can share a local object's name.
    key = getattr(obj, "name_full", None)
    return key if isinstance(key, str) else obj.name


def _render_enabled_collection_objects(collection: Any) -> set[str] | None:
    """Find render-enabled links below the named collection itself."""
    enabled = set()
    pending = [collection]
    while pending:
        current = pending.pop()
        hidden = current.hide_render
        if not isinstance(hidden, bool):
            return None
        if not hidden:
            enabled.update(_object_key(obj) for obj in current.objects)
            pending.extend(current.children)
    return enabled


def _render_enabled_objects(view_layer: Any, export_collection: Any = None) -> set[str] | None:
    """Return render-enabled objects in the export scope, or None if unreadable.

    A collection's render restriction applies to its entire branch. An excluded
    layer collection can have re-included children.
    """
    try:
        collection_keys = None
        if export_collection is not None:
            # Named exports filter the active view layer by render-enabled links below the named collection.
            collection_keys = _render_enabled_collection_objects(export_collection)
            if not collection_keys:
                return collection_keys
        enabled = set()
        pending = [view_layer.layer_collection]
        while pending:
            layer = pending.pop()
            collection = layer.collection
            excluded, hidden = layer.exclude, collection.hide_render
            if not isinstance(excluded, bool) or not isinstance(hidden, bool):
                return None
            if hidden:
                continue
            if not excluded:
                keys = map(_object_key, collection.objects)
                enabled.update(key for key in keys if collection_keys is None or key in collection_keys)
            pending.extend(layer.children)
        return enabled
    except Exception:
        return None


def _has_animated_render_visibility(obj: Any) -> bool:
    try:
        animation = getattr(obj, "animation_data", None)
        if animation is None:
            return False
        paths = {"hide_render", "show_instancer_for_render", "instance_type"}
        curves = chain(getattr(animation, "drivers", ()), (curve for _, curve in action_fcurves(obj)))
        if any(curve.data_path in paths and not getattr(curve, "mute", False) for curve in curves):
            return True
        # shortcut: active NLA strips can blend and remap visibility, inspect strip curves if exact NLA checks are needed.
        return getattr(animation, "use_nla", True) and any(
            not track.mute and track.strips for track in getattr(animation, "nla_tracks", ())
        )
    except (AttributeError, ReferenceError, RuntimeError, TypeError):
        return True


def _render_exported(obj: Any, enabled: set[str] | None, animate: bool) -> bool | None:
    """Whether a render-mode USD export writes ``obj`` itself; None when unknown."""
    if enabled is not None and _object_key(obj) not in enabled:
        return False
    if animate and _has_animated_render_visibility(obj):
        return None
    if getattr(obj, "hide_render", False) is True:
        return False
    if getattr(obj, "instance_type", None) in {"VERTS", "FACES"} and getattr(obj, "show_instancer_for_render", True) is False:
        return False
    return True if enabled is not None else None


def _bound_usd_materials(
    bpy: Any, options: dict, selected: bool, evaluation_mode: str
) -> tuple[list[str], list[str]]:
    """Return material names Blender is certain to export, plus why other expectations are unknown."""
    collection_name = options.get("collection")
    collection = None
    if collection_name:
        collection = bpy.data.collections.get(collection_name)
        objects = collection.all_objects if collection is not None else []
    else:
        objects = getattr(bpy.context.view_layer, "objects", bpy.data.objects)
    if options.get("selected_objects_only", selected):
        objects = [obj for obj in objects if obj.select_get()]

    names = set()
    unknown = set()
    depsgraph = None
    render = evaluation_mode == "RENDER"
    animate = bool(options.get("export_animation"))
    evaluation_flag = "show_render" if render else "show_viewport"
    enabled = _render_enabled_objects(bpy.context.view_layer, collection) if render else None
    for obj in objects:
        if obj is None or obj.type not in {"MESH", "META", "FONT", "CURVE", "CURVES"}:
            continue
        if obj.type in {"MESH", "META", "FONT"} and options.get("export_meshes") is False:
            continue
        if obj.type in {"CURVE", "CURVES"} and options.get("export_curves") is False:
            continue
        if render:
            exported = _render_exported(obj, enabled, animate)
            if exported is None:
                unknown.add("visibility")
                continue
            if not exported:
                continue
        else:
            visible_get = getattr(obj, "visible_get", None)
            if getattr(obj, "hide_viewport", False) or (callable(visible_get) and not visible_get()):
                continue
        has_modifiers = any(getattr(modifier, evaluation_flag, False) for modifier in getattr(obj, "modifiers", []))
        if has_modifiers:
            # Render export builds its own depsgraph, which can produce different geometry.
            if render:
                unknown.add("modifiers")
                continue
            if depsgraph is None:
                depsgraph = bpy.context.evaluated_depsgraph_get()
            obj = obj.evaluated_get(depsgraph)

        slots = [getattr(slot, "material", None) for slot in getattr(obj, "material_slots", [])]
        primary = next((material for material in slots if material is not None), None)
        if primary is None:
            continue
        names.add(primary.name)
        # Blender binds the first populated slot and adds subsets for multiple face groups.
        indices = {poly.material_index for poly in getattr(obj.data, "polygons", [])}
        if len(indices) > 1:
            names.update(slots[i].name for i in indices if 0 <= i < len(slots) and slots[i] is not None)
    return sorted(names), sorted(unknown)



def _usd_material_prim_count(path: Path) -> int | None:
    try:
        from pxr import Usd, UsdShade

        stage = Usd.Stage.Open(str(path))
        if stage:
            return sum(1 for prim in stage.Traverse() if prim.IsA(UsdShade.Material))
    except Exception:
        # Some Blender builds omit the USD Python bindings.
        pass

    with path.open("rb") as stream:
        if stream.readline(7).startswith(b"#usda"):
            return sum(bool(_USDA_MATERIAL.match(line)) for line in stream)
    return None


def _import_by_format(
    bpy: Any,
    target: Path,
    format: str,  # noqa: A002
    options: dict[str, Any],
) -> tuple[list[str], list[str], dict | None]:
    before = _object_names(bpy)
    warnings = []
    try:
        if format == "fbx":
            _call_with_options(bpy.ops.import_scene.fbx, {"filepath": str(target)}, options, warnings)
        elif format == "obj":
            wm_import = getattr(bpy.ops.wm, "obj_import", None)
            scene_import = getattr(getattr(bpy.ops, "import_scene", None), "obj", None)
            operator = wm_import if callable(wm_import) else scene_import
            if not callable(operator):
                return (
                    [],
                    warnings,
                    skill_error("OBJ import unavailable", "No Blender OBJ import operator is available."),
                )
            _call_with_options(operator, {"filepath": str(target)}, options, warnings)
        elif format == "gltf":
            _call_with_options(bpy.ops.import_scene.gltf, {"filepath": str(target)}, options, warnings)
        elif format == "usd":
            usd_import = getattr(bpy.ops.wm, "usd_import", None)
            if not callable(usd_import):
                return (
                    [],
                    warnings,
                    skill_error("USD import unavailable", "Blender USD import operator is not available."),
                )
            base = {"filepath": str(target)}
            _call_with_options(usd_import, base, options, warnings)
        elif format == "alembic":
            alembic_import = getattr(bpy.ops.wm, "alembic_import", None)
            if not callable(alembic_import):
                return (
                    [],
                    warnings,
                    skill_error("Alembic import unavailable", "Blender Alembic import operator is not available."),
                )
            _call_with_options(alembic_import, {"filepath": str(target)}, options, warnings)
        else:
            return [], warnings, skill_error("Unsupported import format", f"Format '{format}' is not importable.")
    except Exception as exc:
        return [], warnings, skill_exception(exc, message=f"Failed to import {target}")
    imported = sorted(_object_names(bpy) - before)
    if not imported:
        warnings.append("Import finished but added no objects")
    return imported, warnings, None


def _export_by_format(
    bpy: Any,
    target: Path,
    format: str,  # noqa: A002
    object_names: Sequence[str] | None,
    options: dict[str, Any],
    frame_range: Sequence[int] | None = None,
) -> tuple[list[str], list[str], dict | None, dict]:
    selected, selected_names, error = _select_objects(bpy, object_names)
    if error:
        return [], [], error, {}
    warnings = []
    expected_materials = []
    unknown_materials = []
    try:
        if format == "fbx":
            _call_with_options(
                bpy.ops.export_scene.fbx, {"filepath": str(target), "use_selection": selected}, options, warnings
            )
        elif format == "obj":
            wm_export = getattr(bpy.ops.wm, "obj_export", None)
            scene_export = getattr(getattr(bpy.ops, "export_scene", None), "obj", None)
            if callable(wm_export):
                _call_with_options(
                    wm_export,
                    {"filepath": str(target), "export_selected_objects": selected},
                    options,
                    warnings,
                )
            elif callable(scene_export):
                _call_with_options(
                    scene_export, {"filepath": str(target), "use_selection": selected}, options, warnings
                )
            elif not options:
                warnings.append("Used basic OBJ fallback writer")
                _write_basic_obj(bpy, target, selected_names if selected else None)
            else:
                raise RuntimeError("No OBJ export operator is available to apply the requested options")
        elif format == "gltf":
            _call_with_options(
                bpy.ops.export_scene.gltf, {"filepath": str(target), "use_selection": selected}, options, warnings
            )
        elif format == "usd":
            operator = bpy.ops.wm.usd_export
            supported = _operator_properties(operator) or {}
            material_options = [key for key in _USD_MATERIAL_OPTIONS if key in supported]
            usd_options = dict(options)
            # Either switch can affect the material policy; preserve explicit choices.
            if material_options and not any(key in usd_options for key in material_options):
                usd_options.update(dict.fromkeys(material_options, True))
            material_flag = "export_materials" if "export_materials" in supported else "generate_preview_surface"
            material_default = getattr(supported.get(material_flag), "default", False)
            if material_options and usd_options.get(material_flag, material_default):
                evaluation_default = getattr(supported.get("evaluation_mode"), "default", "RENDER")
                evaluation_mode = usd_options.get("evaluation_mode", evaluation_default)
                expected_materials, unknown_materials = _bound_usd_materials(
                    bpy, usd_options, selected, evaluation_mode
                )
            _call_with_options(
                operator, {"filepath": str(target), "selected_objects_only": selected}, usd_options, warnings
            )
        elif format == "alembic":
            base = {"filepath": str(target), "selected": selected}
            if frame_range is not None:
                base.update({"start": int(frame_range[0]), "end": int(frame_range[1])})
            _call_with_options(bpy.ops.wm.alembic_export, base, options, warnings)
        else:
            return [], warnings, skill_error("Unsupported export format", f"Format '{format}' is not exportable."), {}
    except Exception as exc:
        return [], warnings, skill_exception(exc, message=f"Failed to export {target}"), {}
    if not _has_nonempty_file(target):
        return [], warnings, skill_error("Export produced no file", "The exporter did not write a non-empty file."), {}
    written = [str(target)]
    material_check = {}
    if expected_materials or unknown_materials:
        material_count = _usd_material_prim_count(target)
        material_check = {
            "expected_material_count": len(expected_materials),
            "exported_material_count": material_count,
            "material_names": expected_materials,
            "material_expectations_complete": not unknown_materials,
        }
        if material_count == 0 and expected_materials:
            error = skill_error(
                "USD export wrote no Material prims",
                "The exported file is missing materials bound in Blender.",
                filepath=str(target),
                written_files=written,
                **material_check,
            )
            return written, warnings, error, material_check
        if material_count is None:
            warnings.append("USD material verification unavailable for this file in the running Blender build.")
        elif material_count < len(expected_materials):
            warnings.append(f"USD export wrote {material_count} of {len(expected_materials)} material(s).")
        if "modifiers" in unknown_materials:
            warnings.append("Render modifiers may change material assignments. Full USD material comparison is unavailable.")
        if "visibility" in unknown_materials:
            warnings.append(
                "Render visibility of some objects could not be determined; their materials were not compared."
            )
    return written, warnings, None, material_check


def _result_for_export(
    label: str, target: Path, written: list[str], warnings: list[str], options: dict[str, Any], material_check: dict
) -> dict:
    return skill_success(
        label,
        filepath=str(target),
        written_files=written,
        warnings=warnings,
        normalized_options=options,
        **material_check,
        prompt="Use import_file or downstream validation tools to inspect exported data.",
    )


def import_file(
    path: str,
    format: str | None = None,  # noqa: A002
    collection_name: str | None = None,
    options: Mapping[str, Any] | None = None,
) -> dict:
    """Import an FBX or OBJ file with Blender-native operators."""
    opts, error = _mapping(options, "options")
    if error:
        return error
    target, error = _path(path, must_exist=True)
    if error:
        return error
    format_key, error = _format_from_path(target, format)
    if error:
        return error
    if format_key not in _IMPORT_FORMATS:
        return skill_error("Unsupported import format", f"Format '{format_key}' is not importable.")
    try:
        import bpy

        imported, warnings, error = _import_by_format(bpy, target, format_key, opts)
        if error:
            return error
        if collection_name and imported:
            collection = bpy.data.collections.get(collection_name) or bpy.data.collections.new(collection_name)
            try:
                bpy.context.scene.collection.children.link(collection)
            except Exception:
                pass
            for name in imported:
                obj = bpy.data.objects.get(name)
                if obj is not None:
                    try:
                        collection.objects.link(obj)
                    except Exception:
                        pass
        return skill_success(
            f"Imported {format_key.upper()}: {target}",
            filepath=str(target),
            format=format_key,
            collection_name=collection_name,
            imported_object_names=imported,
            imported_count=len(imported),
            warnings=warnings,
            normalized_options=opts,
            prompt="Use scene or object tools to inspect imported objects.",
        )
    except ImportError:
        return skill_error("Blender not available", "bpy could not be imported")
    except Exception as exc:
        return skill_exception(exc, message=f"Failed to import {target}")


def import_fbx(path: str, options: Mapping[str, Any] | None = None) -> dict:
    """Import an FBX file."""
    return import_file(path=path, format="fbx", options=options)


def import_obj(path: str, options: Mapping[str, Any] | None = None) -> dict:
    """Import an OBJ file."""
    return import_file(path=path, format="obj", options=options)


def import_alembic(path: str, options: Mapping[str, Any] | None = None) -> dict:
    """Import an Alembic cache."""
    return import_file(path=path, format="alembic", options=options)


def _summarize_imported_scene(bpy: Any, imported_names: list[str]) -> dict[str, Any]:
    """Build a summary of the imported objects by type."""
    summary: dict[str, Any] = {
        "total_objects": len(imported_names),
        "by_type": {},
        "materials": [],
        "collections": [],
    }
    seen_materials: set[str] = set()
    seen_collections: set[str] = set()
    for name in imported_names:
        obj = bpy.data.objects.get(name)
        if obj is None:
            continue
        obj_type = getattr(obj, "type", "UNKNOWN")
        summary["by_type"][obj_type] = summary["by_type"].get(obj_type, 0) + 1
        if hasattr(obj, "material_slots"):
            for slot in obj.material_slots:
                mat = getattr(slot, "material", None)
                if mat and mat.name not in seen_materials:
                    seen_materials.add(mat.name)
                    summary["materials"].append(mat.name)
        for coll in getattr(bpy.data, "collections", []):
            if obj.name in getattr(coll, "objects", ()):
                if coll.name not in seen_collections:
                    seen_collections.add(coll.name)
                    summary["collections"].append(coll.name)
    return summary


def import_usd(
    filepath: str,
    scale: float = 1.0,
    import_meshes: bool = True,
    import_materials: bool = True,
    import_cameras: bool = False,
    import_lights: bool = False,
    import_textures: bool = True,
    import_subdiv: bool = False,
    prim_path_mask: str | None = None,
    collection_name: str | None = None,
    return_summary: bool = True,
    options: Mapping[str, Any] | None = None,
) -> dict:
    """Import a USD file into Blender with typed options and optional summary."""
    import time

    start = time.perf_counter()
    opts, error = _mapping(options, "options")
    if error:
        return error
    target, error = _path(filepath, must_exist=True)
    if error:
        return error
    base_opts: dict[str, Any] = {
        "import_meshes": import_meshes,
        "import_materials": import_materials,
        "import_cameras": import_cameras,
        "import_lights": import_lights,
        # Blender's operator has no boolean ``import_textures``: it was ignored,
        # so textures were never imported.
        "import_textures_mode": "IMPORT_PACK" if import_textures else "IMPORT_NONE",
        "import_subdiv": import_subdiv,
        "scale": float(scale),
    }
    if prim_path_mask:
        base_opts["prim_path_mask"] = str(prim_path_mask)
    try:
        import bpy

        properties = _operator_properties(getattr(bpy.ops.wm, "usd_import", None))
        if properties is not None and "import_subdivision" in properties:
            # Newer Blender renamed the option.
            base_opts["import_subdivision"] = base_opts.pop("import_subdiv")
        base_opts.update(opts)
        imported, warnings, error = _import_by_format(bpy, target, "usd", base_opts)
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        if error:
            return error
        if collection_name and imported:
            collection = bpy.data.collections.get(collection_name) or bpy.data.collections.new(collection_name)
            try:
                bpy.context.scene.collection.children.link(collection)
            except Exception:
                pass
            for name in imported:
                obj = bpy.data.objects.get(name)
                if obj is not None:
                    try:
                        collection.objects.link(obj)
                    except Exception:
                        pass
        result = skill_success(
            f"Imported USD: {target}",
            filepath=str(target),
            format="usd",
            collection_name=collection_name,
            imported_object_names=imported,
            imported_count=len(imported),
            elapsed_ms=elapsed_ms,
            warnings=warnings,
            prompt="Use scene or object tools to inspect imported objects.",
        )
        if return_summary and imported:
            result["context"]["summary"] = _summarize_imported_scene(bpy, imported)
        return result
    except ImportError:
        return skill_error("Blender not available", "bpy could not be imported")
    except Exception as exc:
        return skill_exception(exc, message=f"Failed to import USD: {target}")


def export_file(
    path: str,
    format: str,  # noqa: A002
    object_names: Sequence[str] | None = None,
    options: Mapping[str, Any] | None = None,
    frame_range: Sequence[int] | None = None,
) -> dict:
    """Export the current scene or selected objects."""
    opts, error = _mapping(options, "options")
    if error:
        return error
    target, error = _path(path, create_parent=True)
    if error:
        return error
    format_key, error = _format_from_path(target, format)
    if error:
        return error
    if format_key not in _EXPORT_FORMATS:
        return skill_error("Unsupported export format", f"Format '{format_key}' is not exportable.")
    if frame_range is not None:
        if isinstance(frame_range, (str, bytes)) or len(frame_range) != 2 or int(frame_range[0]) > int(frame_range[1]):
            return skill_error("Invalid frame_range", "frame_range must contain [start, end] with start <= end.")
    try:
        import bpy

        written, warnings, error, material_check = _export_by_format(bpy, target, format_key, object_names, opts, frame_range)
        if error:
            return error
        return _result_for_export(f"Exported {format_key.upper()}: {target}", target, written, warnings, opts, material_check)
    except ImportError:
        return skill_error("Blender not available", "bpy could not be imported")
    except Exception as exc:
        return skill_exception(exc, message=f"Failed to export {target}")


def export_fbx(path: str, object_names: Sequence[str] | None = None, options: Mapping[str, Any] | None = None) -> dict:
    """Export FBX."""
    return export_file(path=path, format="fbx", object_names=object_names, options=options)


def export_obj(path: str, object_names: Sequence[str] | None = None, options: Mapping[str, Any] | None = None) -> dict:
    """Export OBJ."""
    return export_file(path=path, format="obj", object_names=object_names, options=options)


def export_gltf(path: str, object_names: Sequence[str] | None = None, options: Mapping[str, Any] | None = None) -> dict:
    """Export glTF or GLB."""
    return export_file(path=path, format="gltf", object_names=object_names, options=options)


def export_usd(path: str, object_names: Sequence[str] | None = None, options: Mapping[str, Any] | None = None) -> dict:
    """Export USD."""
    return export_file(path=path, format="usd", object_names=object_names, options=options)


def export_alembic(
    path: str,
    object_names: Sequence[str] | None = None,
    frame_range: Sequence[int] | None = None,
    options: Mapping[str, Any] | None = None,
) -> dict:
    """Export Alembic."""
    return export_file(path=path, format="alembic", object_names=object_names, options=options, frame_range=frame_range)


def _get_store(scene: Any) -> dict[str, Any]:
    raw = scene.get(_PRESET_STORE_KEY, "{}") if callable(getattr(scene, "get", None)) else "{}"
    if isinstance(raw, dict):
        return dict(raw)
    try:
        payload = json.loads(raw)
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _save_store(scene: Any, store: dict[str, Any]) -> None:
    scene[_PRESET_STORE_KEY] = json.dumps(store, sort_keys=True)


def list_export_presets() -> dict:
    """List scene-stored export presets."""
    try:
        import bpy

        store = _get_store(bpy.context.scene)
        presets = [
            {"name": name, "format": data.get("format"), "option_count": len(data.get("options", {}))}
            for name, data in sorted(store.items())
        ]
        return skill_success(
            f"Found {len(presets)} export preset(s)",
            presets=presets,
            count=len(presets),
            prompt="Use load_export_preset to inspect options or batch_export to apply a preset.",
        )
    except ImportError:
        return skill_error("Blender not available", "bpy could not be imported")
    except Exception as exc:
        return skill_exception(exc, message="Failed to list export presets")


def save_export_preset(name: str, format: str, options: Mapping[str, Any]) -> dict:  # noqa: A002
    """Save a scene-stored export preset."""
    if not name or not name.strip():
        return skill_error("Invalid name", "name must be a non-empty preset name.")
    opts, error = _mapping(options, "options")
    if error:
        return error
    format_key = format.lower()
    if format_key not in _EXPORT_FORMATS:
        return skill_error("Unsupported export format", f"Format '{format_key}' is not exportable.")
    try:
        import bpy

        store = _get_store(bpy.context.scene)
        store[name] = {"name": name, "format": format_key, "options": opts}
        _save_store(bpy.context.scene, store)
        return skill_success(
            f"Saved export preset {name}",
            name=name,
            format=format_key,
            normalized_options=opts,
            preset_count=len(store),
            prompt="Use batch_export with preset_name to reuse these options.",
        )
    except ImportError:
        return skill_error("Blender not available", "bpy could not be imported")
    except Exception as exc:
        return skill_exception(exc, message=f"Failed to save export preset {name}")


def load_export_preset(name: str) -> dict:
    """Load a scene-stored export preset."""
    try:
        import bpy

        store = _get_store(bpy.context.scene)
        preset = store.get(name)
        if preset is None:
            return skill_error(f"Preset not found: {name}", f"No export preset named '{name}'.")
        return skill_success(
            f"Loaded export preset {name}",
            name=name,
            format=preset.get("format"),
            normalized_options=preset.get("options", {}),
            prompt="Use batch_export or a format-specific export tool with these options.",
        )
    except ImportError:
        return skill_error("Blender not available", "bpy could not be imported")
    except Exception as exc:
        return skill_exception(exc, message=f"Failed to load export preset {name}")


def delete_export_preset(name: str) -> dict:
    """Delete a scene-stored export preset."""
    try:
        import bpy

        store = _get_store(bpy.context.scene)
        if name not in store:
            return skill_error(f"Preset not found: {name}", f"No export preset named '{name}'.")
        del store[name]
        _save_store(bpy.context.scene, store)
        return skill_success(
            f"Deleted export preset {name}",
            name=name,
            preset_count=len(store),
            prompt="Use list_export_presets to inspect remaining presets.",
        )
    except ImportError:
        return skill_error("Blender not available", "bpy could not be imported")
    except Exception as exc:
        return skill_exception(exc, message=f"Failed to delete export preset {name}")


def batch_export(items: Sequence[Mapping[str, Any]], preset_name: str | None = None) -> dict:
    """Run multiple exports with optional preset options."""
    if isinstance(items, (str, bytes)) or not items:
        return skill_error("Invalid items", "items must be a non-empty list of export item objects.")
    try:
        import bpy

        preset = {}
        if preset_name:
            store = _get_store(bpy.context.scene)
            preset = store.get(preset_name)
            if preset is None:
                return skill_error(f"Preset not found: {preset_name}", f"No export preset named '{preset_name}'.")
        results = []
        written_files = []
        warnings = []
        for item in items:
            if not isinstance(item, Mapping):
                return skill_error("Invalid batch item", "Every batch export item must be an object.")
            path = item.get("path")
            if not path:
                return skill_error("Invalid batch item", "Every batch export item must include a non-empty path.")
            format_key = str(item.get("format") or preset.get("format") or "").lower()
            options = dict(preset.get("options", {}))
            options.update(dict(item.get("options") or {}))
            target, error = _path(str(path), create_parent=True)
            if error:
                return error
            format_key, error = _format_from_path(target, format_key)
            if error:
                return error
            written, item_warnings, error, material_check = _export_by_format(
                bpy,
                target,
                format_key,
                item.get("object_names"),
                options,
                item.get("frame_range"),
            )
            if error:
                return error
            written_files.extend(written)
            warnings.extend(item_warnings)
            results.append(
                {"path": str(target), "format": format_key, "written_files": written, "warnings": item_warnings, **material_check}
            )
        return skill_success(
            f"Batch exported {len(results)} item(s)",
            preset_name=preset_name,
            results=results,
            written_files=written_files,
            warnings=warnings,
            count=len(results),
            prompt="Use file_exists or import_file to validate exported files.",
        )
    except ImportError:
        return skill_error("Blender not available", "bpy could not be imported")
    except Exception as exc:
        return skill_exception(exc, message="Failed to run batch export")


def _camera_info(camera: Any) -> dict[str, Any]:
    data = getattr(camera, "data", None)
    return {
        "camera_name": camera.name,
        "data_name": getattr(data, "name", None),
        "lens": getattr(data, "lens", None),
        "sensor_width": getattr(data, "sensor_width", None),
        "location": [float(value) for value in getattr(camera, "location", [0.0, 0.0, 0.0])],
        "rotation_euler": [float(value) for value in getattr(camera, "rotation_euler", [0.0, 0.0, 0.0])],
    }


def get_shot_info(camera_name: str | None = None, frame_range: Sequence[int] | None = None) -> dict:
    """Return camera, frame-range, and render metadata for shot export."""
    if frame_range is not None:
        if isinstance(frame_range, (str, bytes)) or len(frame_range) != 2 or int(frame_range[0]) > int(frame_range[1]):
            return skill_error("Invalid frame_range", "frame_range must contain [start, end] with start <= end.")
    try:
        import bpy

        scene = bpy.context.scene
        camera = bpy.data.objects.get(camera_name) if camera_name else getattr(scene, "camera", None)
        if camera is None:
            return skill_error(
                "Camera not found",
                f"No camera named '{camera_name}'." if camera_name else "Scene has no active camera.",
            )
        if getattr(camera, "type", None) != "CAMERA":
            return skill_error(f"{camera.name} is not a camera", f"Object type is {getattr(camera, 'type', None)}.")
        frames = list(frame_range) if frame_range else [int(scene.frame_start), int(scene.frame_end)]
        return skill_success(
            f"Shot info for {camera.name}",
            camera=_camera_info(camera),
            frame_range=frames,
            fps=getattr(scene.render, "fps", None),
            resolution=[getattr(scene.render, "resolution_x", None), getattr(scene.render, "resolution_y", None)],
            prompt="Use export_camera to write camera metadata or export_alembic/export_fbx for animated shots.",
        )
    except ImportError:
        return skill_error("Blender not available", "bpy could not be imported")
    except Exception as exc:
        return skill_exception(exc, message="Failed to get shot info")


def export_camera(camera_name: str, path: str, format: str = "json", frame_range: Sequence[int] | None = None) -> dict:  # noqa: A002
    """Write camera and shot metadata to a JSON file."""
    if format.lower() != "json":
        return skill_error("Unsupported camera export format", "Only json camera export is currently supported.")
    target, error = _path(path, create_parent=True)
    if error:
        return error
    try:
        info = get_shot_info(camera_name=camera_name, frame_range=frame_range)
        if not info.get("success"):
            return info
        payload = info["context"]
        target.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        return skill_success(
            f"Exported camera metadata: {target}",
            camera_name=camera_name,
            filepath=str(target),
            format="json",
            written_files=[str(target)],
            shot_info=payload,
            prompt="Use the JSON file with downstream shot, camera, or layout tooling.",
        )
    except Exception as exc:
        return skill_exception(exc, message=f"Failed to export camera metadata to {target}")
