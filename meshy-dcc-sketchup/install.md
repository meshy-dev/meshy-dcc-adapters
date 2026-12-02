# Install Meshy DCC SketchUp

This runbook is the contract for agent-driven installation. The lifecycle command plans by
default and uses stable exit codes: `0` success, `10` preflight, `20` acquire, `30` install,
`40` verify, and `50` restart required because an installed file is locked.

## Requirements

- SketchUp Desktop 2021 or newer on Windows or macOS (PBR materials need 2025 or newer).
- The release package, which brings CPython 3.11 with `meshy-dcc-sketchup` and
  `meshy-dcc-core>=0.2.0,<0.3.0`; or, for development, a Python 3.9+ environment with both.
- A versioned per-user SketchUp profile created by starting the selected SketchUp version once.

SketchUp Desktop is supported on Windows and macOS. Linux is not a supported SketchUp host
platform; on Linux only the installer plan, receipt, and package contracts are tested.
Interpreter selection is `--python`, then `MESHY_DCC_INSTALL_PYTHON`, then the interpreter running
the command. A venv interpreter is used as given, not resolved to the interpreter it links to.

## Supported versions

SketchUp 2021 and newer versioned profiles are supported. The installer selects the newest
profile by default. `--dcc-path` selects an exact SketchUp executable or application bundle and
requires a matching versioned profile; it never silently installs into another SketchUp version.

## Two runtimes: host-side Python and in-SketchUp Ruby

The adapter is two programs separated by an authenticated loopback socket, and the boundary
determines what each side can prove.

| | Host-side Python sidecar | In-SketchUp Ruby extension |
| --- | --- | --- |
| Runs in | A separate Python process, one per SketchUp PID | The SketchUp process, on the UI thread |
| Owns | MCP surface, skill schemas, install lifecycle, compatibility matrix | The model: every read and every mutation |
| Started by | The Ruby extension, which passes it the port and token | SketchUp, when it loads the Plugins directory |
| Can see | Nothing about the model until the host answers | The whole model, and only on the UI thread |

**Discovery order.** SketchUp launches the sidecar, never the reverse. The extension binds an
ephemeral loopback port, generates a random per-session token, exports
`MESHY_DCC_SKETCHUP_BRIDGE_PORT` and `MESHY_DCC_SKETCHUP_BRIDGE_TOKEN` to the child, and spawns the
sidecar. The sidecar polls `bridge.health` until SketchUp answers and exits when the host PID
disappears. Readiness is therefore only ever established by the host answering across the
socket — a running Python process, or files copied into place, are not readiness evidence.

**Bridge protocol.** One JSON-RPC request per connection over `127.0.0.1`, at most 16
authenticated connections and one request in flight on the UI thread. Connections that have not shown the token yet have 2 seconds to send their request and a separate pool of 8, so they cannot take the 16 slots of authenticated connections. Requests carry a 32-hex request id and a
deadline; responses are correlated by id and compared in constant time. `bridge.health` is a
virtual method the Ruby runtime routes to `diagnostics.ping`.

**Mutations are proven on the Ruby side.** Python cannot read the model, so every mutating tool
requires the Ruby extension to re-read the target and report `expected` / `actual` evidence
before the tool returns success. A read-back that disagrees aborts the undo operation and
reports the tool, the check, both values, and the host product year. Python additionally
rejects any mutating result that arrives without a verified read-back block.

## Host support

Supported versions come from one machine-readable file, `compat_matrix.json`, shipped inside the
wheel. It is the single source of truth: the `doctor`, this installer's `verify`, and the Ruby
API probe all read it. A product year outside the declared ranges is rejected with an explicit
error code; it is never silently treated as compatible.

SketchUp reports its version either as a product year (`2026.0`) or as a build line
(`26.0.575`). Both name the same application, so both are folded onto the product year before
classification.

```bash
meshy-dcc-sketchup doctor --json
```

`doctor` separates what it observes from what it infers:

