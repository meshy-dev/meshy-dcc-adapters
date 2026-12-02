# Project guidance

`meshy-dcc-touchdesigner` is the Meshy-owned TouchDesigner adapter for Meshy
DCC Core, one directory of the `meshy-dcc-adapters` repository. It began as a
fork of an MIT-licensed project and has fully diverged from it. It tracks no
upstream and shares no names with one. Keep `LICENSE` and `NOTICE` intact.

- Python package `meshy_dcc_touchdesigner`, dcc type `touchdesigner`,
  environment variables `MESHY_DCC_TOUCHDESIGNER_*`.
- The adapter runs inside TouchDesigner 2025 on its embedded Python 3.11. Every
  TouchDesigner object is touched on the main thread through `td.run()`; the
  tool catalog is typed only, with no arbitrary Python or expression tool.
- Runs on the `meshy_dcc_core` wheel from meshy-dcc-core; the core range is in
  `pyproject.toml` and `_core_compat.py` (`MIN_CORE_VERSION`). Keep them in
  step.
- Host-specific behavior belongs here, not in meshy-dcc-core.

Tests: install the `meshy_dcc_core` wheel (`--no-deps`), this package
(`--no-deps -e .`) and `pytest pyyaml jsonschema` into a venv, then
`PYTHONPATH=src:. python -m pytest tests` and `python tools/lint_skills.py`.
Local commits only; do not push or publish unless the user asks.
