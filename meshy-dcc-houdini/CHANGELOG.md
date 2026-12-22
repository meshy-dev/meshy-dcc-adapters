# Changelog

## 0.1.6 (Unreleased)

- A failed model import now returns a stable error code, with the exception name when Houdini raised one.
- Bundle Meshy DCC Core 0.4.2: with the background service installed, a gateway started by this connector no longer stops when idle.

## 0.1.5 (2026-12-15)

- When Core cannot save job history, the connector keeps it in memory until you quit and warns if you set a storage path.

## 0.1.4 (2026-12-05)

- Defer headless shutdown until it can complete safely, fix LOP, HDA, Mantra and DOP tools, and expose parameter menus.
- Rebuild with meshy-dcc-core 0.3.0.

## 0.1.3 (2026-11-09)

- `import_to_scene` carries an OBJ+MTL `map_Kd` diffuse texture onto the
  Principled shader's base-colour texture and enables it. Nested `mtllib`
  paths and quoted names work, textures resolve beside their MTL, and a
  texture, MTL or symlink outside the asset folder is never read. A required
  channel or texture the shader did not take now gives `status` `partial` with
  a `material_fallback` warning instead of `as_authored`.
- The VEX allowlist check no longer lets a disallowed call hide behind a `//`
  or `/*` inside a string, a single-quoted string, or a stray quote in a
  comment.
- Parameter tools reject a `null` value instead of writing the string `"None"`
  to a string parm or `False` to a toggle. This covers `set_parms`,
  `set_material_parms`, `load_preset` and string defaults in
  `author_hda_interface`. Lookdev toggles read `"false"` and `"0"` as off.
- `get_parms` with an empty `names` list returns nothing; only omitting `names`
  reads the whole node.
- `load_preset` fails when every parameter in the preset is rejected, and
  lists the applied parameters when only some are.
- Literal values written by the node, HDA, material, lookdev, material-library
  and export-preset tools replace a parm's channel reference without changing
  the parm it points at. A tuple of the wrong length is rejected before any
  component is written.
- Rebuild with meshy-dcc-core 0.2.4. A sidecar of the same Core version no
  longer takes over a running gateway, a call that may already have reached
  the app is never replayed, and tools no longer receive an empty `_meta`.

## 0.1.2 (2026-11-03)

- Rebuild with meshy-dcc-core 0.2.3 for the corrected macOS native wheel,
  launch target isolation and managed request/lifecycle integration.

## 0.1.1 (2026-10-28)

- Packaging: `build_package.py` reuses its cached CPython only when the
  interpreter is there. An empty cache directory produced a package without
  Python, whose installer then failed.
- `import_to_scene` reports materials it lost instead of `as_authored`. The
  result's `extra.materials_lost` counts the materials the carrier declares
  minus the material nodes that reached the scene, and `status` is
  `as_authored` only when it is 0. A truncated GLB, a USD stage that will not
  open, and a USD material with no readable `UsdPreviewSurface` (Arnold or
  MaterialX surfaces, or no `diffuseColor`) are `carrier_unreadable` with a
  `material_fallback` warning; the readable materials of a partly readable
  stage are still imported. A material no node could be created for is
  `import_incomplete`.
- `import_to_scene` sets metallic, roughness and opacity on the materials it
  builds. A single value never reached the Houdini parm, so these materials
  kept Houdini's defaults and every import warned that the shader does not
  expose those parms.
- Rebuilt on meshy-dcc-core 0.2.2: security fixes in the MCP server (rmcp 2.1) and Python bindings (PyO3 0.29), and tool calls whose deadline passes before they start are no longer run.

## 0.1.0 (2026-10-19)

First Meshy release. Versions restart at 0.1.0 and are unrelated to the
adapter this one was forked from. Not verified on a real Houdini yet.

- Meshy-owned adapter:
  - Python package and environment variables are renamed to
    `meshy_dcc_houdini` / `MESHY_DCC_HOUDINI_*`;
  - the adapter builds against `meshy_dcc_core` 0.2.x.
- `packaging/build_package.py` builds the Meshy DCC package for macOS arm64
  and Windows x64: the adapter and `meshy_dcc_core` in `lib/`, startup files
  in `houdini/`, and a pinned CPython for the registration step. The
  registration (`bin/meshy-dcc-houdini install|uninstall --dcc-path`) writes
  or removes one Houdini package file in the user preferences.
- Startup runs from `pythonX.Ylibs/uiready.py` only, in interactive sessions.
  The quickinstall's `123.py` / `456.py` hooks are gone: Houdini runs only the
  first of each on its path, so they hid a user's own scripts.
- A Houdini launched by `meshy-dcc start-instance` advertises a safe stop that
  refuses while the scene has unsaved changes unless the request carries
  `discard_unsaved`.
- The live e2e smoke runner moves to `tools/run_houdini_e2e.py`.
