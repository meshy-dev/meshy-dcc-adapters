"""Import an asset described by an AssetDescriptor into the active Blender scene.

Consumes the shared meshy_dcc_core.asset_import contract and delegates to
Blender-native import operators via the existing _interchange_ops module.

Textures listed in ``descriptor.extra.textures`` (one per material channel)
become one material assigned to the imported meshes when ``material_mode`` is
``as_authored``.

The caller may delete the source file and its folder as soon as the import
returns, so every image the import loads from disk is packed into the .blend
data before the import reports success.
"""

from __future__ import annotations

import os
import re
from typing import Any, List, Mapping, Optional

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


def _pick_variant(descriptor: AssetDescriptor) -> AssetFileVariant | None:
    """Pick the variant to import: the preferred one Blender can read, else the first it can read."""
    from meshy_dcc_blender._interchange_ops import _FORMAT_EXTENSIONS

    readable = [v for v in descriptor.variants if os.path.splitext(v.local_path)[1].lower() in _FORMAT_EXTENSIONS]
    for variant in readable:
        if variant.preferred:
            return variant
    return readable[0] if readable else None


def _placement_matrix(placement: PlacementHint) -> Any:
    import math

    from mathutils import Euler, Matrix

    translate = (list(placement.translate or []) + [0.0, 0.0, 0.0])[:3]
    rotate = [math.radians(float(v)) for v in (list(placement.rotate or []) + [0.0, 0.0, 0.0])[:3]]
    scale = (list(placement.scale or []) + [1.0, 1.0, 1.0])[:3]
    return Matrix.LocRotScale(translate, Euler(rotate, "XYZ"), scale)


def _apply_placement(
    bpy: Any,
    imported_names: list[str],
    placement: PlacementHint,
) -> list[ImportWarning]:
    """Place the imported asset by its root objects.

    The hint is applied on top of the transform each root got from the
    importer (axis and unit conversion included), and children keep their
    place under their root. With ``parent_name`` the roots are parented with
    the hint relative to that object. Returns any warnings encountered.
    """
    warnings: list[ImportWarning] = []
    objects = [obj for obj in (bpy.data.objects.get(name) for name in imported_names) if obj is not None]
    names = {obj.name for obj in objects}
    roots = [obj for obj in objects if obj.parent is None or obj.parent.name not in names]

    parent = None
    if placement.parent_name:
        parent = bpy.data.objects.get(placement.parent_name)
        if parent is None:
            warnings.append(
                ImportWarning(
                    code=ImportWarningCode.UNKNOWN,
                    message=f"Parent object '{placement.parent_name}' not found",
                )
            )
    hint = _placement_matrix(placement) if (placement.translate or placement.rotate or placement.scale) else None

    for obj in roots:
        if parent is not None:
            obj.parent = parent
            obj.matrix_parent_inverse.identity()
        if hint is not None:
            # matrix_basis writes through whichever rotation mode the object uses.
            obj.matrix_basis = hint @ obj.matrix_basis
    return warnings


#: Scene-wide settings an import must not change (Blender's FBX importer sets
#: the frame rate, its USD and Alembic importers set the frame range).
_SCENE_SETTINGS = (
    ("render", "fps"),
    ("render", "fps_base"),
    (None, "frame_start"),
    (None, "frame_end"),
    (None, "frame_current"),
)


#: Material channels of ``descriptor.extra.textures`` and whether each holds colour (sRGB) data.
_TEXTURE_CHANNELS = {
    "base_color": True,
    "metallic": False,
    "roughness": False,
    "metallic_roughness": False,
    "normal": False,
    "emission": True,
    "height": False,
}


def _texture_channels(desc: AssetDescriptor) -> dict:
    textures = (desc.extra or {}).get("textures")
    if not isinstance(textures, Mapping):
        return {}
    return {str(channel): path for channel, path in textures.items() if isinstance(path, str) and path}


