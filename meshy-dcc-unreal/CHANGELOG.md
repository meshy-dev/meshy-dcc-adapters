# Changelog

## 0.1.7 (Unreleased)

- A rigged FBX without animations is imported as a skeletal mesh. It became a static mesh and lost its skeleton.
- Animations get the names they have in the file, such as `Walking` instead of `HeroWalking`, when the caller sends them.
- Importing a model with several animations reports which ones arrived, and warns when some are missing.
- With `extra.animation: false`, an animation the file has is not kept.
- Requires Meshy DCC Core 0.4.3. With an older one the installer and the plugin say so and stop, instead of failing on the first import.
- An import that fails after Unreal saved its assets removes them again.
- The result warns, with a count, when animations keep the names Unreal gave them. The UMG skill names Core 0.4.3 as
  required.

## 0.1.6 (2026-12-25)

- An FBX that is empty, cut short or not an FBX is reported as `model_unreadable` instead of `nothing_imported`.
- A failed model import now returns a stable error code, with the exception name when Unreal raised one.
- Bundle Meshy DCC Core 0.4.2: with the background service installed, a gateway started by this connector no longer stops when idle.

## 0.1.5 (2026-12-15)

- Support Meshy DCC Core 0.4.x.

## 0.1.4 (2026-12-05)

- Support toolset descriptions on Unreal Engine 5.8 and newer, and load bundled Python modules first.
- Rebuild with meshy-dcc-core 0.3.0.

## 0.1.3 (2026-11-09)

- `prepare_official_mcp` no longer rewrites the project's editor INI. It
  appends its four settings and leaves the existing bytes alone, so comments,
  repeated keys and `+Key` array lines survive. It validates the project file
  and the INI before writing either, reads both back after writing, and
  restores the originals if a write or the read-back fails, so a failure no
  longer leaves the plugin enabled without its settings. An INI syntax error is
  reported by line number only.
- `prepare_official_mcp` finds the open project through the editor on macOS
  and Linux, where the editor's Python does not see its command line and the
  call reported that no `.uproject` was given.
- Rebuild with meshy-dcc-core 0.2.4. A sidecar of the same Core version no
  longer takes over a running gateway, a call that may already have reached
  the app is never replayed, and tools no longer receive an empty `_meta`.

## 0.1.2 (2026-11-03)

- Rebuild with meshy-dcc-core 0.2.3 for the corrected macOS native wheel,
  launch target isolation and managed request/lifecycle integration.

## 0.1.1 (2026-10-28)

- Rebuilt on meshy-dcc-core 0.2.2: security fixes in the MCP server (rmcp 2.1) and Python bindings (PyO3 0.29), and tool calls whose deadline passes before they start are no longer run.

## 0.1.0 (2026-10-19)

First Meshy release. Versions restart at 0.1.0 and are unrelated to the
adapter this one was forked from.

- Meshy-owned adapter:
  - the Python package is `meshy_dcc_unreal`, the plugin is `MeshyDccUnreal`,
    and environment variables are `MESHY_DCC_UNREAL_*`;
  - the plugin runs on `meshy_dcc_core` 0.2.x.
- Unreal Engine 5.0 or newer only. The Unreal Engine 4 standalone sidecar is
  gone: its launcher, native tool discovery, PyOxidizer build and Windows
  installer, and the `meshy-dcc-unreal-standalone` command.
- The upstream `unreal-automotive-rain-film` skill, a film demo built around
  one Audi asset, is removed.
- The plugin keeps its C++ editor module and ships it as source; the
  installer builds it for each project. It depends on the Python Editor Script
  Plugin and Editor Scripting Utilities.
- `packaging/build_package.py` builds the Meshy DCC package: the plugin, with
  this adapter and `meshy_dcc_core` in its `python/` folder, and a relocatable
  CPython for `bin/meshy-dcc-unreal`, the installer. Nothing is installed into
  the engine. The package leaves out `direct_url.json`, which would record
  local build paths.
- `packaging/build_package.py --platform windows-x86_64` builds the Windows
  package on any machine: a pinned python-build-standalone CPython 3.11.15
  (its SHA-256 checked), the plugin's packages installed for Windows, and
  `bin/meshy-dcc-unreal.cmd` as the installer.
- On Windows the installer runs `Build.bat` directly. `cmd /c` dropped the
  outer quotes once both the engine path and the project path had spaces.
- New installer (`meshy-dcc-unreal install | uninstall | status`): copies the
  plugin into `Plugins/MeshyDccUnreal`, builds the module with the engine's
  build script as the editor's rebuild prompt would (exit 20 and a rollback
  when the toolchain cannot), records the start-instance launch plan, the
  build log and a file receipt in `.meshy-dcc/`, and leaves the `.uproject`
  alone. The engine comes from `--engine`, `MESHY_DCC_UNREAL_ENGINE` or the
  project's `EngineAssociation` in the Epic Games Launcher's install list.
  Repair, upgrade and uninstall touch only receipted files and refuse while
  the plugin folder holds anything else, apart from build output and
  `__pycache__`. It replaces the upstream installer, which installed wheels
  into the engine's Python.
- The startup script no longer adds a project's `src/` or a sibling
  `meshy-dcc-core` checkout to the editor's `sys.path`.
- The startup script registers itself as `meshy_dcc_unreal_init`. Unreal runs
  `init_unreal.py` rather than importing it, so `import init_unreal` (the
  menu commands, `mcp_self_check`) ran the file again: a second tick callback
  and server start, and from `mcp_self_check`'s worker thread an engine
  assertion that crashed the editor. `mcp_self_check` also reads the engine's
  identity on the editor thread now.
- An editor launched by `meshy-dcc start-instance` advertises a safe stop.
  Unreal quits without asking to save, so the stop refuses while any map or
  asset of the project is unsaved, or when the editor cannot tell, unless the
  request carries `discard_unsaved`. Engine content that gets dirty on its own
  does not count.
- `unreal-level` `save_level` with `save_all_dirty` no longer saves engine
  packages, and `create_level` takes `template_path` to copy a level such as
  `/Engine/Maps/Templates/Template_Default`.
- The registry row reports the adapter version as the server version.
- `meshy-unreal` skill: session with the open level and unsaved packages;
  GLB, glTF and FBX import into `/Game/Meshy/<name>`, with Meshy's FBX texture
  set turned into one PBR material; placement through undo with the model's
  base at the given location; mesh, material and texture readback (role,
  sRGB, compression, green-channel flip, Nanite); and a scene-capture render
  that works with the editor in the background.
