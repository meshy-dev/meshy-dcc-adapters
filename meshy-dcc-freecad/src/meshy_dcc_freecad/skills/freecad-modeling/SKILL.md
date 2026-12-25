---
name: freecad-modeling
description: >-
  Build parametric FreeCAD primitives, update dimensions and placements, scale
  copy and mirror objects, perform booleans, and import or export CAD/mesh
  geometry. Use after freecad-session has created or inspected a durable FCStd
  document.
license: MIT
compatibility: "Python 3.7+; FreeCAD 1.0.x or 1.1.x (see compat_matrix.json); meshy-dcc-core 0.2.x, 0.3.x or 0.4.x"
allowed-tools: "python"
metadata:
  meshy-dcc:
    dcc: freecad
    layer: domain
    version: "0.1.0"
    tags: [freecad, cad, parametric-modeling, pipeline]
    depends: [freecad-session]
    search-hint: >-
      FreeCAD add update transform scale copy mirror primitive box cylinder
      sphere cone torus wedge helix boolean union cut intersection import export
      STEP IGES BREP STL OBJ GLB 3MF Meshy model
    tools: tools.yaml
---

# FreeCAD Modeling

Use these typed tools after creating or inspecting an `.FCStd` document with
`freecad-session`. Mutations are atomic and preserve the original document on
failure. Boolean results remain parametric and retain their operand links.

Scaling, copying and mirroring all write to a **new** object named by the
caller, because FreeCAD silently ignores a `Shape` assignment on a parametric
primitive - an in-place variant would report success while the geometry stayed
the same. A copy of a primitive keeps its parametric type; a scaled or mirrored
result becomes a plain `Part::Feature`, except that a mirror which keeps its
source stays a live `Part::Mirroring` linked to it. A copy's `translation` is
absolute for every source type, so copying without it puts the copy at the
document origin. A copy's `rotation_degrees` is absolute for a primitive; for a
shape or mesh source it composes on top of the orientation already in the copied
geometry, because a boolean result and a mesh hold their orientation in their
coordinates with no `Placement` to invert.

Geometry import supports STEP, IGES, BREP, STL, OBJ and GLB; export supports
STEP, IGES, BREP, STL, OBJ and 3MF. A GLB (the format Meshy models download in)
lands as a `Mesh::Feature` converted from metres to millimetres and from
glTF's Y-up to FreeCAD's Z-up, without materials or textures. FreeCAD joins
triangles that lie in one plane, so flat parts can end up with fewer triangles
than the file; the surface stays the same, and the reported `facets` is the
count after the import. A GLB with scaled or mirrored parts, such as a rigged
model, keeps every triangle of the file and lands in its rest pose. A GLB with points, lines, triangle strips or fans, or
with compressed geometry (Draco, meshopt, quantized positions), is refused
because FreeCAD would leave those parts out. The source file must sit inside the
allowed roots like any other input. Only the self-contained `.glb` form is accepted, not `.gltf`. Mesh export uses explicit bounded tessellation
settings. No inline Python is accepted here — the typed tools accept arguments,
never source text. The one escape hatch is `freecad-session`'s `run_script`,
which takes a **path to a script file** and runs it in a disposable FreeCAD
process; it is not a sandbox, and it does not load user workbenches, plugins, or
macros. Every 3MF export is asserted to declare the millimetre unit, because a
consumer scales the model by that declaration.
