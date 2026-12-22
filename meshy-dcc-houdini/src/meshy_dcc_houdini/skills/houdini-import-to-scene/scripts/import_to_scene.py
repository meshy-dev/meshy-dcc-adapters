"""Import an asset described by an AssetDescriptor into Houdini.

Consumes the shared meshy_dcc_core.asset_import contract and creates a geo
container with a File SOP to import the asset file. Returns a typed
ImportToSceneResult with imported node paths and any non-fatal warnings.

The caller may delete the source file and its folder as soon as the import
returns, so the imported scene must not read from them again: the reader SOP is
hard-locked (its cooked geometry is saved in the .hip file) and textures are
copied next to the scene before a shader points at them.

Textures listed in ``descriptor.extra.textures`` (one per material channel)
become one principled shader bound to the geo container when
``material_mode`` is ``as_authored``, in place of the carrier's materials.
"""

from __future__ import annotations

import filecmp
import os
import re
import shutil
from typing import Any, Callable, Mapping, Optional

from _asset_material_import import (
    build_materials,
    decode_materials_report,
    detect_material_format,
)
from meshy_dcc_core.asset_import import (
    AssetDescriptor,
    AssetFileVariant,
    ImportToSceneResult,
    ImportWarning,
    ImportWarningCode,
    MaterialMode,
    PlacementHint,
)
from meshy_dcc_core.skill import skill_entry, skill_error, skill_success

VALID_MATERIAL_MODES = (MaterialMode.AS_AUTHORED, MaterialMode.DEFAULT_GRAY, MaterialMode.SKIP)


def _safe_node_name(asset_id: str) -> str:
    """Convert an asset_id into a safe Houdini node name."""
    return re.sub(r"[^a-zA-Z0-9_]", "_", asset_id)


def _pick_variant(descriptor: AssetDescriptor) -> AssetFileVariant | None:
    """Pick the best file variant from the descriptor."""
    for variant in descriptor.variants:
        if variant.preferred:
            return variant
    if descriptor.variants:
        return descriptor.variants[0]
    return None


def _apply_placement(
    hou: Any,
    obj_node: Any,
    placement: PlacementHint,
) -> list[ImportWarning]:
    """Apply placement hints to the imported geo container.

    Returns any warnings encountered.
    """
    warnings: list[ImportWarning] = []

    if placement.translate:
        obj_node.setParms(
            {
                "tx": placement.translate[0] if len(placement.translate) > 0 else 0.0,
                "ty": placement.translate[1] if len(placement.translate) > 1 else 0.0,
                "tz": placement.translate[2] if len(placement.translate) > 2 else 0.0,
            }
        )

    if placement.rotate:
        obj_node.setParms(
            {
                "rx": placement.rotate[0] if len(placement.rotate) > 0 else 0.0,
                "ry": placement.rotate[1] if len(placement.rotate) > 1 else 0.0,
                "rz": placement.rotate[2] if len(placement.rotate) > 2 else 0.0,
            }
        )

    if placement.scale:
        obj_node.setParms(
            {
                "sx": placement.scale[0] if len(placement.scale) > 0 else 1.0,
                "sy": placement.scale[1] if len(placement.scale) > 1 else 1.0,
                "sz": placement.scale[2] if len(placement.scale) > 2 else 1.0,
            }
        )

    if placement.parent_name:
        parent = hou.node(placement.parent_name)
        if parent:
            obj_node.setInput(0, parent)
        else:
            warnings.append(
                ImportWarning(
                    code=ImportWarningCode.UNKNOWN,
                    message=f"Parent node '{placement.parent_name}' not found",
                )
            )

    return warnings


