---
name: meshy-openusd
description: >-
  Domain skill — Bring a Meshy model into an OpenUSD stage: copy a Meshy USDZ
  (or a .usd/.usda/.usdc export) into the project, reference it under the
  stage's default prim, read back its meshes, UVs, material bindings and every
  texture, then validate the stage and package it as one self-contained USDZ.
  GLB/glTF is not imported; the error names the USDZ route.
license: MIT
compatibility: "Python 3.9+; meshy-dcc-core 0.2.x, 0.3.x or 0.4.x; requires pxr (usd-core) OpenUSD runtime"
allowed-tools: Bash Read Write
metadata:
  meshy-dcc:
    dcc: openusd
    layer: domain
    version: "0.1.5"
    search-hint: >-
      Meshy import model usdz usd stage reference payload material texture
      UsdPreviewSurface UV readback validate package self-contained usdz glb
    tags: "openusd, usd, usdz, meshy, import, material, texture, package"
    tools: tools.yaml
---

# Meshy models in OpenUSD

1. Download the model from Meshy as **USDZ**. A USDZ carries the mesh, its UVs
   and a UsdPreviewSurface material with every PBR texture (base color,
   normal, roughness, metallic and so on). GLB is refused with
   `unsupported_format`: download the USDZ instead, or import the GLB with the
   Blender connector and export USDZ from there.
2. `import_model {"model_path": "<download>.usdz"}` copies the model into the
   project's `assets/` (a loose `.usd`/`.usda`/`.usdc` is packaged into one
   USDZ there first, so its textures come along) and references it at
   `/World/<model name>` in `scene.usda`, creating the stage with the model's
   up axis and units when it does not exist. Pass `prim_name`, `arc:
   "payload"`, and `translate` / `rotate` / `scale` as needed. The model may
   live anywhere; the stage, assets and packages are written only inside the
   workspace roots (the project first).
3. Check the result's `readback` (or call `inspect_model`): `mesh_count`,
   `point_count`, `face_count`, `meshes[].uv_primvars`, `meshes[].material`,
   `materials[].surface` and `parameters`, and `materials[].textures[]` with
   the surface `inputs` each texture feeds, its `file` and `resolved`.
   `complete: true` means every mesh has UVs and a material and every texture
   resolves; `problems` lists what is missing.
4. Compose the scene with `openusd-stage`, `openusd-light-camera` and
   `openusd-material` as needed.
5. `validate_and_package` runs `openusd_validate__validate_stage`, refuses
   errors, `UNRESOLVED_REFERENCE`, `UNBOUND_MATERIAL` and textures that do not
   resolve (`not_ready_to_package`, with the issues), then writes
   `packages/<stage>.usdz` and reopens it to confirm the meshes and textures
   read back from inside the package. A previous package is replaced only by
   one that reads back. The package is self-contained: it opens without the
   project, for example in Blender's USD importer.

## What a package carries

Packages built by `import_model` (from a loose layer) and `validate_and_package`
carry USD layers (`.usd`, `.usda`, `.usdc`, `.usdz`) and images (`.png`,
`.jpg`, `.jpeg`, `.bmp`, `.tga`, `.hdr`, `.exr`, `.avif`, `.tif`, `.tiff`)
only. Any other file a layer points at is left out and listed in
`skipped_dependencies`; every dependency from outside the source file's folder
is listed in `external_dependencies`, so you can see what came from elsewhere.

A loose `.usd`/`.usda`/`.usdc` can point at any file on the machine, including
images outside its folder, which are packaged. Import loose USD files only from
a source you trust, and check `external_dependencies` before sharing a
package. A USDZ is copied as it is and brings nothing from outside itself.
A corrupt file is refused with `model_unreadable` (import) or
`stage_unreadable` (`inspect_model`).

`warnings` in the import result flag an up-axis or unit mismatch between the
model and an existing stage; USD does not convert them, so rotate or scale the
prim to match.
