# Changelog

## 0.1.9 (2026-12-31)

These fixes are for Windows, where Maya can crash when it reads a file from a long path.

- Importing an FBX from a long path no longer makes Maya crash. When the path is over 180 characters, the connector
  imports a temporary copy from a short path, with the same result, and deletes the copy afterwards.
- The textures of such an FBX stay where they would be without the copy. When their own paths are too long, they go to
  the project's `sourceimages` folder. A texture that fits in neither place is named in a warning.
- When the copy cannot be made, for example on a full disk, the import stops with an error before Maya reads the file.
  Errors name the file you gave, not the copy.
- `open_scene` does not open an FBX from a path that long. It asks you to import the file or to move it.
- An OBJ, USD, Maya scene or other file that is not an FBX no longer makes Maya crash when its path is over 240
  characters. The connector stops before Maya reads the file and asks you to move it, with the files it refers to, to a
  shorter path.
- `sync_usd_revision` checks the path before it copies anything, and names the setting that makes the path shorter.

## 0.1.8 (2026-12-30)

- An FBX with several animations brings in all of them: one skeleton, and for each animation a Time Editor clip with
  its name from the file. The first one plays, the others are muted. Before, only the last one arrived.
- In clip names, characters that Maya does not allow become underscores, and a name in use gets `_2`, `_3` and so on.
- When fewer animations arrive than you asked for or the file lists, the result says how many.
- A rig without animations no longer gets curves from its placeholder take.
- Importing a rig next to one with the same bone names, or the same model twice, keeps the bone names and leaves the
  existing rig, its animation and the Time Editor content alone.
- An import that fails leaves nothing in the scene.
- Maya reads normal, metalness and roughness maps from FBX files as raw data to prevent dark patches on the model.
- FBX imports check that Maya cleared the previous take before reading a new file. The geometry tool reports an error if the import adds nothing.
- When you import without animation, Maya warns you if any imported motion remains.
- Exporting an FBX restores your export settings, even if the export fails.
- Requires Meshy DCC Core 0.4.3. With an older one the installer and the plug-in stop and name both versions.
- The `meshy-maya` skill names that required version too.

## 0.1.7 (2026-12-28)

- Fixed a problem that could leave an animated FBX model standing still in Maya. If you request animation and Maya imports no curves from a file with keyframes, the connector now warns you.
- When you ask to import an FBX without animation, the scene tool now leaves out motion even if the file lists no takes.
- The scene and geometry tools now import skinning, blend shapes and bones even if you turned them off for another file.
- Both tools restore your FBX import settings, even when an import fails. If Maya no longer accepts your previous take name, the next import uses the last take in the file.

## 0.1.6 (2026-12-25)

- A failed model import now returns a stable error code, with the exception name when Maya raised one.
- Bundle Meshy DCC Core 0.4.2: with the background service installed, a gateway started by this connector no longer stops when idle.

## 0.1.5 (2026-12-15)

- When Core cannot save job history, the connector keeps it in memory until you quit and warns if you set a storage path.

## 0.1.4 (2026-12-05)

- Dispatch standalone calls on the main thread, select Maya's active Qt binding, remove the extra packaging dependency and rotate bootstrap logs.
- Rebuild with meshy-dcc-core 0.3.0.

## 0.1.3 (2026-11-09)

- Verified rollbacks undo only their own edit. A mutation that failed before
  its first write used to undo the artist's previous edit and still report
  `rollback_verified=true`; the rollback now runs only when Maya's top undo
  item is the tool's own chunk, and otherwise reports
  `rollback_verified=false` with `rollback_skipped_reason`.
- `MESHY_DCC_MAYA_DISABLE_ARBITRARY_SCRIPT=1` now blocks every tool that runs
  code, not only `execute_python`, `execute_mel` and `write_module`:
  `create_expression`, `edit_expression`, `get_script_node` (create),
  `introspect_eval`, `load_plugin`, and the `maya-dev` tools `run_script`,
  `run_entrypoint`, `run_check`, `reload_modules` and `start_debugpy`. It is a
  tool policy, not a sandbox; read-only and typed tools stay available.
- `bake_textures` checks what it bakes. It samples the unlit `baseColor` or
  `color` network into IFF textures with `convertSolidTx`, and reports success
  only when every output file exists and is not empty. A failure lists each
  failed object and keeps the verified files; the renderer and selection are
  restored in every case. Only `bake_type="diffuse"` is supported: full render,
  normals and AO were never implemented and now return a clear error. A single
  object name is accepted as well as a list.
