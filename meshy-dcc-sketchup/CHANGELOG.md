# Changelog

## 0.1.0 (Unreleased)

- First release of the Meshy DCC adapter for SketchUp 2021 and newer: a Ruby
  extension inside SketchUp and a Python sidecar on an authenticated loopback
  bridge, with typed session, modeling, materials and scenes tools.
- `meshy-sketchup` skill: import a local Meshy GLB or USDZ without the import
  summary dialog, place a definition the importer left unplaced, bind PBR
  texture files, and read back entities, faces, sizes and materials.
- SketchUp 2025+ metallic-roughness PBR materials: read and write metallic,
  roughness, normal and ambient occlusion values and maps; older SketchUp reads
  as classic materials.
- Release package with its own Python; `install --sidecar --files-only` for
  `meshy-dcc install`, and a safe stop that refuses unsaved changes unless
  they are discarded.
- Verified with contract tests against a stubbed SketchUp API; not yet run on a
  real SketchUp.
