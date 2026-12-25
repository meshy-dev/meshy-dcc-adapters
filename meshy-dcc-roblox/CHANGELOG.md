# Changelog

## 0.1.7 (2026-12-25)

- Install the Studio plugin and a user-wide launch plan without a project.
- Connect to an open place before starting Studio. Keep existing project bindings.
- Keep a launch plan you wrote yourself instead of replacing it, and remove only plans this connector wrote.
- Connect to an open place even when the Studio program cannot be found; only starting Studio needs it.
- A failed model import now returns a stable error code, with the exception name when Studio raised one.
- Bundle Meshy DCC Core 0.4.2: with the background service installed, a gateway started by this connector no longer stops when idle.

## 0.1.6 (2026-12-17)

- Fix the connector not connecting in the latest Roblox Studio, which blocks plugin requests to numeric local addresses: the plugin now reaches the sidecar as `localhost`.
- The plugin now prints one warning in Studio's Output when it cannot reach or connect to the agent, instead of failing silently.

## 0.1.5 (2026-12-15)

- Support Meshy DCC Core 0.4.x.

## 0.1.4 (2026-12-05)

- Discover system-wide 64-bit Roblox Studio installations on Windows.
- Rebuild with meshy-dcc-core 0.3.0.

## 0.1.3 (2026-11-09)

- Rebuild with meshy-dcc-core 0.2.4. A sidecar of the same Core version no
  longer takes over a running gateway, a call that may already have reached
  the app is never replayed, and tools no longer receive an empty `_meta`.

## 0.1.2 (2026-11-03)

- Rebuild with meshy-dcc-core 0.2.3 for the corrected macOS native wheel,
  launch target isolation and managed request/lifecycle integration.

## 0.1.1 (2026-10-28)

- Rebuilt on meshy-dcc-core 0.2.2: security fixes in the MCP server (rmcp 2.1) and Python bindings (PyO3 0.29), and tool calls whose deadline passes before they start are no longer run.

## 0.1.0 (2026-10-19)

First release, experimental: not yet verified in a real Roblox Studio.

- Studio plugin `MeshyDcc.lua` and a Python sidecar on `meshy_dcc_core` 0.2.x,
  joined by a loopback WebSocket on ports 13890-13893. The sidecar binds only
  the plugin of the place it was started for and refuses browser origins.
- `install --project <dir>` writes the plugin to Studio's local plugins folder
  and binds the project to its place file (or `--place-id`/`--universe-id`);
  `launch` opens the place in Studio for `meshy-dcc start-instance`.
- Skills `roblox-scene` (scene tree, inspect, create, set properties, move,
  delete, and Luau that the user must allow in Studio) and `meshy-roblox`
  (GLB import into MeshParts with a PBR SurfaceAppearance, readback; optional
  upload to the user's inventory so the model persists).
- Packages for macOS arm64 and Windows x64 with their own CPython 3.11.
