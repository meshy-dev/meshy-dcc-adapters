---
name: meshy-sketchup
description: >-
  Domain skill — Bring a Meshy model into the open SketchUp model: import a
  local GLB or USDZ with SketchUp's own importer (no summary dialog), place it
  when the importer only made a component definition, optionally bind PBR
  texture files on SketchUp 2025+, then read back the imported groups and
  components, their size, face and edge counts, and every material with its
  PBR channels. OBJ and FBX are refused with the GLB/USDZ route.
license: MIT
compatibility: "SketchUp 2021+ (PBR on 2025+); external sidecar Python 3.9+; meshy-dcc-core 0.2.x"
allowed-tools: Python
metadata:
  meshy-dcc:
    dcc: sketchup
    layer: domain
    version: "0.1.0"
    stage: import
    search-hint: >-
      Meshy import model glb usdz sketchup component material texture pbr
      metallic roughness normal ambient occlusion readback faces bounds
    tags: "sketchup,meshy,import,glb,usdz,material,pbr"
    tools: tools.yaml
---

# Meshy models in SketchUp

1. Download the model from Meshy as **GLB** (or USDZ). SketchUp has no
   built-in OBJ or FBX importer, so those are refused with that route; a
   `.gltf` with side files is refused too, because SketchUp reads glTF only
   as one `.glb`.
2. `import_model {"path": "/absolute/path/model.glb"}` imports into the active
   model with the summary dialog off: as a component definition through
   `DefinitionList#import` (SketchUp 2021.1+, no interactive placement tool),
   or, where SketchUp has no definition importer for the format, through the
   model importer with its placement tool ended (`import_route` says which).
   The sidecar
   checks the file first: an absolute local path, a real `.glb`/`.usdz` after
   links, GLB buffers and images either embedded or inside the model's own
   folder, USDZ entries without absolute or `..` paths and none stored as a
   link, and asset paths in the USDZ's text layers (`.usda`, and `.usd` with a
   text header, also in nested packages) that stay inside the archive. Binary
   crate layers (`.usdc`, or `.usd` with a crate header) are not parsed, so
   their asset paths are not checked. The model file is only read; nothing in
   it is run.
3. When the import leaves the model only as a component definition, one
   instance of it is placed at the origin (`placed_definitions`); pass
   `"place": false` to leave it unplaced (`unplaced_definitions`). Unplaced,
   the model is only in the component library, not in the model: `readback`
   reads 0 faces with `complete: false`, and a later `inspect_model` without
   `entity_ids` is refused, because that import left no entity to read. Import
   without `"place": false` to inspect the geometry.
4. Optional `pbr_textures` binds image files to one material:
   `basecolor` (the classic texture), and on SketchUp 2025+ `metallic`,
   `roughness`, `normal` and `ao`, each texture set before its channel is
   turned on (a normal map must be 24-bit color or deeper). The target is
   the single material the import brought; pass `material` to choose when it
   brought several. When it brought none, a `<file name> PBR` material is
   created and assigned to the imported entities. Every binding is read back;
   a binding that did not stick fails the tool and is undone, while the
   imported geometry stays.
5. Read `readback` in the result, or call `inspect_model` later (without
   `entity_ids` it reads the last import of this session):
   - `entities[]`: type (Group / ComponentInstance), `definition_name`, `size`
     in inches, `face_count`, `edge_count`, `nested_instance_count`,
     `material_names`;
   - `materials[]`: color, alpha, `texture_path` and `pbr` (`supported`,
     `workflow`, the enable flag, scalar and texture of `metallic`,
     `roughness`, `normal` and `ao`, and `normal_style`);
   - `complete`: faces were found and the walk was not cut short.
6. Save with `sketchup_session__save_model` once the result looks right.

What SketchUp's importer keeps from a GLB or USDZ material differs by version;
`inspect_model` shows what actually arrived, and `pbr_textures` fills in what
did not.
