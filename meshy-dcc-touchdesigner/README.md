# meshy-dcc-touchdesigner

Typed, main-thread-safe TouchDesigner control for [Meshy DCC](https://github.com/meshy-dev/meshy-dcc-core).

The adapter embeds the Meshy DCC HTTP runtime in TouchDesigner, registers the instance with the local gateway, and executes TouchDesigner API work through the documented `td.run()` scheduler. Agents can inspect and edit operator networks, parameters, Unicode DAT content, and root timeline state, then save projects and export TOP images without sending TouchDesigner objects to background threads.

## Install

```text
meshy-dcc install --dcc-type touchdesigner
```

installs the package (the adapter, `meshy_dcc_core` and a Python for the
installer) and runs `bin/meshy-dcc-touchdesigner install --dcc-path
<TouchDesigner> --yes --json`. That writes two files and a receipt under
`~/.meshy-dcc/` and nothing else:

- `~/.meshy-dcc/touchdesigner/bootstrap.py` puts the package's `plugin/python`
  on TouchDesigner's `sys.path` and starts the adapter;
- `~/.meshy-dcc/touchdesigner/execute_dat.py` holds the `onStart()` /
  `onExit()` callbacks that run it.

TouchDesigner keeps startup code inside each project, so connecting a project
is a one-time step: add an Execute DAT, paste `execute_dat.py` into it, turn
on its **Start** and **Exit** parameters and save the project. Every time that
project opens, the adapter starts and registers with the Meshy DCC gateway.
[install.md](install.md) walks through it, along with verify, upgrade,
uninstall and troubleshooting.

## Import a Meshy model

`touchdesigner_scripting__import_model` and the `meshy-touchdesigner` skill
bring a downloaded Meshy model into the open project:

| Tool | What it does |
| --- | --- |
| `touchdesigner_scripting__import_model` | Imports one local `.glb`/`.gltf`, `.fbx` or `.usdz`/`.usd`/`.usda`/`.usdc` with TouchDesigner's glTF In, FBX or USD COMP (under `/project1` by default) and pulses Import. Also takes Meshy DCC Core's standard scene import request (`descriptor` instead of `path`): the model and the files it needs (glTF/GLB buffers and images, the images an FBX names and its `.fbm` folder, the listed textures) are first copied into `<project folder>/imports/<name>/`, so the project does not depend on the original file, and the result has `imported_nodes` and `warnings`. Only local image files are copied as textures, never one on a network share or behind a link that leaves the model's folder; the `.fbm` folder is listed without following its links, and a link there the FBX does not name is reported in `missing_textures`. An FBX that names a texture on a network share or another host is refused with `external_reference` |
| `meshy_touchdesigner__import_model` | Kept for one release; runs `touchdesigner_scripting__import_model` with `path`, `parent_path` and `name` |
| `meshy_touchdesigner__inspect_model` | Reads back the Geometry COMPs and their SOP/POP meshes, each MAT's texture maps (`basecolormap`, `normalmap`, `roughnessmap`, `metallicmap`, ...) with the TOP and resolution they resolve to, and whether the material wiring is complete |

The adapter declares `touchdesigner_scripting__import_model` in
`capabilities.scene_import` with the format `glb`. The tool also takes an FBX
without animation; it is not declared because the FBX COMP gives every
animation in a file the same length. USDZ is not declared: in TouchDesigner 2025 the USD COMP builds a USDZ's geometry but
leaves out the textures packed in it. The standard request refuses loose USD
layers (`.usd`, `.usda`, `.usdc`), whose sublayers and textures would not come
with the copy into the project.

Only local files are imported and nothing in a model runs. A glTF/GLB whose
buffers or images point outside its own folder (including through `..`, a
backslash, a link or an absolute path) is refused, as is a USDZ with entries
outside the package. FBX and loose USD files (`.usd`, `.usda`, `.usdc`) are
not checked: TouchDesigner resolves the texture and layer paths inside them
as it finds them, wherever they point. GLB from Meshy is the recommended
format.

## Keep the TouchDesigner window open

By default TouchDesigner stops playing while its main window is minimized, and
the connector stops responding with it: calls wait until they time out. Keep
the window open (it may sit behind other windows), or turn off **Stop Playing
when Minimized** under General in TouchDesigner's
[Preferences](https://docs.derivative.ca/Preferences).

## Screenshots

Full-window screenshots are not supported in TouchDesigner:
`dcc_diagnostics__screenshot` returns `unsupported_on_host` without capturing
anything. To see an image, save one TOP to a PNG with
`touchdesigner_scripting__capture_top`.

## Operator graph tools (`touchdesigner-scripting`)

| Tool | Contract | Risk |
| --- | --- | --- |
| `get_project_info` | Read redacted host/project identity, cook rate, real-time mode, and root count | Read-only |
| `list_operators` | List bounded direct/recursive operators with an optional family/type filter | Read-only |
| `inspect_operator` / `inspect_connections` | Read flags, cook diagnostics, and connector topology | Read-only |
| `get_op_parameters` | Read selected or bounded parameters from one operator | Read-only |
| `create_operator` | Create a documented operator type under an explicit COMP | Mutation |
| `connect_operators` | Connect an explicit output connector to an explicit input | Mutation |
| `disconnect_operator_input` | Disconnect one exact input without touching sibling connections | Idempotent mutation |
| `set_op_parameter` | Set one parameter and return its evaluated value | Idempotent mutation |
| `pulse_op_parameter` | Pulse one exact parameter with bounded frame/second duration | Mutation |
| `set_operator_flags` | Atomically update allowlisted flags with rollback | Idempotent mutation |
| `set_operator_layout` | Atomically set bounded Network Editor position/size fields with rollback | Idempotent mutation |
| `get_dat_content` / `set_dat_content` | Read/write bounded, language-independent Unicode Text/Table DAT content with SHA-256 concurrency | Read / mutation |
| `get_timeline_state` / `set_timeline_state` | Read or atomically update root frame/play/cook controls | Read / mutation |
| `capture_top` | Save one TOP to an explicit PNG path with size and SHA-256 metadata | File write |
| `save_project` | Save the current project to an explicit `.toe` path | File write |
| `delete_operator` | Delete one explicitly addressed non-root operator | Destructive |

All 19 tools have JSON input/output contracts and are dispatched on TouchDesigner's main thread. `capture_top` and `save_project` require an explicit absolute path and reject accidental overwrite unless `overwrite=true` is supplied; `save_project` then replaces the `.toe` and the `.1.toe` copy TouchDesigner opens without a prompt on the host. Operator paths are exact; pattern characters are refused. Deleting `/` is rejected. `set_dat_content` edits only Text and Table DATs, which limits that one tool and nothing else: see Security controls. No tool runs Python or evaluates an expression it is given.

## Security controls

No tool takes Python or an expression to run, but the graph tools are not a sandbox. They create any operator type and set or pulse any parameter, so they can build operators that TouchDesigner scripts itself, such as a Script CHOP with its callbacks Text DAT, an Execute DAT whose `file` parameter names a script on disk, or a component extension: an agent that can call them can make TouchDesigner run Python. Reading and writing files and reaching the network need no Script operator at all: ordinary operators such as File In DAT, File Out DAT and Web Client DAT do it. `create_operator`, `set_op_parameter`, `pulse_op_parameter` and `set_dat_content` are marked destructive and open-world for that reason. Connect only agents you trust, as with the TouchDesigner Textport. Recursive graph, parameter, connector, JSON, and DAT operations are bounded; DAT writes use optional SHA-256 optimistic concurrency and only target Text/Table DATs. DAT text is treated as arbitrary Unicode data rather than a finite language list: RTL text, combining marks, ZWJ sequences, and non-BMP characters are preserved without language detection or normalization. Operator and parameter identifiers still follow TouchDesigner's own naming rules. The adapter binds to loopback by default. Do not expose the per-instance port directly to an untrusted network. Use the Meshy DCC gateway when multiple instances or attributable agent sessions are required.

## Runtime configuration

| Variable | Purpose |
| --- | --- |
| `MESHY_DCC_TOUCHDESIGNER_SKILL_PATHS` | Additional skill directories |
| `MESHY_DCC_TOUCHDESIGNER_METRICS` | Enable Prometheus `/metrics` |
| `MESHY_DCC_TOUCHDESIGNER_ENABLE_GATEWAY_FAILOVER` | Enable gateway failover; on by default |

## Development

```sh
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python --no-deps <meshy_dcc_core wheel> -e .
uv pip install --python .venv/bin/python pytest pyyaml jsonschema
PYTHONPATH=src:. .venv/bin/python -m pytest tests
.venv/bin/python tools/lint_skills.py
python packaging/build_package.py --core-wheel <meshy_dcc_core wheel> --platform macos-arm64
```

Unit and contract tests use a deterministic TouchDesigner API double. A
release is also checked against a real TouchDesigner: install from the built
package, connect a project, import a GLB with PBR textures, read the material
maps back, capture a texture, save, stop and uninstall.

## License

MIT
