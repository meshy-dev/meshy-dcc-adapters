# Project guidance

`meshy-dcc-sketchup` is the Meshy-owned SketchUp adapter for Meshy DCC Core,
one directory of the `meshy-dcc-adapters` repository. It began as a fork of an
MIT-licensed project and has fully diverged from it. It tracks no upstream and
shares no names with one. Keep `LICENSE` and `NOTICE` intact.

- Python package `meshy_dcc_sketchup`, dcc type `sketchup`, environment
  variables `MESHY_DCC_SKETCHUP_*`. The Ruby extension lives in
  `src/meshy_dcc_sketchup/sketchup_plugin/` under `MeshyDcc::SketchupAdapter`
  and installs as `meshy_dcc_sketchup.rb` plus `meshy_dcc_sketchup/` in the
  versioned SketchUp `Plugins` directory.
- Two runtimes: the Ruby extension owns the model and runs every command on
  SketchUp's UI thread; the Python sidecar owns the MCP surface, the install
  lifecycle and the compatibility matrix. They talk over an authenticated
  loopback JSON-RPC bridge that the extension opens and hands to the sidecar.
- Install from the release package: `bin/meshy-dcc-sketchup-sidecar install
  --dcc-path <SketchUp> --sidecar <that launcher> --files-only --yes --json`
  copies the extension, writes `server_argv.json` (SketchUp starts the
  package's interpreter directly, `pythonw.exe` on Windows, never the `.cmd`)
  and a receipt with `install_mode: "package"`, and exits 0 without a live
  host. `uninstall` follows the receipt and needs no package. Run from the
  package's launcher, the installer finds that launcher itself, so `status`
  and a repeated `uninstall` need neither a receipt nor `--sidecar`. It
  refuses to install or uninstall through a symbolic link or junction in the
  extension's place, and its transaction removes a linked backup as a link,
  never through it; keep that. Junctions are recognised from the reparse tag
  (`os.lstat().st_reparse_tag`), not `Path.is_junction()`, which only exists
  from Python 3.12: the release package runs CPython 3.11.
- `meshy-sketchup` imports local `.glb`/`.usdz` only. `meshy_import.py` checks
  the file on the sidecar first (real extension after links, GLB references
  inside the model folder, USDZ entries inside the archive and not links, and
  the asset paths of text layers, `.usda` or `.usd` with a text header, also in
  nested packages; crate layers are not parsed); keep those checks. OBJ
  and FBX are refused with the GLB/USDZ route. Imports always pass
  `show_summary: false`; the Meshy import prefers `DefinitionList#import` (no
  placement tool) and places the definition itself.
- SketchUp 2025+ PBR material calls are guarded by `respond_to?`; an older host
  reads `pbr.supported: false` and PBR writes are refused, never ignored.
  Normal and AO textures are set before their channel is enabled:
  `normal_enabled=`/`ao_enabled=` exist only from 2025.0.2 and raise without a
  texture; 2025.0.0 and 2025.0.1 turn the channel on with the texture. In
  `compat_matrix.json` those two are `feature: pbr_enable_flags`, so the
  doctor reports `pbr_supported` and `pbr_enable_flags` separately. A normal or
  AO value is refused as a missing texture only when the caller passed none
  and the material has none; a passed texture that does not stick is a failed
  read-back.
- The safe stop calls the Ruby `session.quit`: refused with `unsaved_changes`
  while the focused model is modified unless `discard_unsaved`, then a one-shot
  timer quits. The Ruby API cannot list model windows (`Sketchup.active_model`
  is the focused one). Where several can be open (macOS, or `Sketchup.mdi?`
  true from 2026.2), a stop without `discard_unsaved` quits a clean focused
  model and leaves any other unsaved window to SketchUp's own save prompt
  (held up, nothing lost; the 202 says `save_prompt_possible`). With
  `discard_unsaved`, every window SketchUp focuses is closed in turn without
  saving, told apart by the live model object (never `Model#guid`, which a
  copied file shares). Before 2024.0 `Model#close` may leave nothing focused,
  so there the discard is refused with `manual_close_required`. The stop
  reply says what was requested, not done. `Sketchup.quit` runs only once no
  model is focused (`active_model` nil or false, never only one of them); if
  closing stops early, SketchUp stays up. `diagnostics.ping` reports
  `last_stop` (`quit_requested` set just before `Sketchup.quit`, or
  `windows_left_open`), which the `get_status` tool returns in
  `context.last_stop`, also from the error's `data` when no model is focused;
  only keys in `HOST_ERROR_CONTEXT_KEYS` pass. The next accepted stop clears
  it. Keep the discard path conservative until a real host proves otherwise.
- The bridge counts a connection as authenticated once its one request frame
  passes the token check. Unauthenticated connections have
  `AUTH_DEADLINE_SECS` (2 s) and their own `MAX_PENDING_CONNECTIONS` pool; get
  one last read before being dropped; and never count against
  `MAX_CONNECTIONS`.
- `entity.transform` reads back by kind: box centre for a pure translation,
  the transformation matrix for groups and components, vertex positions for
  loose faces and edges; other entities can only be translated. Read-back
  evidence must stay bounded (counts, largest deviation, first mismatch): the
  operation has committed before the response is encoded, and a response over
  1 MiB becomes `response_too_large`.
- A files-only install does not read the startup log; a live verify counts
  only entries written after the receipt's `installed_at`.
- No tool runs code it is given, but the file tools read and write any path the
  user can, limited by file type. Do not describe them as sandboxed.
- Every mutating command reads its change back on the Ruby side, and
  `write_contract.py` rejects a mutating result without that evidence. A new
  Ruby command must be classified there.
- `compat_matrix.json` is the single source of host support. Its evidence is
  contract level (Ruby tests against `tests/ruby/sketchup_fakes.rb`) until a
  real SketchUp run says otherwise; do not claim more. The PBR symbols there
  are `required: false`.
- Real-host checks use an isolated `MESHY_DCC_REGISTRY_DIR`, data directory
  and gateway port; the extension passes its environment to the sidecar.
  Installing into the user's real `Plugins` folder needs the user's approval
  and an uninstall afterwards.
- Runs on the `meshy_dcc_core` wheel from meshy-dcc-core; the core range is in
  `pyproject.toml`, `install.py` and `doctor.py` (`MIN_CORE_VERSION`). Keep
  them in step.
- Version `0.1.0` lives in `pyproject.toml`, `__version__.py`,
  `sketchup_plugin/registration.rb`, `sketchup_plugin/commands.rb`
  (`ADAPTER_VERSION`), every `skills/*/SKILL.md` and `CHANGELOG.md`;
  `tests/test_server.py` checks they agree.
- Host-specific behavior belongs here, not in meshy-dcc-core.

Tests: install the `meshy_dcc_core` wheel (`--no-deps`), this package
(`--no-deps -e .`) and `pytest pyyaml jsonschema` into a venv, then
`PYTHONPATH=src:. python -m pytest tests`, `python tools/lint_skills.py`, and
each `tests/ruby/test_*.rb` with Ruby 3.2, the Ruby that SketchUp 2025 and
2026 embed. Local commits only; do not push or publish unless the user asks.
