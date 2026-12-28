---
name: blender-import-to-scene
description: >-
  Blender cross-DCC asset import skill — consumes an AssetDescriptor, opens the
  asset file in Blender, and returns an ImportToSceneResult. Use as the
  receiving end of the asset import pipeline after an asset-source skill
  resolves the descriptor.
license: "MIT"
allowed-tools: ["Bash", "Read"]
metadata:
  meshy-dcc:
    dcc: blender
    layer: domain
    stage: import
    version: "1.0.0"
    tags: [blender, asset-import, pipeline, destructive]
    search-hint: >-
      import to scene, asset import, import asset, import fbx, import obj,
      import usd, import gltf, import glb, cross-dcc import, asset descriptor
    search-aliases: [import to scene, asset import, import asset, cross dcc import, import descriptor, blender import]
    intent: "Import an asset described by an AssetDescriptor into the active Blender scene and return an ImportToSceneResult."
    recall-context:
      app_type: blender
      domain: io
      workflow_stage: import
      task_category: import
    preconditions:
      - type: software
        name: blender
        version: ">=4.0"
      - type: scene_state
        predicate: has_open_scene
    side-effects:
      creates: true
      modifies: true
      imports: true
      targets: [scene_node]
    produces: [scene_node, import_result]
    requires:
      - asset-source
    tools: tools.yaml
---

# blender-import-to-scene

Blender asset import skill that consumes a validated `AssetDescriptor` from
the shared `meshy_dcc_core.asset_import` contract and imports the asset file into
the active Blender scene. Returns a typed `ImportToSceneResult` with imported
node names and any non-fatal warnings.

Load this skill after `asset-source` resolves the descriptor.

The request fields are tool arguments: `descriptor`, `material_mode`,
`placement`, `target_collection`, `skip_existing` and `extra`. An import that
adds no object is a failure, never an empty success. The scene keeps its own
frame rate and frame range: Blender's FBX importer writes the file's frame
rate into the scene (its USD importer writes the frame range), so those
settings are put back after the import and a warning names what the file
asked for. Imported keys stay on the file's frame numbers.

Each animation in the file becomes an action with the file's name for it, plus
a number such as `.001` when the scene already has an action with that name.
The result's `extra` lists the file's names in `imported_animations`. With
`extra.animation: false` no action is kept; the caches that move a USD model
stay. With `extra.animation_names`, an animation that did not arrive is
reported as `missing_animations`.

`placement` moves the imported root objects: the hint is applied on top of
the transform the importer gave each root (its axis and unit conversion
included), and children keep their place under their root. With
`parent_name`, the roots are parented to that object and the hint is relative
to it. Imported objects are tagged with `meshy_dcc_asset_id` before any of
this, and an error in a step that follows the import (placement, textures) is
reported as a warning; the import itself still succeeds.

With `material_mode: as_authored`, the textures in `descriptor.extra.textures`
(`base_color`, `metallic`, `roughness`, `metallic_roughness` with roughness in
green and metallic in blue, `normal`, `emission`, `height`) become one
Principled BSDF material that replaces the file's materials on the imported
meshes; other channel names are reported and not used. When none of the
listed textures can be loaded, the file's own materials stay and the textures
are reported as `missing_textures`.

The scene does not depend on the imported file afterwards, so the caller may
delete it: every image the import loads from disk, including textures the FBX
and OBJ importers only reference by path, is packed into the .blend data
before the import reports success. An image that cannot be packed is reported
as `missing_textures`.

## Tools

| Tool | Category | Description |
|------|----------|-------------|
| `import_to_scene` | Import | Import an asset from an AssetDescriptor into the active Blender scene |

## Gateway flow

```
search_skills("asset import") → load_skill("asset-source") → call("search_assets", {query: "table"})
→ AssetDescriptor → load_skill("blender-import-to-scene") → call("import_to_scene", {descriptor: ...})
→ ImportToSceneResult
```
