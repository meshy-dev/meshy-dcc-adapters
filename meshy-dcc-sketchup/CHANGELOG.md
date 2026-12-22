# Changelog

## 0.1.2 (Unreleased)

- A failed model import now returns a stable error code, with the exception name when SketchUp raised one.
- Bundle Meshy DCC Core 0.4.2: with the background service installed, a gateway started by this connector no longer stops when idle.

## 0.1.1 (2026-12-15)

- Support Meshy DCC Core 0.4.x.

## 0.1.0 (2026-12-05)

- Built with meshy-dcc-core 0.3.0.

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
- Verified on SketchUp 2027.0 (build 27.0.300) on Apple Silicon, in addition to
  contract tests against a stubbed SketchUp API. Includes STL export and live
  bridge verification after installation.