def _bind_texture_channels(
    bpy: Any, imported_names: list[str], textures: Mapping[str, str], name: str
) -> list[ImportWarning]:
    """Build one material from the channel *textures* and assign it to the imported meshes.

    It replaces the materials the file carried: the caller lists these
    textures because they are the asset's look. Returns warnings for channels
    that were not bound.
    """
    warnings: list[ImportWarning] = []
    unknown = sorted(set(textures) - set(_TEXTURE_CHANNELS))
    if unknown:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNSUPPORTED_FEATURE,
                message=f"Texture channel(s) not used: {', '.join(unknown)}",
            )
        )
    meshes = [obj for obj in (bpy.data.objects.get(n) for n in imported_names) if getattr(obj, "type", None) == "MESH"]
    if not meshes:
        return warnings

    missing = []
    colour_spaces = []
    loaded = {}
    for channel in _TEXTURE_CHANNELS:
        if channel not in textures:
            continue
        if channel == "metallic_roughness" and {"metallic", "roughness"} <= set(textures):
            continue
        try:
            image = bpy.data.images.load(textures[channel], check_existing=False)
        except Exception as exc:  # noqa: BLE001 - a missing texture must not fail the import
            missing.append(f"{channel}: {exc}")
            continue
        if not _TEXTURE_CHANNELS[channel]:
            try:
                image.colorspace_settings.name = "Non-Color"
            except Exception as exc:  # noqa: BLE001 - e.g. an OCIO config without that space
                colour_spaces.append(f"{channel}: {exc}")
        loaded[channel] = image
    if missing:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MISSING_TEXTURES,
                message=f"{len(missing)} texture(s) could not be loaded",
                detail="; ".join(missing),
            )
        )
    if colour_spaces:
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.UNSUPPORTED_FEATURE,
                message="Data texture(s) are read with the colour space Blender gave them, not Non-Color",
                detail="; ".join(colour_spaces),
            )
        )
    if not loaded:
        # Nothing to build from: the file's own materials stay.
        return warnings

    material = bpy.data.materials.new(name)
    if getattr(material, "node_tree", None) is None:
        material.use_nodes = True
    nodes, links = material.node_tree.nodes, material.node_tree.links
    bsdf = next((n for n in nodes if n.type == "BSDF_PRINCIPLED"), None) or nodes.new("ShaderNodeBsdfPrincipled")
    output = next((n for n in nodes if n.type == "OUTPUT_MATERIAL"), None) or nodes.new("ShaderNodeOutputMaterial")
    if not output.inputs["Surface"].is_linked:
        links.new(bsdf.outputs["BSDF"], output.inputs["Surface"])

    def image(channel: str) -> Any:
        if channel not in loaded:
            return None
        node = nodes.new("ShaderNodeTexImage")
        node.image = loaded[channel]
        return node

    for channel, socket in (("base_color", "Base Color"), ("metallic", "Metallic"), ("roughness", "Roughness")):
        node = image(channel)
        if node is not None:
            links.new(node.outputs["Color"], bsdf.inputs[socket])
    node = image("metallic_roughness")
    if node is not None:
        # glTF packing: roughness in green, metallic in blue.
        split = nodes.new("ShaderNodeSeparateColor")
        links.new(node.outputs["Color"], split.inputs["Color"])
        if "roughness" not in loaded:
            links.new(split.outputs["Green"], bsdf.inputs["Roughness"])
        if "metallic" not in loaded:
            links.new(split.outputs["Blue"], bsdf.inputs["Metallic"])
    node = image("normal")
    if node is not None:
        normal_map = nodes.new("ShaderNodeNormalMap")
        links.new(node.outputs["Color"], normal_map.inputs["Color"])
        links.new(normal_map.outputs["Normal"], bsdf.inputs["Normal"])
    node = image("emission")
    if node is not None:
        links.new(node.outputs["Color"], bsdf.inputs["Emission Color"])
        bsdf.inputs["Emission Strength"].default_value = 1.0
    node = image("height")
    if node is not None:
        displacement = nodes.new("ShaderNodeDisplacement")
        links.new(node.outputs["Color"], displacement.inputs["Height"])
        links.new(displacement.outputs["Displacement"], output.inputs["Displacement"])

    for obj in meshes:
        obj.data.materials.clear()
        obj.data.materials.append(material)
    return warnings


#: Image sources whose pixels Blender reads from a file and can pack.
_PACKABLE_SOURCES = ("FILE", "TILED")


def _image_pointers(bpy: Any) -> set:
    return {image.as_pointer() for image in bpy.data.images}


