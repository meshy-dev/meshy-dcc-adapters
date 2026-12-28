"""Helpers for 3ds Max geometry import/export skill scripts."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from meshy_dcc_3dsmax._fbx_time import apply_source_timeline, range_from_0, verify_timeline_after_import
from meshy_dcc_3dsmax._fbx_upright import fbx_moves
from meshy_dcc_3dsmax._scene_utils import iter_scene_nodes, node_identity

SUPPORTED_IMPORT_FORMATS = {
    ".fbx": "fbx",
    ".obj": "obj",
    ".3ds": "3ds",
}
SUPPORTED_EXPORT_FORMATS = {
    ".fbx": "fbx",
    ".obj": "obj",
}
FBX_UNITS = {"mm", "cm", "dm", "m", "km", "in", "ft", "yd"}
FBX_UP_AXIS = {"Y", "Z"}
FBX_IMPORT_MODES = {"create", "merge", "exmerge"}
# How the scene timeline is aligned with the FBX file's own time settings:
# "source" adopts them, "union" widens the range instead of shrinking it,
# "off" leaves the scene untouched (and still reports the mismatch).
FBX_TIMELINE_MODES = {"source", "union", "off"}

#: ``ConvertUnit`` value for each 3ds Max system unit the FBX importer can convert to.
_SYSTEM_UNITS = {
    "inches": "in",
    "feet": "ft",
    "millimeters": "mm",
    "centimeters": "cm",
    "meters": "m",
    "kilometers": "km",
}
_AUTOMATIC_UNITS = Path(__file__).resolve().with_name("automatic_units.fbximportpreset")
_FBX_IMPORT_SETTERS = ("FbxImporterSetParam", "FBXImporterSetParam", "FBXIMPSetParam")

_IMPORT_PLUGINS = {
    "fbx": ("FBXIMP", "FbxImporter"),
    "obj": ("OBJIMP", "ObjImporter"),
}
_EXPORT_PLUGINS = {
    "fbx": ("FBXEXP", "FbxExporter"),
    "obj": ("OBJEXP", "ObjExporter"),
}


def io_success(message: str, **data: Any) -> Dict[str, Any]:
    """Return a consistent success envelope."""
    return {"success": True, "status": "success", "message": message, "data": data}


def io_error(message: str, **data: Any) -> Dict[str, Any]:
    """Return a consistent error envelope."""
    return {"success": False, "status": "error", "message": message, "data": data}


def file_info(path: Path) -> Dict[str, Any]:
    """Return JSON-safe file metadata."""
    exists = path.exists()
    return {
        "path": str(path),
        "name": path.name,
        "extension": path.suffix.lower(),
        "exists": exists,
        "is_file": path.is_file() if exists else False,
        "size_bytes": path.stat().st_size if path.is_file() else None,
    }


def resolve_import_file(
    file_path: str, expected_format: Optional[str] = None
) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
    """Validate an existing import file path."""
    path = Path(file_path).expanduser()
    format_name = _format_from_path(path, SUPPORTED_IMPORT_FORMATS, expected_format)
    if format_name is None:
        return None, io_error(
            "Unsupported geometry import format",
            file=file_info(path),
            supported_formats=sorted(set(SUPPORTED_IMPORT_FORMATS.values())),
        )
    if not path.exists():
        return None, io_error("Geometry file does not exist", file=file_info(path), format=format_name)
    if not path.is_file():
        return None, io_error("Geometry path is not a file", file=file_info(path), format=format_name)
    return path, None


def resolve_export_file(
    output_path: str,
    *,
    expected_extension: str,
    overwrite: bool,
) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
    """Validate an export target path."""
    path = Path(output_path).expanduser()
    expected = expected_extension.lower()
    if not expected.startswith("."):
        expected = ".{}".format(expected)
    if path.suffix.lower() != expected:
        return None, io_error("Output path extension must be {}".format(expected), file=file_info(path))
    if not path.parent.exists():
        return None, io_error("Output directory does not exist", file=file_info(path), parent=str(path.parent))
    if path.exists() and not path.is_file():
        return None, io_error("Output path exists and is not a file", file=file_info(path))
    if path.exists() and not overwrite:
        return None, io_error("Output file already exists; pass overwrite=true to replace it", file=file_info(path))
    return path, None


def import_geometry_file(
    runtime: Any,
    file_path: Path,
    *,
    format_name: str,
    fbx_options: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Import one geometry file and return created node identities.

    The FBX importer's settings belong to the user, and 3ds Max keeps them for
    the next import, so they are put back afterwards whatever happens.
    """
    if format_name != "fbx":
        return _import_geometry_file(runtime, file_path, format_name=format_name, fbx_options=fbx_options)
    with contextlib.suppress(Exception):
        # The importer has no settings to read until its plug-in is loaded.
        runtime.pluginManager.loadClass(runtime.FBXIMP)
    options = fbx_options or {}
    names = [name for name, _value in _fbx_import_settings(runtime, options)]
    problems: List[str] = []
    automatic = _converts_by_itself(runtime)
    system_unit = _system_unit(runtime)
    if automatic and options.get("units"):
        names.remove("ConvertUnit")  # Writing it back would end the automatic unit.
    elif automatic and (system_unit is None or str(_fbx_import_setting(runtime, "ConvertUnit")) != system_unit):
        # Either 3ds Max will update this unit by itself, or another tool wrote it and it would stay.
        _resume_automatic_units(runtime)
    # ScaleConversion is put back last, in case writing the unit changes it.
    names.sort(key="ScaleConversion".__eq__)
    try:
        with _borrowed_fbx_settings(runtime, names, problems):
            result = _import_geometry_file(runtime, file_path, format_name=format_name, fbx_options=fbx_options)
            if result.get("success") and not options.get("units"):
                problems.extend(_size_warnings(runtime, not automatic))
    finally:
        if automatic and options.get("units") and _resume_automatic_units(runtime):
            if system_unit is not None:
                # The next best thing: right for as long as the scene keeps its unit.
                _apply_options(runtime, _FBX_IMPORT_SETTERS, [("ConvertUnit", system_unit)])
            problems.append(
                "Importing with units='{}' ended 3ds Max's automatic FBX unit conversion, for your own imports too, "
                "until 3ds Max is restarted".format(options["units"])
            )
    result["data"]["warnings"].extend(problems)
    return result


