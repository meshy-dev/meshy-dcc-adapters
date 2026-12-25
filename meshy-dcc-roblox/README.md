# Meshy DCC for Roblox Studio

Lets an agent working through [Meshy DCC Core](https://github.com/meshy-dev/meshy-dcc-core)
read and edit an open Roblox Studio place and put Meshy models into it.

Supports the current Roblox Studio release on macOS (Apple Silicon) and
Windows x64.

## How it works

Studio plugins cannot listen on a port or start programs, so the adapter has
two parts:

- **Studio plugin** (`MeshyDcc.lua`, one Luau file in Studio's local plugins
  folder). In the edit DataModel of every place it probes ports 13890-13893 on
  localhost, opens a WebSocket to a Meshy DCC sidecar that accepts it and runs
  that sidecar's requests inside Studio as undoable steps.
- **Sidecar** (Python package `meshy_dcc_roblox`, run by the CPython bundled in
  the package). Meshy DCC starts it on demand. It listens on the first free
  port for 6.5 seconds before starting Studio if no plugin has connected.
  Open a place in edit mode. The first place to connect owns the session.
  Check its name before making changes, especially with multiple places open.
  The sidecar exits on disconnect or if no plugin connects within 90 seconds.

## Install

With a catalog that supports global installation, run:

```sh
meshy-dcc install --dcc-type roblox --execute
```

This writes `launch-plans/roblox.json` under the Core registry and installs
`MeshyDcc.lua` under `~/Documents/Roblox/Plugins` on macOS or
`%LOCALAPPDATA%\Roblox\Plugins` on Windows. Restart Studio after installing
or updating the plugin. Allow local connections if Studio prompts you.
Installing 0.1.7 or later from the Meshy DCC catalog needs Meshy DCC Core 0.4.2
or later. On Core 0.4.1 or earlier that install is refused with a prompt to
upgrade Core first; it does not fall back to a per-project install. An earlier
version you already installed keeps working there: start it with
`meshy-dcc start-instance --dcc-type roblox --project <dir>`.

Sending a model to Roblox from the Meshy website uploads it to your Roblox
account by default, without this connector. For a model over 20 MB, the website
can import it through Meshy DCC into the place open in Studio instead, which
needs Meshy DCC Core 0.4.2 or later.

`<roblox-cli> uninstall --global` removes the plan and shared plugin.

The package is not on `PATH`. `<roblox-cli>` is the package's own Python with
the adapter module (`python\python.exe -I -m meshy_dcc_roblox` on Windows,
`python/bin/python3.11 -I -m meshy_dcc_roblox` on macOS), run from the package
folder under `meshy-dcc/adapters/meshy-dcc-roblox/` in the Meshy DCC data
directory (macOS: `~/Library/Application Support`, Windows: `%APPDATA%`).

### Target a specific place

Existing project plans still work with
`meshy-dcc start-instance --dcc-type roblox --project <dir>`. To create a
binding, run `<roblox-cli> install --project <dir>` with a directory
containing one local place file (`.rbxl` or `.rbxlx`), or add `--place-id`
and `--universe-id` for a published place. This writes `.meshy-dcc/roblox.json`
and `.meshy-dcc/launch-plan.json` there. The project launch opens the specified
place and only accepts a matching file name or PlaceId.
`<roblox-cli> uninstall --project <dir>` leaves the shared plugin in place.

## Tools

| Skill | Tools |
|---|---|
| `roblox-scene` | `session`, `get_scene_tree`, `inspect_instance`, `create_instance`, `set_properties`, `move_instance`, `delete_instance`, `execute_luau`, `import_model` |
| `meshy-roblox` | `import_model` (kept for one release; runs `roblox_scene__import_model`), `inspect_model` |

`roblox_scene__import_model` also takes Meshy DCC Core's standard scene import
request (`descriptor` instead of `path`) and returns `imported_nodes` and
`warnings` as `{code, message}`; a call with `path` keeps its older result and
adds `imported_nodes` and `import_warnings`. The adapter declares it in
`capabilities.scene_import` with the format `glb`.

`execute_luau` is refused until the user clicks **Allow Luau** in Studio's
Meshy DCC toolbar.

## Limits

- **Saving.** Studio gives plugins no way to save a place or to tell whether
  it has unsaved changes. The user saves in Studio; `stop-instance` always
  needs `--discard-unsaved`, and then ends the Studio process it started.
  Close a manually opened Studio yourself.
- **Imported models.** Studio cannot import a file from disk without a
  dialog. The sidecar decodes the GLB (textures with Pillow) and the plugin
  rebuilds it with `EditableMesh` and `EditableImage` (at most 60,000 vertices
  and 20,000 triangles per MeshPart, so larger meshes are split; images at most
  1024 px). Roblox does not save editable meshes with a place, so such a model
  lasts for the Studio session. `publish: true` uploads the meshes and images to
  the logged-in user's Roblox inventory through `AssetService:CreateAssetAsync`
  (no prompt, Roblox moderation applies) and builds the model from those
  assets, which persists. No Open Cloud key is used.
- **Concurrency.** At most four places can be served at once (one port each).
- Play-test DataModels are ignored.

## Development

```sh
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python --no-deps <meshy_dcc_core wheel>
uv pip install --python .venv/bin/python --no-deps -e .
uv pip install --python .venv/bin/python pytest 'websockets>=14,<18' pillow
.venv/bin/python -m pytest tests -q
.venv/bin/python tools/lint_skills.py
python3 packaging/build_package.py --core-wheel <wheel for the platform> \
    --platform macos-arm64 --output-dir dist      # or windows-x64
```

`tests/test_plugin.py` also runs `luau-analyze` from the official Luau release
over the plugin when `LUAU_ANALYZE` points to it.

## License

MIT. See [LICENSE](LICENSE).
