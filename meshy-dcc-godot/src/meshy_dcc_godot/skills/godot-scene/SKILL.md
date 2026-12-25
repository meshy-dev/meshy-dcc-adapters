---
name: godot-scene
description: >-
  Domain skill — Inspect and edit the current Godot 4 scene with undoable,
  typed node operations. Use for scene trees, nodes, properties, and importing
  a GLB or FBX model into the open scene. Not for
  GDScript authoring — use godot-project. Not for complete game generation —
  use godot-roguelike.
license: MIT
compatibility: "Godot 4.4+; meshy-dcc-core 0.4.3 or a later 0.4.x"
allowed-tools: "python"
metadata:
  meshy-dcc:
    dcc: godot
    layer: domain
    version: "0.1.0"
    search-hint: "Godot scene tree create node set property save scene import model GLB FBX"
    tags: "godot,scene,nodes,game-development"
    tools: tools.yaml
    depends: "dcc-diagnostics"
---

# Godot Scene

Scene mutations use Godot's `EditorUndoRedoManager`. Inspect the scene before choosing node paths.

## Importing a model

`import_model` takes a standard scene import request: `descriptor` (with `asset_id` and absolute
`variants[].local_path`), `material_mode`, `placement`, `target_collection`, `skip_existing` and
`extra`. In one call it copies the `.glb` with the buffers and images it refers to beside it (or
the `.fbx` with the images it names beside it, its `.fbm` folder and the textures in
`descriptor.extra.textures`) into a new `res://assets/imports/<name>/` folder, asks the editor to
scan, waits until Godot has imported it (up to 90 s) and instances it once below the root of the
open scene through undo/redo. The scene then uses the copy, so it keeps working after the
original files are deleted. The node is named after `descriptor.extra.display_name` or
`asset_id`, with `_2`, `_3`... added when the scene root already has a child with that name. The
result has `success`, `imported_nodes` (the node name) and `warnings`. A scene must be open; the
scene is not saved, and project settings are not changed. Only local images and `.bin` buffers
are copied: nothing on a network share, no link that leads out of the model's folder, no link in
the `.fbm` folder. A GLB that refers to a file outside its folder is refused
(`external_reference`); a texture that is not copied comes back as a `missing_textures` warning,
and a model without vertices is refused with `nothing_imported`.

The result's `extra` lists the model's animations in `imported_animations`. With
`extra.animation: false` Godot imports none. With `extra.animation_names`, an animation that did
not arrive is reported as `missing_animations`. Godot replaces characters such as `/` and `:` in
animation names and removes a `loop` or `cycle` ending after turning looping on; the result gives
the name in the file whenever only one can be meant.

With `path` (a model already imported below `res://assets/meshy/` or `res://assets/imports/`)
and an optional `name` instead, it only instances that model, as `meshy_godot__import_model` did.