def _import_file_to_houdini(
    hou: Any,
    filepath: str,
    node_name: str,
    parent_path: str = "/obj",
) -> tuple[list[str], list[ImportWarning]]:
    """Import a file into a Houdini geo container via a File SOP (glTF: GLTF SOP).

    *filepath* must already be user- and variable-expanded (see
    :func:`_expand_path`) so the geometry import and the material decode agree
    on one single path.

    Returns (imported_node_paths, warnings).
    """
    warnings: list[ImportWarning] = []
    expanded = filepath

    if not os.path.exists(expanded):
        raise FileNotFoundError(f"Asset file not found: {expanded}")

    # Get or create the parent network
    parent = hou.node(parent_path)
    if parent is None:
        raise RuntimeError(f"Parent network not found: {parent_path}")

    # Create a geo container for the asset
    container = parent.createNode("geo", node_name=node_name)
    container_path = container.path()

    # Read the asset inside the container: the File SOP cannot parse glTF,
    # Houdini reads it with its GLTF SOP. Houdini 22 creates gltf::2.0, whose
    # file parm is gltffile; the earlier GLTF SOP calls it filename.
    try:
        if expanded.lower().endswith((".glb", ".gltf")):
            reader = container.createNode("gltf")
            file_parm = reader.parm("gltffile") or reader.parm("filename")
        else:
            reader = container.createNode("file")
            file_parm = reader.parm("file")
        if file_parm is None:
            raise RuntimeError(f"The {reader.type().name()} SOP has no file parameter to read {expanded}")
        file_parm.set(expanded)
    except Exception:
        container.destroy()
        raise

    # A file Houdini cannot read is a failed import, not an empty container.
    try:
        reader.cook(force=True)
    except Exception as exc:
        errors = "; ".join(reader.errors()) or str(exc)
        container.destroy()
        raise RuntimeError(f"Houdini could not read {expanded}: {errors}") from exc
    # A reader can also report its errors without raising from cook().
    errors = list(reader.errors())
    if errors:
        container.destroy()
        raise RuntimeError(f"Houdini could not read {expanded}: {'; '.join(errors)}")
    # Neither is a file that cooks to no geometry at all.
    geometry = reader.geometry()
    # Counted through intrinsics: points() would build one hou.Point per point.
    if geometry is None or not any(geometry.intrinsicValue(name) for name in ("pointcount", "primitivecount")):
        container.destroy()
        return [], warnings
    # Keep the cooked geometry in the scene: a hard-locked SOP saves it in the
    # .hip file and never reads the source file again, which the caller may
    # delete once this import returns.
    reader.setHardLocked(True)

    # Collect imported node names
    imported_nodes = [container_path]
    # List children of the geo container (generated by File SOP processing)
    for child in container.children():
        imported_nodes.append(child.path())

    return imported_nodes, warnings


def _exception_name(exc: BaseException) -> str:
    """The class name of *exc*; a lower-case one gets its module: struct.error is StructError."""
    kind = type(exc)
    if kind.__module__ in ("struct", "zlib", "socket") and kind.__name__.islower():
        return kind.__module__.capitalize() + kind.__name__.capitalize()
    return kind.__name__


def _error_meta(exc: BaseException) -> dict:
    name = _exception_name(exc)
    return {"dcc.error": {"type": name}} if re.fullmatch(r"[A-Z][A-Za-z0-9_]{1,47}", name) else {}


def _failed(message: str) -> dict:
    """A failed ImportToSceneResult for an error envelope's context, so callers get error_message."""
    return ImportToSceneResult(success=False, error_message=message).to_dict()


def _expand_path(filepath: str) -> str:
    """Expand ``~`` and environment variables in *filepath* exactly once."""
    return os.path.expandvars(os.path.expanduser(filepath))


def _texture_dir(hou: Any, folder: str) -> str:
    """Where this import's textures are kept, outside the folder they came from.

    A saved scene keeps them in ``tex/<folder>`` beside the .hip file; an
    unsaved one in the user's Houdini directory, since it has no folder yet.
    """
    if not hou.hipFile.isNewFile():
        base = os.path.join(os.path.dirname(hou.hipFile.path()), "tex")
    else:
        base = os.path.join(hou.homeHoudiniDirectory(), "meshy_dcc", "tex")
    return os.path.join(base, folder)


def _copy_out(source: Any, target_dir: str) -> str:
    """Copy *source* into *target_dir*, reusing an identical copy, and return the copy's path.

    *source* is a file path, or an image embedded in the carrier (``name`` and
    ``read()``), which is written out under its name.
    """
    os.makedirs(target_dir, exist_ok=True)
    if isinstance(source, str):
        name = os.path.basename(source)

        def same(target: str) -> bool:
            return filecmp.cmp(source, target, shallow=False)

        def write(target: str) -> None:
            shutil.copy2(source, target)

    else:
        name, data = source.name, source.read()

        def same(target: str) -> bool:
            with open(target, "rb") as handle:
                return handle.read() == data

        def write(target: str) -> None:
            with open(target, "wb") as handle:
                handle.write(data)

    stem, suffix = os.path.splitext(name)
    target = os.path.join(target_dir, stem + suffix)
    index = 1
    while os.path.exists(target):
        if same(target):
            return target
        target = os.path.join(target_dir, f"{stem}_{index}{suffix}")
        index += 1
    write(target)
    return target


