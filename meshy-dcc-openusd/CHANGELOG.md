# Changelog

## Next (the release after 0.1.4)

- Linux x86_64 package, tested on Ubuntu 22.04 and started on Rocky Linux 8.

## 0.1.4 (Unreleased)

- Bundle Meshy DCC Core 0.4.2: with the background service installed, a gateway started by this connector no longer stops when idle.

## 0.1.3 (2026-12-15)

- When Core cannot save job history, the connector keeps it in memory until you quit and warns if you set a storage path.

## 0.1.2 (2026-12-06)

- Keep OpenUSD setup files inside the selected project directory. Setup accepts
  linked project roots and requires a regular `.meshy-dcc` directory, with no
  symbolic links or junctions in the setup paths.

## 0.1.1 (2026-12-06)

- Preserve existing project launch plans owned by another connector or whose
  owner cannot be identified. OpenUSD reinstallations still update their own plans.

## 0.1.0 (2026-12-05)

First Meshy release. Versions restart at 0.1.0 and are unrelated to the
adapter this one was forked from.

- Built with meshy-dcc-core 0.3.0.
- Meshy-owned adapter: the Python package is `meshy_dcc_openusd`, environment
  variables are `MESHY_DCC_OPENUSD_*`, and it runs on `meshy_dcc_core` 0.2.x or 0.3.x.
- New `meshy-openusd` skill. `import_model` copies a Meshy `.usdz` (or a
  `.usd`/`.usda`/`.usdc`, packaged into one USDZ with its textures) into the
  project's `assets/` and references it from the stage; `inspect_model` reads
  back meshes, UVs, material bindings, UsdPreviewSurface parameters and every
  texture with its resolution status; `validate_and_package` validates the
  stage, writes a self-contained USDZ and reads it back. GLB and glTF are
  refused with the USDZ route: download USDZ from Meshy, or convert with the
  Blender connector. Packages carry USD layers and images only; other files a
  loose layer points at are left out and listed, and files from outside the
  source's folder are listed too.
- One instance per project. `install-project <project> --sidecar <launcher>`
  checks that `pxr` imports and writes `<project>/.meshy-dcc/launch-plan.json`;
  `serve --project <dir>` runs the adapter with the project as its first
  workspace root (`MESHY_DCC_OPENUSD_ALLOWED_ROOTS`) and working directory.
- An instance launched by `meshy-dcc start-instance` advertises a safe stop.
  Every tool saves before it returns, so a stop for that instance always
  proceeds.
- The registry reports the `usd-core` version (for example `26.8`).
- `packaging/build_package.py` builds the macOS arm64 and Windows x64
  packages: a pinned CPython 3.11.15 with `meshy_dcc_core`, this adapter and
  `usd-core` 26.8, plus `bin/meshy-dcc-openusd` (`.cmd` on Windows).
  OpenTimelineIO is not bundled; `openusd-timeline` reports it missing.