def _pack_new_images(bpy: Any, before: set) -> ImportWarning | None:
    """Pack every image the import loaded from disk; return a warning naming those that could not be packed.

    FBX and OBJ importers reference textures by path, so without this the
    scene loses them once the source folder is deleted.
    """
    unpacked = []
    for image in bpy.data.images:
        if image.as_pointer() in before or image.packed_file is not None:
            continue
        if image.source not in _PACKABLE_SOURCES or not image.filepath:
            continue
        try:
            image.pack()
        except Exception as exc:  # noqa: BLE001 - a missing texture must not fail the import
            unpacked.append(f"{image.name}: {exc}")
            continue
        if image.packed_file is None:
            unpacked.append(f"{image.name}: not packed")
    if not unpacked:
        return None
    return ImportWarning(
        code=ImportWarningCode.MISSING_TEXTURES,
        message=f"{len(unpacked)} texture(s) could not be packed into the scene and will be missing",
        detail="; ".join(unpacked),
    )


def _action_pointers(bpy: Any) -> set:
    return {action.as_pointer() for action in bpy.data.actions}


def _animated_data(bpy: Any, imported_names: list[str]) -> list:
    """The imported objects and shape keys that carry animation."""
    objects = [obj for obj in (bpy.data.objects.get(name) for name in imported_names) if obj is not None]
    shape_keys = [getattr(getattr(obj, "data", None), "shape_keys", None) for obj in objects]
    return [data for data in (*objects, *shape_keys) if getattr(data, "animation_data", None) is not None]


def _fbx_animation_name(action_name: str, requested: list) -> str:
    """The animation in *action_name*, which the FBX importer builds as ``<object>|<animation>|<layer>``.

    It leaves out a layer named like the animation, and the animation can have a
    ``|`` too. *requested* has the names the file holds, as far as the caller
    knows them; without it only the usual layer name is taken off.
    """
    name = action_name.partition("|")[2] or action_name
    known = [full for full in requested if name == full or name.startswith(f"{full}|")]
    if not known and len(action_name.encode()) >= 60:
        # Blender 4.5 cuts names to 63 bytes, and shorter still to add ".001".
        start = re.sub(r"\.\d{3}$", "", name)
        known = [full for full in requested if full.startswith(start)]
        known = known if len(known) == 1 else []
    return max(known, key=len) if known else re.sub(r"\|BaseLayer(\.\d{3})?$", "", name)


def _imported_animations(bpy: Any, imported_names: list[str], before: set, suffix: str, requested: list) -> list[str]:
    """Name the actions the import created after the file's animations, and return those names."""
    # The glTF importer stashes each action on an NLA track that keeps the
    # name when the scene already has an action called that.
    tracks = {
        strip.action.as_pointer(): track.name
        for data in _animated_data(bpy, imported_names)
        for track in data.animation_data.nla_tracks
        for strip in track.strips
        if strip.action is not None
    }
    names = []
    for action in [action for action in bpy.data.actions if action.as_pointer() not in before]:
        name = tracks.get(action.as_pointer(), action.name)
        if suffix == ".fbx":
            name = _fbx_animation_name(name, requested)
        names.append(name)
        # Blender adds a number when the user's scene already has the name.
        action.name = name
    return names


def _remove_animations(bpy: Any, imported_names: list[str], before: set) -> None:
    for data in _animated_data(bpy, imported_names):
        data.animation_data_clear()
        # Clearing keeps the pose of the current frame.
        for bone in getattr(getattr(data, "pose", None), "bones", ()):
            bone.matrix_basis.identity()
    bpy.data.batch_remove([action for action in bpy.data.actions if action.as_pointer() not in before])


def _best_effort(message: str, code: str, step: Any, *args: Any) -> list[ImportWarning]:
    """Run a step that follows a finished import; an error in it becomes a warning, not a failed import."""
    try:
        return list(step(*args))
    except Exception as exc:  # noqa: BLE001 - the asset is already in the scene
        return [ImportWarning(code=code, message=message, detail=f"{type(exc).__name__}: {exc}")]


def _exception_name(exc: BaseException) -> str:
    """The class name of *exc*; a lower-case one gets its module: struct.error is StructError."""
    kind = type(exc)
    if kind.__module__ in ("struct", "zlib", "socket") and kind.__name__.islower():
        return kind.__module__.capitalize() + kind.__name__.capitalize()
    return kind.__name__


def _error_meta(name: str) -> dict:
    return {"dcc.error": {"type": name}} if re.fullmatch(r"[A-Z][A-Za-z0-9_]{1,47}", name) else {}


def _failed(message: str, warnings: Optional[List[ImportWarning]] = None) -> dict:
    """A failed ImportToSceneResult for an error envelope's context, so callers get error_message."""
    return ImportToSceneResult(success=False, warnings=list(warnings or []), error_message=message).to_dict()


