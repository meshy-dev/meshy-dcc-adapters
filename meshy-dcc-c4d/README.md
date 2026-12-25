# meshy-dcc-c4d

The Meshy DCC Core adapter for Maxon Cinema 4D. It has two parts:

- **The Cinema 4D plugin** imports models into the scene open in the Cinema 4D
  GUI. A small plugin inside Cinema 4D starts a sidecar service that registers
  that Cinema 4D with Meshy DCC Core.
- **The headless service** automates `.c4d` documents on disk through Maxon's
  licensed headless `c4dpy`, for work without a Cinema 4D window.

**Experimental.** The tests are contract-level: they prove the adapter's own
logic (path policy, staged writes, read-back checks, process ownership, the
plugin's request handling), not Cinema 4D's behaviour.

## With Meshy DCC

`packaging/build_package.py` builds the Meshy DCC package: a relocatable
CPython 3.11 with `meshy_dcc_core` and this adapter, plus `bin/meshy-dcc-c4d`
(`.cmd` on Windows). Cinema 4D's own Python only runs the plugin (standard
library and `c4d` only) and, for the headless service, `c4dpy`.

### Import into the open Cinema 4D scene

```bash
bin/meshy-dcc-c4d install --gui --yes --json
```

copies the plugin into Cinema 4D's user plugin folder,
`<preferences>/plugins/meshy_dcc_c4d/`, with a `sidecar.json` that names the
package's Python and an `install-receipt.json`. `<preferences>` is
`%APPDATA%\Maxon\<install folder>_<id>` on Windows and
`~/Library/Preferences/Maxon/<install folder>_<id>` on macOS. Without
`--dcc-path` every Cinema 4D installation's preferences get the plugin, except
releases before R23, whose Python 2.7 cannot run it; with
`--dcc-path <Cinema 4D executable>` only that installation's (on macOS the
`Cinema 4D.app` bundle or the binary inside it). The folders that
c4dpy, Commandline, Team Render and the Agent use (`_p`, `_x`, `_c`, `_s`,
`_m`) are left alone. `--plugins-dir` (or `MESHY_DCC_C4D_PLUGINS_DIR`) names the
plugin folder directly, for example one passed to Cinema 4D in
`g_additionalModulePath`. Start Cinema 4D once before installing, so that its
preferences folder exists, and restart it afterwards.

When Cinema 4D has started, the plugin binds an ephemeral `127.0.0.1` port with
a random token and starts `meshy-dcc-c4d serve --mode gui-bridge`. The sidecar
registers that Cinema 4D as a `c4d` instance under Cinema 4D's process id,
declares `capabilities.scene_import` (skill `cinema4d-scene`, tool
`import_model`, formats `glb`, `fbx`, `obj`) and serves `import_model`,
`get_scene` and `get_status`. Every call runs on Cinema 4D's main thread; one
the main thread cannot start before its deadline is dropped, never run late.
The plugin restarts a sidecar that exits and stops it when Cinema 4D quits;
the sidecar unregisters then. If the plugin stops answering while Cinema 4D
keeps running, the instance counts as booting until it answers again. The
plugin accepts one request line of at most 1 MiB per connection, which has to
arrive within 5 seconds. Up to 16 connections may be sending their request at
once, the oldest dropped for a new one, and only a request with the sidecar's
token takes one of the 8 places for requests being answered, so connections
that never send a request cannot hold those places. A dropped connection is
not answered even when its request had arrived.

`import_model` takes the standard import request:

- Before Cinema 4D sees the file, the model and every picture in
  `descriptor.extra.textures` are copied to a folder that stays:
  `<document folder>/tex/meshy_imports/<asset>-<time>-<id>/` for a saved
  document, else `<MESHY_DCC_DATA_DIR>/c4d/imports/` (or
  `MESHY_DCC_C4D_IMPORT_DIR`) with a warning (code `unknown`, detail
  `unsaved_document`). For FBX and OBJ the pictures and MTL files beside the
  model (and in a `textures`, `tex`, `images`, `maps` or `<name>.fbm` folder)
  go along, and so do the pictures an OBJ's MTL names, also from subfolders;
  a GLB carries its own. The scene never points into the download folder,
  which Meshy DCC deletes after the import. Extra textures are kept but not
  assigned to materials, which the result says in a warning.
