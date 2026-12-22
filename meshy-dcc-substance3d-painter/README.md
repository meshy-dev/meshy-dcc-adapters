# meshy-dcc-substance3d-painter

The Meshy DCC Core adapter for Adobe Substance 3D Painter. A startup plugin
runs on Painter's own embedded Python, serves the adapter's tools over MCP,
and registers Painter with the local `meshy-dcc` registry; host calls run on
Painter's Qt main thread.

Supports Painter 10.0 to 12.1 on macOS (Apple Silicon) and Windows x64.
Painter 8.1 to 9.x load the plugin, but the PBR layer tools need 10.0.

## With Meshy DCC

`packaging/build_package.py` builds the Meshy DCC package for one platform:

```
plugin/python/                      this adapter and meshy_dcc_core (what Painter imports)
python/                             a relocatable CPython 3.11 that runs the installer
bin/meshy-dcc-substance3d-painter   the installer (bin/meshy-dcc-substance3d-painter.cmd on Windows)
```

```bash
meshy-dcc install --dcc-type substance3d_painter --execute
meshy-dcc start-instance --dcc-type substance3d_painter --project /path/to/work --wait-ready --yes
```

The install extracts the package into the Meshy DCC data directory and runs
`bin/meshy-dcc-substance3d-painter install --yes --json`. That writes one
file, the startup loader
`<Documents>/Adobe/Adobe Substance 3D Painter/python/startup/meshy_dcc_substance3d_painter_plugin.py`.
Painter loads every module in that folder when it starts; the loader puts the
package's `plugin/python` folder on `sys.path` and starts the adapter. Nothing
is installed into Painter itself. On Windows, Documents is the shell's
Documents folder, so a OneDrive-redirected one is followed.
`MESHY_DCC_SUBSTANCE3D_PAINTER_PROFILE` points the installer at another
Painter profile (tests use it).

`install`, `uninstall` and `status` only report a plan without `--yes`. The
installer never overwrites or deletes a file of that name that it did not
write (exit 10).

### Without the installer

Painter also reads plugins from `SUBSTANCE_PAINTER_PLUGINS_PATH`. Point it at
`plugin/python/meshy_dcc_substance3d_painter/painter` (the folder holding
`startup/`) and add `plugin/python` to `PYTHONPATH` before starting Painter.

### Uninstall

```bash
<package>/bin/meshy-dcc-substance3d-painter uninstall --yes
```

removes the loader (and the bytecode Painter's Python left next to it). The
package itself lives under the Meshy DCC data directory,
`meshy-dcc/adapters/meshy-dcc-substance3d-painter/` (macOS:
`~/Library/Application Support`, Windows: `%APPDATA%`); delete that folder
after the loader is gone. Without the package, deleting the loader file by
hand is the whole uninstall. Painter picks up either change at its next start.

### Safe stop

A Painter launched by `start-instance` advertises a safe stop. It reads the
open project's state and refuses while the project needs saving, or when
Painter cannot tell, unless the request carries `discard_unsaved`; then it
closes Painter with `substance_painter.application.close()`. A Painter the
user opened is never stopped this way.

## Skills

- `painter-project`: create a project from a mesh, open, save, save as,
  close a clean project, reload the mesh; inspect the project, texture sets
  and layer stack; fill, textured and paint layers, masks, generators, smart
  materials; import resources; bake mesh maps as a job; build an export preset
  and export textures with readback; `execute_materialized_script` for a
  script materialized by core.
- `painter-material`: per-layer channel inventory and uniform channel values.
- `painter-compositing`: layer visibility, opacity, blending mode.
- `painter-lighting`: environment map, exposure and rotation (Painter has no
  light objects).
- `painter-diagnostics`: `ping`, which proves the main-thread bridge answers.

Every mutation reads the value back from Painter before it reports success.

## Scene import

`painter-project` `create_project` is the scene import tool the adapter
declares to Meshy DCC Core (`glb`, `fbx`, `obj`, no animation). Painter cannot
add a mesh to an open project, so with a standard scene import request:

- With no project open, it creates a project from the model (OpenGL normal
  maps and 2048 by default) and returns its texture sets in `imported_nodes`.
  `descriptor.extra.textures` (local image files only) become one fill layer
  on every texture set. Painter imports copies of them, kept in a temporary
  folder until Painter quits, because it may read an image only after the
  download has been deleted. The project is not saved; its default save path is
  `project_path` when given, else `<profile>/projects/<name>.spp`, numbered
  when the file exists.
- With a project open, it changes nothing and returns `needs_action`
  (`project_already_open`, offering only `close_and_new`, and nothing when the
  project has unsaved changes). Calling again with
  `extra.conflict_policy: close_and_new` closes a project that has no unsaved
  changes and creates the new one.
- Before Painter opens the model, the paths inside it are read: a model that
  names a file on another host (a network share or a URL), or a GLB buffer or
  image or an OBJ material library outside its folder, is refused with
  `external_reference`, and one that cannot be read whole (such as an FBX cut
  short) with `model_unreadable`. A model without a mesh is refused with
  `nothing_imported`. One with a mesh without UV coordinates is refused with
  `import_failed` on Painter versions that unwrap a model only when asked to
  (API 0.3.6, Painter 12.0.2 and newer): Painter loads none of the model then,
  so unwrap every mesh first.

While Painter shows a dialog (such as one at startup), the import creates
nothing and asks for the dialog to be closed first. Painter's Home screen does
not count: the project opens behind it. The import waits for
Painter to load the new mesh for up to about 90 seconds. Painter's Python API
does not report a mesh that could not be loaded; when Painter's own log has an
error of its paint editor, in any language, the import fails within seconds
and closes the project it created. When the mesh is still loading at the
limit, the import fails and the new project stays open: close it in Painter
before importing again. When the new project is closed before the import has
finished, the import fails, and a project opened since is not read, changed or
closed. Project creation and the refusals above were checked on Painter 12.2
for Windows; ending early on a logged error, other Painter versions and macOS
are unverified.

## Development

```bash
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python --no-deps <meshy_dcc_core wheel>
uv pip install --python .venv/bin/python pytest pytest-xdist pyyaml 'jsonschema>=4.18'
PYTHONPATH=src .venv/bin/python -m pytest tests -n 2
PYTHONPATH=src .venv/bin/python tools/lint_skills.py
uv run --python 3.11 --no-project python packaging/build_package.py \
    --core-wheel <meshy_dcc_core wheel for the platform> --platform macos-arm64 --output-dir dist
```

`--platform windows-x64` builds the Windows package on any machine with the
`win_amd64` core wheel. Both downloads of python-build-standalone CPython
3.11.15 (release 20260504) are checked against pinned SHA-256 digests.

## License

MIT. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
