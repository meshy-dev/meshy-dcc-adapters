"""Unit tests for Blender interchange, export preset, and shot export skills."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from tests.conftest import load_and_call, make_mock_bpy

SKILLS_ROOT = Path(__file__).parent.parent / "src" / "meshy_dcc_blender" / "skills"
INTERCHANGE_DIR = SKILLS_ROOT / "blender-interchange"
PRESET_DIR = SKILLS_ROOT / "blender-export-preset"
SHOT_DIR = SKILLS_ROOT / "blender-shot-export"
GEOMETRY_DIR = SKILLS_ROOT / "blender-geometry"

INTERCHANGE_TOOLS = {
    "import_file",
    "import_fbx",
    "import_obj",
    "import_usd",
    "import_alembic",
    "export_gltf",
    "export_usd",
    "export_alembic",
    "batch_export",
}
PRESET_TOOLS = {"list_export_presets", "save_export_preset", "load_export_preset", "delete_export_preset"}
SHOT_TOOLS = {"get_shot_info", "export_camera"}


class FakeObjects(list):
    def get(self, name):
        return next((obj for obj in self if obj.name == name), None)

    def __contains__(self, item):
        return self.get(item) is not None if isinstance(item, str) else super().__contains__(item)


class FakeScene(dict):
    def __init__(self):
        super().__init__()
        self.frame_start = 1
        self.frame_end = 24
        self.frame_current = 1
        self.camera = None
        self.collection = MagicMock()
        self.render = MagicMock()
        self.render.fps = 24
        self.render.resolution_x = 1920
        self.render.resolution_y = 1080


class FakeVertex:
    def __init__(self, co):
        self.co = co


class FakePolygon:
    def __init__(self, vertices):
        self.vertices = vertices


class FakeMesh:
    def __init__(self):
        self.vertices = [
            FakeVertex((0.0, 0.0, 0.0)),
            FakeVertex((1.0, 0.0, 0.0)),
            FakeVertex((0.0, 1.0, 0.0)),
        ]
        self.polygons = [FakePolygon([0, 1, 2])]


class FakeObject:
    def __init__(self, name, obj_type="MESH"):
        self.name = name
        self.type = obj_type
        self.data = FakeMesh() if obj_type == "MESH" else MagicMock()
        self.location = [0.0, 0.0, 0.0]
        self.rotation_euler = [0.0, 0.0, 0.0]
        self.matrix_world = None
        self._selected = False

    def select_set(self, state):
        self._selected = bool(state)

    def select_get(self):
        return self._selected


def _collection(name, objects=(), hide_render=False, children=()):
    return SimpleNamespace(name=name, objects=objects, hide_render=hide_render, children=children)


def _layer(collection, children=(), exclude=False):
    return SimpleNamespace(collection=collection, children=list(children), exclude=exclude)


def _bpy_with_scene(objects):
    bpy = make_mock_bpy()
    bpy.data.objects = FakeObjects(objects)
    bpy.context.scene = FakeScene()
    bpy.context.view_layer.objects = FakeObjects(objects)
    bpy.context.view_layer.objects.active = None
    # Every object sits in the render-enabled scene collection by default.
    bpy.context.view_layer.layer_collection = _layer(_collection("Scene Collection", bpy.data.objects))
    return bpy


def _write_file_operator(text):
    def _operator(filepath, **_kwargs):
        Path(filepath).write_text(text, encoding="utf-8")
        return {"FINISHED"}

    return _operator


def test_interchange_preset_shot_tools_yaml_declares_modern_contracts():
    for skill_dir, expected in (
        (INTERCHANGE_DIR, INTERCHANGE_TOOLS),
        (PRESET_DIR, PRESET_TOOLS),
        (SHOT_DIR, SHOT_TOOLS),
    ):
        doc = yaml.safe_load((skill_dir / "tools.yaml").read_text(encoding="utf-8"))
        tools = {tool["name"]: tool for tool in doc["tools"]}
        assert set(tools) == expected
        for name, tool in tools.items():
            assert (skill_dir / tool["source_file"]).exists(), name
            assert tool["execution"] == "sync"
            assert tool["affinity"] == "main"
            assert isinstance(tool["timeout_hint_secs"], int)
            assert tool["input_schema"]["type"] == "object"
            assert tool["output_schema"]["properties"]["success"]["type"] == "boolean"
            assert "annotations" in tool

    geometry = yaml.safe_load((GEOMETRY_DIR / "tools.yaml").read_text(encoding="utf-8"))
    geometry_tools = {tool["name"]: tool for tool in geometry["tools"]}
    for name in ("export_fbx", "export_obj"):
        assert geometry_tools[name]["input_schema"]["type"] == "object"
        assert geometry_tools[name]["annotations"]["open_world_hint"] is True


def test_import_obj_reports_imported_objects_and_missing_file(tmp_path):
    source = tmp_path / "asset.obj"
    source.write_text("o Imported\nv 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="utf-8")
    bpy = _bpy_with_scene([])

    def import_obj(filepath, **_kwargs):
        assert filepath == str(source)
        bpy.data.objects.append(FakeObject("Imported"))
        return {"FINISHED"}

    bpy.ops.wm.obj_import.side_effect = import_obj

    result = load_and_call("blender-interchange/scripts/import_obj.py", bpy, path=str(source))

    assert result["success"] is True
    assert result["context"]["imported_object_names"] == ["Imported"]
    assert result["context"]["format"] == "obj"

    missing = load_and_call("blender-interchange/scripts/import_file.py", bpy, path=str(tmp_path / "missing.fbx"))
    assert missing["success"] is False


def test_import_alembic_reports_imported_cache_objects(tmp_path):
    source = tmp_path / "energy_fx.abc"
    source.write_bytes(b"Ogawa")
    bpy = _bpy_with_scene([])

    def alembic_import(filepath, **_kwargs):
        assert filepath == str(source)
        bpy.data.objects.append(FakeObject("EnergyFxCache"))
        return {"FINISHED"}

    bpy.ops.wm.alembic_import.side_effect = alembic_import

    result = load_and_call("blender-interchange/scripts/import_alembic.py", bpy, path=str(source))

    assert result["success"] is True
    assert result["context"]["format"] == "alembic"
    assert result["context"]["imported_object_names"] == ["EnergyFxCache"]


def test_import_file_supports_gltf(tmp_path):
    source = tmp_path / "asset.gltf"
    source.write_text("{}", encoding="utf-8")
    bpy = _bpy_with_scene([])

    def import_gltf(filepath, **_kwargs):
        assert filepath == str(source)
        bpy.data.objects.append(FakeObject("ImportedGlTF"))
        return {"FINISHED"}

    bpy.ops.import_scene.gltf.side_effect = import_gltf
    result = load_and_call("blender-interchange/scripts/import_file.py", bpy, path=str(source))

    assert result["success"] is True
    assert result["context"]["format"] == "gltf"
    assert result["context"]["imported_object_names"] == ["ImportedGlTF"]


def test_export_obj_fallback_and_gltf_batch_export(tmp_path):
    cube = FakeObject("Cube")
    bpy = _bpy_with_scene([cube])
    bpy.ops.wm.obj_export = None
    bpy.ops.export_scene.obj = None
    bpy.ops.export_scene.gltf.side_effect = _write_file_operator("gltf")

    obj_path = tmp_path / "mesh.obj"
    result = load_and_call("blender-geometry/scripts/export_obj.py", bpy, path=str(obj_path), object_names=["Cube"])
    assert result["success"] is True
    assert obj_path.read_text(encoding="utf-8").startswith("# Exported by meshy-dcc-blender")
    assert result["context"]["written_files"] == [str(obj_path)]

    preset = load_and_call(
        "blender-export-preset/scripts/save_export_preset.py",
        bpy,
        name="GameGLTF",
        format="gltf",
        options={"export_format": "GLTF_SEPARATE"},
    )
    assert preset["success"] is True

    gltf_path = tmp_path / "mesh.gltf"
    batch = load_and_call(
        "blender-interchange/scripts/batch_export.py",
        bpy,
        preset_name="GameGLTF",
        items=[{"path": str(gltf_path), "object_names": ["Cube"]}],
    )
    assert batch["success"] is True
    assert batch["context"]["written_files"] == [str(gltf_path)]
    assert gltf_path.read_text(encoding="utf-8") == "gltf"

    invalid = load_and_call(
        "blender-interchange/scripts/export_alembic.py",
        bpy,
        path=str(tmp_path / "bad.abc"),
        frame_range=[10, 1],
    )
    assert invalid["success"] is False


def test_export_preset_lifecycle():
    bpy = _bpy_with_scene([])

    saved = load_and_call(
        "blender-export-preset/scripts/save_export_preset.py",
        bpy,
        name="UsdShot",
        format="usd",
        options={"visible_objects_only": True},
    )
    assert saved["success"] is True

    listed = load_and_call("blender-export-preset/scripts/list_export_presets.py", bpy)
    assert listed["context"]["presets"] == [{"format": "usd", "name": "UsdShot", "option_count": 1}]

    loaded = load_and_call("blender-export-preset/scripts/load_export_preset.py", bpy, name="UsdShot")
    assert loaded["success"] is True
    assert loaded["context"]["normalized_options"] == {"visible_objects_only": True}

    deleted = load_and_call("blender-export-preset/scripts/delete_export_preset.py", bpy, name="UsdShot")
    assert deleted["success"] is True

    missing = load_and_call("blender-export-preset/scripts/load_export_preset.py", bpy, name="UsdShot")
    assert missing["success"] is False


def test_shot_info_and_camera_export(tmp_path):
    camera = FakeObject("Camera", "CAMERA")
    camera.data.name = "CameraData"
    camera.data.lens = 35.0
    camera.data.sensor_width = 32.0
    bpy = _bpy_with_scene([camera])
    bpy.context.scene.camera = camera

    shot = load_and_call("blender-shot-export/scripts/get_shot_info.py", bpy)
    assert shot["success"] is True
    assert shot["context"]["camera"]["camera_name"] == "Camera"
    assert shot["context"]["frame_range"] == [1, 24]

    output = tmp_path / "camera.json"
    exported = load_and_call(
        "blender-shot-export/scripts/export_camera.py",
        bpy,
        camera_name="Camera",
        path=str(output),
        frame_range=[5, 12],
    )
    assert exported["success"] is True
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["frame_range"] == [5, 12]

    invalid = load_and_call("blender-shot-export/scripts/get_shot_info.py", bpy, camera_name="Cube")
    assert invalid["success"] is False


def test_import_usd_reports_imported_objects_and_summary(tmp_path):
    """USD import should return imported objects with summary counts."""
    source = tmp_path / "scene.usda"
    source.write_text("#usda 1.0\n", encoding="utf-8")
    bpy = _bpy_with_scene([])

    def usd_import(filepath, **_kwargs):
        assert filepath == str(source)
        cube = FakeObject("UsdCube", "MESH")
        light = FakeObject("UsdLight", "LIGHT")
        bpy.data.objects.append(cube)
        bpy.data.objects.append(light)
        return {"FINISHED"}

    bpy.ops.wm.usd_import.side_effect = usd_import

    result = load_and_call(
        "blender-interchange/scripts/import_usd.py",
        bpy,
        filepath=str(source),
        scale=0.5,
        import_meshes=True,
        import_lights=True,
        import_materials=False,
        return_summary=True,
    )

    assert result["success"] is True
    assert result["context"]["imported_object_names"] == ["UsdCube", "UsdLight"]
    assert result["context"]["format"] == "usd"
    assert result["context"]["imported_count"] == 2
    assert "elapsed_ms" in result["context"]
    assert "summary" in result["context"]
    summary = result["context"]["summary"]
    assert summary["total_objects"] == 2
    assert summary["by_type"] == {"MESH": 1, "LIGHT": 1}


def test_import_usd_filters_only_unsupported_operator_options(tmp_path):
    """One unsupported Blender option must not discard the supported USD options."""
    source = tmp_path / "scene.usda"
    source.write_text("#usda 1.0\n", encoding="utf-8")
    bpy = _bpy_with_scene([])
    received = {}

    class Property:
        def __init__(self, identifier):
            self.identifier = identifier

    class UsdImportOperator:
        def get_rna_type(self):
            properties = [
                Property("rna_type"),
                Property("filepath"),
                Property("import_meshes"),
                Property("import_materials"),
                Property("import_cameras"),
                Property("import_lights"),
                Property("import_subdivision"),
                Property("import_textures_mode"),
                Property("scale"),
            ]
            return type("RnaType", (), {"properties": properties})()

        def __call__(self, **kwargs):
            received.update(kwargs)
            bpy.data.objects.append(FakeObject("UsdMesh"))
            return {"FINISHED"}

    bpy.ops.wm.usd_import = UsdImportOperator()

    result = load_and_call(
        "blender-interchange/scripts/import_usd.py",
        bpy,
        filepath=str(source),
        import_meshes=True,
        import_materials=True,
        import_cameras=True,
        import_lights=True,
        import_textures=True,
        import_subdiv=True,
        scale=0.5,
    )

    assert result["success"] is True
    assert received == {
        "filepath": str(source),
        "import_meshes": True,
        "import_materials": True,
        "import_cameras": True,
        "import_lights": True,
        "import_subdivision": True,
        "import_textures_mode": "IMPORT_PACK",
        "scale": 0.5,
    }
    assert result["context"]["warnings"] == []


def test_import_usd_reports_missing_file(tmp_path):
    """USD import should fail gracefly for missing file."""
    bpy = _bpy_with_scene([])
    missing = tmp_path / "missing.usda"
    result = load_and_call(
        "blender-interchange/scripts/import_usd.py",
        bpy,
        filepath=str(missing),
    )
    assert result["success"] is False


def test_import_usd_with_collection(tmp_path):
    """USD import should optionally place objects into a named collection."""
    source = tmp_path / "asset.usdc"
    source.write_text("#usda 1.0\n", encoding="utf-8")
    bpy = _bpy_with_scene([])

    def usd_import(filepath, **_kwargs):
        bpy.data.objects.append(FakeObject("UsdMesh"))
        return {"FINISHED"}

    bpy.ops.wm.usd_import.side_effect = usd_import

    result = load_and_call(
        "blender-interchange/scripts/import_usd.py",
        bpy,
        filepath=str(source),
        collection_name="USD_Assets",
    )
    assert result["success"] is True
    assert result["context"]["collection_name"] == "USD_Assets"


def test_import_usd_exposes_typed_options(tmp_path):
    """Ensure import_usd tool schema exposes typed USD import options."""
    import yaml

    doc = yaml.safe_load((INTERCHANGE_DIR / "tools.yaml").read_text(encoding="utf-8"))
    tool = next((t for t in doc["tools"] if t["name"] == "import_usd"), None)
    assert tool is not None, "import_usd tool must exist in tools.yaml"

    props = tool["input_schema"]["properties"]
    assert "filepath" in props
    assert "scale" in props
    assert "import_meshes" in props
    assert "import_materials" in props
    assert "import_cameras" in props
    assert "import_lights" in props
    assert "import_textures" in props
    assert "import_subdiv" in props
    assert "prim_path_mask" in props
    assert "collection_name" in props
    assert "return_summary" in props
    assert "options" in props

    required = tool["input_schema"]["required"]
    assert required == ["filepath"]

    assert tool["affinity"] == "main"
    assert tool["execution"] == "sync"


class _RnaProperty:
    def __init__(self, identifier, is_enum_flag=False):
        self.identifier = identifier
        self.is_enum_flag = is_enum_flag


class _FbxExportOperator:
    """Behaves like bpy.ops.export_scene.fbx: an enum-flag option must be a set."""

    def __init__(self):
        self.received = None

    def get_rna_type(self):
        props = [_RnaProperty("filepath"), _RnaProperty("use_selection"), _RnaProperty("bake_anim")]
        props.append(_RnaProperty("object_types", is_enum_flag=True))
        return type("RnaType", (), {"properties": props})()

    def __call__(self, **kwargs):
        if not isinstance(kwargs.get("object_types", set()), set):
            raise TypeError("FBX export: object_types expected a set, not list")
        if not isinstance(kwargs.get("bake_anim", False), bool):
            raise TypeError("FBX export: bake_anim expected True/False or 0/1")
        self.received = kwargs
        Path(kwargs["filepath"]).write_text("fbx", encoding="utf-8")
        return {"FINISHED"}


def test_export_fbx_takes_enum_flag_options_as_a_list(tmp_path):
    """S01: a JSON list for object_types made the export retry without every option."""
    bpy = _bpy_with_scene([FakeObject("Boar")])
    bpy.ops.export_scene.fbx = _FbxExportOperator()

    result = load_and_call(
        "blender-geometry/scripts/export_fbx.py",
        bpy,
        path=str(tmp_path / "boar.fbx"),
        options={"object_types": ["MESH", "ARMATURE"], "bake_anim": False},
    )

    assert result["success"] is True, result
    assert bpy.ops.export_scene.fbx.received["object_types"] == {"MESH", "ARMATURE"}
    assert bpy.ops.export_scene.fbx.received["bake_anim"] is False
    assert result["context"]["warnings"] == []


def test_export_fbx_fails_on_a_bad_option_instead_of_dropping_all(tmp_path):
    bpy = _bpy_with_scene([FakeObject("Boar")])
    bpy.ops.export_scene.fbx = _FbxExportOperator()

    result = load_and_call(
        "blender-geometry/scripts/export_fbx.py",
        bpy,
        path=str(tmp_path / "boar.fbx"),
        options={"object_types": ["MESH"], "bake_anim": "sometimes"},
    )

    assert result["success"] is False
    assert "bake_anim" in json.dumps(result)
    assert bpy.ops.export_scene.fbx.received is None


def test_import_fails_when_the_operator_is_cancelled(tmp_path):
    source = tmp_path / "asset.glb"
    source.write_bytes(b"glTF")
    bpy = _bpy_with_scene([])
    bpy.ops.import_scene.gltf.return_value = {"CANCELLED"}

    result = load_and_call("blender-interchange/scripts/import_file.py", bpy, path=str(source))

    assert result["success"] is False
    assert "did not finish" in str(result)


def test_import_that_adds_no_objects_says_so(tmp_path):
    source = tmp_path / "asset.glb"
    source.write_bytes(b"glTF")
    bpy = _bpy_with_scene([])
    bpy.ops.import_scene.gltf.return_value = {"FINISHED"}

    result = load_and_call("blender-interchange/scripts/import_file.py", bpy, path=str(source))

    assert result["context"]["imported_count"] == 0
    assert result["context"]["warnings"] == ["Import finished but added no objects"]


def test_export_fails_when_a_finished_operator_wrote_nothing(tmp_path):
    bpy = _bpy_with_scene([FakeObject("Cube")])
    bpy.ops.export_scene.gltf.return_value = {"FINISHED"}
    target = tmp_path / "empty.glb"

    result = load_and_call("blender-interchange/scripts/export_gltf.py", bpy, path=str(target))

    assert result["success"] is False
    assert "non-empty file" in str(result)

    target.write_bytes(b"")  # an empty file is no better than a missing one
    again = load_and_call("blender-interchange/scripts/export_gltf.py", bpy, path=str(target))
    assert again["success"] is False


def test_batch_export_stops_on_a_cancelled_item(tmp_path):
    bpy = _bpy_with_scene([FakeObject("Cube")])
    bpy.ops.export_scene.gltf.return_value = {"CANCELLED"}

    result = load_and_call(
        "blender-interchange/scripts/batch_export.py",
        bpy,
        items=[{"path": str(tmp_path / "a.glb"), "object_names": ["Cube"]}],
    )

    assert result["success"] is False


class _TaggableObject(FakeObject):
    """FakeObject that accepts the asset-id custom property import_to_scene writes."""

    def __init__(self, name):
        super().__init__(name)
        self.material_slots = []
        self.data = MagicMock()
        self.props = {}

    def __setitem__(self, key, value):
        self.props[key] = value


def _import_to_scene(tmp_path, new_objects, status=None, **kwargs):
    source = tmp_path / "model.glb"
    source.write_bytes(b"glTF")
    bpy = _bpy_with_scene([])

    def gltf_import(filepath, **_kwargs):
        bpy.data.objects.extend(new_objects)
        return status or {"FINISHED"}

    bpy.ops.import_scene.gltf.side_effect = gltf_import
    descriptor = {"asset_id": "demo/model", "variants": [{"local_path": str(source), "format": "glb"}]}
    return load_and_call(
        "blender-import-to-scene/scripts/import_to_scene.py",
        bpy,
        func_name="import_to_scene",
        descriptor=descriptor,
        **kwargs,
    )


def test_import_to_scene_reports_the_imported_objects(tmp_path):
    result = _import_to_scene(tmp_path, [_TaggableObject("Model")])

    assert result["success"] is True
    assert result["context"]["imported_nodes"] == ["Model"]


def test_import_to_scene_is_not_a_success_when_nothing_was_imported(tmp_path):
    result = _import_to_scene(tmp_path, [])

    assert result["success"] is False
    assert "added no objects" in str(result)


def test_import_to_scene_is_not_a_success_when_the_import_is_cancelled(tmp_path):
    result = _import_to_scene(tmp_path, [_TaggableObject("Model")], status={"CANCELLED"})

    assert result["success"] is False


def test_import_to_scene_skip_materials_clears_the_data_block_slots(tmp_path):
    obj = _TaggableObject("Model")

    result = _import_to_scene(tmp_path, [obj], material_mode="skip")

    assert result["success"] is True
    obj.data.materials.clear.assert_called_once_with()


@pytest.mark.parametrize("materials", [[], ["Clay"], ["Clay", "Glaze"]])
def test_usd_requests_and_verifies_bound_materials(tmp_path, materials):
    cube = FakeObject("Cube")
    cube.material_slots = [SimpleNamespace(material=SimpleNamespace(name=name)) for name in ("Clay", "Glaze")]
    cube.data.polygons = [SimpleNamespace(material_index=i) for i in (0, 1)]
    extra = FakeObject("Unselected")
    extra.material_slots = [SimpleNamespace(material=SimpleNamespace(name="UnselectedMaterial"))]
    bpy = _bpy_with_scene([cube, extra])
    operator = bpy.ops.wm.usd_export
    operator.get_rna_type.return_value.properties = [
        SimpleNamespace(identifier=name) for name in ("export_materials", "generate_preview_surface", "evaluation_mode")
    ]
    prims = "".join(f'def Material "{name}" {{}}\n' for name in materials)
    operator.side_effect = _write_file_operator("#usda 1.0\n" + prims)

    target = tmp_path / "scene.usd"
    result = load_and_call("blender-interchange/scripts/export_usd.py", bpy, path=str(target), object_names=["Cube"])

    assert result["success"] is bool(materials), result
    operator.assert_called_once_with(
        filepath=str(target), selected_objects_only=True, export_materials=True, generate_preview_surface=True
    )
    assert result["context"]["expected_material_count"] == 2
    assert result["context"]["exported_material_count"] == len(materials)
    if len(materials) == 1:
        assert "1 of 2" in str(result["context"]["warnings"])
        cube.data.polygons[1].material_index = 0
        result = load_and_call("blender-interchange/scripts/export_usd.py", bpy, path=str(target), object_names=["Cube"])
        assert result["context"]["expected_material_count"] == 1
        assert not result["context"]["warnings"]

    if not materials:
        cube.hide_render = True
        result = load_and_call(
            "blender-interchange/scripts/export_usd.py", bpy, path=str(target), object_names=["Cube"],
            options={"export_materials": True, "evaluation_mode": "VIEWPORT"},
        )
        assert not result["success"], result
        assert result["context"]["expected_material_count"] == 2
        cube.hide_render = False
        cube.material_slots = []
        cube.modifiers = [SimpleNamespace(show_render=True)]
        result = load_and_call("blender-interchange/scripts/export_usd.py", bpy, path=str(target), object_names=["Cube"])
        assert result["success"], result
        assert result["context"]["material_expectations_complete"] is False
        assert "Render modifiers" in str(result["context"]["warnings"])


def test_usd_material_check_follows_collection_render_visibility(tmp_path):
    def textured(name, material=None):
        obj = FakeObject(name)
        obj.material_slots = [SimpleNamespace(material=SimpleNamespace(name=material))] if material else []
        obj.data.polygons = [SimpleNamespace(material_index=0)]
        return obj

    clay, nested_clay, plain = textured("Clay", "Clay"), textured("Nested", "NestedClay"), textured("Plain")
    bpy = _bpy_with_scene([clay, nested_clay, plain])
    bpy.context.view_layer.objects = [clay, nested_clay, plain]
    render_off = _layer(_collection("RenderOff", [clay], hide_render=True), [_layer(_collection("Child", [nested_clay]))])
    render_on = _layer(_collection("RenderOn", [plain]))
    root = _layer(_collection("Scene Collection", []), [render_off, render_on])
    bpy.context.view_layer.layer_collection = root
    operator = bpy.ops.wm.usd_export
    operator.get_rna_type.return_value.properties = [
        SimpleNamespace(identifier=name) for name in ("export_materials", "generate_preview_surface", "evaluation_mode")
    ]
    operator.side_effect = _write_file_operator("#usda 1.0\n")
    target = tmp_path / "scene.usda"

    def export():
        return load_and_call("blender-interchange/scripts/export_usd.py", bpy, path=str(target))

    # Viewport-visible meshes in a render-disabled collection (and its children)
    # are not part of a default render-mode export, so zero materials is correct.
    result = export()
    assert result["success"], result
    assert result["context"].get("expected_material_count", 0) == 0

    # A second link through a render-enabled collection makes Blender export it.
    render_on.collection.objects.append(clay)
    result = export()
    assert not result["success"], result
    assert result["context"]["material_names"] == ["Clay"], result
    render_on.collection.objects.remove(clay)

    # An excluded layer collection does not enable render export.
    root.children.append(_layer(_collection("Excluded", [clay]), exclude=True))
    assert export()["success"]

    # When the layer tree cannot be read, report incomplete expectations instead
    # of failing a written file.
    bpy.context.view_layer.layer_collection = None
    result = export()
    assert result["success"], result
    assert result["context"]["material_expectations_complete"] is False
    assert result["context"]["expected_material_count"] == 0
    assert "visibility" in str(result["context"]["warnings"])


def test_usd_checks_materials_in_a_reincluded_child_collection(tmp_path):
    parent_mesh = FakeObject("ParentMesh")
    child_mesh = FakeObject("ChildMesh")
    for obj, name in [(parent_mesh, "ParentClay"), (child_mesh, "ChildClay")]:
        obj.material_slots = [SimpleNamespace(material=SimpleNamespace(name=name))]
        obj.data.polygons = [SimpleNamespace(material_index=0)]
    bpy = _bpy_with_scene([parent_mesh, child_mesh])
    bpy.context.view_layer.objects = [child_mesh]
    child = _layer(_collection("Child", [child_mesh]))
    parent = _layer(_collection("Parent", [parent_mesh]), [child], exclude=True)
    bpy.context.view_layer.layer_collection = _layer(_collection("Scene Collection"), [parent])
    operator = bpy.ops.wm.usd_export
    operator.get_rna_type.return_value.properties = [SimpleNamespace(identifier="export_materials")]
    operator.side_effect = _write_file_operator('#usda 1.0\ndef Mesh "ChildMesh" {}\n')

    result = load_and_call("blender-interchange/scripts/export_usd.py", bpy, path=str(tmp_path / "scene.usda"))

    assert not result["success"], result
    assert result["context"]["material_names"] == ["ChildClay"]
    assert result["context"]["material_expectations_complete"] is True


def test_usd_render_checks_viewport_hidden_materials_in_a_named_collection(tmp_path):
    cube = FakeObject("Cube")
    cube.hide_viewport = True
    cube.visible_get = lambda: False
    cube.material_slots = [SimpleNamespace(material=SimpleNamespace(name="Clay"))]
    cube.data.polygons = [SimpleNamespace(material_index=0)]
    bpy = _bpy_with_scene([cube])
    collection = _collection("Props", [cube])
    collection.all_objects = collection.objects
    bpy.data.collections = {collection.name: collection}
    bpy.context.view_layer.layer_collection = _layer(_collection("Scene Collection"), [_layer(collection)])
    operator = bpy.ops.wm.usd_export
    operator.get_rna_type.return_value.properties = [
        SimpleNamespace(identifier=name) for name in ("export_materials", "evaluation_mode", "collection")
    ]
    operator.side_effect = _write_file_operator('#usda 1.0\ndef Material "Clay" {}\n')

    result = load_and_call(
        "blender-interchange/scripts/export_usd.py", bpy, path=str(tmp_path / "scene.usda"),
        options={"collection": collection.name, "evaluation_mode": "RENDER"},
    )

    assert result["success"], result
    assert result["context"]["material_names"] == ["Clay"]
    assert result["context"]["exported_material_count"] == 1
    assert result["context"]["material_expectations_complete"] is True
    assert not result["context"]["warnings"]


@pytest.mark.parametrize(
    ("restriction", "outside_link", "materials"),
    [("hide_render", True, []), ("exclude", False, []), ("exclude", True, ["Clay"])],
)
def test_usd_named_collection_requires_render_paths_in_collection_and_view_layer(
    tmp_path, restriction, outside_link, materials
):
    cube = FakeObject("Cube")
    cube.hide_viewport = True
    cube.visible_get = lambda: False
    cube.material_slots = [SimpleNamespace(material=SimpleNamespace(name="Clay"))]
    cube.data.polygons = [SimpleNamespace(material_index=0)]
    bpy = _bpy_with_scene([cube])
    nested = _collection("Nested", [cube], hide_render=restriction == "hide_render")
    props = _collection("Props", children=[nested])
    props.all_objects = [cube]
    bpy.data.collections = {props.name: props}
    props_layer = _layer(props, [_layer(nested, exclude=restriction == "exclude")])
    outside = _layer(_collection("Outside", [cube] if outside_link else []))
    bpy.context.view_layer.layer_collection = _layer(_collection("Scene Collection"), [props_layer, outside])
    operator = bpy.ops.wm.usd_export
    operator.get_rna_type.return_value.properties = [
        SimpleNamespace(identifier=name) for name in ("export_materials", "evaluation_mode", "collection")
    ]
    prims = "".join(f'def Material "{name}" {{}}\n' for name in materials)
    operator.side_effect = _write_file_operator("#usda 1.0\n" + prims)

    result = load_and_call(
        "blender-interchange/scripts/export_usd.py", bpy, path=str(tmp_path / "scene.usda"),
        options={"collection": props.name, "evaluation_mode": "RENDER"},
    )

    assert result["success"], result
    assert result["context"].get("material_names", []) == materials
    assert result["context"].get("expected_material_count", 0) == len(materials)
    assert not result["context"]["warnings"]


def test_usd_selected_export_uses_the_actual_selection_for_materials(tmp_path):
    stand = FakeObject("Stand")
    clay = FakeObject("ClayCube")
    clay.material_slots = [SimpleNamespace(material=SimpleNamespace(name="Clay"))]
    clay.data.polygons = [SimpleNamespace(material_index=0)]
    clay.hide_viewport = True
    clay.select_set = MagicMock()
    bpy = _bpy_with_scene([stand, clay])
    props = _collection("Props", [stand, clay])
    props.all_objects = FakeObjects(props.objects)
    bpy.data.collections = {props.name: props}
    bpy.context.view_layer.layer_collection = _layer(_collection("Scene Collection"), [_layer(props)])
    operator = bpy.ops.wm.usd_export
    operator.get_rna_type.return_value.properties = [
        SimpleNamespace(identifier=name) for name in ("export_materials", "collection", "evaluation_mode")
    ]
    operator.side_effect = _write_file_operator('#usda 1.0\ndef Mesh "Stand" {}\n')

    result = load_and_call(
        "blender-interchange/scripts/export_usd.py", bpy, path=str(tmp_path / "selected.usda"),
        object_names=[stand.name, clay.name], options={"collection": props.name, "evaluation_mode": "RENDER"},
    )

    clay.select_set.assert_called_once_with(True)
    assert stand.select_get() and not clay.select_get()
    assert result["success"], result
    assert result["context"].get("expected_material_count", 0) == 0
    assert not result["context"]["warnings"]


@pytest.mark.parametrize("source", ["keyframe", "driver", "nla", "transform"])
def test_usd_animated_export_marks_time_dependent_render_visibility_unknown(tmp_path, source):
    clay = FakeObject("ClayCube")
    clay.material_slots = [SimpleNamespace(material=SimpleNamespace(name="Clay"))]
    clay.data.polygons = [SimpleNamespace(material_index=0)]
    clay.hide_viewport = True
    clay.hide_render = False
    curve = SimpleNamespace(data_path="location" if source == "transform" else "hide_render")
    if source == "driver":
        clay.animation_data = SimpleNamespace(drivers=[curve])
    elif source == "nla":
        strip = SimpleNamespace(action=SimpleNamespace(fcurves=[curve]))
        clay.animation_data = SimpleNamespace(nla_tracks=[SimpleNamespace(mute=False, strips=[strip])])
    else:
        clay.animation_data = SimpleNamespace(action=SimpleNamespace(fcurves=[curve]))
    bpy = _bpy_with_scene([clay])
    props = _collection("Props", [clay])
    props.all_objects = props.objects
    bpy.data.collections = {props.name: props}
    bpy.context.view_layer.layer_collection = _layer(_collection("Scene Collection"), [_layer(props)])
    operator = bpy.ops.wm.usd_export
    operator.get_rna_type.return_value.properties = [
        SimpleNamespace(identifier=name)
        for name in ("export_materials", "collection", "evaluation_mode", "export_animation")
    ]
    prims = 'def Material "Clay" {}\n' if source == "transform" else ""
    operator.side_effect = _write_file_operator("#usda 1.0\n" + prims)

    result = load_and_call(
        "blender-interchange/scripts/export_usd.py", bpy, path=str(tmp_path / "animation.usda"),
        options={"collection": props.name, "evaluation_mode": "RENDER", "export_animation": True},
    )

    assert result["success"], result
    assert result["context"]["material_expectations_complete"] is (source == "transform")
    assert result["context"]["material_names"] == (["Clay"] if source == "transform" else [])