def _persist_textures(specs: list, target_dir: Callable[[], str]) -> None:
    """Point each spec's textures at copies outside the source folder.

    A texture that cannot be copied is reported through the spec's texture
    issues, so the import warns instead of binding a path that will vanish.
    """
    for spec in specs:
        texture = spec.get("base_color_texture")
        if texture and not spec.get("base_color_texture_issue"):
            try:
                spec["base_color_texture"] = _copy_out(texture, target_dir())
            except Exception as exc:  # noqa: BLE001 - reported as an unapplied texture
                spec["base_color_texture"] = None
                spec["base_color_texture_issue"] = f"could not be copied out of the import folder: {exc}"
        kept = {}
        issues = spec.setdefault("channel_texture_issues", {})
        for channel, texture in (spec.get("channel_textures") or {}).items():
            try:
                kept[channel] = _copy_out(texture, target_dir())
            except Exception as exc:  # noqa: BLE001 - reported as an unapplied texture
                issues[channel] = f"could not be copied out of the import folder: {exc}"
        spec["channel_textures"] = kept


# The channels of ``descriptor.extra.textures`` that become shader textures,
# besides ``base_color``.
_DESCRIPTOR_CHANNELS = ("metallic", "roughness", "normal", "emission", "height")


def _channel_textures(desc: AssetDescriptor) -> dict:
    textures = (desc.extra or {}).get("textures")
    if not isinstance(textures, Mapping):
        return {}
    return {str(channel): path for channel, path in textures.items() if isinstance(path, str) and path}


def _texture_material(
    hou: Any, container: Any, textures: Mapping[str, str], name_prefix: str, texture_dir: Callable[[], str]
) -> dict:
    """Build one principled shader from the channel *textures* and bind it to *container*.

    It replaces the carrier's materials: the caller lists these textures
    because they are the asset's look. When none of them can be used, no
    shader is built (``materials_detected`` is 0) and the caller keeps the
    carrier's own materials; the returned warnings say why.
    """
    warnings: list = []
    unused = sorted(set(textures) - set(_DESCRIPTOR_CHANNELS) - {"base_color", "metallic_roughness"})
    if "metallic_roughness" in textures and not {"metallic", "roughness"} <= set(textures):
        unused.append("metallic_roughness (the principled shader needs separate metallic and roughness maps)")
    if unused:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNSUPPORTED_FEATURE,
                message="Texture channel(s) not used: {0}".format(", ".join(unused)),
            )
        )
    copies: dict = {}
    missing = []
    for channel, path in textures.items():
        if channel not in _DESCRIPTOR_CHANNELS and channel != "base_color":
            continue
        try:
            copies[channel] = _copy_out(path, texture_dir())
        except Exception as exc:  # noqa: BLE001 - reported, the import itself succeeded
            missing.append(f"{channel}: {exc}")
    if missing:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message="{0} texture(s) could not be kept beside the scene".format(len(missing)),
                detail="; ".join(missing),
            )
        )
    if not copies:
        return {"materials_detected": 0, "warnings": warnings}

    spec: dict = {
        "name": "textures",
        "base_color": [1.0, 1.0, 1.0],
        # A map multiplies its scalar, so the scalar is 1 only where a map is bound.
        "metallic": 1.0 if "metallic" in copies else 0.0,
        "roughness": 1.0 if "roughness" in copies else 0.5,
        "emissive": None,
        "opacity": 1.0,
        "channel_textures": {channel: copy for channel, copy in copies.items() if channel != "base_color"},
    }
    if "base_color" in copies:
        spec["base_color_texture"] = copies["base_color"]

    built = build_materials(hou, [spec], container, name_prefix=name_prefix)
    report = {
        "status": "as_authored" if built["created"] and not built["unapplied_required"] else "partial",
        "materials_detected": 1,
        "materials_imported": len(built["created"]),
        "materials_lost": 1 - len(built["created"]),
        "material_paths": list(built["created"]),
        "material_assignments": list(built["assigned"]),
        "unapplied_parameters": list(built["unapplied"]),
        "unapplied_required": list(built["unapplied_required"]),
        "warnings": warnings,
    }
    if not built["created"] or built["unapplied_required"]:
        report["warnings"].append(
            ImportWarning(
                code=ImportWarningCode.MATERIAL_FALLBACK,
                message="The texture material could not be built in full: {0}".format(
                    ", ".join(built["unapplied_required"]) or "no shader node could be created"
                ),
            )
        )
    return report


