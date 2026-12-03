---
name: godot-scene-management
description: >-
  Domain skill — Return the edited scene or a saved scene hierarchy. Read a bounded .tscn file as text. Create and optionally open a new scene. Open a scene in the editor. Delete a project scene file. Instance a PackedScene below an edited-scene node. Run the main, current, or specified scene. Stop the running project. Save the edited scene, optionally to a new path.
license: MIT
compatibility: "Godot 4.4+; meshy-dcc-core 0.2.x"
allowed-tools: "python"
metadata:
  meshy-dcc:
    dcc: godot
    layer: domain
    version: "0.1.0"
    search-hint: "Godot scene-management get_scene_tree get_scene_file_content create_scene open_scene delete_scene add_scene_instance play_scene stop_scene save_scene"
    tags: "godot,scene-management,game-development"
    tools: tools.yaml
---

# Godot Scene Management

Use these editor-integrated tools after opening the target Godot project. Paths must remain under `res://`.

Omit `scene_path` to inspect the edited scene, including unsaved changes. Pass a project `.tscn` or `.scn` path to inspect its saved contents without opening it. Node paths in a saved scene snapshot are relative to its root. Godot loads the scene's dependencies as it would when opening the scene in the editor. Loading can run static initializers in dependency `@tool` scripts.
