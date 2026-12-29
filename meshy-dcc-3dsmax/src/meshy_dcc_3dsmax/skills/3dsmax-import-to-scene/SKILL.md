---
name: 3dsmax-import-to-scene
description: >-
  Domain skill - import asset descriptor contracts into the current Autodesk
  3ds Max scene. Use when converting an AssetDescriptor into scene nodes with
  variant selection, unit/axis handling, placement hints, and material mode
  overrides.
license: MIT
compatibility: "meshy-dcc-core 0.4.3 or a later 0.4.x, 3ds Max 2024+"
metadata:
  meshy-dcc:
    dcc: 3dsmax
    version: "1.0.0"
    layer: domain
    stage: authoring
    search-hint: "3ds Max asset import contract ImportToSceneRequest ImportToSceneResult FBX OBJ 3DS placement material mode"
    tags: "3dsmax, import, asset-import, fbx, obj, placement, materials"
    tools: tools.yaml
    intent: "Import AssetDescriptor contracts into a 3ds Max scene as nodes."
    search_aliases: ["import to scene", "asset import", "scene import"]
    recall_context:
      app_type: "3dsmax"
      domain: "import"
      workflow_stage: "authoring"
      task_category: "mutate"
    preconditions:
      - type: software
        name: "3ds Max"
        version: ">=2024"
    side_effects:
      creates: true
      modifies: true
      deletes: false
      exports: false
      imports: true
      file_output: false
      render: false
      targets: ["scene_node"]
    produces: ["scene_node", "scene_layer"]
---

# 3ds Max Import To Scene

Import asset contract payloads into the current 3ds Max scene. The bundled
tool accepts a serialized `ImportToSceneRequest`, picks the best supported
variant, routes through the existing FBX or generic geometry import action,
and returns a serialized `ImportToSceneResult`.

Prefer FBX when available: it stores its own up axis, so `descriptor.up_axis`
is not needed and not used for it. OBJ and 3DS variants fall back to the generic
geometry import path and then apply best-effort placement and layer/material
overrides.

The request fields are tool arguments: `descriptor`, `material_mode`,
`placement`, `target_collection`, `skip_existing` and `extra`. The result's
`imported_nodes` lists the new scene nodes; an import that adds none is a
failure. The scene's frame rate and animation range stay as they are: FBX is
imported with `timeline_mode` `off`, and anything the importer still changes
is put back with a warning. Pass `extra.timeline_mode` (`source` or `union`)
to adopt the FBX file's timeline instead; any other value is refused. An FBX
is imported in `create` mode by default: its nodes are added even when nodes
with the same names are already in the scene, and those stay as they are. Use
`skip_existing` to reuse an earlier import of the same asset instead. In the
`merge` and `exmerge` modes (`extra.fbx_mode`) the importer updates nodes with
the same names instead of adding them, so such an import adds nothing and fails.
`extra.animation: false` imports an FBX without its animation. Imported nodes
carry the `meshy_dcc_asset_id` user property, which `skip_existing` looks for;
it is set before the texture steps below, and an error in those steps is
reported as a warning, not a failed import.

With `extra.animation: true`, or a list of names in `extra.animation_names`,
an FBX with several animations brings in all of them: one skeleton and mesh, and
one animation layer on the bones for each animation, named as in the file. When
the scene already has a layer of that name, the new one gets `_2`, `_3` and so
on; an animation without a name gets `Action`. All of them start at frame 0, and
the first one is on; with `timeline_mode` `source` or `union` the range covers
the longest. `Base Layer` holds a neutral pose and must stay on. Use
`switch_animation` of the `3dsmax-animation` skill to play another one.

The result's `extra` lists the file's names in `imported_animations`, and the
layer of each in `animation_layers`. An animation that did not arrive is
reported as `missing_animations`, with the reasons in `animation_problems`; tell
the user instead of reporting a clean import. A layer holds the position,
rotation and scale of nodes: an `animation_stripped` warning says how many of
the animations also change something else, such as morph targets, which is left
out. When an import with several
animations fails, everything it added is removed again. A request with neither
hint gets only the last animation of the file, as before, and so do the `merge`
and `exmerge` modes. Each animation is imported on its own, so many of them take
a while: about three seconds each on the machine they were measured on.

An FBX ends up upright in the Z-up scene. After the import the new nodes are
compared with the rotations stored in the file. The result carries a warning
when the model is not upright (3ds Max cannot convert a file with several takes
whose top node is itself animated, unless each comes in on its own as above), and another when that could not be
confirmed (an ASCII FBX, or one older than version 7.0). Tell the user about
either instead of reporting a clean import.

Skinning and morph targets are always imported. The user's FBX import settings,
selection and time slider are put back after the import, also when it fails.

An FBX comes in at its real size: it stores its own unit, so
`descriptor.unit_hint` is not used for it. A warning says so when the size is
wrong or cannot be ensured; pass it on to the user.

An import cannot be undone, by the user or with `undo_last`: 3ds Max empties
its undo history when it imports a file. To remove the model, delete
`imported_nodes`.

The scene does not depend on the imported file afterwards, so the caller may
delete it: every texture a new bitmap reads, including what the FBX importer
extracts into a `.fbm` folder, is copied into
`<project>/sceneassets/images/<asset_id>/` and the bitmap repointed. 3ds Max
opens an image by the ending of its name, so a copy gets the ending of what the
file really is: JPEG data named `skin.png` becomes `skin.jpg`. A texture that
cannot be copied is reported as `missing_textures`.

The bones of an FBX come in as dummies. They are shown as small boxes, 2% of the
model's height, without the lines between them. Other nodes in the scene keep
their display.

With `material_mode: as_authored`, the textures in `descriptor.extra.textures`
(`base_color`, `metallic`, `roughness`, `normal`, `emission`, `height`) become
one Physical Material, copied into the same folder, that replaces the file's
materials on the imported nodes. A packed `metallic_roughness` texture is not
split into channels here; it is reported and not used unless separate
`metallic` and `roughness` textures come with it. The metallic, roughness,
normal and height maps are read as data rather than colour, with OCIO colour
management and in gamma mode. Their copies are in the subfolder `data`, because
3ds Max keeps the first reading of a file. When none of the listed textures can
be copied, the file's own materials stay and the textures are reported as
`missing_textures`.
