---
name: sketchup-materials
description: >-
  List, create, edit, assign, and remove SketchUp materials through typed host
  operations. Use for color and texture look development after entity discovery;
  use sketchup-modeling for geometry changes.
license: MIT
compatibility: "SketchUp 2021+; external sidecar Python 3.9+; meshy-dcc-core 0.2.x, 0.3.x or 0.4.x"
allowed-tools: Python
metadata:
  meshy-dcc:
    dcc: sketchup
    layer: domain
    version: "0.1.1"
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
`normal_style` (`opengl` or `directx`). Any metallic or roughness value turns
that channel on. Normal and ambient occlusion mapping work only with their
texture: pass `normal_texture_path` or `ao_texture_path` (in the same call, or
on a material that already has it) with `normal_scale` or `ao_strength`; the
texture is set first and the channel turned on after it, and a scale or
strength without its texture is refused. A normal map must be 24-bit color or
deeper. `normal_style` alone sets the style and leaves normal mapping as it
is. Every value is read back before the tool succeeds. Older SketchUp has no
PBR material API: PBR values are refused there, and `list_materials` reports
`pbr.supported: false`.
