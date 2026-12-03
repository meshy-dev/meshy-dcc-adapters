"""Driver channel isolation and validation before Blender mutations."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tests.conftest import load_and_call, make_mock_bpy


def _drive(*, value=(0.0, 0.0, 0.0), **kwargs):
    obj = MagicMock()
    obj.name = "Cube"
    obj.path_resolve.return_value = value
    obj.animation_data = None
    obj.driver_add.return_value = SimpleNamespace(driver=SimpleNamespace(expression=""))
    bpy = make_mock_bpy()
    bpy.data.objects.get.return_value = obj
    bpy.types.DriverVariable.bl_rna.properties = {
        "type": SimpleNamespace(enum_items={"SINGLE_PROP": None, "TRANSFORMS": None})
    }
    bpy.types.DriverTarget.bl_rna.properties = {"transform_type": SimpleNamespace(enum_items={"LOC_X": None})}

    args = {"object_name": "Cube", "data_path": "location", "expression": "frame / 10"}
    args.update(kwargs)
    return obj, load_and_call("blender-rigging/scripts/set_driver.py", bpy, **args)


def test_driver_adds_only_requested_vector_channel():
    obj, result = _drive(array_index=2)

    assert result["success"], result
    obj.driver_add.assert_called_once_with("location", 2)
    assert result["context"]["array_index"] == 2
    assert obj.driver_add.return_value.driver.expression == "frame / 10"

    scalar, result = _drive(data_path="rotation_mode", value="XYZ")
    assert result["success"], result
    scalar.driver_add.assert_called_once_with("rotation_mode")

    for spec, error in (
        ({"type": "UNKNOWN"}, "Invalid variable type"),
        ({"type": "TRANSFORMS", "transform_type": "UNKNOWN"}, "Invalid transform_type"),
        ({"target_data_path": chr(0xD800)}, "Invalid variable target_data_path"),
        ({"target_data_path": "name" + chr(0)}, "Invalid variable target_data_path"),
    ):
        untouched, result = _drive(array_index=2, variables=[spec])
        assert result["message"] == error
        untouched.driver_add.assert_not_called()


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({}, "array_index"),
        ({"array_index": 3}, "array_index"),
        ({"expression": "é" * 128, "array_index": 2}, "expression"),
        ({"variables": [{"name": "é" * 32}], "array_index": 2}, "variable name"),
    ],
)
def test_driver_rejects_invalid_inputs_before_adding_any_curves(arguments, error):
    obj, result = _drive(**arguments)

    assert not result["success"], result
    assert result["message"].lower().startswith(f"invalid {error}")
    obj.driver_add.assert_not_called()
