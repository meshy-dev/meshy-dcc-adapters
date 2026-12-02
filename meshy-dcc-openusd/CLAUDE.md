# Project guidance

`meshy-dcc-openusd` is the Meshy-owned OpenUSD adapter for Meshy DCC Core, one
directory of the `meshy-dcc-adapters` repository. It began as a fork of an
MIT-licensed project and has fully diverged from it. It tracks no upstream and
shares no names with one. Keep `LICENSE` and `NOTICE` intact.

- Python package `meshy_dcc_openusd`, dcc type `openusd`, environment
  variables `MESHY_DCC_OPENUSD_*`.
- OpenUSD has no application to attach to: the adapter is a standalone,
  headless service that authors and inspects USD files on disk with Pixar's
  `pxr` bindings (`usd-core`). Without `pxr` it falls back to bounded USDA text
  authoring and says so in every result (`runtime: "text-fallback"`).
- Runs on the `meshy_dcc_core` wheel from meshy-dcc-core; the core range is in
  `pyproject.toml` and `doctor.py` (`MIN_CORE_VERSION`). Keep them in step.
- Host-specific behavior belongs here, not in meshy-dcc-core.

Tests: install the `meshy_dcc_core` wheel (`--no-deps`), this package
(`--no-deps -e .`) and `usd-core pytest pyyaml jsonschema` into a venv, then
`PYTHONPATH=src python -m pytest tests` and `python tools/lint_skills.py`.
Local commits only; do not push or publish unless the user asks.
