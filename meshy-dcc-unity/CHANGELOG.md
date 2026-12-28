# Changelog

## 0.1.6 (Unreleased)

- Linux x86_64 package. Installing, removing and the sidecar are tested, and the editor package compiles with
  Unity 6000.6.12f1; it is not tested in a running Editor on Linux.
- On Linux, the installer finds Editors in Unity Hub's default folder, in the folder set in the Hub, and those added
  to the Hub by hand.
- `--dcc-path` also takes the folder of one Editor version, as Unity Hub lays it out on Linux.
- Waiting for a Unity test run no longer creates a new object on every Editor update. The objects of a run are removed
  when it ends and before a script reload.
- An idle Editor no longer parses the stored jobs on every update.
- Importing a model with several animations reports which clips arrived, and warns when some are missing.
- With `extra.animation: false` no animation clip is imported; the skeleton and skin stay.
- `extra.animation_names` counts as not given unless it is a list of strings, so one wrong entry can no longer fail an
  import.
- An import that Unity refuses because scripts started compiling is reported as `editor_busy`, not `import_failed`.
- The skills name the Meshy DCC Core version they need.
- Requires Meshy DCC Core 0.4.3.

## 0.1.5 (2026-12-25)

- A damaged FBX or OBJ is reported as a failed import with Unity's own error when Unity logs one (Unity 2022.2 and newer).
- A failed model import now returns a stable error code, with the exception name when Unity raised one.
- Bundle Meshy DCC Core 0.4.2: with the background service installed, a gateway started by this connector no longer stops when idle.

## 0.1.4 (2026-12-15)

- Support Meshy DCC Core 0.4.x.

## 0.1.3 (2026-11-09)

- Model handoff and renderer inspection now compile on Unity 6.6, which removed
  the `GetInstanceID` API.
- Rebuild with meshy-dcc-core 0.2.4. A sidecar of the same Core version no
  longer takes over a running gateway, a call that may already have reached
  the app is never replayed, and tools no longer receive an empty `_meta`.

## 0.1.2 (2026-11-03)

- Rebuild with meshy-dcc-core 0.2.3 for the corrected macOS native wheel,
  launch target isolation and managed request/lifecycle integration.

## 0.1.1 (2026-10-28)

- Rebuilt on meshy-dcc-core 0.2.2: security fixes in the MCP server (rmcp 2.1) and Python bindings (PyO3 0.29), and tool calls whose deadline passes before they start are no longer run.

## 0.1.0 (unreleased)

First Meshy release. Versions restart at 0.1.0 and are unrelated to the
adapter this one was forked from.

- Meshy-owned adapter:
  - the Python package is `meshy_dcc_unity`, the UPM package is
    `ai.meshy.dcc`, and environment variables are `MESHY_DCC_UNITY_*`;
  - the sidecar runs on `meshy_dcc_core` 0.2.x;
  - the Editor bridge defaults to port 13852.
- `install --python` accepts a venv interpreter; it no longer follows the
  symlink out of the venv.
- `packaging/build_package.py` builds the Meshy DCC package: a relocatable
  CPython with `meshy_dcc_core`, this adapter and `websockets`, plus
  `bin/meshy-dcc-unity-sidecar`. Unity needs no Python of its own.
- `install --sidecar <path>` records the project's start-instance launch plan
  (the Editor matching `ProjectVersion.txt`) and the sidecar in
  `.meshy-dcc/`, which ignores itself for version control. `--files-only`
  skips the live readiness check. `uninstall` removes both files.
- Project installs leave out the package's NUnit `Tests/`. Unity compiles an
  embedded package's tests, which fails in projects without the Unity Test
  Framework.
- The Editor package starts the recorded sidecar and gives each Editor its own
  bridge port, so several Editors can run at once.
- `meshy-unity` skill: session, model inspect and instantiate with a keyed PBR
  texture set, object and renderer readback, save and open scene.
- An Editor launched by `meshy-dcc start-instance` advertises a safe stop. It
  exits when every scene is saved and refuses otherwise, unless the request
  carries `discard_unsaved`.
