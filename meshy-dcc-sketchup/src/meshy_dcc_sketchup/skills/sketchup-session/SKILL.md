---
name: sketchup-session
description: >-
  Inspect a live SketchUp model and manage save, validation, import, and export
  through typed host operations. Use for session discovery and interchange;
  use sketchup-modeling for geometry changes. Never executes arbitrary Ruby.
license: MIT
compatibility: "SketchUp 2021+; external sidecar Python 3.9+; meshy-dcc-core 0.2.x, 0.3.x or 0.4.x"
allowed-tools: Python
metadata:
  meshy-dcc:
    dcc: sketchup
    layer: domain
    version: "0.1.2"
    stage: session
    search-hint: "SketchUp session inspect entities save copy validate import export SKP DAE STL GLB"
    tags: "sketchup,session,model,interchange"
    tools: tools.yaml
---

# SketchUp Session

Inspect before mutating. File paths must be absolute. Import/export support is
determined by the active SketchUp edition and installed importers/exporters.
USDZ import supports text layers. For binary USDZ, download GLB (recommended)
and import it instead.
Existing output files are rejected unless `overwrite` is explicit.

`import_model` also takes a standard scene import request: `descriptor` (with
`asset_id` and `variants[].local_path` naming a GLB or text USDZ),
`material_mode`, `placement`, `target_collection`, `skip_existing` and
`extra`, instead of `path`. The file is imported as a component definition and
placed at the origin without the interactive placement tool, and the result
has `success`, `imported_nodes` (the placed components) and `warnings` for the
options SketchUp does not apply. SketchUp keeps the geometry and images in the
model, so the file can be deleted afterwards; a definition name already in the
model gets a numbered one. Each placed component is named after
`descriptor.extra.display_name` (else `asset_id`), with a number added when a
component at the top of the model already has that name, and
`imported_nodes` lists those names. Placed components with no faces or edges
are removed again and the import fails with `nothing_imported`. A failure with
`outcome_unknown` means SketchUp did not answer and may have imported the file
anyway: read the model back before trying again; `bridge_unavailable` means the
request never reached SketchUp and nothing was imported.

`import_model` runs synchronously for both kinds of call. Through the Meshy DCC
gateway a synchronous call is limited to 120 seconds; when that runs out the
gateway reports an unknown outcome while SketchUp keeps importing, and nothing
else runs in SketchUp until it finishes. For a large file (a big `.dae`,
`.ifc` or `.dwg`), pass `_meta: {"dcc": {"async": true}}` to run the import as
a job and poll it, rather than calling again after a timeout, which would
import the file a second time.
