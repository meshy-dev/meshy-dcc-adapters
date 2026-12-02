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
- Every mutating command reads its change back on the Ruby side, and
  `write_contract.py` rejects a mutating result without that evidence. A new
  Ruby command must be classified there.
- `compat_matrix.json` is the single source of host support. Its evidence is
  contract level (Ruby tests against `tests/ruby/sketchup_fakes.rb`) until a
  real SketchUp run says otherwise; do not claim more.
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
