# Project guidance

`meshy-dcc-touchdesigner` is the Meshy-owned TouchDesigner adapter for Meshy
DCC Core, one directory of the `meshy-dcc-adapters` repository. It began as a
fork of an MIT-licensed project and has fully diverged from it. It tracks no
upstream and shares no names with one. Keep `LICENSE` and `NOTICE` intact.

- Python package `meshy_dcc_touchdesigner`, dcc type `touchdesigner`,
  environment variables `MESHY_DCC_TOUCHDESIGNER_*`.
- The adapter runs inside TouchDesigner 2025 on its embedded Python 3.11. Every
  TouchDesigner object is touched on the main thread through `td.run()`. No
  tool runs Python or evaluates an expression it is given; the graph tools
  can still author Script operators and extensions, so they are not a
  sandbox. Do not describe them as one.
- Install: the package's `bin/meshy-dcc-touchdesigner install --dcc-path <TD>`
  writes only `~/.meshy-dcc/touchdesigner/{bootstrap.py,execute_dat.py}` and
  `~/.meshy-dcc/receipts/touchdesigner.json`, and exits 0. The user pastes
  `execute_dat.py` into one Execute DAT per project (Start and Exit on); the
  adapter starts when that project opens. `uninstall` removes the files, the
  bootstrap log in its default place (`~/.meshy-dcc/logs`) and empty folders,
  and never deletes a file the receipt does not list; a log moved with
  `MESHY_DCC_TOUCHDESIGNER_BOOTSTRAP_ERROR_LOG` is kept and reported. The
  receipt's `integration_root` decides where status, verify and uninstall
  look.
- `meshy-touchdesigner` imports local model files only (glTF In / FBX / USD
  COMP) and reads back geometry, MAT texture maps and TOP resolutions. Keep
  the glTF external-reference check and the USDZ entry check.
- The safe stop refuses with `unsaved_state_unknown` unless
  `discard_unsaved` is set; TouchDesigner has no dirty flag to read.
- Runs on the `meshy_dcc_core` wheel from meshy-dcc-core; the core range is in
  `pyproject.toml` and `_core_compat.py` (`MIN_CORE_VERSION`). Keep them in
  step.
- Host-specific behavior belongs here, not in meshy-dcc-core.
- Real-host checks use an isolated `HOME` for the installer, an isolated
  `MESHY_DCC_REGISTRY_DIR`, data directory and gateway port, and
  `MESHY_DCC_TOUCHDESIGNER_BOOTSTRAP_ERROR_LOG` pointed at a test directory.

Tests: install the `meshy_dcc_core` wheel (`--no-deps`), this package
(`--no-deps -e .`) and `pytest pyyaml jsonschema` into a venv, then
`PYTHONPATH=src:. python -m pytest tests` and `python tools/lint_skills.py`.
`tests/conftest.py` drops every `MESHY_DCC_*` variable passed in and points
home, data, registry, gateway port and the integration folder at temporary
folders before any test imports the adapter; keep it that way (constructing a
server writes logs, a jobs database and a skills folder under home).
Local commits only; do not push or publish unless the user asks.
