# Changelog

## 0.1.3 (Unreleased)

- An animated model is taken as GLB only. The FBX importer in TouchDesigner gives every animation in a file the same length.
- The connector declares only GLB, so the asset library and `meshy-dcc import` no longer send an FBX to TouchDesigner. The import tool still takes an FBX without animation when it is called directly.
- Importing a model with several animations reports which ones arrived, and warns when some are missing.
- Requires Meshy DCC Core 0.4.3.

## 0.1.2 (2026-12-25)

- `dcc_diagnostics__screenshot` now returns `unsupported_on_host` at once instead of freezing TouchDesigner for good. Use `touchdesigner_scripting__capture_top` to save a TOP to a PNG.
- A failed model import now returns a stable error code, with the exception name when TouchDesigner raised one.
- Bundle Meshy DCC Core 0.4.2: with the background service installed, a gateway started by this connector no longer stops when idle.

## 0.1.1 (2026-12-15)

- When Core cannot save job history, the connector keeps it in memory until you quit and warns if you set a storage path.

## 0.1.0 (2026-12-05)

First Meshy release. Versions restart at 0.1.0 and are unrelated to the
adapter this one was forked from.

- Built with meshy-dcc-core 0.3.0.
- Meshy-owned adapter: the Python package is `meshy_dcc_touchdesigner`,
  environment variables are `MESHY_DCC_TOUCHDESIGNER_*`, and it runs on
  `meshy_dcc_core` 0.2.x or 0.3.x.
- The `touchdesigner-scripting` skill: 19 typed, main-thread tools to inspect
  and edit operator networks, parameters, Text/Table DATs and the root
  timeline, export a TOP to PNG and save the project.
- New `meshy-touchdesigner` skill. `import_model` imports one local Meshy
  model (`.glb`/`.gltf`, `.fbx`, `.usdz`/`.usd`/`.usda`/`.usdc`) with
  TouchDesigner's glTF In, FBX or USD COMP and pulses Import; `inspect_model`
  reads back the Geometry COMPs and their SOP/POP meshes, every MAT's texture
  maps with the TOP and resolution each resolves to, and whether the material
  wiring is complete. Only local files are accepted; a glTF/GLB that points
  outside its folder, or a USDZ with entries outside the package, is refused.
- Self-contained installer. The package carries the adapter and
  `meshy_dcc_core` in `plugin/python` and a Python for
  `bin/meshy-dcc-touchdesigner`, which writes
  `~/.meshy-dcc/touchdesigner/{bootstrap.py,execute_dat.py}` and a receipt,
  exits 0 when done, and reports the one-time Execute DAT step.
  `uninstall` removes those files, the bootstrap log and any folder left empty.
  TouchDesigner older than 2025 is refused.
- A TouchDesigner launched by `meshy-dcc start-instance` advertises a safe
  stop. It refuses with `unsaved_state_unknown` until the caller passes
  `--discard-unsaved`, then quits TouchDesigner without a save prompt.
- `packaging/build_package.py` builds the macOS arm64 and Windows x64
  packages with a pinned CPython 3.11.15.