def _scene_settings(scene: Any) -> dict:
    values = {}
    for owner, name in _SCENE_SETTINGS:
        target = getattr(scene, owner) if owner else scene
        values[(owner, name)] = getattr(target, name)
    return values


def _restore_scene_settings(scene: Any, before: dict) -> ImportWarning | None:
    """Put back any scene setting the importer changed; return a warning naming them."""
    changed = []
    for (owner, name), value in before.items():
        target = getattr(scene, owner) if owner else scene
        current = getattr(target, name)
        if current != value:
            changed.append(f"{name} {current} -> {value}")
            setattr(target, name, value)
    if not changed:
        return None
    return ImportWarning(
        code=ImportWarningCode.UNSUPPORTED_FEATURE,
        message=(
            "The file's frame rate and frame range were not applied; the scene keeps its own, "
            "so imported keys stay on the file's frame numbers"
        ),
        detail="; ".join(changed),
    )


def _apply_material_mode(bpy: Any, imported_names: list[str], material_mode: str) -> list[ImportWarning]:
    warnings: list[ImportWarning] = []

    # Handle material mode
    if material_mode == MaterialMode.DEFAULT_GRAY:
        for name in imported_names:
            obj = bpy.data.objects.get(name)
            if obj and hasattr(obj, "material_slots"):
                for slot in obj.material_slots:
                    if slot.material:
                        # Replace with default gray material
                        mat = bpy.data.materials.get("meshy_dcc_default_gray")
                        if not mat:
                            mat = bpy.data.materials.new("meshy_dcc_default_gray")
                            mat.diffuse_color = (0.5, 0.5, 0.5, 1.0)
                        slot.material = mat
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MATERIAL_FALLBACK,
                message="Materials replaced with default gray per material_mode",
            )
        )

    elif material_mode == MaterialMode.SKIP:
        for name in imported_names:
            obj = bpy.data.objects.get(name)
            # ``material_slots`` is read-only; the slots live on the data block.
            materials = getattr(getattr(obj, "data", None), "materials", None) if obj else None
            if materials is not None:
                materials.clear()
        warnings.append(
            ImportWarning(
                code=ImportWarningCode.MATERIAL_FALLBACK,
                message="Materials removed per material_mode=skip",
            )
        )

    return warnings