- `render_frame` picks the camera exactly. It keeps the full DAG path, refuses a
  camera name that matches more than one node (`camera_source="ambiguous"`),
  makes only the chosen camera renderable for the render (other renderable
  cameras add output subfolders) and restores every camera flag afterwards. It
  refuses to render, with `CAMERA_RENDERABLE_UPDATE_FAILED`, when another
  camera cannot be switched off. The result also reports the configured
  `view_transform`.
- Animation curve infinity modes read back correctly. Maya numbers them
  constant 0, linear 1, cycle 3, cycle with offset 4, oscillate 5 (2 is
  unused), so a cycle curve was reported as `cycle_relative`, a relative cycle
  as `oscillate`, and an oscillating curve was rejected as unknown.
  `get_anim_curves` and `set_keyframes` now use Maya's values.
- Starting Maya no longer pops up viewport messages. The sidecar and server
  banners are printed to the Script Editor only.
- `capture_viewport` finds the playblast image reliably. It renders into its own
  temporary folder, takes the path Maya returned (or the single PNG written when
  Maya returns a sequence template), refuses a path outside that folder or a
  symlink, and removes the folder on every outcome. A folder that cannot be
  removed is reported in the result instead of replacing it.
- `meshy-dcc-maya` (the pip installer) writes `PLATFORM:mac` on macOS. Maya's
  module platform token is `mac`; `macos` never matched, so Maya on macOS
  ignored the module file.
- The Meshy DCC menu no longer has Restart MCP Server and Stop MCP Server.
  Stopping the server removed the Maya instance from the gateway until Maya was
  restarted. To unload the connector, use Maya's Plug-in Manager.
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
- With `MESHY_DCC_MAYA_SIDECAR=1` the sidecar no longer opens a LAN gateway
  listener by default. The gateway has no authentication, so the listener
  stays off (port 0, host 127.0.0.1) unless `MESHY_DCC_GATEWAY_REMOTE_PORT`
  and `MESHY_DCC_GATEWAY_REMOTE_HOST` are set; a malformed or out-of-range
  port also means off. It was 59765 on 0.0.0.0.
- Rebuilt on meshy-dcc-core 0.2.2: security fixes in the MCP server (rmcp 2.1) and Python bindings (PyO3 0.29), and tool calls whose deadline passes before they start are no longer run.

## 0.1.0 (2026-10-19)

First Meshy release. Versions restart at 0.1.0 and are unrelated to the
adapter this one was forked from. Not verified on a real Maya yet.

- Meshy-owned adapter:
  - the Python package is `meshy_dcc_maya`, the plug-in
    `meshy_dcc_maya_plugin`, and environment variables are
    `MESHY_DCC_MAYA_*`;
  - the adapter runs on `meshy_dcc_core` 0.2.x and Python 3.8+.
- `packaging/build_package.py --platform {macos-arm64,windows-x64}` builds
  the Meshy DCC package: a Maya module (plug-in, a module-scoped
  `userSetup.py`, and this adapter with `meshy_dcc_core` and `packaging` on
  its `PYTHONPATH`), a pinned python-build-standalone CPython 3.11.15 (its
  SHA-256 checked) for the installer, and `bin/meshy-dcc-maya`. It replaces
  the module-ZIP assembly, which downloaded core from PyPI, and its
  install scripts, which edited the user's `userSetup.py`.
- `bin/meshy-dcc-maya install` writes one file, `meshy_dcc_maya.mod`, into
  the user's Maya modules folder (`$MAYA_APP_DIR/modules`, or the per-user
  default; on Windows the Documents known folder); `uninstall` removes it,
  only if Meshy DCC wrote it.
- A Maya launched by `meshy-dcc start-instance` advertises a safe stop. It
  quits with `cmds.quit(force=True)` only when the scene is saved or the
  request carries `discard_unsaved`; a main thread that does not answer
  in 30 s counts as unsaved.
- New `meshy-maya` skill: `import_model` imports a Meshy FBX or OBJ under a
  new group and builds a `standardSurface` from Meshy's texture set (colour
  maps sRGB, data maps Raw, a packed metallic-roughness map read as glTF:
  green roughness, blue metalness); `inspect_model` reads it back.
- Off by default, since the module loads in every Maya session the user
  starts: the `meshy-dcc-server` sidecar and its LAN listener
  (`MESHY_DCC_MAYA_SIDECAR=1`), turning AutoSave off
  (`MESHY_DCC_MAYA_DISABLE_AUTOSAVE=1`), and closing the default
  commandPort and turning off its security warning
  (`MESHY_DCC_MAYA_COMMANDPORT_HYGIENE=1`).
- Job history: the default store is core's per-process database; a shared
  `<data>/meshy-dcc-maya/jobs.db` let only one Maya session start. An
  explicit `job_storage_path` or `MESHY_DCC_MAYA_JOB_STORAGE` now reaches
  core, and `""` turns persistence off.
