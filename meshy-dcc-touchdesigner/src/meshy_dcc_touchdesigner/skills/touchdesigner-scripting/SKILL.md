---
name: touchdesigner-scripting
description: "Inspect and author TouchDesigner operator graphs through typed, main-thread-safe tools"
metadata:
  meshy-dcc:
    dcc: touchdesigner
    layer: authoring
    version: "0.1.3"
    tags: [touchdesigner, scripting, project, operator, node-graph]
    search-hint: "TouchDesigner inspect create connect operator TOP parameter save project capture"
    tools: tools.yaml
---

# TouchDesigner Scripting

Use these 20 bounded tools to inspect, author, connect, validate, save, and
capture a live TouchDesigner project, and to import a model file into it.
Every tool declares `affinity: main`; never access TouchDesigner operators
from a background thread.

## Recommended workflow

1. Call `get_project_info` and `list_operators` before editing.
2. Use `inspect_operator`, `inspect_connections`, and `get_op_parameters` to
   capture the exact pre-mutation state.
3. Use `create_operator` with documented type names such as `noiseTOP` and
   `levelTOP`; wire them with `connect_operators`.
4. Use `set_op_parameter`, `pulse_op_parameter`, `set_operator_flags`,
   `set_operator_layout`, or `disconnect_operator_input` for one explicitly
   addressed mutation.
5. Read/write arbitrary Unicode Text/Table DAT content without a language
   allowlist, using SHA-256 optimistic concurrency, and control root time
   through the typed timeline tools.
6. Export a representative TOP with `capture_top` and save the project with
   `save_project`; both return artifact hashes.
7. Use `delete_operator` only for explicitly named non-root nodes.

## Screenshots

There is no window screenshot in TouchDesigner: `dcc_diagnostics__screenshot`
returns `unsupported_on_host`. Use `capture_top` to see what a TOP shows.

## Importing a model

`import_model {"path": "/absolute/path/model.glb"}` creates TouchDesigner's
glTF In COMP (FBX COMP for `.fbx`, USD COMP for `.usdz`/`.usd`/`.usda`/`.usdc`)
under `parent_path` (default `/project1`), points its File parameter at the
file, pulses Import and returns a `readback` of the geometry, materials and
textures; `meshy_touchdesigner__inspect_model` reads it again later. A `name`
already taken is refused with `operator_exists`. An FBX that names a texture
on a network share or another host is refused with `external_reference`
before TouchDesigner opens it, with either kind of request.

It also takes a standard scene import request: `descriptor` (with `asset_id`
and `variants[].local_path`), `material_mode`, `placement`,
`target_collection`, `skip_existing` and `extra`, instead of `path`. Then the
model and the files it needs are copied into `<project folder>/imports/<name>/`
first, because the importer keeps reading its file: the buffers and images a
glTF or GLB refers to, the images an FBX names (beside it or at the relative
path it gives) and its `.fbm` folder, and the textures in
`descriptor.extra.textures`. Only local image files are copied as textures;
nothing on a network share or behind a link that leaves the model's folder is
opened, and the `.fbm` folder is listed without following its links. A
listed texture left out is reported as `missing_textures`, as are the `.fbm`
links the FBX does not name and an FBX texture TouchDesigner still read from
outside the copy. An unsaved
project, or one whose folder is inside TouchDesigner's own installation, gets
the copy in the adapter's own `imports` folder instead. The component goes in
`/project1`, named after `descriptor.extra.display_name` or `asset_id` with a
number added when the name is taken. The request takes `.glb`, `.gltf`,
`.fbx` and `.usdz` variants; a loose `.usd`/`.usda`/`.usdc` layer is refused
there (also behind a link with another name), since its sublayers and
textures would not come with the copy. With `extra.animation: true`, or
names in `extra.animation_names`, only a GLB or glTF is taken: the FBX COMP
gives every animation in a file the same length, and nothing checks those of
a USDZ. To play one, set the component's `animation` parameter to an entry of
`par.animation.menuNames`, such as `Walk:animation1`: the number counts the
file's animations from 0, and colons in the name are left out. The name alone
plays nothing, and `None:animation` is no animation. The result's `extra`
lists the names as they are in the file in `imported_animations`, and those of
`extra.animation_names` (also the names in the file) that did not arrive are
reported as `missing_animations`. The result has `success`,
`imported_nodes` (the component path) and `warnings`. An import that builds
no points or primitives fails and leaves nothing behind. The cook rate,
real-time mode and root timeline are kept.

## Safety

- `save_project` and `capture_top` reject existing files unless `overwrite` is
  explicitly true. TouchDesigner saves `show.toe` together with `show.1.toe`,
  which becomes the open project; `overwrite` replaces both without a prompt
  on the host, and a name ending in a version number (`show.2.toe`) is refused.
- Operator paths are exact: `*`, `?`, `[`, `]`, `^` and spaces are refused,
  never matched as a pattern.
- For a Table DAT, `content` is tab-delimited text that drops tabs and newlines
  inside cells; `sha256` covers every cell value, so pass it back as
  `expected_sha256` to catch any edit.
- `/` cannot be deleted.
- Recursive graph, parameter, connector, JSON, and DAT results have explicit
  size/count limits.
- `set_dat_content` edits only Text DAT and Table DAT. That limits this one
  tool, not the graph: an Execute DAT can still be created and pointed at a
  script file with `set_op_parameter`.
- DAT text is opaque Unicode data: never detect a language, normalize content,
  or assume LTR layout. TouchDesigner still owns identifier naming rules.
- No tool runs Python or evaluates an expression it is given, but these tools
  are not a sandbox. Operators that TouchDesigner scripts itself (Script
  operators and their callbacks DAT, Execute DATs, component extensions) can
  be authored with them, and ordinary operators (File In/Out DAT, Web Client
  DAT) read and write files and use the network. `create_operator`,
  `set_op_parameter`, `pulse_op_parameter` and `set_dat_content` are marked
  destructive and open-world. Do not build such operators unless the user
  asked for that.
