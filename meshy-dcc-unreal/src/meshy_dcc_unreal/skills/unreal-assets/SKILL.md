---
name: unreal-assets
description: >-
  Domain skill - Unreal Engine Content Browser asset management: list, import,
  export, inspect, and delete assets. Use for package and asset operations in
  the Unreal Editor. Not for actor placement or transforms - use unreal-actors
  for that.
license: MIT
compatibility: Unreal Engine 5.0+, Python 3.9+
allowed-tools: Bash Read Write
metadata:
  meshy-dcc:
    dcc: unreal
    version: "0.1.0"
    layer: domain
    stage: interchange
    search-hint: "unreal content browser asset registry import export delete fbx glb texture package place level"
    tags: "unreal, assets, content-browser, import, export, pipeline"
    tools: tools.yaml
---

# Unreal Assets

## Importing a model into the open level

`import_asset` also takes a standard scene import request instead of
`source_path`: `descriptor` (with `asset_id` and absolute
`variants[].local_path`), `material_mode`, `placement`, `target_collection`,
`skip_existing` and `extra`. For a `.glb`, `.gltf` or `.fbx` variant:

- The model and the files it reads (a glTF's buffers and images, the images an
  FBX names beside it and its `.fbm` folder, the textures in
  `descriptor.extra.textures`) are copied to a work folder and Unreal imports
  the copies. Only local files are copied (a glTF's buffers whatever their
  names, images for everything else): nothing on a network share, no link
  that leads out of the model's folder, and a listed texture elsewhere only
  when no link or junction is on its way. A glTF that refers outside its
  folder and an FBX that names a file on a network share or another host (any
  URL) are refused with `external_reference`; a model that cannot be read
  whole (a GLB cut short, broken JSON, a key given twice) with
  `model_unreadable`.
- The assets go into a new `/Game/Imports/<name>` folder (`extra.content_root`
  picks another folder below `/Game`), with `_2`, `_3`... added when the
  folder already holds assets, and are saved. The project keeps them after
  the originals are deleted. Each asset names the file it was copied from as
  its source, so Unreal's Reimport reads that file, not the deleted copy.
- With `extra.skeletal: true`, or `extra.animation: true` when `skeletal` is not
  given, an FBX is imported as a skeletal mesh; one without a skin falls back to
  a static mesh with an `animation_stripped` warning. A GLB brings its skeleton
  and animation along. `extra.animation: false` keeps no animation.
- Each animation is one AnimSequence. Unreal puts the model's name before the
  animation's, or calls one on its own `<model>_Anim`. With
  `extra.animation_names` (the names in the file) each gets its own name, unless
  another imported asset has it, and one that did not arrive is reported as
  `missing_animations`. The result's `extra` lists the names in
  `imported_animations`.
- With `material_mode: as_authored` and a `base_color` texture, the listed
  textures become one material `M_<name>` on every slot: sRGB base colour and
  emission, a normal map with its green channel flipped, linear metallic and
  roughness, or a packed `metallic_roughness` map read by channel (G
  roughness, B metallic). Without `base_color` the model keeps its own
  materials. A height map is reported as unused.
- Each mesh is placed in the open level as one actor named after
  `descriptor.extra.display_name` or `asset_id` (`_2`... when an actor has the
  name), through one undo transaction, with the model's base at
  `placement.translate` (default the world origin); `placement.rotate` and
  `scale` apply too, and `target_collection` is the World Outliner folder.
  With an engine map open, or `extra.place: false`, nothing is placed.
- The result has `success`, `imported_nodes` (the actor labels, or the mesh
  asset names when nothing was placed) and `warnings`. A model without a mesh
  is refused with `nothing_imported` and its folder removed; an FBX that gave
  no mesh because its file is empty, cut short or not an FBX is refused with
  `model_unreadable` instead. A step after the
  import that fails (material, placement) is a warning. The level is not
  saved, and project settings such as the frame rate are not changed.

## Detailed import verification

`import_asset` refuses a destination containing pre-existing unsaved assets.
After the synchronous import, it explicitly saves returned objects and assets
newly created or dirtied by that import inside the destination, including
materials and textures omitted from `AssetImportTask.imported_object_paths`.
The `persistence` receipt lists successful saves and failures. A partial save
returns an error while leaving imported assets available for inspection; it is
not rolled back. Saving is not a fresh-session reload verification.

Call `get_asset_info` with an exact object path, `include_dependencies: true`
and `include_details: true` after import. Details report each observation as
`observed` (including a real zero/empty value) or `unavailable` with a reason.
Static meshes include per-LOD render vertices/triangles/sections, section-to-slot
mapping, screen sizes, local bounds in centimeters, collision counts, material
slots, parent materials, global parameters and package dirty state. Material
property readbacks and instance overrides are raw evidence, not a synthesized
effective shader result. Layer parameters are outside the global parameter scope.

Direct dependency load checks exclude script packages explicitly. This is not a
recursive dependency closure or proof of saved disk state. Native SpeedTree wind
binding is not reflected by this contract; shader parameters are not dynamic wind
validation. The tool does not save assets, change the level or render a preview.

Tools for Content Browser asset discovery, import, export, inspection, and deletion.

Static Groom imports require `HairStrands` and `AlembicHairImporter`. Generic
imports of `.usd`, `.usda`, `.usdc`, or `.usdz` require `USDImporter`. These
dependencies are checked before an import task or Content Browser mutation is
created, and failures include the exact missing plugin names.

## Scripts

- `list_assets`
- `import_asset`
- `import_groom_cache`
- `import_static_groom`
- `export_asset`
- `get_asset_info`
- `delete_asset`
- `create_ocio_configuration`
