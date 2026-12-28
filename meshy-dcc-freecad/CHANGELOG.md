# Changelog

## 0.1.6 (Unreleased)

- Linux x86_64 package, tested with the FreeCAD 1.1.4 AppImage and Debian's FreeCAD 1.0.
- A FreeCAD AppImage works as the FreeCAD to use, and stopping a call ends everything the AppImage started.
- A Snap FreeCAD is refused with the reason: it cannot read the connector's files.

## 0.1.5 (2026-12-25)

- Bundle Meshy DCC Core 0.4.2: with the background service installed, a gateway started by this connector no longer stops when idle.
- A GLB imports with every triangle of the file. The import refused a model with flat parts as "not a triangle"
  and one with scaled parts, such as a rigged model, with "Moving with scaling transformation is forbidden",
  and could leave out triangles that touch no other.
- Scaled, mirrored, rigged and morphed parts land at the size, place and pose the file opens in.
- A GLB with points, lines, triangle strips or fans, or with compressed geometry such as Draco, is refused with
  the reason before FreeCAD starts, and so is a damaged file. Parts of such a model could go missing.
- Large GLB models import faster.

## 0.1.4 (2026-12-15)

- Support Meshy DCC Core 0.4.x.

## 0.1.3 (2026-11-09)

- A call that opens FreeCAD's GUI (`render_view`, and any call given
  `visible_objects`) closes its
  main window before it writes its result, so FreeCAD 1.1.x no longer exits
  non-zero during teardown and voids a result that was already verified. A
  window that cannot be closed, or a document still open at that point, fails
  the call, and the operation's own error is kept when both happen. Not yet
  confirmed on a real FreeCAD 1.1.x.
- Rebuild with meshy-dcc-core 0.2.4. A sidecar of the same Core version no
  longer takes over a running gateway, a call that may already have reached
  the app is never replayed, and tools no longer receive an empty `_meta`.

## 0.1.2 (2026-11-03)

- Rebuild with meshy-dcc-core 0.2.3 for the corrected macOS native wheel,
  launch target isolation and managed request/lifecycle integration.

## 0.1.1 (2026-10-28)

- A tool that writes a document or an export (`create_document`, `save_copy`,
  `export_geometry` and every editing tool) no longer publishes the file when
  the FreeCAD child exits non-zero after writing its result. The call fails
  with the exit code and the child's stderr, the user's file is untouched, and
  the call is not replayed. Read-only calls still report `exit_code` as before.
- Rebuilt on meshy-dcc-core 0.2.2: security fixes in the MCP server (rmcp 2.1) and Python bindings (PyO3 0.29), and tool calls whose deadline passes before they start are no longer run.

## 0.1.0 (2026-10-19)

First Meshy release. Versions restart at 0.1.0 and are unrelated to the
adapter this one was forked from.

- Meshy-owned adapter: the Python package is `meshy_dcc_freecad`, the command
  is `meshy-dcc-freecad`, and environment variables are `MESHY_DCC_FREECAD_*`.
- Runs on `meshy_dcc_core` 0.2.x.
- `packaging/build_package.py --platform {macos-arm64,windows-x64}` builds the
  Meshy DCC package: CPython 3.11.15 (python-build-standalone 20260504, pinned
  by digest) with `meshy_dcc_core` and this adapter, plus
  `bin/meshy-dcc-freecad` (`.cmd` on Windows).
- `install --project <dir> --dcc-path <FreeCAD>` finds FreeCADCmd from the app
  bundle, `FreeCAD.exe` or FreeCADCmd, runs `verify` against it and writes the
  project's start-instance launch plan to `.meshy-dcc/` (which ignores itself);
  `uninstall` removes it. It refuses a project whose launch plan belongs to
  another adapter.
- `serve --project <dir> --freecad <FreeCADCmd>` makes the project the only
  allowed root and registers the FreeCAD version. On Windows the service runs
  on `pythonw.exe`, so it opens no console.
- A service launched by `meshy-dcc start-instance` advertises a safe stop.
  Every call saves, so there is no unsaved work; a stop is refused while a
  FreeCAD call runs unless it carries `discard_unsaved`, which cancels the call
  before it replaces its document. The service exits once no call is running,
  and refuses new FreeCAD calls meanwhile.
- `import_geometry` takes GLB (what Meshy exports): it lands as a mesh in
  millimetres and Z-up, without materials, and is checked against the file's
  triangle count. `.gltf` is refused, since its side files could sit outside
  the allowed roots.
- `render_view` refuses on macOS with `render_host_limited`, and
  `get_capabilities` reports it `host_limited` there: Qt's offscreen platform
  has no OpenGL context on macOS, and FreeCADCmd crashed instead of rendering.
