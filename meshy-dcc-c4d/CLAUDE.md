# Project guidance

`meshy-dcc-c4d` is the Meshy-owned Cinema 4D adapter for Meshy DCC Core. It
began as a fork of an MIT-licensed project and has fully diverged from it. It
tracks no upstream and shares no names with one. Keep `LICENSE` and `NOTICE`
intact.

- Python package `meshy_dcc_c4d`, dcc type `c4d`, environment variables
  `MESHY_DCC_C4D_*`.
- Two parts. The GUI part: `c4d_plugin/meshy_dcc_c4d.pyp` (standard library
  and `c4d` only, plus `maxon` for node materials, R23+) runs inside Cinema
  4D, listens on loopback, runs the allowlisted bridge methods on the main
  thread, and starts the sidecar `serve --mode gui-bridge` (`gui/`), which
  registers that Cinema 4D and serves the `cinema4d-scene` skill through the
  `SceneTransport` interface (`gui/transport.py`). `install --gui` puts the
  plugin into Cinema 4D's user plugin folder. The headless part: `serve --project` runs in its own Python
  and starts Maxon's licensed `c4dpy` once per operation with the packaged
  driver (`cinema4d_driver.py`), which only handles allowlisted methods; its
  tools work on `.c4d` files inside the allowed roots and it declares
  `scene_import: false`.
- The plugin id `PLUGIN_ID` is Maxon's development id 1000001; replace it with
  a registered id before a public release.
- The core range is declared in `pyproject.toml` and `install.py`
  (`MINIMUM_CORE_VERSION`); keep them in step.
- Host-specific behavior belongs here, not in meshy-dcc-core.
- The tests are contract-level (a fake `c4d` module for the plugin, a fake
  transport for the sidecar); say so and never describe a mock as host
  evidence.

Tests: install the `meshy_dcc_core` wheel and this package (`pip install
--no-deps -e .`) into a venv, then `python -m pytest tests` and
`python tools/lint_skills.py`. Local commits only; do not push or publish
unless the user asks.
