# meshy-dcc-sketchup

SketchUp adapter for Meshy DCC. It combines a small Ruby extension inside
SketchUp with an external Python sidecar, and exposes typed tools without
arbitrary Ruby execution. The `meshy-sketchup` skill imports Meshy GLB and
USDZ models and reads back their geometry and PBR materials.

The connector has contract tests against a stubbed SketchUp Ruby API and has
been verified on SketchUp 2027.0 (build 27.0.300) on Apple Silicon. See
[Host support](#host-support-doctor).

## Capabilities

- Import a local Meshy GLB or USDZ as a component definition without the
  summary dialog or the interactive placement tool, place it at the origin,
  bind PBR texture files, and read back entities, face counts, sizes, and
  materials (`meshy-sketchup`).
- Read and write the SketchUp 2025+ metallic-roughness PBR material channels
  (metallic, roughness, normal, ambient occlusion); older SketchUp reads as
  classic materials. Normal and ambient occlusion mapping need their texture:
  the texture is set first and the channel turned on after it.
- Inspect model identity, bounds, entities, selection, and validation state.
- Save or copy `.skp` models and use installed SketchUp importers/exporters.
- Create boxes and cylinders, group, transform, rename, select, and erase entities.
- List, create, edit, assign, and safely remove materials.
- Manage saved scenes and Tags.
- Reference entities through SketchUp persistent IDs.
- Package five discoverable skills with complete JSON Schemas and MCP annotations.

## Architecture

```text
Meshy DCC client
      |
      v
external Python sidecar (meshy-dcc-core)
      |
      | authenticated, bounded JSON-RPC on 127.0.0.1
      v
UI.start_timer callback on SketchUp's UI thread
      |
      | nonblocking, bounded socket pump + one-request queue
      |
      v
typed SketchUp Ruby API command map
```

The Ruby extension has a single socket owner: the repeating UI timer. Each tick
uses zero-timeout `IO.select` and nonblocking accept, read, and write operations
across at most 16 authenticated connections, then executes at most one
validated request. Connections that have not shown the token yet have 2 seconds to send their request and a separate pool of 8, so they cannot take the 16 slots of authenticated connections.
Frame, response, connection, and deadline limits keep every tick bounded while
preserving SketchUp's thread affinity. No worker thread performs socket I/O or
calls the SketchUp API. Every model mutation is a named undoable operation.

## Two runtimes: host-side Python, in-SketchUp Ruby

This adapter is two programs, not one. Knowing which side owns what explains
most of its behaviour.

| | Host-side Python sidecar | In-SketchUp Ruby extension |
| --- | --- | --- |
| Runs in | A separate Python process, one per SketchUp PID | The SketchUp process, on the UI thread |
| Owns | MCP surface, skill schemas, install lifecycle, compatibility matrix | The model: every read and every mutation |
| Talks | Authenticated JSON-RPC over loopback, newline-delimited | Same socket, pumped by a `UI.start_timer` callback |
| Can see | Nothing about the model until the host answers | The whole model, and only on the UI thread |

**Discovery order.** SketchUp launches the sidecar, not the other way round.
The extension binds an ephemeral loopback port, generates a random per-session
token, writes `MESHY_DCC_SKETCHUP_BRIDGE_PORT` / `_TOKEN` into the child
environment, and spawns the sidecar. The sidecar then polls `bridge.health`
until SketchUp answers, and exits when the host PID disappears. So a running
Python process alone proves nothing; readiness is only ever established by the
host answering across that socket.

**Bridge protocol.** One JSON-RPC request per connection, at most 16
authenticated connections (plus 8 that have 2 seconds to show the token), one
request in flight on the UI thread. Requests carry a 32-hex
request id and a deadline; responses are correlated by id and compared in
constant time. `bridge.health` is a virtual method that the Ruby runtime routes
to `diagnostics.ping`.

**Python cannot verify anything on its own.** It cannot read the model, so a
mutation is only proven once the Ruby side has read the target back. See
[Write verification](#write-verification-across-the-ruby-boundary).

## Requirements

- SketchUp Desktop 2021 or newer on Windows or macOS.
- The release package brings its own Python 3.11 for the sidecar; a
  development install needs Python 3.9 or newer.
- `meshy-dcc-core>=0.2.0,<0.5.0` (bundled in the release package).
- PBR materials need SketchUp 2025 or newer. SketchUp has no built-in OBJ or
  FBX importer; Meshy models come in as GLB or USDZ.

Importer and exporter availability varies by SketchUp edition, version, and
installed extensions. The adapter reports the host error instead of claiming a
format is available when SketchUp rejects it.

## Install

See the [Install and lifecycle runbook](install.md) for the JSON contract,
supported host versions, verification, transactional upgrade, receipt-driven
uninstall, and troubleshooting.

`meshy-dcc install --dcc-type sketchup` downloads the release package
(`meshy-dcc-sketchup-<platform>.zip`: a pinned CPython 3.11 with this adapter
and `meshy_dcc_core`, plus `bin/meshy-dcc-sketchup-sidecar`), extracts it, and
runs:

```bash
bin/meshy-dcc-sketchup-sidecar install --dcc-path "/Applications/SketchUp 2026/SketchUp.app" \
  --sidecar "<package>/bin/meshy-dcc-sketchup-sidecar" --files-only --yes --json
```

That copies `meshy_dcc_sketchup.rb` and `meshy_dcc_sketchup/` into the
versioned SketchUp `Plugins` folder of the current user, writes a receipt, and
records in `server_argv.json` how SketchUp starts the sidecar: the package's
interpreter directly (`pythonw.exe` on Windows), never the `.cmd` launcher.
`--files-only` exits 0 once the installed files check out (it does not read
the extension's startup log, which may hold a failure of the install being
replaced); the live probe
belongs to `meshy-dcc start-instance`. Start SketchUp once before installing,
so its versioned profile exists. Run from the package's own launcher,
`--sidecar` may be left out: the installer uses the launcher of the package it
runs from. The installer refuses to install or uninstall when the extension
folder, its `.rb` file or its receipt is a symbolic link or junction, so a
linked source checkout is never moved or deleted.

Open or restart SketchUp after installation. The extension binds an ephemeral
loopback port, generates a random token, and launches the host-bound sidecar
automatically. It terminates the sidecar when SketchUp exits.

To remove only files owned by this package (no receipt, no `--sidecar` and a
repeated uninstall all work):

```bash
bin/meshy-dcc-sketchup-sidecar uninstall --dcc-path "/Applications/SketchUp 2026/SketchUp.app" --json --yes
```

For development, `meshy-dcc-sketchup install --python <venv python>` binds the
extension to a Python environment that has this package installed instead.

## Stopping SketchUp

A SketchUp started by `meshy-dcc start-instance` advertises a safe stop. A
SketchUp the user opened is never stopped this way.

- Without `--discard-unsaved`, `meshy-dcc stop-instance` is refused with
  `unsaved_changes` while the focused model has unsaved changes; otherwise
  SketchUp is asked to quit. On macOS several model windows can be open and
  SketchUp's Ruby API shows only the focused one, so another window with
  unsaved changes is left to SketchUp: it shows its save prompt and stays up
  until the user answers it. Nothing is lost that way, and the reply says it
  can happen (`save_prompt_possible: true`).
- With `--discard-unsaved`, SketchUp closes the model without saving and quits.
  On macOS it closes every model window it focuses in turn, without saving, and
  quits once no model is focused (`Sketchup.active_model` is nil or false).
  Before SketchUp 2024.0, closing a model can leave no window focused while
  others stay open, so there a discard stop is refused with
  `manual_close_required`: close the other windows by hand. If closing stops
  while a window may still be open, SketchUp is not quit, since it would stop
  at a save prompt.

The reply leaves before SketchUp acts, so it only says what was requested. To
tell whether SketchUp quit, check `meshy-dcc list`: an instance that quit is no
longer listed. For one still listed, call the `sketchup-session` skill's
`get_status` tool (`sketchup_session__get_status`) and read
`context.last_stop`:

- `{outcome: "quit_requested", discard_unsaved, at}`: SketchUp was asked to
  quit and is still up, usually because a save prompt is open or the user
  cancelled one. While a prompt is open, `get_status` may not answer until it
  is closed (not yet checked on a real host).
- `{outcome: "windows_left_open", reason, windows_closed, at}`: a discard stop
  stopped closing windows early. `reason` is `focus_unchanged` (a closed model
  keeps the focus), `model_invalid` (the focused model is no longer valid),
  `model_not_closable` (what is focused cannot be closed) or `window_limit`
  (64 windows were closed and a model is still focused); `windows_closed`
  counts the windows that went away.

With no model focused, `get_status` fails with "No active SketchUp model", and
that error carries `context.last_stop` too. The next stop SketchUp accepts
clears it.

## Skills and tools

| Skill | Tools |
| --- | --- |
| `meshy-sketchup` | import a Meshy GLB/USDZ, inspect what arrived (geometry, materials, PBR channels) |
| `sketchup-session` | status, inspection, root entities, save, copy, validate, import, export |
| `sketchup-modeling` | box, cylinder, group, transform, rename, erase, select |
| `sketchup-materials` | list, create, update (with SketchUp 2025+ PBR channels), assign, remove |
| `sketchup-scenes` | list/create/update/remove scenes and Tags |

File paths must be absolute. Existing export and copy targets are refused unless
`overwrite=true`. Removing a material or Tag is refused while model content uses
it. The default Untagged Tag is never removable.

`meshy-sketchup__import_model` checks the file on the sidecar before SketchUp
sees it: a real `.glb` or `.usdz` after links, GLB buffers and images embedded
or inside the model's own folder, USDZ entries without absolute or `..` paths
and none stored as a link, and asset paths in the USDZ's text layers (`.usda`,
and `.usd` files with a text header) that stay inside the archive. USDZ
packages nested in the archive get the same check. Binary crate layers
(`.usdc`, or `.usd` with a crate header) need a USD runtime to read, so their
asset paths are not checked.
`sketchup-session__import_model` applies the same check to GLB and USDZ; other
formats it passes to SketchUp's importer as they are. Both imports keep the
modal import summary off (`show_summary` is always false).
`sketchup_session__import_model` also takes Meshy DCC Core's standard scene
import request (`descriptor` instead of `path`): it imports the GLB as a
placed component named after the asset (numbered when the name is taken) and
returns `imported_nodes` and `warnings`. The adapter
declares this tool in `capabilities.scene_import` with the format `glb`. The
tool now runs synchronously for both kinds of call, so the caller gets the
result instead of a job to poll. Through the Meshy DCC gateway a synchronous
call is limited to 120 seconds; for a large file pass
`_meta: {"dcc": {"async": true}}` to run the import as a job instead.

## Host support (doctor)

Supported SketchUp versions are declared in one machine-readable file,
`src/meshy_dcc_sketchup/compat_matrix.json`, which ships inside the package. It
is the single source of truth: the `doctor`, the installer's `verify`, and the
Ruby API probe all read it. A version outside the declared ranges is rejected
with an explicit error code instead of being assumed compatible.

`doctor` reports what it can actually observe, and says so when it cannot:

```bash
bin/meshy-dcc-sketchup-sidecar doctor --json
```

| Report field | Meaning |
| --- | --- |
| `checks.installed_host` | A SketchUp executable and matching versioned profile exist on this machine |
| `checks.live_host` | A SketchUp process answered `bridge.health`; `sketchup_version` and `ruby_version` are observed, not inferred |
| `checks.host_matrix` | The version classified against the matrix, plus `source` (`live_host` or `installed_host`) |
| `checks.api_surface` | Which required Ruby API symbols the live host actually exposes |
| `checks.api_surface.pbr_supported` | Whether the live host has the SketchUp 2025+ PBR material API (optional; without it materials read as classic) |
| `checks.api_surface.pbr_enable_flags` | Whether the host has `normal_enabled=` and `ao_enabled=` (SketchUp 2025.0.2+). Without them PBR still works: 2025.0.0 and 2025.0.1 turn normal and ambient occlusion mapping on with the texture alone |
| `verify.directly_usable` | True only when every check passed, which requires a **live** host |

Exit codes follow the install lifecycle: `0` usable, `10` preflight, `40`
verify. Installed-but-not-running SketchUp exits `40` with
`error_code` `sketchup_host_not_running` — an executable on disk is not evidence
that the adapter works.

`doctor` folds product years (`2026.0`) and build lines (`26.0.575`) onto the
same axis when checking the supported ranges. Desktop evidence applies only
when the platform, including architecture, and complete build string match
the recorded run. For example, `macos-arm64` with build `27.0.300` has host
evidence. Other installations in that range have contract evidence and show
the desktop run under `checks.host_matrix.matrix.reference`.

### Write verification across the Ruby boundary

Every mutating tool proves its change took effect before it reports success. The
read-back runs **on the Ruby side**, because Python cannot see the model, and is
enforced **on the Python side**, because a read-back only Ruby knows about is
not a contract:

1. Ruby performs the mutation inside a named undoable operation, then re-reads
   the target through its persistent id and records `expected` / `actual` pairs.
2. A disagreement is raised before the operation commits, so the mutation is
   rolled back rather than left half-applied. The error carries the tool, the
   check, both values, and the host version.
3. Ruby returns a `verification` block with the checks that passed.
4. Python rejects any mutating result that does not carry a verified block, so a
   Ruby side that stopped verifying, or a response that never crossed the wire,
   fails instead of being read as success.

Adding a command to the Ruby map without deciding whether it owes a read-back
fails the test suite. That classification lives in
`src/meshy_dcc_sketchup/write_contract.py`.

## Development and verification

Install the `meshy_dcc_core` wheel from the meshy-dcc-core release (`--no-deps`),
this package (`--no-deps -e .`) and `pytest pyyaml jsonschema` into a venv, then:

```bash
PYTHONPATH=src:. python -m pytest tests
python tools/lint_skills.py
for test in tests/ruby/test_*.rb; do ruby "$test"; done   # Ruby 3.2, as SketchUp 2025/2026 embed
python packaging/build_package.py --core-wheel <wheel> --platform macos-arm64 --output-dir dist
```

### What the Ruby tests do and do not prove

The Ruby tests run against `tests/ruby/sketchup_fakes.rb`, an in-memory stub of
the SketchUp API. They are **contract-level evidence, not host-level evidence**:

- They prove the command layer honours its contract: parameter validation, typed
  coercion, one undo operation per mutation, and a read-back that disagrees
  loudly when the model does not match the request.
- They do **not** prove that a real SketchUp executed the commands, or that the
  SketchUp Ruby API on a given product year behaves as the stubs do.

Every entry in `compat_matrix.json` records that bound, and the doctor echoes
it. Contract green is not host green, and nothing in this repository treats it
as such.

## Security boundary

- Loopback-only listener on an operating-system-assigned port.
- Random per-session bearer token with constant-time comparison. A connection
  that has not shown it within 2 seconds is closed, and such connections have
  their own pool of 8, apart from the 16 authenticated slots.
- Correlated request IDs, deadlines, 1 MiB request/response limits, and a bounded queue.
- Fixed typed command allowlist; no `eval`, arbitrary Ruby, shell, or generic property access.
  No tool runs Ruby or Python it is given, and importing a model only reads the file.
- Sidecar is bound to one SketchUp PID and stops when that host exits.
- Installer owns only `meshy_dcc_sketchup.rb`, the `meshy_dcc_sketchup/` directory and
  its receipt and log under `.meshy-dcc/` in the Plugins folder.

The file tools act with the user's own file access and are not sandboxed to a
folder; connect only agents you trust with that:

- `save_model`, `save_copy` and `export_model` write to any absolute path the
  user can write, limited to their file types (`.skp`, or the exporter
  formats). An existing file is replaced only with `overwrite=true`.
- `import_model` (both skills), `create_material`/`update_material` texture
  paths and `pbr_textures` read any absolute file the user can read, limited
  to their file types. SketchUp's importers may follow references inside what
  this adapter does not check: binary crate layers in a USDZ (`.usdc`, or
  `.usd` with a crate header), and the other import formats (for example
  texture paths in COLLADA).
- Outputs are refused when the output path is a symbolic link, so a save or
  export never writes through one.

## References

- [SketchUp Ruby API](https://ruby.sketchup.com/)
- [SketchUp extension registration tutorial](https://developer.sketchup.com/tut-hello-cube-rb)
- [SketchUp model API](https://ruby.sketchup.com/Sketchup/Model.html)
- [SketchUp UI timer API](https://ruby.sketchup.com/UI)

## License

MIT; see `LICENSE` and `NOTICE`. SketchUp and its marks are property of Trimble
Inc.; this project is an independent integration and is not affiliated with or
endorsed by Trimble.
