---
name: sketchup-modeling
description: >-
  Create and edit SketchUp geometry through bounded, undoable typed operations.
  Use for primitives, grouping, transforms, naming, selection, and explicit
  erasure. Use sketchup-session first to discover persistent entity IDs.
license: MIT
compatibility: "SketchUp 2021+; external sidecar Python 3.9+; meshy-dcc-core 0.2.x, 0.3.x or 0.4.x"
allowed-tools: Python
metadata:
  meshy-dcc:
    dcc: sketchup
    layer: domain
    version: "0.1.0"
    stage: modeling
    search-hint: "SketchUp create box cylinder group transform rename erase select persistent entity id"
    tags: "sketchup,modeling,geometry,transform"
    tools: tools.yaml
---

# SketchUp Modeling

All geometry mutations execute on SketchUp's UI thread inside one named undo
operation. Length inputs declare a unit; returned native bounds are identified
as inches. Entity editing uses persistent IDs from `list_entities`.
`transform_entity` rotates and scales about the entity's bounding-box centre
and can rotate or scale groups, components, faces and edges; other root
entities can only be translated.
