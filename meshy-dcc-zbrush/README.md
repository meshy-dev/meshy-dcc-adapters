# meshy-dcc-zbrush

The Meshy DCC Core adapter for Maxon ZBrush 2026.1 and later. It ships a
bridge that runs inside ZBrush and puts every `zbrush.commands` call on the
ZBrush main thread, an external Python sidecar that serves MCP and registers
ZBrush with the local `meshy-dcc` registry, and typed tools for subtools, OBJ
import and export, saving and opening projects and tools, map baking,
brushes and turntable captures.

Supports ZBrush 2026.1 to 2027.1 on macOS (Apple Silicon) and Windows x64; 2027.1
is verified on Windows.

## Requirements

- ZBrush 2026.1 or newer (its Python SDK and `-script` command line) on macOS
  arm64 or Windows x64.
- `meshy-dcc-core >= 0.2.0, < 0.5.0`. The Meshy DCC package bundles CPython
  3.11 and Core, so no Python install is needed.

## With Meshy DCC

Install once for this user with a catalog that supports global setup.

```bash
meshy-dcc install --dcc-type zbrush --execute
```

Add `--dcc-path <ZBrush>` when ZBrush is not in its default location or several
versions are installed.

The package runs its `setup-global` command, checks the ZBrush version
and Maxon signature, and writes `launch-plans/zbrush.json` in the Core registry.
Use Send To to launch ZBrush and import a model. Installing 0.1.6 or later from
the Meshy DCC catalog needs Meshy DCC Core 0.4.2 or later, as does launching
ZBrush from Send To on the Meshy website. On Core 0.4.1 or earlier that install
is refused with a prompt to upgrade Core first; it does not fall back to a
per-project install. An earlier version you already installed keeps working
there: start it with `meshy-dcc start-instance --dcc-type zbrush --project <folder>`
(add `--yes` in a non-interactive terminal) and then send the model. Existing
project plans still work with `start-instance --project`.

Meshy DCC starts `ZBrush -script <bridge>`; the bridge listens on a free loopback port and
starts the sidecar from the package's Python with that port and a per-launch
token. Nothing is written into the ZBrush installation or ZBrush's own
settings, so a ZBrush opened by hand does not load the bridge.

See [install.md](install.md) for the commands the package runs, the manual
path and troubleshooting.

## How it works

```
Agent → meshy-dcc gateway → sidecar (package Python, meshy_dcc_zbrush serve)
      → loopback TCP, token → bridge inside ZBrush → zbrush.commands (main thread)
```

The bridge serves one SDK request at a time; a second one gets a retryable
busy answer, and `ping` is answered without touching the SDK. A request still
running when the 600 s bridge timeout ends is reported as still running, not
retried. So is a request whose connection resets, closes or times out, or whose
reply is unreadable, after it was sent: the outcome is unknown and the call is
not replayed. Each request carries the client's wall-clock deadline: the bridge
refuses one that expired while it waited in the queue (`ZBRUSH_REQUEST_EXPIRED`,
nothing was started, safe to retry) and never starts it late. On Windows the bridge drains requests from a UI-thread timer; on
macOS it pumps them from a loop that keeps calling `zbc.update`.

## Tools

| Skill | Tools |
|-------|-------|
| `zbrush-scripting` | `execute_python`, `get_session_info` |
| `zbrush-scene` | `get_scene_info`, `list_subtools` |
| `zbrush-subtool` | `select_subtool`, `get_subtool_status`, `inspect_active_mesh`, `refine_active_subtool`, `remesh_active_subtool`, `bake_active_subtool_map` |
| `zbrush-brush` | `create_wrinkle_brush`, `load_wrinkle_brush` |
| `zbrush-viewport` | `capture_turntable` |
| `zbrush-interchange` | `export_active_subtool_obj` |
| `zbrush-import-to-scene` | `import_to_scene` (OBJ only) |
| `zbrush-file` | `save_project`, `save_tool`, `open_project` |
| `zbrush-dialog` | `get_active_dialog`, `click_dialog_button` (macOS only: read and answer a note that blocks ZBrush) |

`zbrush-dialog` answers a note or message box that blocks a running ZBrush.
It cannot answer a dialog that ZBrush shows while it starts, before its bridge
listens (for example the notice after an abnormal exit): the bridge starts the
sidecar only once it listens, so close such a dialog by hand.

ZBrush imports OBJ without a dialog; FBX opens an interactive importer and is
refused, and ZBrush has no GLB importer. An OBJ face with more than four
vertices would open a blocking Note, so the import refuses it first. ZBrush
cannot report unsaved changes, so `meshy-dcc stop-instance` is refused unless
the user agreed to `--discard-unsaved`; save with `zbrush-file` first. An agreed
stop closes ZBrush like a user would, never force-quits it, and succeeds only
once ZBrush has exited: on Windows it answers the "save changes?" question with
"No", and when another window is open or ZBrush has not exited in time it reports
`close_blocked` and leaves ZBrush open.

## Environment variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `MESHY_DCC_ZBRUSH_SOCKET_PORT` | free port (19876 for a bridge without a package) | Bridge port |
| `MESHY_DCC_ZBRUSH_BRIDGE_TOKEN` | per launch | Token the bridge requires; set the same value for a hand-started sidecar |
| `MESHY_DCC_ZBRUSH_EXECUTABLE` | | ZBrush for `setup-global` or `setup-project` when `--dcc-path` is not given |
| `MESHY_DCC_ZBRUSH_BRIDGE_LOG` | | File the bridge appends startup notes to |
| `MESHY_DCC_ZBRUSH_PORT` | free port | Fixed MCP port for the sidecar |
| `MESHY_DCC_GATEWAY_PORT` | `19765` | Gateway port |
| `MESHY_DCC_MINIMAL` | `1` | Load only `zbrush-scripting` and `zbrush-scene` at start |

## Development

```bash
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python --no-deps <meshy_dcc_core wheel> -e .
uv pip install --python .venv/bin/python pytest pytest-xdist pytest-mock 'jsonschema>=4.18' pyyaml
PYTHONPATH=src:. .venv/bin/python -m pytest tests -q
.venv/bin/python tools/lint_skills.py
python packaging/build_package.py --core-wheel <wheel> --platform macos-arm64 --output-dir dist
```

The earlier receipt-driven installer into a ZBrush Asset Directory
(`meshy-dcc-zbrush install|status|verify|uninstall|upgrade --asset-dir …`),
`tools/pack_plugin.py` and `tools/bootstrap_agent_install.py` are still in the
tree but are not part of the Meshy DCC path and are untested here.

## License

MIT; see [LICENSE](LICENSE) and [NOTICE](NOTICE).