def _apply_material_mode(
    hou: Any,
    container: Any,
    material_mode: str,
    filepath: str,
    variant_format: Optional[str],
    name_prefix: str,
    texture_dir: Optional[Callable[[], str]] = None,
    textures: Optional[Mapping[str, str]] = None,
) -> dict:
    """Honour *material_mode* for the freshly imported *container*.

    The File-SOP import path carries geometry only, so ``as_authored`` has to be
    reconstructed from the carrier itself.  Whatever happens, the returned
    report tells the caller exactly how many materials landed and how many did
    not (``materials_lost``, counted against what reached the scene), so the
    import can warn instead of silently dropping the look of the asset.
    """
    report: dict = {
        "material_mode": material_mode,
        "materials_detected": 0,
        "materials_imported": 0,
        "materials_lost": 0,
        "material_paths": [],
        "material_assignments": [],
        "unapplied_parameters": [],
        "unapplied_required": [],
        "status": "skipped",
        "warnings": [],
    }

    if container is None:
        return report

    if material_mode == MaterialMode.SKIP:
        return report

    if material_mode == MaterialMode.DEFAULT_GRAY:
        built = build_materials(
            hou,
            [
                {
                    "name": "default_gray",
                    "base_color": [0.5, 0.5, 0.5],
                    "metallic": 0.0,
                    "roughness": 0.5,
                    "emissive": None,
                    "opacity": 1.0,
                }
            ],
            container,
            name_prefix=name_prefix,
        )
        report["status"] = "default_gray" if built["created"] else "failed"
        report["materials_detected"] = 1
        report["materials_imported"] = len(built["created"])
        report["materials_lost"] = 1 - len(built["created"])
        report["material_paths"] = list(built["created"])
        report["material_assignments"] = list(built["assigned"])
        if not built["created"]:
            report["warnings"].append(
                ImportWarning(
                    code=ImportWarningCode.MATERIAL_FALLBACK,
                    message=(
                        "material_mode='default_gray' was requested but no material could be created; "
                        "the imported geometry has no material assignment"
                    ),
                )
            )
        return report

    texture_warnings: list = []
    if textures and texture_dir is not None:
        textured = _texture_material(hou, container, textures, name_prefix, texture_dir)
        if textured["materials_detected"]:
            report.update(textured)
            return report
        # None of the listed textures could be used: keep the carrier's own look.
        texture_warnings = textured["warnings"]

    material_format = detect_material_format(filepath, variant_format)
    specs, status, decode_detail, declared = decode_materials_report(filepath, material_format)

    skipped: list = []
    if specs:
        if texture_dir is not None:
            _persist_textures(specs, texture_dir)
        # ``carrier_unreadable`` can still carry readable specs: the carrier was
        # partly decoded, and dropping those would lose more than the decoder
        # admitted to.
        built = build_materials(hou, specs, container, name_prefix=name_prefix)
        report["materials_imported"] = len(built["created"])
        report["material_paths"] = list(built["created"])
        report["material_assignments"] = list(built["assigned"])
        report["unapplied_parameters"] = list(built["unapplied"])
        report["unapplied_required"] = list(built["unapplied_required"])
        skipped = list(built["skipped"])

    # ``materials_detected`` counts what the carrier declares, readable or not;
    # ``materials_lost`` is what of that did not reach the scene, whether the
    # decoder could not read it or no node could be created for it.
    report["materials_detected"] = max(declared, len(specs or []))
    report["materials_lost"] = max(0, report["materials_detected"] - report["materials_imported"])
    if status != "decoded":
        report["status"] = status
    elif report["materials_lost"]:
        report["status"] = "import_incomplete"
    else:
        # A required channel or texture that no shader parm took is not the authored look.
        report["status"] = "partial" if report["unapplied_required"] else "as_authored"

    detail = "file={0}; format={1}".format(filepath, material_format or "unknown")

    def _fallback(reason: str) -> None:
        report["warnings"].append(
            ImportWarning(
                code=ImportWarningCode.MATERIAL_FALLBACK,
                message=(
                    "material_mode='as_authored' was requested but the authored materials were not imported: " + reason
                ),
                detail=detail,
            )
        )

    if status in ("unsupported_format", "decode_failed", "carrier_unreadable"):
        reason = {
            "unsupported_format": "this adapter has no material path for '{0}' carriers".format(
                material_format or "unknown"
            ),
            "decode_failed": "the carrier could not be decoded for materials",
            "carrier_unreadable": "the carrier declares materials that could not be read",
        }[status]
        if decode_detail:
            reason = "{0} ({1})".format(reason, decode_detail)
        _fallback(reason)
    elif skipped:
        # Decoded, but ``build_materials`` made no node for these: they never
        # reached the scene, whatever the decoded count says.
        _fallback("no material node could be created for {0}".format(", ".join(skipped)))
    elif report["unapplied_required"]:
        # Materials exist but the shader did not expose the parms that carry
        # the base look, so the imported material is not the authored one.
        _fallback(
            "required material channels could not be applied: {0}".format(", ".join(report["unapplied_required"]))
        )
    # ``no_materials`` is the only quiet outcome: the carrier was read and
    # genuinely carries no materials, so nothing was lost.
    report["warnings"] = texture_warnings + report["warnings"]
    return report