- `checks.installed_host` — a SketchUp executable and matching profile exist on this machine.
- `checks.live_host` — a SketchUp process answered `bridge.health`. Only here are
  `sketchup_version` and `ruby_version` observed rather than inferred.
- `checks.host_matrix` — the version classified against the matrix, with `source` naming whether
  the version came from the live host or from an installed profile.
- `checks.api_surface` — which required Ruby API symbols the live host actually exposes. The
  symbol list is sent from the matrix, so the Ruby side never owns a second copy that could drift.
- `verify.directly_usable` — true only when every check passed, which requires a live host.

An installed-but-not-running SketchUp exits `40` with error code
`sketchup_host_not_running`: an executable on disk is not evidence the adapter works.

`verify --json` reports the same matrix verdict for the profile being verified, under
`verify.host_matrix`. It only fails on the matrix when a host version was actually resolved and
found unsupported — on Linux, where no SketchUp release exists, nothing is discovered and the
readiness check remains the gate.

## Agent quick path

`meshy-dcc install --dcc-type sketchup` extracts the release package and runs its launcher:

```bash
<package>/bin/meshy-dcc-sketchup-sidecar install --dcc-path /path/to/SketchUp \
  --sidecar <package>/bin/meshy-dcc-sketchup-sidecar --files-only --yes --json
```

`--sidecar` names the package launcher. The installer checks that it reports this version and
that the package interpreter imports the adapter, writes `server_path.txt` (the launcher) and
`server_argv.json` (the interpreter and `-I -m meshy_dcc_sketchup`, `pythonw.exe` on
Windows), and records `install_mode: "package"` in the receipt. SketchUp starts the sidecar from
`server_argv.json`, so it never goes through the `.cmd` launcher. `--files-only` exits `0` once
the installed files, the launcher and the interpreter import check out, and reports
`verify.bootstrap.skipped` and `verify.readiness.skipped`; `meshy-dcc start-instance` checks the
live host. The startup log (`.meshy-dcc/logs/sketchup-bootstrap-errors.jsonl`) is shared by every
install in the profile and cleared only by a successful start, so a files-only install does not
read it, and a live `verify` reports only entries written after the receipt's `installed_at`: a
startup failure of the extension being replaced never blocks its repair. Without
`--files-only` a missing live SketchUp rolls the install back and exits `40`, leaving no empty
`.meshy-dcc` folders behind. `status`, `verify` and `uninstall` follow the receipt and need no
`--sidecar`; uninstall works even after the package folder was deleted. Run from the package's own
launcher, the installer knows that launcher: `--sidecar` may be left out of `install`, and
`status` and a repeated `uninstall` work without a receipt. An explicit `--sidecar` wins over the
package the installer runs from, which wins over the launcher in the receipt.

For a development environment, review the adapter plan, then execute it non-interactively:

```bash
meshy-dcc-sketchup install --dcc-path /path/to/SketchUp --json --dry-run
meshy-dcc-sketchup install --dcc-path /path/to/SketchUp --python /path/to/python --json --yes
```

Every verb supports `--json`, `--yes`, `--dry-run`, `--dcc-path`, and `--python`. JSON follows
schema version `1` and includes the selected host version, profile, interpreter, sidecar path,
partial/current/repair/upgrade state, steps, machine-executable next steps, receipt path, and the
verify-to-usable verdict. A copied extension may correctly exit `40` until a live SketchUp probe
succeeds; only a real locked-file deferral exits `50`.

## Manual path

```bash
meshy-dcc-sketchup install --dcc-path /path/to/SketchUp --python /path/to/python --yes
```

The Ruby payload and registration file are fully prepared in the selected Plugins directory,
then swapped as one rollback-protected transaction. The previous extension, registration, and
receipt remain recoverable until the new receipt is durable. Re-running `install --yes` converges
an already-current install and repairs partial state.