def _import_geometry_file(
    runtime: Any,
    file_path: Path,
    *,
    format_name: str,
    fbx_options: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    before = _node_keys(iter_scene_nodes(runtime))
    # Without an undo record 3ds Max may not see that the scene changes from here on, also when the import fails.
    with contextlib.suppress(Exception):
        runtime.setSaveRequired(True)
    warnings = []
    timeline = None
    if format_name == "fbx":
        warnings.extend(apply_fbx_import_options(runtime, fbx_options or {}))
        # The 3ds Max FBX importer keeps the scene's own time settings, so a
        # 24 fps clip imported into a 30 fps scene no longer matches its source
        # frame-for-frame. Align the timeline before importing so frame N here
        # is frame N there. See _fbx_time for why this must happen first.
        timeline = apply_source_timeline(runtime, file_path, fbx_options, fbx_moves)
        warnings.extend(timeline.pop("warnings", []))

    try:
        plugin = _plugin(runtime, _IMPORT_PLUGINS.get(format_name, ()))
        args = [str(file_path), _no_prompt(runtime)]
        kwargs = {"using": plugin} if plugin is not None else {}
        still = format_name == "fbx" and (fbx_options or {}).get("include_animation") is False
        with range_from_0(runtime) if still else contextlib.nullcontext():
            result = runtime.importFile(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        created_nodes = [node for node in iter_scene_nodes(runtime) if _node_key(node) not in before]
        timeline = verify_timeline_after_import(runtime, timeline)
        if timeline is not None:
            warnings.extend(timeline.pop("warnings", []))
        return io_error(
            "Geometry import failed",
            file=file_info(file_path),
            format=format_name,
            warnings=warnings,
            timeline=timeline,
            exception_type=type(exc).__name__,
            error=str(exc),
            created_nodes=[node_identity(node) for node in created_nodes],
            created_count=len(created_nodes),
            recovery="Inspect the scene before retrying; import may have partially modified existing nodes.",
        )

    # The importer can reset the time settings it was handed, so the timeline
    # is checked again and restored before the result is reported.
    timeline = verify_timeline_after_import(runtime, timeline)
    if timeline is not None:
        warnings.extend(timeline.pop("warnings", []))

    after_nodes = iter_scene_nodes(runtime)
    created_nodes = [node for node in after_nodes if _node_key(node) not in before]
    if result is False:
        return io_error(
            "Geometry import did not complete",
            file=file_info(file_path),
            format=format_name,
            warnings=warnings,
            timeline=timeline,
            created_nodes=[node_identity(node) for node in created_nodes],
            created_count=len(created_nodes),
            recovery="Inspect the scene before retrying; import may have partially modified existing nodes.",
        )
    return io_success(
        "Imported geometry",
        file=file_info(file_path),
        format=format_name,
        warnings=warnings,
        timeline=timeline,
        created_nodes=[node_identity(node) for node in created_nodes],
        created_count=len(created_nodes),
    )


def export_geometry_file(
    runtime: Any,
    output_path: Path,
    *,
    format_name: str,
    selected_only: bool,
    fbx_options: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Export geometry and return counts plus observed output metadata."""
    warnings = []
    nodes = _export_nodes(runtime, selected_only)
    material_count = _material_count(runtime)
    if format_name == "fbx":
        warnings.extend(apply_fbx_export_options(runtime, fbx_options or {}))

    try:
        plugin = _plugin(runtime, _EXPORT_PLUGINS.get(format_name, ()))
        args = [str(output_path), _no_prompt(runtime)]
        kwargs = {"selectedOnly": bool(selected_only)}
        if plugin is not None:
            kwargs["using"] = plugin
        result = runtime.exportFile(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        return io_error(
            "Geometry export failed",
            file=file_info(output_path),
            format=format_name,
            selected_only=bool(selected_only),
            exception_type=type(exc).__name__,
            error=str(exc),
            warnings=warnings,
        )

    output = file_info(output_path)
    if result is False or not output["is_file"] or not output["size_bytes"]:
        return io_error(
            "Geometry export did not complete",
            file=output,
            format=format_name,
            selected_only=bool(selected_only),
            exported_node_count=len(nodes),
            material_count=material_count,
            warnings=warnings,
        )
    return io_success(
        "Exported geometry",
        file=file_info(output_path),
        format=format_name,
        selected_only=bool(selected_only),
        exported_node_count=len(nodes),
        exported_nodes=[node_identity(node) for node in nodes],
        material_count=material_count,
        warnings=warnings,
    )


def apply_fbx_import_options(runtime: Any, options: Mapping[str, Any]) -> List[str]:
    """Apply supported FBX import options and return warnings."""
    return _apply_options(runtime, _FBX_IMPORT_SETTERS, _fbx_import_settings(runtime, options))


def _fbx_import_settings(runtime: Any, options: Mapping[str, Any]) -> List[Tuple[str, Any]]:
    """The FBX importer settings for one import.

    Skinning and morphs are always asked for: another tool may have left them
    off, and the importer then drops them without a word.
    """
    settings: List[Tuple[str, Any]] = [("Skin", True), ("Shape", True)]
    mode = options.get("mode")
    if mode is not None:
        settings.append(("Mode", _max_name(runtime, str(mode))))
    settings.extend(_unit_settings(runtime, options.get("units")))
    if options.get("up_axis") is not None:
        settings.append(("UpAxis", str(options["up_axis"]).upper()))
    if options.get("include_animation") is not None:
        settings.append(("Animation", bool(options["include_animation"])))
    return settings


def _unit_settings(runtime: Any, units: Optional[str]) -> List[Tuple[str, Any]]:
    """What it takes to bring the model in at its real size; nothing when 3ds Max converts by itself.

    Writing ``ConvertUnit`` once ends the automatic conversion, and the settings
    do not show it: the user's own imports would come in at the wrong size.
    """
    settings: List[Tuple[str, Any]] = [] if _converts_by_itself(runtime) else [("ScaleConversion", True)]
    unit = units or (_system_unit(runtime) if settings else None)
    if unit is not None and (units or str(_fbx_import_setting(runtime, "ConvertUnit")) != unit):
        settings.append(("ConvertUnit", str(unit)))
    return settings


def _converts_by_itself(runtime: Any) -> bool:
    return str(_fbx_import_setting(runtime, "ScaleConversion")).lower() != "false"


def _resume_automatic_units(runtime: Any) -> List[str]:
    """Let 3ds Max choose the unit by itself again; returns what went wrong.

    Nothing else brings this back within a session, except resetting all of the
    user's import settings.
    """
    return _apply_options(runtime, _FBX_IMPORT_SETTERS, [("LoadImportPresetFile", str(_AUTOMATIC_UNITS))])


def _size_warnings(runtime: Any, was_off: bool) -> List[str]:
    """Say so when the file just imported was not converted to the scene's unit."""
    system_unit, used = _system_unit(runtime), _fbx_import_setting(runtime, "ConvertUnit")
    if not _converts_by_itself(runtime) or (was_off and system_unit is None):
        return [
            "The FBX unit conversion is switched off in 3ds Max and could not be set to the scene's unit, so the model "
            "may have the wrong size. Check its size, or switch Automatic on in the FBX import settings and import again"
        ]
    # The automatic conversion leaves the unit it used in this setting.
    if system_unit is None or used is None or str(used) == system_unit:
        return []
    return [
        "The model was converted to '{}' but the scene uses '{}', so its size is wrong: another tool set the FBX "
        "import unit. Restart 3ds Max and import again".format(used, system_unit)
    ]


def _system_unit(runtime: Any) -> Optional[str]:
    """The scene's system unit as a ``ConvertUnit`` value, when one unit is exactly that."""
    try:
        if float(runtime.units.SystemScale) != 1.0:
            return None
        return _SYSTEM_UNITS.get(str(runtime.units.SystemType).lstrip("#").lower())
    except (AttributeError, TypeError, ValueError):
        return None


@contextlib.contextmanager
def _borrowed_fbx_settings(runtime: Any, names: Sequence[str], problems: List[str]) -> Iterator[None]:
    """Put the FBX importer settings *names* back on the way out, adding what could not be to *problems*."""
    saved = {name: _fbx_import_setting(runtime, name) for name in names}
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is not None and str(_fbx_import_setting(runtime, name)) != str(value):
                _apply_options(runtime, _FBX_IMPORT_SETTERS, [(name, value)])
        # Checked once all are written, since one setting may change another.
        for name, value in saved.items():
            if value is None:
                problems.append("The FBX import setting {} could not be read, so it was not put back".format(name))
            elif str(_fbx_import_setting(runtime, name)) != str(value):
                problems.append("The FBX import setting {} could not be put back to {}".format(name, value))


def _fbx_import_setting(runtime: Any, name: str) -> Any:
    """Read one FBX importer setting; ``None`` when this 3ds Max does not have it."""
    try:
        value = runtime.execute('FBXImporterGetParam "{}"'.format(name))
    except Exception:  # noqa: BLE001 - pymxs raises host-specific errors
        return None
    return None if str(value).lower() in ("undefined", "unsupplied") else value


def apply_fbx_export_options(runtime: Any, options: Mapping[str, Any]) -> List[str]:
    """Apply supported FBX export options and return warnings."""
    fbx_options = []
    if options.get("units") is not None:
        fbx_options.append(("ConvertUnit", str(options["units"])))
    if options.get("up_axis") is not None:
        fbx_options.append(("UpAxis", str(options["up_axis"]).upper()))
    if options.get("include_animation") is not None:
        fbx_options.append(("Animation", bool(options["include_animation"])))
    if options.get("embed_textures") is not None:
        fbx_options.append(("EmbedTextures", bool(options["embed_textures"])))
    if options.get("ascii") is not None:
        fbx_options.append(("ASCII", bool(options["ascii"])))
    return _apply_options(runtime, ("FbxExporterSetParam", "FBXExporterSetParam", "FBXEXPSetParam"), fbx_options)


def fbx_option_error(
    *,
    units: Optional[str] = None,
    up_axis: Optional[str] = None,
    mode: Optional[str] = None,
    timeline_mode: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Return an error for unsupported FBX options."""
    if units is not None and units not in FBX_UNITS:
        return io_error("Unsupported FBX unit", units=units, supported_units=sorted(FBX_UNITS))
    if up_axis is not None and up_axis.upper() not in FBX_UP_AXIS:
        return io_error("Unsupported FBX up_axis", up_axis=up_axis, supported_up_axis=sorted(FBX_UP_AXIS))
    if mode is not None and mode not in FBX_IMPORT_MODES:
        return io_error("Unsupported FBX import mode", mode=mode, supported_modes=sorted(FBX_IMPORT_MODES))
    if timeline_mode is not None and timeline_mode not in FBX_TIMELINE_MODES:
        return io_error(
            "Unsupported FBX timeline_mode",
            timeline_mode=timeline_mode,
            supported_timeline_modes=sorted(FBX_TIMELINE_MODES),
        )
    return None


def _format_from_path(path: Path, supported: Mapping[str, str], expected_format: Optional[str]) -> Optional[str]:
    if expected_format:
        expected = expected_format.lower().lstrip(".")
        if expected not in set(supported.values()):
            return None
        if supported.get(path.suffix.lower()) != expected:
            return None
        return expected
    return supported.get(path.suffix.lower())


def _node_key(node: Any) -> Tuple[Optional[int], str]:
    handle = getattr(node, "handle", None)
    try:
        object_id = int(handle) if handle is not None else None
    except (TypeError, ValueError):
        object_id = None
    return object_id, str(getattr(node, "name", ""))


def _node_keys(nodes: Iterable[Any]) -> set:
    return {_node_key(node) for node in nodes}


def _export_nodes(runtime: Any, selected_only: bool) -> List[Any]:
    if selected_only:
        try:
            return list(runtime.selection)
        except Exception:  # noqa: BLE001
            return []
    return iter_scene_nodes(runtime)


def _material_count(runtime: Any) -> int:
    for attr in ("sceneMaterials", "materials"):
        try:
            values = getattr(runtime, attr)
            return len(list(values))
        except Exception:  # noqa: BLE001
            continue
    return 0


def _plugin(runtime: Any, names: Sequence[str]) -> Any:
    for name in names:
        try:
            value = getattr(runtime, name)
        except Exception:  # noqa: BLE001
            continue
        if value is not None:
            return value
    return None


def _no_prompt(runtime: Any) -> Any:
    return _max_name(runtime, "noPrompt")


def _max_name(runtime: Any, value: str) -> Any:
    for attr in ("Name", "name"):
        factory = getattr(runtime, attr, None)
        if callable(factory):
            try:
                return factory(value)
            except Exception:  # noqa: BLE001
                continue
    return "#{}".format(value)


def _apply_options(runtime: Any, setter_names: Sequence[str], options: Sequence[Tuple[str, Any]]) -> List[str]:
    if not options:
        return []
    setter = None
    for name in setter_names:
        candidate = getattr(runtime, name, None)
        if callable(candidate):
            setter = candidate
            break
    if setter is None:
        return ["FBX option setter is unavailable; 3ds Max defaults were used"]

    warnings = []
    for key, value in options:
        try:
            result = setter(key, value)
        except Exception as exc:  # noqa: BLE001
            warnings.append("Could not set FBX option {}: {}".format(key, exc))
            continue
        if str(result).lower() == "unsupplied":
            warnings.append("FBX option {} was not recognized by this 3ds Max version".format(key))
    return warnings
