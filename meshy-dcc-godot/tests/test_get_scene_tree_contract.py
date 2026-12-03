"""Keep the generated scene tree schema aligned with the editor implementation."""

from pathlib import Path

import jsonschema
import pytest
import yaml

ROOT = Path(__file__).parents[1]


def test_scene_tree_schema_accepts_an_optional_project_scene_path():
    tools_file = ROOT / "src/meshy_dcc_godot/skills/godot-scene-management/tools.yaml"
    tools = yaml.safe_load(tools_file.read_text(encoding="utf-8"))["tools"]
    schema = next(tool["input_schema"] for tool in tools if tool["name"] == "get_scene_tree")
    jsonschema.validate({}, schema)
    for path in ("res://scenes/other.tscn", "res://scenes/other.scn"):
        jsonschema.validate({"scene_path": path}, schema)
    for path in ("/tmp/other.tscn", "res://scenes/other.gd", 42):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({"scene_path": path}, schema)
