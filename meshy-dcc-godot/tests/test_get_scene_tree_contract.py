"""Keep the generated scene tree schema aligned with the editor implementation."""

from pathlib import Path

import jsonschema
import pytest
import yaml

from meshy_dcc_godot import capability_dispatch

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


def test_scene_tree_refuses_a_legacy_reply_even_when_the_active_path_matches(monkeypatch):
    active_scene = {"scene_path": "res://active.tscn", "root": {"name": "Unsaved"}}
    monkeypatch.setattr(capability_dispatch, "call_host", lambda *_: active_scene)

    edited = capability_dispatch.dispatch("get_scene_tree", {})
    assert edited["success"] is True
    assert edited["context"]["root"]["name"] == "Unsaved"

    params = {"scene_path": active_scene["scene_path"]}
    saved = capability_dispatch.dispatch("get_scene_tree", params)
    assert saved["success"] is False
    assert saved["error"] == "unsupported_scene_path"

    monkeypatch.setattr(
        capability_dispatch,
        "call_host",
        lambda *_: {**active_scene, "source": "file", "root": {"name": "Saved"}},
    )
    saved = capability_dispatch.dispatch("get_scene_tree", params)
    assert saved["success"] is True
    assert saved["context"]["root"]["name"] == "Saved"
