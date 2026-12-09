---
name: houdini-import-to-scene
description: >-
  Houdini cross-DCC asset import skill — consumes an AssetDescriptor, imports the
  asset file into a geo container via a File SOP, and returns an
  ImportToSceneResult. Use as the receiving end of the asset import pipeline
  after an asset-source skill resolves the descriptor.
license: MIT
compatibility: "meshy-dcc-houdini 0.1+, Houdini 20.5+, meshy-dcc-core 0.2.0+"
allowed-tools: Bash Read Write Edit
metadata:
  meshy-dcc:
    dcc: houdini
    layer: domain
    stage: import
    version: "1.0.0"
    tags: [houdini, asset-import, pipeline, destructive]
    search-hint: >-
      import to scene, asset import, import asset, import fbx, import obj,
      import usd, import abc, import gltf, import glb, cross-dcc import,
      asset descriptor
    search-aliases: [import to scene, asset import, import asset, cross dcc import, import descriptor, houdini import]
    intent: "Import an asset described by an AssetDescriptor into a Houdini geo container and return an ImportToSceneResult."
    recall-context:
      app_type: houdini
      domain: io
      workflow_stage: import
      task_category: import
    preconditions:
      - type: software
        name: houdini
        version: ">=20.5"
    side-effects:
      creates: true
      modifies: true
      imports: true
      targets: [scene_node, geo_container]
    produces: [scene_node, import_result]
    requires:
      - asset-source
    tools: tools.yaml
---

# houdini-import-to-scene

Houdini asset import skill that consumes a validated `AssetDescriptor` from
the shared `meshy_dcc_core.asset_import` contract and imports the asset file into
a Houdini geo container via a File SOP. Returns a typed `ImportToSceneResult`
with imported node names and any non-fatal warnings.

Load this skill after `asset-source` resolves the descriptor.

The request fields are tool arguments: `descriptor`, `material_mode`,
`placement`, `target_collection`, `skip_existing` and `extra`. A file that
cooks to no geometry, or whose reader reports errors, is a failed import (the
container is removed), never an empty success. The import only adds a geo
container and its reader node; the scene's frame rate, playbar range and units
are never changed. Geometry is read at the current frame, so animation is not
imported. Checked on Houdini 22.0 on Windows; earlier versions are not
verified on a real Houdini.

The scene does not depend on the imported file afterwards, so the caller may
delete it: the reader SOP is hard-locked, which saves its cooked geometry in
the .hip file, and an OBJ's `map_Kd` texture is copied before the shader points
at it, into `tex/<container>/` beside a saved .hip file or, for an unsaved
scene, into `meshy_dcc/tex/<container>/` in the user's Houdini directory.

With `material_mode: as_authored`, the textures in `descriptor.extra.textures`
(`base_color`, `metallic`, `roughness`, `normal`, `emission`, `height`) are
copied to the same place and become one principled shader bound to the geo
container, in place of the carrier's materials. A packed `metallic_roughness`
texture is reported and not used unless separate `metallic` and `roughness`
textures come with it. When none of the listed textures can be used or
copied, the carrier's own materials are imported instead and the textures are
reported.

## Tools

| Tool | Category | Description |
|------|----------|-------------|
| `import_to_scene` | Import | Import an asset from an AssetDescriptor into a Houdini geo container |

## Material handling

A File SOP carries geometry only — Houdini does not rebuild the shading networks
stored in an interchange carrier. `material_mode` therefore has to be honoured
explicitly, and the outcome has to be reported rather than assumed.

