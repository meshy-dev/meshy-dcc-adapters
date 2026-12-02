# meshy-dcc-touchdesigner

Typed, main-thread-safe TouchDesigner control for [Meshy DCC](https://github.com/meshy-dev/meshy-dcc-core).

The adapter embeds the Meshy DCC HTTP runtime in TouchDesigner, registers the instance with the local gateway, and executes TouchDesigner API work through the documented `td.run()` scheduler. Agents can inspect and edit operator networks, parameters, Unicode DAT content, and root timeline state, then save projects and export TOP images without sending TouchDesigner objects to background threads.

## Install

TouchDesigner 2025 uses Python 3.11. Install this package into the interpreter
that TouchDesigner will import, inspect the machine-readable plan, and apply the
receipt-owned integration:

```text
python -m pip install --upgrade meshy-dcc-touchdesigner
meshy-dcc-touchdesigner install --dry-run --json
meshy-dcc-touchdesigner install --yes --json
meshy-dcc-touchdesigner verify --json
```

TouchDesigner physically stores startup callbacks in a project Execute DAT, so
the installer returns one structured `file_edit` and exit code 50 until that
edit and a restart are complete. See [install.md](install.md) for supported
platforms, exact flags and exit codes, the `TDPyEnvManager`/Preferences manual
route, upgrade, uninstall, verification, and recovery.

## Start in TouchDesigner

Run this from the Textport or an Execute DAT `onStart()` callback:

```python
import meshy_dcc_touchdesigner

server = meshy_dcc_touchdesigner.start_server()
print(server.mcp_url)
```

`start_server()` is idempotent inside one TouchDesigner process. It loads the bundled skill by default, selects an OS-assigned loopback port, starts the main-thread pump, and advertises the instance to a running Meshy DCC gateway. Stop it explicitly during project teardown when needed:

```python
meshy_dcc_touchdesigner.stop_server()
```

## Typed tools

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

All 19 tools have JSON input/output contracts and are dispatched on TouchDesigner's main thread. File-writing tools require an explicit absolute path and reject accidental overwrite unless `overwrite=true` is supplied. Root deletion and executable-DAT mutation are always rejected. The catalog exposes no arbitrary Python or expression-evaluation tool.

## Security controls

The public contract is typed-only: it has no arbitrary Python escape hatch. Recursive graph, parameter, connector, JSON, and DAT operations are bounded; DAT writes use optional SHA-256 optimistic concurrency and only target Text/Table DATs. DAT text is treated as arbitrary Unicode data rather than a finite language list: RTL text, combining marks, ZWJ sequences, and non-BMP characters are preserved without language detection or normalization. Operator and parameter identifiers still follow TouchDesigner's own naming rules. The adapter binds to loopback by default. Do not expose the per-instance port directly to an untrusted network. Use the Meshy DCC gateway when multiple instances or attributable agent sessions are required.

## Runtime configuration

| Variable | Purpose |
| --- | --- |
| `MESHY_DCC_TOUCHDESIGNER_SKILL_PATHS` | Additional skill directories |
| `MESHY_DCC_TOUCHDESIGNER_METRICS` | Enable Prometheus `/metrics` |
| `MESHY_DCC_TOUCHDESIGNER_ENABLE_GATEWAY_FAILOVER` | Enable gateway failover; on by default |

## Development

```powershell
py -3.11 -m pip install -e ".[dev]"
pytest
ruff check .
ruff format --check .
meshy-dcc lint src/meshy_dcc_touchdesigner/skills/touchdesigner-scripting --warnings-as-errors
python -m build
python -m twine check dist/*
```

Unit and contract tests use a deterministic TouchDesigner API double. A release additionally requires a real TouchDesigner process, six readiness checks, discovery of all 19 typed tools, and a create/connect/layout/set/pulse/DAT/timeline/capture/save/delete chain through `meshy-dcc`; simulation alone is not release evidence.

## License

MIT
