# meshy-dcc-openusd

The Meshy DCC Core adapter for OpenUSD: a headless service that imports Meshy
USDZ models into USD stages, reads back their meshes, UVs, materials and
textures, composes scenes (references, payloads, sublayers, variants, lights,
cameras, animation) and packages self-contained USDZ files.

Runs on macOS (Apple Silicon), Windows x64 and Linux x86_64. It needs no DCC application:
the package carries Pixar's `usd-core` 26.8 (`pxr`).

## With Meshy DCC

```bash
meshy-dcc install --dcc-type openusd --project /path/to/scene --execute
meshy-dcc start-instance --dcc-type openusd --project /path/to/scene --wait-ready --yes
```

The package is a relocatable CPython 3.11 with `meshy_dcc_core`, this adapter
and `usd-core`. `install` runs the package's `install-project`, which checks
that `pxr` imports and records the project's start-instance launch plan in
`.meshy-dcc/`. The instance is the adapter process. Its first workspace root
and working directory is the project, so `scene.usda`, `assets/` and
`packages/` resolve there. See [`install.md`](install.md).

## Meshy models

```text
meshy_openusd__import_model {"model_path": "/Downloads/robot.usdz"}
meshy_openusd__inspect_model {}
meshy_openusd__validate_and_package {}
```

`import_model` copies the model into `assets/` and references it at
`/World/<name>` in `scene.usda` (created with the model's up axis and units
when missing). It accepts `.usdz`, `.usd`, `.usda` and `.usdc`; a loose layer
is packaged into one USDZ with its textures first. GLB and glTF are refused
with `unsupported_format`: download the model from Meshy as USDZ, or import
the GLB with the Blender connector and export USDZ from there.

Packages carry USD layers and images only: any other file a loose layer
points at is left out and listed in `skipped_dependencies`, and files from
outside the source's folder are listed in `external_dependencies`. Import
loose USD files only from a source you trust; a USDZ is copied as it is.

`inspect_model` reads the composed stage back: mesh, point and face counts,
UV primvars, bound materials, UsdPreviewSurface parameters, and every
UsdUVTexture with the surface inputs it feeds and whether its file resolves.
`validate_and_package` validates the stage, refuses errors, unresolved
references, unbound materials and missing textures, writes
`packages/<stage>.usdz`, and reopens the package to confirm everything reads
back from inside it.

## Skills

Nine skills; `skills/recipes/` holds worked examples, not a skill.

| Skill | Purpose |
| --- | --- |
| `meshy-openusd` | Import a Meshy model, read it back, validate and package a self-contained USDZ. |
| `openusd-project` | Create project folders and snapshots. |
| `openusd-stage` | Create stages, list prims, define xforms and meshes, author UVs, set xform ops and stage metadata, add references, and repair broken reference paths. |
| `openusd-validate` | Validate stage invariants and package a USDZ with dependency checks. |
| `openusd-material` | Create materials and UsdPreviewSurface shaders, connect UV textures, bind materials, and suggest missing bindings. |
| `openusd-light-camera` | Create cameras and distant, dome and sphere lights; set transforms and visibility. |
| `openusd-animation` | Set stage time codes and author transform and attribute time samples. |
| `openusd-composition` | Add sublayers, payloads, variant sets and variant selections. |
| `openusd-timeline` | OpenTimelineIO interop. Needs `opentimelineio`, which the package does not carry; the tools say so when it is missing. |

`validate_stage` returns a `ValidationResult` (`{success, message,
stage_file, issues, summary, next_steps}`); each issue names the skill that
fixes it in `suggested_fix`. See
[`openusd-validate/SKILL.md`](src/meshy_dcc_openusd/skills/openusd-validate/SKILL.md),
[validation and packaging boundaries](docs/native-validation.md) and
[UVs and textures](docs/uv-textures.md).

Without `pxr` (a source install without `usd-core`) the adapter
falls back to bounded USDA text authoring for stages, prims and references and
reports `runtime: "text-fallback"` in every result; materials, lights, cameras,
animation, composition and the `meshy-openusd` tools need `pxr`.

## Development

```bash
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python --no-deps <meshy_dcc_core wheel>
uv pip install --python .venv/bin/python --no-deps -e .
uv pip install --python .venv/bin/python 'usd-core==26.8' pytest pyyaml 'jsonschema>=4.18'
PYTHONPATH=src .venv/bin/python -m pytest tests
.venv/bin/python tools/lint_skills.py
uv run --python 3.11 --no-project python packaging/build_package.py \
    --core-wheel <wheel> --platform macos-arm64 --output-dir dist
```

`tests/` covers both runtimes: the `pxr` cases run against `usd-core`, and the
text-fallback cases force the no-`pxr` path.