| `material_mode` | Behaviour |
|-----------------|-----------|
| `as_authored` (default) | Decode the carrier and rebuild its materials as `principledshader::2.0` nodes under `/mat`, then bind the first one to the geo container through `shop_materialpath`. Supported carriers: glTF/GLB, OBJ+MTL, and USD (via Houdini's bundled `pxr` bindings). |
| `default_gray` | Create and bind one neutral gray material. |
| `skip` | Geometry only; no materials and no warnings. |

The decode outcome is reported in `extra.status`:

| `status` | Meaning | Warning |
|-----------|---------|---------|
| `as_authored` | Every material the carrier declares was decoded and created (`materials_lost` is 0) and its required channels were applied. | no |
| `partial` | Material nodes were created, but a required channel or texture could not be applied. | **yes** |
| `default_gray` | A neutral gray material was created and bound. | no |
| `no_materials` | The carrier was read and genuinely carries no materials. | **no** — nothing was lost |
| `carrier_unreadable` | The carrier declares materials that could not be read (missing `.mtl` sidecar, unknown `usemtl` name, dangling glTF material index, truncated GLB, USD stage that will not open, USD material with no readable `UsdPreviewSurface`: no surface shader, or none that authors `diffuseColor`, as with `arnold:standard_surface` or MaterialX). When only *some* USD materials are readable, those are still imported and `materials_lost` counts the rest. | **yes** |
| `import_incomplete` | Materials were decoded but no node could be created in the scene for some or all of them. | **yes** |
| `decode_failed` | The carrier could not be decoded at all. | **yes** |
| `unsupported_format` | This adapter has no material path for the format (fbx, abc, bgeo, …). | **yes** |

Only `no_materials` is quiet: a carrier that never had a material loses
nothing. Everything else attaches a `material_fallback` warning naming the
actual cause:

```json
{"code": "material_fallback",
 "message": "material_mode='as_authored' was requested but the authored materials were not imported: the carrier declares materials that could not be read (OBJ declares mtllib asset.mtl but mtllib sidecar(s) not found: asset.mtl)",
 "detail": "file=/data/assets/showcase.obj; format=obj"}
```

A material can also be created with the wrong look: if the shader does not
expose a channel that carries the base look (`base_color`, `metallic`,
`roughness`, or an OBJ `map_Kd` texture), the import reports it in
`extra.unapplied_required` **and** warns, with `status` `partial` rather than a
clean `as_authored`. Optional channels (`opacity`,
`emissive`) are only recorded in `extra.unapplied_parameters`.

Material accounting is always machine-readable in `ImportToSceneResult.extra`:

```json
{"material_mode": "as_authored", "status": "as_authored",
 "materials_detected": 1, "materials_imported": 1, "materials_lost": 0,
 "material_paths": ["/mat/asset_brushed_metal"],
 "material_assignments": [{"object": "/obj/asset", "material": "/mat/asset_brushed_metal", "parm": "shop_materialpath"}],
 "unapplied_parameters": [], "unapplied_required": []}
```

`materials_detected` counts what the carrier declares, readable or not;
`materials_lost` is the part of that which did not reach the scene, counted from
the nodes actually created. A USD stage with two materials where only one is
readable reports `"materials_detected": 2, "materials_imported": 1,
"materials_lost": 1` and `"status": "carrier_unreadable"`, never `as_authored`.
When the carrier cannot be read at all (a truncated GLB, a stage that will not
open) it does not say how many materials it declared, so `materials_lost` stays
0: trust `status` and the warning, not the count.

Check `warnings[].code == "material_fallback"` and `extra.materials_lost`
before treating an import as look-complete — a silent `success: true` means the
geometry arrived, not that the look did.

The asset path is expanded (`~`, environment variables) exactly once, before it
is handed to both the File SOP and the material decoder, so `$ASSETS/x.glb`
cannot reach the geometry import while missing the material decode.

OBJ/MTL also binds `map_Kd` to the Principled base-colour texture and enables
it. Nested relative `mtllib` paths and quoted filenames are kept; textures
resolve relative to their MTL sidecar and must lie inside the OBJ's folder. A
missing file, a URL or UNC path, a path or symlink that leaves the folder, or a
texture option is reported as `partial` with `material_fallback`.

Known limits: only surface PBR values (base colour, metallic, roughness,
emissive, opacity) and plain local OBJ diffuse textures are translated. Other
texture slots, UDIM sets and non-PBR shader graphs are not rebuilt, and a
multi-material carrier binds its first material to the container.

## Gateway flow

```
search_skills("asset import") → load_skill("asset-source") → call("search_assets", {query: "table"})
→ AssetDescriptor → load_skill("houdini-import-to-scene") → call("import_to_scene", {descriptor: ...})
→ ImportToSceneResult
```
