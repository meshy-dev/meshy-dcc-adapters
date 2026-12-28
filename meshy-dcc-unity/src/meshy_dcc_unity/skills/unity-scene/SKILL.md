---
name: unity-scene
description: >-
  Domain skill — Inspect and edit the active Unity scene with typed, undoable
  GameObject operations. Use for hierarchy, object creation, transforms, scene
  saves, and importing an FBX or OBJ model into the scene. Not for asset
  settings or other asset imports — use unity-project.
license: MIT
compatibility: "Unity 2018.4.25f1+ (.NET 4.x); meshy-dcc-core 0.4.3 or a later 0.4.x"
allowed-tools: "python"
metadata:
  meshy-dcc:
    dcc: unity
    layer: domain
    version: "0.1.6"
    search-hint: "Unity scene hierarchy GameObject transform save Undo import model FBX OBJ"
    tags: "unity,scene,gameobject,transform,game-development"
    tools: tools.yaml
    depends: "dcc-diagnostics"
---

# Unity Scene

Inspect the hierarchy immediately before using instance IDs. Treat every Unity instance ID as an
opaque, session-scoped value and return it unchanged; Unity 6000.5+ emits decimal strings while
older Editors retain integer output for compatibility. Both forms are accepted as input. Object
creation and transform edits register with Unity Undo.

Do not automatically retry a timed-out mutation. Inspect the project and scene first because the
Editor may have completed the original request near the timeout boundary.

## Importing a model

`import_model {"path": "Assets/Models/model.fbx"}` imports an FBX or OBJ that is already below
`Assets/` and instantiates it once in the active scene with Undo; a keyed `material_textures` set
(with `material_root`, each file's byte count and SHA-256) maps to one Standard or URP Lit
material, as `meshy_unity__instantiate_model` did.

It also takes a standard scene import request instead of `path`: `descriptor` (with `asset_id`
and absolute `variants[].local_path`), `material_mode`, `placement`, `target_collection`,
`skip_existing` and `extra`. The `.fbx` or `.obj` variant and the files it reads (an OBJ's `.mtl`
and its images, the images an FBX names beside it and its `.fbm` folder, the textures in
`descriptor.extra.textures`) are copied into a new `Assets/Imports/<name>/` folder first, so the
scene keeps working after the originals are deleted. Only local image and `.mtl` files are
copied: nothing on a network share, no link that leads out of the model's folder, no link in the
`.fbm` folder. A file the model names that is not copied comes back as a `missing_textures`
warning. A model without vertices is refused with `nothing_imported`, or with `import_failed` when
Unity's import log has an error for it (Unity 2022.2 and newer). With `material_mode: as_authored`, PNG `base_color`, `normal` and a
`metallic`/`roughness` pair become one material; textures Unity cannot wire leave the model's own
materials and come back as warnings. The object is named after `descriptor.extra.display_name` or
`asset_id`, with `_2`, `_3`... added when a root object already has the name. The result has
`success`, `imported_nodes` (the object name) and `warnings`. With `extra.animation: false` the model
keeps its skeleton and skin but no animation clip. Its `extra` lists the clips in
`imported_animations`, and those of `extra.animation_names` (the names in the file) that did not
arrive are reported as `missing_animations`. No AnimatorController is made. GLB is not supported; convert it to
FBX first. The scene is not saved, and project settings such as the frame rate are not changed.
