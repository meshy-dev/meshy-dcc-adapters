# Install Meshy DCC for ZBrush

Verified on Windows x64 with ZBrush 2027.1 (install, launch, model import, stop
and uninstall). On macOS only the setup and removal commands have been verified,
with ZBrush 2026.2.

## Requirements

- ZBrush 2026.1 or newer on macOS arm64 or Windows x64. Installations are
  found at `/Applications/Maxon ZBrush 20*/ZBrush.app` (also under
  `~/Applications`) and `C:\Program Files\Maxon ZBrush 20*\ZBrush.exe`; pass
  `--dcc-path` for any other location or when several versions are installed.
- `meshy-dcc-core >= 0.2.0, < 0.5.0`. The Meshy DCC package carries CPython
  3.11 with Core and this adapter; ZBrush's embedded Python cannot run the
  sidecar (its interpreter is ZBrush itself).

## With Meshy DCC

Install once for this user with a catalog that supports global setup.

```bash
meshy-dcc install --dcc-type zbrush --execute
```

Add `--dcc-path <ZBrush>` when ZBrush is not in its default location or several
versions are installed.

Choose **Send To ZBrush** and confirm the launch. Meshy DCC runs
`ZBrush -script <package>/…/meshy_dcc_zbrush/plugin/mcp_socket_bridge.py`.
Opening ZBrush yourself does not load the bridge.

Installing 0.1.6 or later from the Meshy DCC catalog needs Meshy DCC Core 0.4.2
or later, as does launching ZBrush from Send To on the Meshy website. On Core
0.4.1 or earlier that install is refused with a prompt to upgrade Core first; it
does not fall back to a per-project install. An earlier version you already
installed keeps working there: start it yourself (see Existing projects below),
then send the model.

The package installer checks the Maxon signature and requires ZBrush 2026.1
or newer. It writes `launch-plans/zbrush.json` under the Core registry.
The following commands set up and remove the global plan respectively.
Omit `--yes` to preview removal. Removal only applies to a plan matching
this package and the selected ZBrush installation.

The package is not on `PATH`. In these commands `<zbrush-cli>` is the launcher
in the package folder (`bin\meshy-dcc-zbrush.cmd` on Windows,
`bin/meshy-dcc-zbrush` on macOS) or, equivalently, the package's own Python
(`python\python.exe -I -m meshy_dcc_zbrush` on Windows,
`python/bin/python3 -I -m meshy_dcc_zbrush` on macOS).

```bash
<zbrush-cli> setup-global --dcc-path <ZBrush> --json
<zbrush-cli> uninstall-global --dcc-path <ZBrush> --yes --json
```

### Existing projects

Global setup leaves project plans in place. For a specific project,
`start-instance` prefers its `.meshy-dcc/launch-plan.json` and falls back to
the global plan when no project plan exists.

```bash
meshy-dcc start-instance --dcc-type zbrush --project /path/to/folder --wait-ready
```

Add `--yes` in a non-interactive terminal, where it cannot ask before launching.

To create or remove an explicit project plan, use the same package for both.

```bash
<zbrush-cli> setup-project /path/to/folder --dcc-path <ZBrush> --json
<zbrush-cli> uninstall --project /path/to/folder --dcc-path <ZBrush> --yes --json
```

## Bridge lifecycle

When ZBrush runs the bridge, the bridge listens on a free loopback port and
starts `python -m meshy_dcc_zbrush serve --watch-pid <ZBrush pid>
--socket-port <port>` from the package with a per-launch token. The sidecar
registers with `meshy-dcc`, exits when ZBrush exits, and for a
`start-instance` launch offers a safe stop.

Nothing is written into the ZBrush installation, its `ZData`, or ZBrush's user
settings. A ZBrush opened by hand therefore has no bridge.

## Manual path

To attach a ZBrush that is already open, run the packaged bridge from
**ZScript > Python Scripting > Load**
(`<package>/python/…/site-packages/meshy_dcc_zbrush/plugin/mcp_socket_bridge.py`).
It starts the sidecar the same way. Untested; on macOS the bridge's request
pump may keep the Load button busy. Without `start-instance` there is no safe
stop; close ZBrush yourself.

## Stop

```bash
meshy-dcc stop-instance --operation-id <id>                    # refused: ZBrush cannot report unsaved work
meshy-dcc stop-instance --operation-id <id> --discard-unsaved  # only after the user agreed
```

Save first with `zbrush_file__save_project` or `zbrush_file__save_tool`. An
agreed stop closes the ZBrush that `start-instance` launched the way a user
would, and discards what is not saved without writing any file. It succeeds only
once ZBrush has exited. On Windows it waits up to 20 seconds and answers
ZBrush's "save changes?" question with "No" whenever it appears in that time, by
control ID, so the UI language does not matter. On macOS it asks ZBrush to quit
and waits ten seconds; a save sheet there has to be answered in ZBrush. ZBrush
is never force-quit: when a window other than that question is open, or ZBrush
has not exited in time, the stop fails with `close_blocked` and ZBrush stays
open. Deal with any other window in ZBrush, then stop again; on Windows the next
stop answers a save question the last one left open. A force-quit leaves
ZBrush's abnormal-exit notice, which blocks the next launch.

## Troubleshooting

- `start-instance` times out at registration: set
  `MESHY_DCC_ZBRUSH_BRIDGE_LOG=<file>` before starting and read it; it records
  the bridge port and the sidecar it started.
- A call reports `ZBRUSH_BLOCKED`: ZBrush is inside a native call, possibly a
  dialog that needs a person. Do not retry; ask the user.
- `ZBRUSH_TIMEOUT_STILL_RUNNING`: the request is still running in ZBrush, or
  its reply was lost after it was sent and the outcome is unknown
  (`execution_state: unknown`). Do not repeat it; wait until `get_session_info`
  answers, then read the scene back.

## Earlier installer

`meshy-dcc-zbrush install|status|verify|uninstall|upgrade --asset-dir <ZBrush
Asset Directory>` is the fork source's receipt-driven installer into a shared
ZBrush startup folder. It is not used by Meshy DCC, its online payload
source does not exist under Meshy, and it is untested here.
