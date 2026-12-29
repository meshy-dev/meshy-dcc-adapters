---
name: 3dsmax-animation
description: >-
  Domain skill - inspect timeline settings, batch and verify transform keys,
  exchange anim-curves v1 data, bake simple animation curves, and control
  viewport playback in 3ds Max.
license: MIT
compatibility: "meshy-dcc-core 0.4.3 or a later 0.4.x, 3ds Max 2024+"
metadata:
  meshy-dcc:
    dcc: 3dsmax
    version: "1.0.0"
    layer: domain
    stage: authoring
    search-hint: "3ds Max animation batch keyframes values tangents playback timeline transform controllers bake curve import export"
    tags: "3dsmax, animation, keyframe, timeline, curves"
    tools: tools.yaml
    intent: "Inspect and manipulate 3ds Max animation keyframes, timeline, and playback controls."
    search_aliases: ["animation", "animation"]
    recall_context:
      app_type: "3dsmax"
      domain: "animation"
      workflow_stage: "authoring"
      task_category: "mutate"
    preconditions:
      - type: software
        name: "3ds Max"
        version: ">=2024"
    side_effects:
      creates: true
      modifies: true
      deletes: true
      exports: true
      imports: true
      file_output: true
      render: false
      targets: ["scene_node", "keyframe", "timeline", "file:animation_curve"]
    produces: ["keyframe_data", "animation_curve", "timeline_state"]
---

# 3ds Max Animation Tools

Inspect timeline state, set bounded transform-key batches, read values and
tangents, exchange `meshy-dcc/anim-curves@1` payloads, bake transform samples,
and start viewport playback. All tools touch the live scene through `pymxs`,
so they declare `affinity: main`.

Tool contracts live in `tools.yaml`. Mutating tools require explicit targets or
explicit `use_selection=true`, validate the complete request before mutation,
and return host-readback evidence with changed-key counts where applicable.

A model that was imported with several animations keeps each one in an
animation layer of its own. `switch_animation` plays another one: it switches
the layers, makes the new one active and ends the timeline where the animation
ends; a timeline that starts after frame 0 then starts there. Call it without
`animation` to list what there is. It fails when some bones do not follow the
switch: 3ds Max mixes up their layers when somebody deletes the first animation
layer in the toolbar. One undo (Ctrl+Z) of that deletion repairs it; otherwise
import the model again. Do not delete an animation: one that is off does nothing.
Editing a bone changes the active layer only.
To export an animation, switch to it, select the model and export an FBX with
`Bake Animation` on; without baking almost all of the curves are lost.

The anim-curves schema remains a thin adapter contract until the Core
verification package tracked by `meshy-dcc-core#2261` publishes the shared owner.
The legacy `export_animation_curves` / `import_animation_curves` tools remain
available for backward compatibility.
