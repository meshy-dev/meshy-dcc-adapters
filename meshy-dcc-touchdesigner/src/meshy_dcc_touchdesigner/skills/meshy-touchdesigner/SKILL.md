---
name: meshy-touchdesigner
description: >-
  Domain skill — Bring a Meshy model into a live TouchDesigner project: import a
  local GLB (or glTF, FBX, USDZ, USD) with TouchDesigner's own importer
  component, then read back the geometry, the PBR materials with every
  texture-map binding, and each texture's resolution.
license: MIT
compatibility: "TouchDesigner 2025 (Python 3.11); meshy-dcc-core 0.4.3 or a later 0.4.x"
metadata:
  meshy-dcc:
    dcc: touchdesigner
    layer: domain
    version: "0.1.3"
    search-hint: >-
      Meshy import model glb gltf fbx usdz usd touchdesigner gltfinCOMP pbrMAT
      material texture basecolor normal roughness metallic readback
    tags: [touchdesigner, meshy, import, glb, material, texture, pbr]
    tools: tools.yaml
---

# Meshy models in TouchDesigner

`import_model` here is kept for one release and runs
`touchdesigner_scripting__import_model` with the same arguments; call that
tool instead. `inspect_model` stays.

1. Download the model from Meshy as **GLB**. It embeds the mesh, its UVs and a
   PBR material with every texture. FBX and USDZ work too; a GLB keeps the
   material wiring most reliably.
2. `import_model {"path": "/absolute/path/model.glb"}` creates a glTF In COMP
   (an FBX COMP for `.fbx`, a USD COMP for `.usdz`/`.usd`/`.usda`/`.usdc`)
   under `/project1`, points its File parameter at the model and pulses
   Import. Pass `parent_path` for another component and `name` for the
   operator name (letters, digits and underscores; the default comes from the
   file name). An existing operator is never replaced.
3. Read the result's `readback`, or call `inspect_model {"path":
   "/project1/<name>"}` once TouchDesigner has built the network:
   - `geometry[]`: each Geometry COMP, the material it renders with and its
     SOP/POP meshes with point and primitive counts;
   - `materials[]`: each MAT (`pbrMAT` for glTF) with `maps` — every texture
     map parameter that is set (`basecolormap`, `normalmap`, `roughnessmap`,
     `metallicmap`, ...) and the TOP it points at with its width and height —
     plus `empty_maps` and `used_by`;
   - `textures[]`: every TOP inside, with its resolution;
   - `complete` is true when there is at least one mesh and one material,
     every mesh's Geometry COMP has a material and every set map resolves to
     a TOP with a real resolution. `unresolved` names each map that does not.
4. To look at a texture, `touchdesigner_scripting__capture_top` exports a TOP
   (for example the base color map's `top`) to a PNG. There is no window
   screenshot: `dcc_diagnostics__screenshot` returns `unsupported_on_host`.
   Save the project with `touchdesigner_scripting__save_project`.

## Rules

- Only a local file is imported: an absolute path to a `.glb`, `.gltf`,
  `.fbx`, `.usdz`, `.usd`, `.usda` or `.usdc`. URLs, folders, `.tox`/`.toe`
  and scripts are refused. Nothing in the model is run.
- A glTF/GLB whose buffers or images point outside the model's folder
  (absolute paths, `..`, URLs, links that lead elsewhere) is refused with
  `external_reference`; a USDZ with entries outside the package likewise, and
  an FBX that names a texture on a network share or another host. Otherwise
  FBX and loose USD files are passed to TouchDesigner as they are; prefer GLB
  or USDZ from Meshy.
- A refused or failed import leaves the project as it was.
- Errors carry a stable `code`: `invalid_path`, `file_not_found`,
  `unsupported_format`, `model_unreadable`, `external_reference`,
  `invalid_name`, `parent_not_found`, `operator_exists`,
  `importer_unavailable`, `import_failed`, `operator_not_found`.
