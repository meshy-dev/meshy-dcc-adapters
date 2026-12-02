# Project guidance

`meshy-dcc-openusd` is the Meshy-owned OpenUSD adapter for Meshy DCC Core, one
directory of the `meshy-dcc-adapters` repository. It began as a fork of an
MIT-licensed project and has fully diverged from it. It tracks no upstream and
shares no names with one. Keep `LICENSE` and `NOTICE` intact.

- Python package `meshy_dcc_openusd`, dcc type `openusd`, environment
  variables `MESHY_DCC_OPENUSD_*`.
- OpenUSD has no application to attach to: the adapter is a standalone,
  headless service that authors and inspects USD files on disk with Pixar's
  `pxr` bindings. The release package carries them (`usd-core`, pinned in
  `packaging/build_package.py`). Without `pxr` the adapter falls back to
  bounded USDA text authoring and says so in every result
  (`runtime: "text-fallback"`).
- One instance per project directory. `install-project` (run by
  `meshy-dcc install`) writes `<project>/.meshy-dcc/launch-plan.json`;
  `serve --project` makes the project the first workspace root
  (`MESHY_DCC_OPENUSD_ALLOWED_ROOTS`) and the working directory. The
  `meshy-openusd` tools write only inside the roots.
- Every tool saves what it changes before it returns, which is why the safe
  stop always proceeds. Keep it that way.
- Meshy models come in as USD (`.usdz`, `.usd`, `.usda`, `.usdc`); GLB and
  glTF are refused with the USDZ route, not converted.
- Runs on the `meshy_dcc_core` wheel from meshy-dcc-core; the core range is in
  `pyproject.toml` and `doctor.py` (`MIN_CORE_VERSION`). Keep them in step.
- Host-specific behavior belongs here, not in meshy-dcc-core.
- Real-host checks use a test-owned project, an isolated
  `MESHY_DCC_REGISTRY_DIR` and gateway port, and `HOME` pointed at a test
  directory. Cross-checks in Blender also need `BLENDER_USER_RESOURCES` set to
  a test directory before any Blender command.

Tests: install the `meshy_dcc_core` wheel (`--no-deps`), this package
(`--no-deps -e .`) and `usd-core pytest pyyaml jsonschema` into a venv, then
`PYTHONPATH=src python -m pytest tests` and `python tools/lint_skills.py`.
Local commits only; do not push or publish unless the user asks.
