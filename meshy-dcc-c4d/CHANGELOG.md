# Changelog

## 0.1.0 (unreleased)

First Meshy release. Versions restart at 0.1.0 and are unrelated to the
adapter this one was forked from.

- Meshy-owned adapter: the Python package is `meshy_dcc_c4d`, the command is
  `meshy-dcc-c4d`, environment variables are `MESHY_DCC_C4D_*`, and the
  adapter registers only as dcc type `c4d`.
- Runs on `meshy_dcc_core` 0.2.x. The lifecycle commands record the
  `meshy-dcc-server` distribution only when it is installed; the Meshy package
  does not ship it.
- `packaging/build_package.py --platform {macos-arm64,windows-x64}` builds
  `meshy-dcc-c4d-<platform>.zip` on any machine: CPython 3.11.15 from
  python-build-standalone 20260504 (checked against the release's SHA-256),
  with `meshy_dcc_core` and this adapter installed for the target platform,
  plus `bin/meshy-dcc-c4d` (`.cmd` on Windows).
- `install --project <folder> --c4dpy <c4dpy>` sets a folder up for
  `meshy-dcc start-instance`: `.meshy-dcc/launch-plan.json` starts
  `python -I -m meshy_dcc_c4d serve --project <folder>` with the package's
  Python, and `.meshy-dcc/c4d.json` records `c4dpy`. It refuses a folder whose
  launch plan belongs to another adapter. `uninstall --project` removes only
  those files.
- `serve --project <folder>` restricts paths to the folder and runs the
  recorded `c4dpy`. A start-instance launch advertises a safe stop; the service
  keeps no document in memory, so it always stops.
- The registered version is the Cinema 4D release read from `c4dpy`'s file
  metadata, not the adapter version.
- Import into the open Cinema 4D scene: `install --gui` copies a plugin into
  Cinema 4D's user plugin folder (found from the preferences folders on
  Windows and macOS, never the c4dpy, Commandline, Team Render or Agent ones;
  `--plugins-dir` or `MESHY_DCC_C4D_PLUGINS_DIR` overrides it) and writes
  receipts; `uninstall --gui` removes only what it installed. Inside Cinema 4D
  the plugin starts `serve --mode gui-bridge`, which registers that Cinema 4D
  as a `c4d` instance, declares `capabilities.scene_import` (glb, fbx, obj,
  with animation) and serves the `cinema4d-scene` skill: `import_model`, `get_scene` and
  `get_status`. Imports copy the model and its textures to a folder that
  stays (only pictures and MTL files inside the model's folder, never over
  one another; MTL map paths are rewritten from the OBJ's folder, where
  Cinema 4D reads them; nothing on a network share is opened and no link is
  followed; an FBX's texture names, node-material ports included, are
  pointed at the copies after the merge; a GLB that names a file outside its
  folder or on another host, or an FBX whose texture paths name a network
  share or another host, is refused with `external_reference` before Cinema
  4D opens it, and one that cannot be read whole with `model_unreadable`), merge without dialogs on the main
  thread, keep the frame rate and time range, and make the import one undo step; a merge that fails or
  adds no object with content is taken back out of the scene. An import answers within
  Core's 120 seconds, and a merge Cinema 4D could not start in time never
  runs. A start-instance stop refuses while documents have unsaved changes
  unless asked to discard them.
- `serve --project` declares `capabilities.scene_import: false`.
- Import without the plugin: `serve --mode maxon-mcp` serves a Cinema 4D
  (2026.4 and later) through its own MCP server. The address and token come
  only from `MESHY_DCC_C4D_MCP_URL` and `MESHY_DCC_C4D_MCP_TOKEN`, and only
  `http` on `127.0.0.1` or `[::1]` with a port, without a query or fragment,
  is accepted. The token is sent only to the Cinema 4D GUI process that
  listens on the port, never after the server refused it, and never logged
  or returned. The service registers that Cinema 4D with `scene_import` while
  the server answers, and unregisters when Cinema 4D quits, its server stops,
  another program takes the port or the token is refused. It stays out when
  the plugin is loaded or another instance serves the same process, and only
  one such service serves one Cinema 4D, so one Cinema 4D is one instance.
  Imports use the same kept copy and checks, within one deadline. The merge
  is Cinema 4D's merge tool, and frame rate, frame range and current frame
  are put back. When Cinema 4D's Allow exec_python Command preference allows
  it, the plugin's own code then relinks and reports textures; a refusal is
  remembered for a minute (or until the tool list changes) instead of asked
  on every import. Without it, `warnings` say what was skipped. A failure
  after the merge reports an unknown outcome and keeps the copy.
- Cinema 4D 2027 is in the compatibility matrix. Every tool now checks the
  build Cinema 4D reports: older, unlisted and unknown builds are refused, and
  builds newer than the matrix run with a `host_warning`.
- Fixed: `c4dpy` started without `APPDATA`, the other Windows profile
  variables and Maxon's `g_*` variables, so it wrote to the user's real
  preferences and started slower. They are kept now, and
  `MESHY_DCC_C4D_PREFS_PATH` / `MESHY_DCC_C4D_TEMP_PATH` set `g_prefsPath` /
  `g_tempPath`.
- Fixed: default timeouts were shorter than a `c4dpy` start. `get_status` now
  waits 300 seconds and document tools 600 (less when
  `MESHY_DCC_C4D_MAX_TIMEOUT_SECS` is lower), and a timeout says `Timed out`
  instead of reporting an unverified process-tree cleanup. `doctor` and
  `verify` report a refused Cinema 4D build as `host_version` with the
  compatibility verdict and next steps.
- Fixed: on macOS, reading `c4dpy.app`'s bundle metadata raised
  `AttributeError`, so `doctor`, `verify` and `install` failed for every
  Cinema 4D there.
- Fixed: the OBJ export read-back rejected files that start with `mtllib`,
  `o`, `g`, `s` or `usemtl` before the first vertex, which the OBJ format
  allows.