- Only files inside the model's folder are taken from what the model and its
  MTL name: a reference that leaves the folder (an absolute path elsewhere,
  `..` past it, a symbolic link out of it) or that is not a picture is never
  read or copied, and one the copy cannot keep is reported as
  `missing_textures`. Map paths in the copied MTL are rewritten relative to
  the OBJ's folder with forward slashes, because Cinema 4D's OBJ importer
  reads them from there even when the MTL is in a subfolder. The copied OBJ
  names only `.mtl` files in the copy, the first 16 it gives (an absolute
  path to one in the model's folder becomes relative), since Cinema 4D reads
  every MTL it is given and only the copied ones are checked; any other
  `mtllib` name is left out. A
  map name that climbs out of the folder (`..`) is commented out, because
  from the copy it would name another place; a picture elsewhere on the
  computer by absolute path stays, unless a link on its way leads to a
  network share. No file
  overwrites another in the copy; an extra texture whose name is taken gets a
  numbered one.
- Nothing on a network share is opened. A UNC or device path, a URL, a drive
  mapped to a share, a path under the automounted `/net` or `/Network` on
  macOS and Linux, a link that leads to one, and a path with a NUL byte are
  refused before anything reads them, whether they are the model's path, an
  extra texture, or a name in the OBJ or MTL. The one exception is the
  extended form of a local drive path (`\\?\C:\...`) for the model and an
  extra texture: Meshy DCC Core sends a Windows download path that way, and
  it is read as `C:\...`. The copied OBJ and MTL comment such names out, so
  Cinema 4D does not open them either, and the result warns about them. The
  folders beside the model are listed without following a link or junction,
  and an extra texture may not be a link.
- A GLB or FBX keeps its file names inside the binary, so the copy is read
  before Cinema 4D merges it. A GLB whose buffers or images name a file
  outside its folder (`..`, an absolute or drive path, a backslash) or on
  another host (a URL other than `data:`, a UNC path), and an FBX whose
  texture or video paths name a network share, another host, a device path
  or a place a link or junction leads to a share, are refused with
  `external_reference`; nothing is merged. A GLB or FBX that cannot be read
  whole (a GLB cut short, with JSON that does not parse or that gives a key
  twice, an ASCII FBX line too long to check, more than 100,000 paths) is
  refused with `model_unreadable`. Comments and embedded image data in an
  FBX are not paths. A share mounted as an ordinary folder (such as under
  `/Volumes` on macOS) cannot be told from a local folder by its path, so an
  FBX path there is left to Cinema 4D. A GLB is copied on its own, so a
  file it names inside its folder is not in the copy unless it is also
  listed in `descriptor.extra.textures`.
- Cinema 4D's FBX importer keeps a texture name as the file wrote it, often a
  bare `albedo.png`. After the merge, a texture of a new material whose file
  was copied is pointed at the copy: by a path from the document's folder for
  a saved document, else by its absolute path. So the picture is found in an
  unsaved document too, and two imports of files with the same name do not
  share one picture. In the GUI the importer makes node materials (Redshift
  by default); their texture ports are pointed at the copy the same way,
  inside the import's one undo step.
- Cinema 4D merges the copy without importer dialogs. The document's frame
  rate and time range stay as they were; a change the importer made is put
  back and reported as a warning. The new objects, materials and layers are
  one undo step.
- `imported_nodes` lists the new top-level object names. A merge Cinema 4D
  reports as failed, or one that adds no object, is taken back out: the
  objects, materials and layers it left are removed, no undo step is made, and
  the import fails with `merge_failed` or `nothing_imported`. Empty nulls and
  polygon objects without points (the empty root a glTF file without content
  leaves, the object an unreadable OBJ leaves) count as no object. `placement`,
  `target_collection` and `skip_existing` are not applied and say so in a
  warning.
- The whole call answers within Meshy DCC Core's 120 seconds for an import.
  Copying and checking the model stop with `timeout` when too little time is
  left for the merge (before each file and each piece of an FBX), and the
  copy is removed. A merge that Cinema 4D's main thread cannot start in time
  (a modal dialog, a render) is dropped and fails with `timeout`; it never
  runs later.
- Animated glTF and FBX files keep their tracks (`accepts_animation: true`).
  A file with several animations is not supported
  (`accepts_multiple_animations: false`).

When `meshy-dcc start-instance` started Cinema 4D, `meshy-dcc stop-instance`
refuses while a document has unsaved changes and quits without saving only
with `--discard-unsaved`. It answers `discard_failed` and leaves Cinema 4D
open if a document still counts as changed after the discard. The sidecar
logs to `meshy-dcc-c4d-<Cinema 4D pid>.log` in the temp folder and the plugin
to `meshy-dcc-c4d-<Cinema 4D pid>-plugin.log` next to it.

To remove the plugin, run `bin/meshy-dcc-c4d uninstall --gui --yes --json`
and restart Cinema 4D. It deletes only plugin folders whose receipt says this
adapter wrote them; the list it works from is
`<state>/gui-plugin.json`. With `--plugins-dir`, `MESHY_DCC_C4D_PLUGINS_DIR`
or `--dcc-path` it removes only the plugin in the folder they name.
`--plugins-dir` and `--dcc-path` need `--gui`.

### Without the plugin: Cinema 4D's own MCP server

Cinema 4D 2026.4 and later can serve its scene over MCP itself. When the
Meshy DCC plugin is not installed or not loaded, the adapter can import
through that server instead. The plugin stays the recommended way: it is what
`install --gui` sets up and what the rest of this section is measured against.

To use it:

1. In Cinema 4D, open Edit > Preferences > MCP, turn on Allow MCP Server
   (Cinema 4D asks you to confirm), and note the port and the Auth Token on
   that page.
2. Put the address and token into the connector's configuration:
   `MESHY_DCC_C4D_MCP_URL=http://127.0.0.1:<port>/mcp` and
   `MESHY_DCC_C4D_MCP_TOKEN=<token>`.
3. Run `bin/meshy-dcc-c4d serve --mode maxon-mcp` and leave it running.

The URL must be `http://` on `127.0.0.1` or `[::1]` with a port from 1 to
65535, in visible ASCII; any other host, `https`, a user name, a space or
control character, a query or a fragment (even an empty `?` or `#`) is
refused. The adapter takes the token only from that variable. It never reads
Cinema 4D's preference folder or any other Maxon file, and the token appears
in no log line, error or result; an error page that repeats it, or any other
`Bearer` credential, is redacted before it is shortened. The adapter sends the
token only after checking that the process listening on the port (for
`127.0.0.1`, an IPv4 listener; for `[::1]`, an IPv6 one) is the Cinema 4D GUI,
not c4dpy, Commandline, Team Render or another program, and that no other
process listens there too. It checks that again before its requests (at most
once a second); only when the check itself fails does the last confirmed
answer hold, for up to 10 seconds. It does not follow redirects. After the
server refuses the token (401) or the client (403), it sends nothing more to
it.

Every 30 seconds the service looks at the server and registers that Cinema 4D
as a `c4d` instance under its process id, with the `cinema4d-scene` skill and
`capabilities.scene_import`. A Cinema 4D is never two instances. If the
plugin is loaded in it (Cinema 4D lists "Meshy DCC Bridge" among its
plugins), or another `c4d` instance in the registry already serves that
process (counted from the moment it registers), this service does not
register, and it steps back if one appears later. A plugin that is loaded
but has registered no instance of its own after 60 seconds (its bridge is
switched off or failed to start) does not keep that Cinema 4D without one:
the service then registers it, and still steps back once the plugin's
instance appears. Only one `serve --mode maxon-mcp` serves one Cinema 4D: it
holds a lock file for that process in Meshy DCC Core's registry folder, and
a second one waits. While registered, it looks every 5 seconds whether
Cinema 4D still runs and still listens on the port, and whether the server
still takes the token. It unregisters within about 5 to 10 seconds when
Cinema 4D quits, its MCP server stops or moves to another port, another
program takes the port or listens next to it, or the server refuses the
token, and registers again when the server is back. It does not register while the server cannot be
reached, refuses the token, or lacks a tool the import needs because a tool
group is switched off. A token the server refused is not offered to that
Cinema 4D again; start the service with the right token. The log names the
reason each time.

`import_model` takes the same request and keeps the same copy of the model
and textures as with the plugin. The same network-path and reference checks
run before Cinema 4D sees anything, and Cinema 4D gets only the copy's local
path. What differs:

- The merge is Cinema 4D's own `merge_scene_file` tool. It reports the new
  top-level objects and materials, so `imported_nodes` names exactly what it
  added. `extra.objects[].id` tells apart objects with the same name, and a
  name shared with another top-level object is reported as `names_collided`.
- The frame rate, frame range and current frame are read before and after
  the merge. A change is put back and reported, as with the plugin. Since
  setting the frame rate rescales the frame range in Cinema 4D, the frame
  range and current frame are written back after it, and the result is read
  again to check. Cinema 4D's tools act on the active document, so nothing
  is written back unless that document still holds the new objects; when you
  switch documents during the import, the change is left and reported as
  `settings_not_restored`.
- Whether the adapter runs Python in Cinema 4D follows Cinema 4D's own
  preference, Allow exec_python Command (Preferences > MCP > Security, on by
  default); the adapter has no switch of its own. When it is allowed, the
  adapter sends the plugin's own scene code through `exec_python`. A merge
  that added only empty objects is deleted again (`nothing_imported`),
  textures of the new materials are pointed at the kept copies, and the
  result reports textures, descendants and animation tracks as the plugin
  does. Cinema 4D's call log keeps the code it ran. That code holds the
  copy's path and the ids of the new objects, never the token.
- Cinema 4D keeps `exec_python` in its tool list when the preference is off.
  So before the scene code is first sent, the adapter asks with a one-line
  script (`pass`). When Cinema 4D refuses, the adapter remembers it and does
  not ask again on every import: it asks again 60 seconds after the refusal,
  or at once when its tool list changes. Cinema 4D's server keeps no session
  and its `ping` describes the Cinema 4D process, so turning the preference
  on (with or without a server restart) shows only through that retry: an
  import in the first minute may still skip the follow-up, with the warning
  below.
- With `exec_python` switched off, that follow-up is skipped and `warnings`
  say so. For FBX and OBJ, a `missing_textures` warning with detail
  `textures_unchecked` says the textures were neither pointed at the copies
  nor checked. A bare texture name such as `albedo.png` may then be missing,
  or found under a saved document's `tex` folder in an earlier import's copy
  of the same name (seen on Cinema 4D 2027.1). A GLB keeps its textures
  inside the file. An empty merge is only recognized when every new object
  is a null without animation. `get_scene` lists top-level objects,
  materials and layers without textures.
- Once the merge has succeeded, a failure in what follows (reading back,
  the follow-up through `exec_python`, too little time left to check what the
  merge added) does not count as "not imported": the import fails with a
  message that the file was merged and its outcome is unknown, the kept copy
  stays, and the scene should be checked before importing again.
  `nothing_imported` means the merge added no object and everything it left
  was deleted again.
- The merge is one undo step, as with the plugin; redoing it keeps the
  relinked textures (seen on Cinema 4D 2027.1).
- The merge tool always brings materials. With `material_mode`
  `default_gray` or `skip` they are deleted again, as their own undo step,
  and a `material_fallback` warning says so.
- The server does not say which open document is active. With one document
  open that is the one. With several, the adapter asks through `exec_python`
  when it is allowed; otherwise the copy goes to the connector's data folder
  with the unsaved-document warning.
- Cinema 4D's own Request Timeout (Preferences > MCP, 30 seconds by default)
  bounds each call, the merge included. All requests of one import share one
  deadline, so the whole import still answers within Core's 120 seconds.
- There is no safe stop: the instance advertises none, `meshy-dcc
  stop-instance` is refused with `safe_stop_unavailable`, and Cinema 4D is
  quit from its own window.

Allowing Cinema 4D's MCP server lets any program that has the token read and
change the open scenes. With `exec_python` or Python-bearing operations
allowed, it can also run Python inside Cinema 4D with your permissions. Keep
the token private and leave the server's remote access off; this adapter
never connects to anything but this machine. Switch Allow exec_python Command
off if you do not need the texture handling above (imports then work with the
warnings described there), and turn the server off when you are not using it.

### Headless service

```bash
meshy-dcc install --dcc-type c4d --project /path/to/folder --execute
meshy-dcc start-instance --dcc-type c4d --project /path/to/folder --wait-ready --yes
```

A Cinema 4D project is a working folder. Install extracts the package and runs
`meshy-dcc-c4d install --project <folder> --c4dpy <c4dpy> --yes --json`, which
writes `.meshy-dcc/launch-plan.json` and `.meshy-dcc/c4d.json` (the `c4dpy`
to use) into the folder; `.meshy-dcc/` ignores itself for version control.
`c4dpy` is found in `/Applications/Maxon Cinema 4D */c4dpy.app` on macOS and
`C:/Program Files/Maxon Cinema 4D */c4dpy.exe` or
`C:/Program Files/Maxon/Cinema 4D */c4dpy.exe` on Windows; with several
releases installed, pass the one to use with `--dcc-path`. Nothing is written
into Cinema 4D or its preferences.

`start-instance` runs `python -I -m meshy_dcc_c4d serve --project <folder>`.
The service may read and write only inside that folder, starts `c4dpy` once per
operation, and keeps no document in memory, so a start-instance launch
advertises a safe stop that always stops it. A call still running when the
service stops ends with an unknown outcome; inspect the document before
retrying it.

The headless service declares `capabilities.scene_import: false`, so it is
never offered as an import target, and registers under its own process id, so
it and a Cinema 4D with the plugin on the same machine are two instances.

`c4dpy` starts with a reduced environment: no Python variables and no credentials,
but with Maxon's `g_*` variables (`g_prefsPath`, `g_tempPath`, ...) and the
Windows profile variables (`APPDATA`, `USERNAME`, ...). `MESHY_DCC_C4D_PREFS_PATH`
and `MESHY_DCC_C4D_TEMP_PATH` set `g_prefsPath` and `g_tempPath` for it. A
`c4dpy` start takes up to a minute, so `get_status` waits 300 seconds by
default, document and modeling tools 600 and renders 1200; pass `timeout_secs`
to change it. A lower `MESHY_DCC_C4D_MAX_TIMEOUT_SECS` shortens these defaults;
a `timeout_secs` above it is refused. A call that runs out of time fails with a message that starts
with `Timed out`.

### Uninstall the headless service

1. Stop the service: `meshy-dcc stop-instance --operation-id <id>`.
2. For each folder, run the package's
   `bin/meshy-dcc-c4d uninstall --project <folder> --yes --json`. It removes the
   two files above (and `.meshy-dcc/` when nothing else is in it) and leaves
   every document alone.
3. Delete the package folder `adapters/meshy-dcc-c4d/` and the receipt
   `installs/c4d-*.json` in the Meshy DCC data folder
   (`~/Library/Application Support/meshy-dcc/` on macOS,
   `%APPDATA%\meshy-dcc\` on Windows, or `MESHY_DCC_DATA_DIR`).

## Headless capabilities

- Discover and report the real Cinema 4D, Python, and API versions.
- Create, inspect, validate, and atomically copy `.c4d` documents.
- Add typed cube, sphere, cylinder, cone, torus, and plane primitives.
- Set absolute translation, HPB rotation, and scale; remove named objects safely.
- Import C4D, OBJ, FBX, glTF/GLB, STL, Alembic, Collada, and 3DS geometry when
  the installed Cinema 4D runtime provides the corresponding importer.
- Export full documents to C4D, OBJ, FBX, glTF/GLB, STL, Alembic, or Collada
  when the installed runtime provides the corresponding exporter.
- Render bounded PNG and JPEG images without a GUI.

The adapter never accepts arbitrary Python source. Every host call executes a packaged,
allowlisted driver in a fresh `c4dpy` process with bounded paths, timeouts, output streams,
and response size. Document mutations use a staged file and atomically replace the durable
document only after a successful host operation.

Format availability depends on the installed Cinema 4D: `get_capabilities` lists the
formats the adapter knows, and a missing importer or exporter fails with a
format-specific error.

## Requirements

- Cinema 4D R23 or newer with a valid license, and the `c4dpy` executable shipped
  with that installation. R21 and R22 ship `c4dpy` with Python 2.7, which cannot
  run the driver.
- Python 3.9 or newer for the service, with `meshy-dcc-core>=0.2.0,<0.5.0`.

## Two interpreters

| Side | Interpreter | Floor | Runs |
| --- | --- | --- | --- |
| Service | the Python the adapter is installed into | 3.9 | MCP server, sidecar, `install`/`doctor`/`verify`, path and timeout policy, bridge |
| Host | the Python **inside `c4dpy`** | 3 | the packaged driver, which imports `c4d` and touches the document |
| GUI | the Python **inside Cinema 4D** | 3 | the plugin: loopback bridge, sidecar start, merge on the main thread |

## Host versions and read-back

Declared support lives in `src/meshy_dcc_c4d/compat_matrix.json`, keyed on the
integer from `c4d.GetC4DVersion()`; it covers R23 to 2027. `doctor`, `verify`,
`get_status` and every tool check the build Cinema 4D reports. A build older
than the matrix, between its ranges, unrecognised, or with a Python 2 `c4dpy`
is refused. A build newer than the matrix still runs, and its results carry a
`host_warning` (for imports a warning with code `unknown` and detail
`host_not_verified`), because Cinema 4D's API may
have moved. `doctor` and `verify` embed the verdict as `host_matrix`.

Every mutating tool reads its change back before reporting success: document mutations
against the reopened document, exports against their format signature, renders against the
requested dimensions. A mismatch raises an error naming the tool, the check, both
values, and the Cinema 4D build.

## Development

```bash
python -m pip install --no-deps <meshy_dcc_core wheel>
python -m pip install --no-deps -e .
python -m pip install pytest pytest-xdist pyyaml jsonschema
python -m pytest tests
python tools/lint_skills.py
```

Build a package (on any machine; `uv` installs the wheels for the target):

```bash
python packaging/build_package.py --core-wheel <meshy_dcc_core wheel for the platform> \
    --platform macos-arm64 --output-dir dist
```

On a machine with a licensed Cinema 4D, the opt-in host test runs the full
create, add, transform, remove, copy, export, render, inspect and validate path:

```bash
C4D_TEST_EXECUTABLE=/path/to/c4dpy python -m pytest -m cinema4d
```

Official references: [c4dpy manual](https://developers.maxon.net/docs/py/2025_1_0/manuals/manual_py_c4dpy.html),
[Cinema 4D Python SDK](https://developers.maxon.net/docs/py/index.html).