def import_to_scene(
    descriptor: Mapping[str, Any],
    material_mode: str = MaterialMode.AS_AUTHORED,
    placement: Optional[Mapping[str, Any]] = None,
    target_collection: Optional[str] = None,
    skip_existing: bool = False,
    extra: Optional[Mapping[str, Any]] = None,
) -> dict:
    """Import an asset into the active Blender scene.

    The scene's frame rate and frame range stay as they were: Blender's own
    importers (FBX, USD) overwrite them with the file's values, so they are put
    back after the import and a warning says what the file asked for.

    Args:
        descriptor: AssetDescriptor dict (from meshy_dcc_core.asset_import).
        material_mode: Material handling mode (as_authored, default_gray, skip).
        placement: Optional placement hint dict.
        target_collection: Optional collection name.
        skip_existing: Skip if asset_id already present in scene.
        extra: Caller hints from the ImportToSceneRequest. With ``animation``
            false no animation is kept, and ``animation_names`` lists those
            the file holds, to report any that is missing.

    Returns:
        ActionResultModel dict with ImportToSceneResult in context.
    """
    try:
        import bpy
    except ImportError as exc:
        return skill_error(
            "Blender not available",
            "host_unavailable",
            _meta=_error_meta(_exception_name(exc)),
            **_failed("Blender not available"),
        )

    try:
        desc = AssetDescriptor.from_dict(descriptor)
        desc.validate()
    except Exception as exc:
        return skill_error(
            f"Invalid AssetDescriptor: {exc}",
            "invalid_descriptor",
            _meta=_error_meta(_exception_name(exc)),
            **_failed(f"Invalid AssetDescriptor: {exc}"),
        )
    try:
        placement_hint = PlacementHint.from_dict(placement) if placement else None
    except Exception as exc:
        return skill_error(
            f"Invalid placement: {exc}",
            "invalid_placement",
            _meta=_error_meta(_exception_name(exc)),
            **_failed(f"Invalid placement: {exc}"),
        )

    # Skip existing check
    if skip_existing:
        # Objects an earlier import tagged with this asset_id; a name that merely
        # contains the id belongs to some other object.
        existing = [
            obj.name
            for obj in bpy.data.objects
            if hasattr(obj, "get") and obj.get("meshy_dcc_asset_id") == desc.asset_id
        ]
        if existing:
            skipped = ImportToSceneResult(
                success=True,
                imported_nodes=existing,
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
            f"No file variant Blender can import for '{desc.asset_id}'",
            "unsupported_format",
            **_failed(f"No file variant Blender can import for '{desc.asset_id}'"),
        )

    filepath = variant.local_path
    suffix = os.path.splitext(filepath)[1].lower()
    hints = extra or {}
    animate = hints.get("animation") is not False

    scene = bpy.context.scene
    settings_before = _scene_settings(scene)
    images_before = _image_pointers(bpy)
    actions_before = _action_pointers(bpy)
    from meshy_dcc_blender._interchange_ops import import_file

    try:
        # A rig without animations still carries a placeholder in its FBX.
        options = {"use_anim": False} if suffix == ".fbx" and not animate else None
        result = import_file(path=filepath, collection_name=target_collection, options=options)
        imported_names = result.get("context", {}).get("imported_object_names", []) if result.get("success") else []
        if isinstance(imported_names, str):
            imported_names = [n.strip() for n in imported_names.split(",") if n.strip()]
        warnings = _apply_material_mode(bpy, imported_names, material_mode) if imported_names else []
    except Exception as exc:
        restored = _restore_scene_settings(scene, settings_before)
        return skill_error(
            "Blender could not import the model",
            "import_failed",
            _meta=_error_meta(_exception_name(exc)),
            **_failed(str(exc), [restored] if restored else []),
        )
    settings_warning = _restore_scene_settings(scene, settings_before)
    if settings_warning is not None:
        warnings.append(settings_warning)
    if not result.get("success"):
        # The interchange operator already caught the exception. Keep only its class.
        name = result.get("_meta", {}).get("dcc.error", {}).get("type", "")
        message = result.get("message") or "Import failed"
        return skill_error(message, "import_failed", _meta=_error_meta(name), **_failed(message, warnings))
    if not imported_names:
        message = "Import finished but added no objects"
        return skill_error(message, "nothing_imported", **_failed(message, warnings))

    # The objects are in the scene now: tag them first, so skip_existing finds
    # them whatever the steps below do.
    for name in imported_names:
        obj = bpy.data.objects.get(name)
        if obj:
            obj["meshy_dcc_asset_id"] = desc.asset_id

    if not animate:
        _remove_animations(bpy, imported_names, actions_before)
    requested = hints.get("animation_names")
    requested = [name for name in requested if isinstance(name, str)] if isinstance(requested, list) else []
    animations = _imported_animations(bpy, imported_names, actions_before, suffix, requested)
    animation_fields, animation_warnings = check_imported_animations(animations, hints)
    warnings.extend(animation_warnings)

    textures = _texture_channels(desc)
    if textures and (material_mode or MaterialMode.AS_AUTHORED) == MaterialMode.AS_AUTHORED:
        warnings.extend(
            _best_effort(
                "The textures in descriptor.extra.textures could not be applied",
                ImportWarningCode.MATERIAL_FALLBACK,
                _bind_texture_channels,
                bpy,
                imported_names,
                textures,
                desc.asset_id,
            )
        )
    pack_warning = _pack_new_images(bpy, images_before)
    if pack_warning is not None:
        warnings.append(pack_warning)

    if placement_hint:
        warnings.extend(
            _best_effort(
                "The placement could not be applied",
                ImportWarningCode.UNKNOWN,
                _apply_placement,
                bpy,
                imported_names,
                placement_hint,
            )
        )

    result = ImportToSceneResult(
        success=True,
        imported_nodes=imported_names,
        warnings=warnings,
        extra=animation_fields,
    )

    return skill_success(
        f"Imported '{desc.asset_id}' into scene ({len(imported_names)} node(s))",
        **result.to_dict(),
        prompt=f"Imported {len(imported_names)} object(s). Use list_objects or get_scene_info to inspect.",
    )


@skill_entry
def main(**kwargs) -> dict:
    """Keep unexpected host exceptions in the scene import result format."""
    try:
        return import_to_scene(**kwargs)
    except Exception as exc:  # noqa: BLE001 - host errors outside the known failure paths
        message = "The model import failed unexpectedly"
        return skill_error(message, "import_failed", _meta=_error_meta(_exception_name(exc)), **_failed(message))


if __name__ == "__main__":
    from meshy_dcc_core.skill import run_main

    run_main(main)