The receipt is stored at `.meshy-dcc/receipts/sketchup.json` under the selected Plugins directory.
It records file hashes, adapter/Core/host versions, the target interpreter, the install mode,
`server_path.txt`, `server_argv.json`, and the exact host paths touched.

## Verify

```bash
meshy-dcc-sketchup status --dcc-path /path/to/SketchUp --json
meshy-dcc-sketchup verify --dcc-path /path/to/SketchUp --python /path/to/python --json
```

`verify` checks the receipt and hashes, diagnoses a missing or stale `server_path.txt`, imports the
adapter in the selected interpreter, checks Ruby bootstrap diagnostics, and calls the read-only
`sketchup_session__get_status` tool through live sidecar readiness. Only all-green evidence sets
`directly_usable: true`.

## Upgrade

```bash
meshy-dcc-sketchup upgrade --dcc-path /path/to/SketchUp --json --dry-run
meshy-dcc-sketchup upgrade --dcc-path /path/to/SketchUp --python /path/to/python --json --yes
```

Upgrade uses the same staged transaction. Any staging, swap, or receipt failure restores the
previous extension and receipt. Close SketchUp and retry the exact command only when exit `50`
reports an actual file lock.

## Uninstall

```bash
meshy-dcc-sketchup uninstall --dcc-path /path/to/SketchUp --json --dry-run
meshy-dcc-sketchup uninstall --dcc-path /path/to/SketchUp --json --yes
```

Uninstall consumes the receipt and removes only the recorded extension directory and registration
file, then the receipt, the bootstrap log, and the `.meshy-dcc` folders it leaves empty. It
refuses to delete an unreceipted payload and is idempotent when all owned paths are absent. It
never closes SketchUp or the user's model.

Install, upgrade and uninstall refuse (exit `10`, stage `ownership`) when the extension folder,
`meshy_dcc_sketchup.rb`, the `.meshy-dcc` or `receipts` folder or the receipt is a symbolic link
or junction, such as a source checkout linked into `Plugins`. Remove the link yourself; the
installer never moves, replaces or deletes anything through one.

## Troubleshooting

- **Exit `10`, host/profile:** start the intended SketchUp version once, or pass its executable
  with `--dcc-path`. The host and profile versions must match. Windows installs are found under
  both `SketchUp <year>/SketchUp/SketchUp.exe` and `SketchUp <year>/SketchUp.exe`; macOS
  installs under `/Applications` and `~/Applications`.
- **Exit `10`, ownership with a link:** a symbolic link or junction stands in the extension's
  place; remove it and repeat the command.
- **Exit `10`, sidecar:** the `--sidecar` launcher is missing or reports another version; run the
  launcher of the package being installed.
- **Exit `10`, interpreter/Core:** pass the Python environment containing this adapter and Core
  with `--python`; inspect the recorded interpreter and versions in the JSON plan.
- **Exit `40`, stale `server_path.txt` or `server_argv.json`:** the recorded package or environment
  moved or was recreated. Reinstall from the current package (`meshy-dcc install` does this), or
  run `meshy-dcc-sketchup upgrade --dcc-path /path/to/SketchUp --python /path/to/python --json --yes`
  for a development environment.
- **Exit `40`, artifact/import:** run `status --json`, then use `upgrade --yes` to repair the exact
  selected profile.
- **Exit `40`, readiness:** open SketchUp, let the extension start, inspect `meshy-dcc list`, and
  rerun `verify`. Transport or copied files alone are not readiness evidence.
- **Exit `50`, locked install:** close every SketchUp process using that profile and repeat the
  command. No existing extension was deleted before this result.
- **Ruby bootstrap failure:** inspect
  `.meshy-dcc/logs/sketchup-bootstrap-errors.jsonl` under the Plugins directory. The startup hook
  records timestamp, stage, error class, and message; a logging failure is also surfaced in the
  SketchUp warning instead of being swallowed.
- **Manual profile override:** during migration, `--plugins-dir` selects an exact versioned Plugins
  directory. Prefer the uniform `--dcc-path` flag for new automation.
