# Installing Meshy DCC for TouchDesigner

This is the TouchDesigner adapter runbook. Agents should read it before
changing an installation.

## Requirements

- TouchDesigner 2025 on macOS (Apple Silicon) or Windows (x64). Its embedded
  Python 3.11 runs the adapter; nothing is installed into it.
- The Meshy DCC CLI (`meshy-dcc`).

| Platform | Support | Notes |
| --- | --- | --- |
| macOS | TouchDesigner 2025, Apple Silicon | The installer reads the version from `TouchDesigner.app`. |
| Windows | TouchDesigner 2025, x64 | A default install folder carries no version; the installer then reports it as `unknown` and continues. |
| Linux | Not supported | TouchDesigner is not available for Linux. |

## Install

```text
meshy-dcc install --dcc-type touchdesigner
```

The CLI downloads the package, extracts it and runs

```text
<package>/bin/meshy-dcc-touchdesigner install --dcc-path <TouchDesigner executable> --yes --json
```

which writes exactly three files and nothing else:

| File | Purpose |
| --- | --- |
| `~/.meshy-dcc/touchdesigner/bootstrap.py` | Puts `<package>/plugin/python` (the adapter and `meshy_dcc_core`) on `sys.path` and starts the adapter. |
| `~/.meshy-dcc/touchdesigner/execute_dat.py` | The Execute DAT callbacks that run the bootstrap on start and stop the adapter on exit. |
| `~/.meshy-dcc/receipts/touchdesigner.json` | The receipt: which files the installer owns and their SHA-256. |

The installer never replaces a file it did not write. `--dry-run` reports the
plan without writing; without `--yes` nothing is applied. Exit codes: `0` done,
`10` preflight refused (no TouchDesigner, TouchDesigner older than 2025, or an
incomplete package), `30` not applied, `40` not verified, `50` a file is held
open (close TouchDesigner and retry).

## Connect a project

TouchDesigner keeps startup code inside each project, and there is no user
folder it loads code from, so each project you want agents to reach is
connected once:

1. Open the project in TouchDesigner.
2. Add an **Execute DAT** (any name, for example `meshy_dcc_startup`).
3. Replace its text with the contents of
   `~/.meshy-dcc/touchdesigner/execute_dat.py`.
4. On the Execute DAT's parameters, turn on **Start** and **Exit**.
5. Save the project. From now on, opening it starts the adapter, which
   registers with the Meshy DCC gateway.

To connect the project that is open right now without reopening it, run this
once in the Textport (Dialogs > Textport and DATs):

```text
import runpy; runpy.run_path("<home>/.meshy-dcc/touchdesigner/bootstrap.py")
```

To have every TouchDesigner start connected, make a project that contains the
Execute DAT the **Startup File** in Preferences > General.

`bin/meshy-dcc-touchdesigner status --json` repeats the Execute DAT content
in `next_steps` until TouchDesigner has run the bootstrap once.

## Verify

```text
<package>/bin/meshy-dcc-touchdesigner status --json
<package>/bin/meshy-dcc-touchdesigner verify --json
```

`status` checks the files against the receipt without starting anything.
`verify` also checks the package's `plugin/python`, the last bootstrap record
(`~/.meshy-dcc/logs/touchdesigner-bootstrap.jsonl`, written by TouchDesigner),
and loads the scripting skill on the registered TouchDesigner instance to
read its project info.
Exit code `0` means directly usable; `40` names the failing stage in
`verify.failure_stage` (`artifact`, `import`, `bootstrap` or `readiness`).
Then `meshy-dcc list` shows the instance with `dcc_type: touchdesigner`.

## Upgrade

Run `meshy-dcc install --dcc-type touchdesigner` again. The installer rewrites
`bootstrap.py` to point at the new package; the Execute DAT already in your
projects keeps working because it only names `bootstrap.py`. Reopen
TouchDesigner to load the new version.

## Uninstall

```text
<package>/bin/meshy-dcc-touchdesigner uninstall --yes --json
```

(`meshy-dcc` runs this for you when it removes the adapter.) It deletes the
three files above and the bootstrap log in `~/.meshy-dcc/logs`, then any of
those folders left empty. A bootstrap log moved with
`MESHY_DCC_TOUCHDESIGNER_BOOTSTRAP_ERROR_LOG` is not deleted; the report lists
it under `kept`.
A file it cannot prove it wrote stops the uninstall instead of being deleted.
The Execute DAT lives in your projects, which the uninstaller does not edit:
delete it from each project and save. Until you do, opening that project
prints an error in the Textport (the bootstrap file is gone) and does
nothing else.

## Developing the adapter

For a development checkout, install into another Python 3.11 that
TouchDesigner imports from (for example one added in Preferences > Python):

```text
python3.11 -m pip install --no-deps <meshy_dcc_core wheel> -e <this folder>
python3.11 -m meshy_dcc_touchdesigner.cli install --python "$(command -v python3.11)" --dcc-path <TouchDesigner> --yes --json
```

With `--python` the bootstrap adds that interpreter's `site-packages` instead
of a package folder. `MESHY_DCC_TOUCHDESIGNER_INTEGRATION_ROOT` moves the
`touchdesigner` folder for isolated runs, and
`MESHY_DCC_TOUCHDESIGNER_BOOTSTRAP_ERROR_LOG` moves the bootstrap log.

## Troubleshooting

- `preflight` / `host`: pass `--dcc-path` with the TouchDesigner executable,
  `TouchDesigner.app`, or the Windows install folder.
- `preflight` / `host_version`: TouchDesigner 2025 or newer is required. Set
  `MESHY_DCC_TOUCHDESIGNER_VERSION` when the version cannot be read.
- `preflight` / `payload`: run the installer from the package's `bin/`, or
  reinstall with `meshy-dcc install --dcc-type touchdesigner`.
- `ownership`: a file in `~/.meshy-dcc/touchdesigner/` was not written by this
  installer. Move it away, then retry.
- `verify` fails at `bootstrap`: read the reason; "no longer installed" means
  the package moved or was removed, so reinstall.
- `verify` fails at `readiness`: TouchDesigner is not running, the project has
  no Execute DAT, or its Start parameter is off.
- `No module named td` in a terminal is expected; the `td` module exists only
  inside TouchDesigner.
- No tool runs Python it is given: use the typed operator, parameter, DAT,
  timeline and import tools. They are not a sandbox, though: they can build
  operators that run Python, read and write files or use the network. See
  [Security controls](README.md#security-controls) before connecting an agent.

TouchDesigner references: [Execute DAT](https://docs.derivative.ca/Execute_DAT),
[glTF In COMP](https://docs.derivative.ca/GlTF_In_COMP),
[Project Class](https://docs.derivative.ca/Project_Class).
