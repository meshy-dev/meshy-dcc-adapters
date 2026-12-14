---
name: cinema4d-scene
description: >-
  Import a GLB, FBX or OBJ into the scene open in the Cinema 4D GUI and read the scene
  back. Runs on Cinema 4D's main thread through the Meshy DCC plugin; one undo step per
  import, no importer dialogs, the document's frame rate is kept.
license: MIT
compatibility: "Cinema 4D R23+ with the Meshy DCC plugin; meshy-dcc-core 0.2.x, 0.3.x or 0.4.x"
allowed-tools: "python"
metadata:
  meshy-dcc:
    dcc: c4d
    layer: domain
    version: "0.1.0"
    stage: import
    search-hint: >-
      cinema 4d import model glb fbx obj merge scene open document undo textures readback
    tags: "cinema4d,import,scene,glb,fbx,obj,gui"
    tools: tools.yaml
    depends: ["dcc-diagnostics"]
---

# Cinema 4D scene

These tools work on the document open in the Cinema 4D window. They exist only on a
Cinema 4D instance started with the Meshy DCC plugin (`meshy-dcc-c4d install --gui`),
or one served through Cinema 4D's own MCP server (`get_status` says
`transport: maxon_mcp`; see the README for what differs there, such as `warnings` when
Cinema 4D's `exec_python` is switched off).

1. `get_status` shows whether the plugin answers, the Cinema 4D build and the active
   document.
2. `import_model` takes the standard import request: `descriptor` with `asset_id` and
   `variants` (absolute `local_path`; GLB is preferred, FBX and OBJ work too) and,
   optionally, `descriptor.extra.textures`. It copies the model, the texture and MTL
   files next to it and the listed textures to
   `<document folder>/tex/meshy_imports/<asset>-<id>/` (an unsaved document uses the
   connector's data folder and the result says so), then merges that copy into the
   active document. `imported_nodes` lists the new top-level objects; `extra` lists the
   materials, layers and the folder used. One Edit > Undo removes the whole import.
   A GLB or FBX that names a file on a network share, another host or (GLB) outside
   its folder fails with `external_reference`, and one that cannot be read whole with
   `model_unreadable`; nothing is merged. Import the GLB Meshy produced instead.
3. `get_scene` reads the document back.

`placement`, `target_collection` and `skip_existing` are not applied and come back as
warnings. If an importer changes the document's frame rate or time range, they are set
back and a warning says so.
