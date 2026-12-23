# Installing the OpenUSD adapter

OpenUSD has no application to install into. The adapter is a standalone
Python process that authors and reads USD files with Pixar's `pxr` bindings.
Each project (a directory with a stage, its assets and packages) gets its own
adapter instance, and that directory is the instance's workspace root.

## With Meshy DCC

```shell
meshy-dcc install --dcc-type openusd --project /path/to/scene --execute
meshy-dcc start-instance --dcc-type openusd --project /path/to/scene --wait-ready --yes
```

`install` downloads the package for macOS (Apple Silicon), Windows x64 or Linux
x86_64 (glibc 2.28 or newer), a relocatable CPython 3.11.15 with `meshy_dcc_core`, this adapter and
`usd-core` 26.8, extracts it, and runs `bin/meshy-dcc-openusd install-project
<project> --sidecar <launcher>` (`bin\meshy-dcc-openusd.cmd` on Windows). That
checks that `pxr` imports and writes `<project>/.meshy-dcc/launch-plan.json`
(the directory ignores itself for version control). Nothing outside the
project and the package directory is written, and there is no host path to
find.

Meshy DCC uses one launch plan per project directory. Reinstalling OpenUSD
updates its own plan. If the existing plan belongs to another connector or its
owner cannot be identified, use a separate project directory for OpenUSD.

The project path itself may be a symbolic link. OpenUSD follows it to find the
project root and keeps all project setup files inside that directory. Setup
rejects a `.meshy-dcc` entry that is a symbolic link, a Windows reparse point
such as a junction, or a file. The launch plan and `.gitignore` must also be
inside that directory and free of symbolic links or Windows reparse points.
Keep the project directory unchanged while installation is running.

`start-instance` runs `meshy-dcc-openusd serve --project <project>`. The
project becomes the first workspace root and the working directory; the
`meshy-openusd` tools write stages, assets and packages only inside the roots.
Stop the instance with `meshy-dcc stop-instance`: every tool saves what it
changes before it returns, so the adapter holds no unsaved state.

Check the package itself with:

```shell
<package>/bin/meshy-dcc-openusd verify --json
```

`runtime.mode` is `pxr`, `runtime.distribution_version` is `26.8`, and the
verification creates and reopens a temporary stage.

## Linux

Tested on Ubuntu 22.04 through Meshy DCC: install, start, importing a textured
USD model and reading it back (triangles, size, texture), the error for a file
that is not a model, stop and removal. On Rocky Linux 8, which has glibc 2.28,
the package starts and passes `verify`; the import was not tested there. Other
distributions are not tested.

Meshy DCC has no uninstall command. To remove the connector, stop its
instance, then delete `<project>/.meshy-dcc`, the package directory
`~/.local/share/meshy-dcc/adapters/meshy-dcc-openusd` and its record
`~/.local/share/meshy-dcc/installs/openusd*.json` (`$XDG_DATA_HOME/meshy-dcc`
when that is set). Models and scenes in the project stay.

## Without Meshy DCC's installer

```shell
python -m pip install --no-deps <meshy_dcc_core wheel>
python -m pip install --no-deps ./meshy-dcc-openusd
python -m pip install "usd-core>=24.11,<27"
meshy-dcc-openusd install-project /path/to/scene --sidecar "$(command -v meshy-dcc-openusd)"
meshy-dcc-openusd serve --project /path/to/scene
```

`meshy_dcc_core` comes from the meshy-dcc-core GitHub releases, not PyPI, and
this adapter from a checkout of this repository. Both install with `--no-deps`:
the core wheel declares a server package that is not on PyPI.
`MESHY_DCC_OPENUSD_ALLOWED_ROOTS` (a path list with the platform separator)
adds workspace roots after the project. Without `usd-core` the adapter runs
in text-fallback mode: bounded USDA authoring for stages, prims and
references, reported as `runtime: "text-fallback"`; the material, light,
camera, animation, composition and `meshy-openusd` tools need `pxr`.
`openusd-timeline` also needs `opentimelineio`.

`meshy-dcc-openusd` with no command runs the service in the foreground;
`--daemon --pidfile <file>` detaches it. Stop a daemon only after checking
that the pidfile's process is this adapter, then send it SIGTERM (or stop
that one process on Windows).

## Diagnostics

```shell
meshy-dcc-openusd doctor --json
meshy-dcc-openusd verify --json
```

The report lists the core and `usd-core` versions and floors, the runtime
mode, a capability map (text-fallback never claims `pxr` capabilities), and
next steps. Exit codes: `0` usable, `10` core, `usd-core` version or
configuration preflight failed, `40` the runtime could not create and reopen a
temporary stage. `doctor` and `verify` never start the service.

## Troubleshooting

- `core_version_below_floor`: the package carries a matching core; run
  `meshy-dcc install --dcc-type openusd --project <project> --execute` again.
- `pxr_version_below_floor`: `usd-core` is older than 24.11; install 24.11 or
  newer below 27.
- `install-project` reports that `pxr` is not importable: reinstall the
  package; a source install needs `usd-core`.
- `path_outside_roots`: write inside the project, or add a root with
  `MESHY_DCC_OPENUSD_ALLOWED_ROOTS`.
- `unsupported_format` for a `.glb`: download the model from Meshy as USDZ,
  or import the GLB with the Blender connector and export USDZ.
