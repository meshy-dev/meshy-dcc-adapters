# Changelog

## 0.1.7 (Unreleased)

- Linux x86_64 package, tested with the Godot 4.4 and 4.8 downloads from godotengine.org.
- On Linux, the installer also finds an official download in the usual folders, and Steam's Godot.
- A Snap or Flatpak Godot is refused with the reason.
- Importing a model with several animations reports which ones arrived, and warns when some are missing.
- A rigged model without animations is imported without the placeholder animation its file can hold.
- Requires Meshy DCC Core 0.4.3.

## 0.1.6 (2026-12-25)

- A failed model import now returns a stable error code, with the exception name when Godot raised one.
- Bundle Meshy DCC Core 0.4.2: with the background service installed, a gateway started by this connector no longer stops when idle.

## 0.1.5 (2026-12-15)

- Support Meshy DCC Core 0.4.x.

## 0.1.4 (2026-12-05)

- Negotiate WebSocket message capacity, resolve global scripts and scene paths, and report structured skill errors and timeouts.
- Rebuild with meshy-dcc-core 0.3.0.

## 0.1.3 (2026-11-09)

- `set_input_action` now writes the action to the project's input settings and
  saves `project.godot`, then reads the file back before reporting success. It
  used to change only the editor's own input map and answer `updated: true`
  while nothing was saved. It rejects invalid names, dead zones and key codes,
  keeps existing keys unless `replace_events` is set, and does not add the same
  key twice. `get_input_actions` lists the project's actions instead of the
  editor's shortcuts.
- Project settings and runtime property reads return packed arrays, such as
  `editor_plugins/enabled`, as JSON arrays instead of a quoted string.
- `set_animation_keyframe` validates the track, time, transition and value,
  converts position, scale and rotation arrays to the types Godot expects, and
  reports an error when Godot rejects the key instead of `inserted: true`.
- `validate_script` rejects a whitespace-only source, also when a path is given.
- Typed playtest actions accept a `script_path` such as `res://scripts/player.gd`;
  the word "script" in a valid path no longer rejects the action.
- `get_resource_preview` uses Godot's asynchronous preview API. It returns the
  preview when Godot has one, and otherwise `available: false` with a reason
  (a preview that is still being generated can be requested again).
- `export_project` accepts `res://`-prefixed output paths.
- Exporting the project, through `export_project` or from the command line,
  no longer starts a second sidecar or saves project settings and readiness
  under the editor that has the project open. `export_project` timed out
  because of it.
- Rebuild with meshy-dcc-core 0.2.4. A sidecar of the same Core version no
  longer takes over a running gateway, a call that may already have reached
  the app is never replayed, and tools no longer receive an empty `_meta`.

## 0.1.2 (2026-11-03)

- Rebuild with meshy-dcc-core 0.2.3 for the corrected macOS native wheel,
  launch target isolation and managed request/lifecycle integration.
- Register the watched Godot editor PID separately from the Python sidecar,
  so Core can verify the exact editor it launched.
- Convert vector property inputs before mutation, reject invalid/non-finite
  values without adding undo history, and return the actual native value.

## 0.1.1 (2026-10-28)

- Rebuilt on meshy-dcc-core 0.2.2: security fixes in the MCP server (rmcp 2.1) and Python bindings (PyO3 0.29), and tool calls whose deadline passes before they start are no longer run.

## 0.1.0 (2026-10-19)

First Meshy release. Versions restart at 0.1.0 and are unrelated to the
adapter this one was forked from.

- Meshy-owned adapter:
  - the Python package is `meshy_dcc_godot`, the addon is
    `addons/meshy_dcc_godot`, and environment variables are
    `MESHY_DCC_GODOT_*`;
  - the sidecar runs on `meshy_dcc_core` 0.2.x;
  - the editor bridge defaults to port 13847.
- `install --python` accepts a venv interpreter; it no longer follows the
  symlink out of the venv. Godot 4.4 is the minimum, matching the skills.
- `packaging/build_package.py` builds the Meshy DCC package: a relocatable
  CPython with `meshy_dcc_core`, this adapter and `websockets`, plus
  `bin/meshy-dcc-godot-sidecar`. Godot needs no Python of its own.
- `install --sidecar <path>` records the project's start-instance launch plan
  and the sidecar in `.meshy-dcc/`, which ignores itself for version control.
  `--files-only` reports success without the live readiness check.
  `uninstall` removes both files. Godot is found through `--dcc-path`,
  `MESHY_DCC_GODOT_EXECUTABLE`, `PATH` or the macOS app bundle.
- Installing the same version again over a valid install leaves the addon in
  place.
- Every capability tool declares the parameters the editor or the running
  game reads for it, which of them are required, the defaults the host
  applies, and rejects any others. The tools of a skill used to share one
  schema listing every parameter of the category and accepting any other, so a
  tool did not say what it needed. `get_runtime_status` and
  `get_game_node_properties` still take the shared runtime schema.
- Arguments the open schemas let through are now refused: `setup_camera_3d`,
  `setup_lighting`, `set_material_3d`, `setup_physics_body` and
  `set_particle_material` take property values under `properties` only, not
  as top-level keys, and the fallback names `name` (for `animation` or
  `state`), `pattern` and `reference` (for `query`) and `path` (for an
  animation track's `property_path`) are gone.
- Repair and upgrade delete the previous addon copy once it is proven to hold
  nothing the project needs: the copy is unchanged since staging, and each of
  its files was owned by the old receipt or sits byte-identical in the new
  addon. Before, every repair or upgrade left the copy as a pending backup,
  and every later install stopped at exit 50 until someone removed it. A copy
  that fails the check (say, the new version replaced a user's file at one of
  its paths) is still kept, and the report says to empty and delete it.
- The EditorPlugin starts the recorded sidecar on a free bridge port per
  editor; `serve --watch-pid` makes the sidecar exit with the editor.
- `meshy-godot` skill: session with unsaved scenes and scripts, GLB scan and
  import readiness, instance through undo/redo, mesh and PBR readback.
- An editor launched by `meshy-dcc start-instance` advertises a safe stop. It
  exits when nothing is unsaved and refuses otherwise, unless the request
  carries `discard_unsaved`; an editor that cannot report unsaved state counts
  as unsaved.
- Vector properties also take `{"x": .., "y": .., "z": ..}`; that form was
  accepted and silently left the property unchanged. `update_property`
  returns the value read back from the node.