def import_to_scene(
    descriptor: Mapping[str, Any],
    material_mode: str = MaterialMode.AS_AUTHORED,
    placement: Optional[Mapping[str, Any]] = None,
    target_collection: Optional[str] = None,
    skip_existing: bool = False,
    extra: Optional[Mapping[str, Any]] = None,
) -> dict:
    """Import an asset into Houdini.

    Only a geo container and its reader node are added: the frame rate,
    playbar range and unit settings of the scene are never changed.

    Args:
        descriptor: AssetDescriptor dict (from meshy_dcc_core.asset_import).
        material_mode: Material handling mode (as_authored, default_gray, skip).
        placement: Optional placement hint dict.
        target_collection: Optional parent network path (default /obj).
        skip_existing: Skip if asset_id already present in the scene.
        extra: Caller hints from the ImportToSceneRequest (for example
            ``animation``); none of them changes how Houdini imports.

    Returns:
        ActionResultModel dict with ImportToSceneResult in context.  Material
        fidelity is reported through ``context.extra`` (``material_mode``,
        ``materials_detected``, ``materials_imported``, ``materials_lost``,
        ``material_paths``, ``material_assignments``) and, when ``as_authored``
        could not be honoured, through a ``material_fallback`` warning.
    """
    try:
        import hou  # noqa: PLC0415
    except ImportError as exc:
        return skill_error(
            "Houdini not available",
            "host_unavailable",
            _meta=_error_meta(exc),
            **_failed("Houdini not available"),
        )

    mode = material_mode or MaterialMode.AS_AUTHORED
    if mode not in VALID_MATERIAL_MODES:
        return skill_error(
            "Unsupported material_mode '{0}'".format(mode),
            "invalid_material_mode",
            material_mode=material_mode,
            supported_modes=list(VALID_MATERIAL_MODES),
            **_failed("Unsupported material_mode '{0}'".format(mode)),
        )

    try:
        desc = AssetDescriptor.from_dict(descriptor)
        desc.validate()
    except Exception as exc:
        return skill_error(
            f"Invalid AssetDescriptor: {exc}",
            "invalid_descriptor",
            _meta=_error_meta(exc),
            **_failed(f"Invalid AssetDescriptor: {exc}"),
        )
    try:
        placement_hint = PlacementHint.from_dict(placement) if placement else None
    except Exception as exc:
        return skill_error(
            f"Invalid placement: {exc}",
            "invalid_placement",
            _meta=_error_meta(exc),
            **_failed(f"Invalid placement: {exc}"),
        )

    node_name = _safe_node_name(desc.asset_id)
    parent_path = target_collection or "/obj"

    # Skip existing check
    if skip_existing:
        full_path = f"{parent_path.rstrip('/')}/{node_name}"
        if hou.node(full_path) is not None:
            skipped = ImportToSceneResult(
                success=True,
                imported_nodes=[full_path],
                extra={"asset_id": desc.asset_id, "skipped": True},
            )
            return skill_success(
                f"Asset '{desc.asset_id}' already present in scene (skipped)",
                **skipped.to_dict(),
                prompt="Asset is already in the scene. No import needed.",
            )

    # Pick variant
    variant = _pick_variant(desc)
    if variant is None:
        return skill_error(
            f"No file variant available for '{desc.asset_id}'",
            "invalid_descriptor",
            **_failed(f"No file variant available for '{desc.asset_id}'"),
        )

    # Expand exactly once: the geometry import and the material decode must
    # look at the same file (`$ASSETS/x.glb` used to reach the File SOP but
    # not the material decoder).
    filepath = _expand_path(variant.local_path)

    try:
        imported_nodes, warnings = _import_file_to_houdini(hou, filepath, node_name, parent_path)
    except Exception as exc:
        return skill_error(
            "Houdini could not import the model",
            "import_failed",
            _meta=_error_meta(exc.__cause__ or exc),
            **_failed(str(exc)),
        )
    if not imported_nodes:
        message = "Houdini read no geometry"
        return skill_error(message, "nothing_imported", **_failed(message))

    # Apply unit conversion: Houdini uses 1 unit = 1 meter natively
    if desc.meters_per_unit != 1.0:
        scale_factor = desc.meters_per_unit
        container = hou.node(imported_nodes[0]) if imported_nodes else None
        if container:
            current_scale = container.parm("scale")
            if current_scale:
                current_scale.set(scale_factor)

    # Apply placement
    if placement_hint:
        container = hou.node(imported_nodes[0]) if imported_nodes else None
        if container:
            placement_warnings = _apply_placement(hou, container, placement_hint)
            warnings.extend(placement_warnings)

    # Tag the container with asset_id for skip_existing support
    container = hou.node(imported_nodes[0]) if imported_nodes else None
    if container:
        container.setComment(f"meshy_dcc_asset_id: {desc.asset_id}")
        container.setUserData("meshy_dcc_asset_id", desc.asset_id)

    # Materials: the File SOP carries geometry only, so the requested mode has
    # to be honoured explicitly (and reported, never dropped in silence).
    material_report = _apply_material_mode(
        hou,
        container,
        mode,
        filepath,
        getattr(variant, "format", None),
        _safe_node_name(desc.asset_id) + "_",
        texture_dir=lambda: _texture_dir(hou, container.name()),
        textures=_channel_textures(desc),
    )
    warnings.extend(material_report.pop("warnings"))

    scene_nodes = list(imported_nodes) + list(material_report["material_paths"])
    result = ImportToSceneResult(
        success=True,
        imported_nodes=scene_nodes,
        warnings=warnings,
        extra=material_report,
    )

    imported_count = material_report["materials_imported"]
    material_note = "{0} material(s)".format(imported_count)
    if material_report["materials_lost"]:
        material_note += ", {0} lost".format(material_report["materials_lost"])
    if imported_count == 0 and mode != MaterialMode.SKIP:
        material_note += " (material_mode='{0}' was not honoured)".format(mode)

    return skill_success(
        f"Imported '{desc.asset_id}' into Houdini ({len(imported_nodes)} node(s), {material_note})",
        **result.to_dict(),
        prompt=(
            f"Imported {len(imported_nodes)} geometry node(s) into {parent_path}. "
            f"material_mode='{mode}' -> {material_report['status']}, "
            f"{imported_count} material(s) created at {material_report['material_paths'] or 'n/a'}."
            + (
                " WARNING: materials were dropped — see context.warnings (code=material_fallback)."
                if any(w.code == ImportWarningCode.MATERIAL_FALLBACK for w in warnings)
                else ""
            )
        ),
    )


@skill_entry
def main(**kwargs) -> dict:
    """Keep unexpected host exceptions in the scene import result format."""
    try:
        return import_to_scene(**kwargs)
    except Exception as exc:  # noqa: BLE001 - host errors outside the known failure paths
        message = "The model import failed unexpectedly"
        return skill_error(message, "import_failed", _meta=_error_meta(exc), **_failed(message))


if __name__ == "__main__":
    from meshy_dcc_core.skill import run_main

    run_main(main)
