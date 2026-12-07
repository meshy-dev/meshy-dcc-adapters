---
name: zbrush-import-to-scene
description: >-
  Pipeline skill — import OBJ asset files into ZBrush as subtools.
  Consumes the meshy-dcc-core asset_import contract (AssetDescriptor) and
  returns an ImportToSceneResult with the imported subtool names. Use when
  you need to bring geometry from disk into the active ZBrush scene.
license: MIT
compatibility: "ZBrush 2026.1+; meshy-dcc-core 0.2.x or 0.3.x"
allowed-tools: Bash Read Write
metadata:
  meshy-dcc:
    dcc: zbrush
    layer: domain
    stage: pipeline
    version: "1.0.0"
    tags: [zbrush, import, obj, mesh, pipeline, asset-import]
    search-hint: "import asset, load mesh, bring in obj, asset import pipeline"
    tools: tools.yaml
---

# zbrush-import-to-scene

Import OBJ asset files into ZBrush using the `meshy-dcc-core` asset import
contract.  The skill validates the `AssetDescriptor`, picks the first
preferred (or first available) variant, and uses the ZBrush SDK
`set_next_filename` + `Tool:Import` pattern to load the geometry. When the
active tool already contains editable geometry, it duplicates the active
subtool first so the existing mesh is preserved. Scripted UI action feedback
and UI updates are suppressed during the import and reliably restored
afterward.

FBX import remains interactive in ZBrush and is rejected before host dispatch.

## Request and result

`import_to_scene` takes the shared `ImportToSceneRequest`:

```json
{
  "descriptor": {"asset_id": "golem", "variants": [{"local_path": "/abs/golem.obj", "format": "obj"}]},
  "material_mode": "as_authored",
  "extra": {}
}
```

It returns an `ImportToSceneResult` whose `imported_nodes` names the new
subtool. An import after which ZBrush reports no subtool is a failure
(`NOTHING_IMPORTED`), never an empty success. ZBrush has no scene placement,
layers or asset tags, so `placement`, `target_collection` and
`skip_existing` come back as `unsupported_feature` warnings. The import
presses only the subtool and import buttons; no ZBrush-wide setting changes.

The older flat payload (`asset_id` and `variants` at the top level) is still
accepted for one release. Send `descriptor` in new code.
