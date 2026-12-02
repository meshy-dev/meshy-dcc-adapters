---
name: sketchup-materials
description: >-
  List, create, edit, assign, and remove SketchUp materials through typed host
  operations. Use for color and texture look development after entity discovery;
  use sketchup-modeling for geometry changes.
license: MIT
compatibility: "SketchUp 2021+; external sidecar Python 3.9+; meshy-dcc-core 0.2.x"
allowed-tools: Python
metadata:
  meshy-dcc:
    dcc: sketchup
    layer: domain
    version: "0.1.0"
    stage: lookdev
    search-hint: "SketchUp materials colors textures PBR metallic roughness normal ambient occlusion assign front back face remove"
    tags: "sketchup,materials,lookdev,textures"
    tools: tools.yaml
---

# SketchUp Materials

Texture paths must be absolute existing image files. Removing a material is
refused while any model or component-definition entity still uses it.

On SketchUp 2025 and newer, `create_material` and `update_material` also take
the metallic-roughness PBR channels: `metallic_factor`, `roughness_factor`,
`normal_scale`, `ao_strength`, the matching `*_texture_path` images and
`normal_style` (`opengl` or `directx`). Setting any value of a channel turns
that channel on, and every value is read back before the tool succeeds. Older
SketchUp has no PBR material API: PBR values are refused there, and
`list_materials` reports `pbr.supported: false`.
