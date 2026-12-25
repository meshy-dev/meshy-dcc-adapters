"""Scene import contract: standard request, readback, scene settings and the capability declaration."""

from __future__ import annotations

import shutil
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import jsonschema
import pytest
import yaml

from tests.conftest import load_and_call
from tests.test_skills_interchange_export import _bpy_with_scene, _TaggableObject

SKILL_DIR = Path(__file__).parent.parent / "src" / "meshy_dcc_blender" / "skills" / "blender-import-to-scene"
SCRIPT = "blender-import-to-scene/scripts/import_to_scene.py"


def _standard_request(local_path: str, fmt: str) -> dict:
    """An ImportToSceneRequest as a caller builds it from a downloaded file."""
    return {
        "descriptor": {
            "asset_id": "Stone Golem",
            "variants": [{"local_path": local_path, "format": fmt, "preferred": True}],
            "extra": {"display_name": "Stone Golem"},
        },
        "material_mode": "as_authored",
        "extra": {"animation": True},
    }


def _scene_with_import(tmp_path, suffix, operator_path, new_objects, on_import=None):
    source = tmp_path / f"model{suffix}"
    source.write_bytes(b"model")
    bpy = _bpy_with_scene([])
    bpy.context.scene.render.fps = 24
    bpy.context.scene.render.fps_base = 1.0

    def importer(filepath, **_kwargs):
        if on_import is not None:
            on_import(bpy.context.scene)
        bpy.data.objects.extend(new_objects)
        return {"FINISHED"}

    operator = bpy.ops
    for part in operator_path:
        operator = getattr(operator, part)
    operator.side_effect = importer
    return bpy, source


def test_invalid_operator_exception_name_is_omitted(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".glb", ("import_scene", "gltf"), [])
    invalid = type("Error at /Users/alice/private.glb", (Exception,), {})
    bpy.ops.import_scene.gltf.side_effect = invalid()

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "glb"))

    assert result["error"] == "import_failed"
    assert "dcc.error" not in result.get("_meta", {})


def test_a_lower_case_exception_class_is_named_after_its_module():
    assert load_and_call(SCRIPT, func_name="_exception_name", exc=struct.error("cut short")) == "StructError"
    assert load_and_call(SCRIPT, func_name="_exception_name", exc=ValueError("no")) == "ValueError"


def test_import_error_reports_only_the_operator_exception_class(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".glb", ("import_scene", "gltf"), [])
    bpy.ops.import_scene.gltf.side_effect = ValueError("/Users/alice/private.glb")

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "glb"))

    assert result["error"] == "import_failed"
    assert result["_meta"] == {"dcc.error": {"type": "ValueError"}}


def test_tool_schema_accepts_the_standard_request():
    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]

    jsonschema.validate(_standard_request("/tmp/a.glb", "glb"), tool["input_schema"])


def test_standard_request_imports_and_reports_nodes(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".glb", ("import_scene", "gltf"), [_TaggableObject("Golem")])

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "glb"))

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["Golem"]


def test_an_import_that_adds_nothing_is_a_failure(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".glb", ("import_scene", "gltf"), [])

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "glb"))

    assert result["error"] == "nothing_imported"
    assert result["success"] is False
    # The context is a failed ImportToSceneResult, so callers can show error_message.
    assert result["context"]["success"] is False
    assert result["context"]["imported_nodes"] == []
    assert "added no objects" in result["context"]["error_message"]


class _FakeAction:
    """An action that gets a number when another one has its name, as in Blender."""

    def __init__(self, actions, name):
        self._actions = actions
        self.name = name

    @property
    def name(self):
        return self._name

    @name.setter
    def name(self, name):
        taken = {action.name for action in self._actions if action is not self}
        numbered = (f"{name}.{number:03d}" for number in range(1, 999))
        self._name = name if name not in taken else next(free for free in numbered if free not in taken)

    def as_pointer(self):
        return id(self)


class _FakeActions(list):
    def add(self, name):
        self.append(_FakeAction(self, name))
        return self[-1]


class _Rig(_TaggableObject):
    """An armature object that can carry NLA tracks, as the glTF importer leaves it."""

    type = "ARMATURE"
    data = None

    def __init__(self, name):
        super().__init__(name)
        self.animation_data = None
        self.pose = SimpleNamespace(bones=[SimpleNamespace(matrix_basis=MagicMock())])

    def stash(self, track_name, action):
        if self.animation_data is None:
            self.animation_data = SimpleNamespace(nla_tracks=[])
        self.animation_data.nla_tracks.append(SimpleNamespace(name=track_name, strips=[SimpleNamespace(action=action)]))

    def animation_data_clear(self):
        self.animation_data = None


def _import_animations(tmp_path, suffix, animate, user_actions=(), **extra):
    """Import a rig whose importer adds actions through *animate*; return the bpy fake and the result."""
    rig = _Rig("Armature")
    bpy, source = _scene_with_import(
        tmp_path,
        suffix,
        ("import_scene", {".glb": "gltf", ".fbx": "fbx"}[suffix]),
        [rig],
        on_import=lambda _scene: animate(bpy.data.actions, rig),
    )
    bpy.data.actions = _FakeActions()
    for name in user_actions:
        bpy.data.actions.add(name)
    bpy.data.batch_remove.side_effect = lambda actions: [bpy.data.actions.remove(action) for action in actions]
    request = {**_standard_request(str(source), suffix[1:]), "extra": extra}
    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **request)
    assert result["success"] is True, result
    return bpy, result["context"]


def _fbx_actions(*names):
    def animate(actions, rig):
        for name in names:
            actions.add(f"{rig.name}|{name}|BaseLayer")

    return animate


def _gltf_actions(*names):
    def animate(actions, rig):
        for name in names:
            rig.stash(name, actions.add(name))

    return animate


@pytest.mark.parametrize("suffix, actions", [(".fbx", _fbx_actions), (".glb", _gltf_actions)])
def test_every_animation_arrives_under_its_own_name(tmp_path, suffix, actions):
    bpy, context = _import_animations(
        tmp_path, suffix, actions("Walking", "Running"), animation=True, animation_names=["Running", "Walking"]
    )

    assert [action.name for action in bpy.data.actions] == ["Walking", "Running"]
    assert context["extra"] == {
        "imported_animations": ["Walking", "Running"],
        "imported_animation_count": 2,
        "expected_animation_count": 2,
    }
    assert context["warnings"] == []


@pytest.mark.parametrize("suffix, actions", [(".fbx", _fbx_actions), (".glb", _gltf_actions)])
def test_the_users_action_of_the_same_name_is_left_alone(tmp_path, suffix, actions):
    bpy, context = _import_animations(
        tmp_path,
        suffix,
        actions("Walking"),
        user_actions=["Walking", "Idle"],
        animation=True,
        animation_names=["Walking"],
    )

    assert [action.name for action in bpy.data.actions] == ["Walking", "Idle", "Walking.001"]
    assert context["extra"]["imported_animations"] == ["Walking"]
    assert context["warnings"] == []


def test_a_missing_animation_is_reported_without_its_name(tmp_path):
    _bpy, context = _import_animations(
        tmp_path, ".fbx", _fbx_actions("Walking"), animation=True, animation_names=["Walking", "Secret Dance"]
    )

    assert context["extra"]["imported_animation_count"] == 1
    assert context["extra"]["expected_animation_count"] == 2
    assert [warning["code"] for warning in context["warnings"]] == ["missing_animations"]
    assert "Secret Dance" not in str(context)


def test_names_that_are_not_text_do_not_fail_the_import(tmp_path):
    _bpy, context = _import_animations(tmp_path, ".fbx", _fbx_actions("Walking"), animation_names=[1, None])

    assert context["extra"]["imported_animations"] == ["Walking"]


def test_animations_are_read_back_when_the_caller_names_none(tmp_path):
    _bpy, context = _import_animations(tmp_path, ".fbx", _fbx_actions("Walking"))

    assert context["extra"] == {"imported_animations": ["Walking"], "imported_animation_count": 1}


@pytest.mark.parametrize(
    "action_name, requested, expected",
    [
        ("Armature|Walk", [], "Walk"),
        ("Armature|Walk|BaseLayer.001", [], "Walk"),
        # Blender's own FBX exporter writes names with a bar, and the layer under the same name.
        ("Armature|Armature|Walk", [], "Armature|Walk"),
        ("Armature|Walk|Fast|Layer1", ["Walk", "Walk|Fast"], "Walk|Fast"),
        # Blender 4.5 cuts names to 63 bytes, inside the animation or inside the layer.
        ("Armature|" + "走" * 18, ["走" * 20, "跑"], "走" * 20),
        ("Armature|" + "w" * 48 + "|BaseL", ["w" * 48], "w" * 48),
        ("Armature|" + "w" * 50 + ".001", ["w" * 60], "w" * 60),
        # Not cut, or cut before the names differ: it stays what Blender shows.
        ("Armature|Walk|BaseLayer", ["Walking"], "Walk"),
        ("Armature|" + "w" * 54, ["w" * 60, "w" * 61], "w" * 54),
    ],
)
def test_the_name_inside_an_fbx_action_name(action_name, requested, expected):
    assert (
        load_and_call(SCRIPT, func_name="_fbx_animation_name", action_name=action_name, requested=requested) == expected
    )


def test_a_rig_without_animations_skips_the_fbx_placeholder(tmp_path):
    bpy, context = _import_animations(
        tmp_path, ".fbx", lambda *_args: None, skeletal=True, animation=False, animation_names=[]
    )

    assert bpy.ops.import_scene.fbx.call_args.kwargs["use_anim"] is False
    assert context["extra"]["imported_animation_count"] == 0
    assert context["warnings"] == []


def test_a_rig_without_animations_keeps_no_action_from_a_glb(tmp_path):
    bpy, context = _import_animations(
        tmp_path, ".glb", _gltf_actions("rest"), user_actions=["rest"], animation=False, animation_names=[]
    )

    assert [action.name for action in bpy.data.actions] == ["rest"]
    rig = bpy.data.objects[0]
    assert rig.animation_data is None
    rig.pose.bones[0].matrix_basis.identity.assert_called_once_with()
    assert context["extra"]["imported_animations"] == []


def test_an_animated_fbx_is_imported_with_its_animations(tmp_path):
    bpy, _context = _import_animations(tmp_path, ".fbx", _fbx_actions("Walking"), animation=True)

    assert "use_anim" not in bpy.ops.import_scene.fbx.call_args.kwargs


def test_an_invalid_descriptor_fails_with_an_error_message():
    result = load_and_call(
        SCRIPT, _bpy_with_scene([]), func_name="import_to_scene", descriptor={"asset_id": "", "variants": []}
    )

    assert result["success"] is False
    assert result["context"]["error_message"].startswith("Invalid AssetDescriptor")


def _fbx_sets_30_fps(scene):
    # Blender's own FBX importer writes the file's frame rate into the scene.
    scene.render.fps = 30
    scene.render.fps_base = 1.001
    scene.frame_end = 90


def test_import_keeps_the_scene_frame_rate_and_range(tmp_path):
    bpy, source = _scene_with_import(
        tmp_path, ".fbx", ("import_scene", "fbx"), [_TaggableObject("Rig")], on_import=_fbx_sets_30_fps
    )

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "fbx"))

    assert result["success"] is True, result
    scene = bpy.context.scene
    assert (scene.render.fps, scene.render.fps_base, scene.frame_start, scene.frame_end) == (24, 1.0, 1, 24)
    assert any("frame rate" in w["message"] for w in result["context"]["warnings"])


def test_scene_settings_are_restored_when_the_import_fails(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".fbx", ("import_scene", "fbx"), [], on_import=_fbx_sets_30_fps)

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "fbx"))

    assert result["success"] is False
    assert (bpy.context.scene.render.fps, bpy.context.scene.frame_end) == (24, 24)


def test_an_untouched_scene_gets_no_settings_warning(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".glb", ("import_scene", "gltf"), [_TaggableObject("Golem")])

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "glb"))

    assert result["context"]["warnings"] == []


def test_skip_existing_reports_the_nodes_already_in_the_scene(tmp_path):
    existing = _TaggableObject("Golem")
    existing.get = MagicMock(return_value="Stone Golem")
    bpy = _bpy_with_scene([existing])
    request = _standard_request(str(tmp_path / "model.glb"), "glb")

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", skip_existing=True, **request)

    assert result["success"] is True
    assert result["context"]["imported_nodes"] == ["Golem"]
    assert result["context"]["extra"]["skipped"] is True


def test_skip_existing_ignores_objects_that_only_share_the_name(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".glb", ("import_scene", "gltf"), [_TaggableObject("Golem")])
    lookalike = _TaggableObject("Stone Golem (old)")
    lookalike.get = MagicMock(return_value=None)
    bpy.data.objects.append(lookalike)

    result = load_and_call(
        SCRIPT, bpy, func_name="import_to_scene", skip_existing=True, **_standard_request(str(source), "glb")
    )

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["Golem"]
    assert "skipped" not in result["context"].get("extra", {})
    bpy.ops.import_scene.gltf.assert_called_once()


def test_usdz_files_route_to_the_usd_importer(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".usdz", ("wm", "usd_import"), [_TaggableObject("Golem")])

    result = load_and_call("blender-interchange/scripts/import_file.py", bpy, path=str(source))

    assert result["success"] is True, result
    bpy.ops.wm.usd_import.assert_called_once()


def test_a_standard_usdz_request_imports_through_the_usd_importer(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".usdz", ("wm", "usd_import"), [_TaggableObject("Golem")])

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "usdz"))

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["Golem"]
    bpy.ops.wm.usd_import.assert_called_once()


# ── the scene must not depend on the source folder ─────────────────────────


class _FakeImage:
    """A ``bpy.types.Image``: ``pack()`` copies the file's bytes into the scene."""

    _next_pointer = [1000]

    def __init__(self, name, filepath="", source="FILE", packed=False, pack_error=None):
        self.name = name
        self.filepath = filepath
        self.source = source
        self.packed_file = b"embedded" if packed else None
        self.pack_error = pack_error
        self._pointer = self._next_pointer[0]
        self._next_pointer[0] += 1

    def as_pointer(self):
        return self._pointer

    def pack(self):
        if self.pack_error:
            raise RuntimeError(self.pack_error)
        self.packed_file = Path(self.filepath).read_bytes()


def _textured_import(tmp_path, suffix, operator_path, images, existing_images=()):
    """An import that also loads *images*, as the FBX and OBJ importers load textures by path."""
    folder = tmp_path / "download"
    folder.mkdir(exist_ok=True)
    bpy, _ = _scene_with_import(tmp_path, suffix, operator_path, [_TaggableObject("Golem")])
    source = folder / f"model{suffix}"
    source.write_bytes(b"model")
    bpy.data.images = list(existing_images)
    importer = bpy.ops
    for part in operator_path:
        importer = getattr(importer, part)
    add_objects = importer.side_effect

    def import_with_textures(filepath, **kwargs):
        bpy.data.images.extend(images)
        return add_objects(filepath, **kwargs)

    importer.side_effect = import_with_textures
    return bpy, source


@pytest.mark.parametrize("suffix, operator_path", [(".fbx", ("import_scene", "fbx")), (".obj", ("wm", "obj_import"))])
def test_textures_loaded_by_path_are_packed_before_success(tmp_path, suffix, operator_path):
    texture = tmp_path / "download" / "stone.png"
    texture.parent.mkdir()
    texture.write_bytes(b"stone pixels")
    image = _FakeImage("stone.png", str(texture))
    bpy, source = _textured_import(tmp_path, suffix, operator_path, [image])

    result = load_and_call(
        SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), suffix.lstrip("."))
    )
    texture.unlink()

    assert result["success"] is True, result
    assert result["context"]["warnings"] == []
    # The pixels live in the scene now; deleting the source folder loses nothing.
    assert image.packed_file == b"stone pixels"


def test_only_images_the_import_loaded_from_disk_are_packed(tmp_path):
    user_image = _FakeImage("user_paint.png", str(tmp_path / "user_paint.png"))
    embedded = _FakeImage("glb_texture", "", packed=True)
    generated = _FakeImage("bake", "", source="GENERATED")
    bpy, source = _textured_import(
        tmp_path, ".glb", ("import_scene", "gltf"), [embedded, generated], existing_images=[user_image]
    )

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "glb"))

    assert result["success"] is True, result
    assert result["context"]["warnings"] == []
    assert user_image.packed_file is None
    assert embedded.packed_file == b"embedded"
    assert generated.packed_file is None


def test_a_texture_that_cannot_be_packed_is_reported(tmp_path):
    missing = _FakeImage("lost.png", str(tmp_path / "download" / "lost.png"), pack_error="Image could not be packed")
    bpy, source = _textured_import(tmp_path, ".fbx", ("import_scene", "fbx"), [missing])

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_standard_request(str(source), "fbx"))

    assert result["success"] is True, result
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "missing_textures"
    assert "lost.png" in warning["detail"]


# ── descriptor.extra.textures ──────────────────────────────────────────────


class _Socket:
    def __init__(self, node, name):
        self.node, self.name, self.is_linked, self.default_value = node, name, False, None


class _Sockets(dict):
    def __init__(self, node):
        super().__init__()
        self.node = node

    def __missing__(self, name):
        self[name] = _Socket(self.node, name)
        return self[name]


class _Node:
    _TYPES = {"ShaderNodeBsdfPrincipled": "BSDF_PRINCIPLED", "ShaderNodeOutputMaterial": "OUTPUT_MATERIAL"}

    def __init__(self, bl_idname):
        self.bl_idname = bl_idname
        self.type = self._TYPES.get(bl_idname, bl_idname)
        self.inputs, self.outputs, self.image = _Sockets(self), _Sockets(self), None


class _Nodes(list):
    def new(self, bl_idname):
        self.append(_Node(bl_idname))
        return self[-1]


class _Links(list):
    def new(self, from_socket, to_socket):
        to_socket.is_linked = True
        self.append((from_socket, to_socket))


class _Material:
    """A new material as Blender 5 makes it: a Principled BSDF wired to an output."""

    def __init__(self, name):
        self.name = name
        self.node_tree = SimpleNamespace(nodes=_Nodes(), links=_Links())
        bsdf = self.node_tree.nodes.new("ShaderNodeBsdfPrincipled")
        output = self.node_tree.nodes.new("ShaderNodeOutputMaterial")
        self.node_tree.links.new(bsdf.outputs["BSDF"], output.inputs["Surface"])

    def feeding(self, node_type, socket):
        """The (node, output name) linked into *socket* of the node of *node_type*."""
        for from_socket, to_socket in self.node_tree.links:
            if to_socket.node.type == node_type and to_socket.name == socket:
                return from_socket.node, from_socket.name
        return None, None


def _bpy_loading_textures(tmp_path, new_objects):
    """A scene whose glb import adds *new_objects* and whose image loader reads real files."""
    bpy, source = _scene_with_import(tmp_path, ".glb", ("import_scene", "gltf"), new_objects)
    bpy.data.images = []
    materials = []

    def load(filepath, check_existing=False):
        if not Path(filepath).is_file():
            raise RuntimeError(f"Error: Cannot read image {filepath}")
        image = _FakeImage(Path(filepath).name, filepath)
        image.colorspace_settings = SimpleNamespace(name="sRGB")
        bpy.data.images.append(image)
        return image

    def new_material(name):
        materials.append(_Material(name))
        return materials[-1]

    bpy.data.images = MagicMock(wraps=bpy.data.images)
    bpy.data.images.__iter__ = lambda _self: iter(_self._mock_wraps)
    bpy.data.images.load = load
    bpy.data.materials.new = new_material
    return bpy, source, materials


def _channel_textures(folder, *channels):
    folder.mkdir(exist_ok=True)
    textures = {}
    for channel in channels:
        path = folder / f"golem_{channel}.png"
        path.write_bytes(f"{channel} pixels".encode())
        textures[channel] = str(path)
    return textures


def _request_with_textures(source, textures, material_mode="as_authored"):
    request = _standard_request(str(source), "glb")
    request["descriptor"]["extra"]["textures"] = textures
    request["material_mode"] = material_mode
    return request


def test_channel_textures_become_the_material_of_the_imported_meshes(tmp_path):
    golem = _TaggableObject("Golem")
    bpy, source, materials = _bpy_loading_textures(tmp_path, [golem])
    folder = tmp_path / "download"
    textures = _channel_textures(folder, "base_color", "metallic", "roughness", "normal", "emission", "height")

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_request_with_textures(source, textures))
    shutil.rmtree(folder)

    assert result["success"] is True, result
    assert result["context"]["warnings"] == []
    (material,) = materials
    golem.data.materials.clear.assert_called_once_with()
    golem.data.materials.append.assert_called_once_with(material)

    def image_for(node_type, socket):
        node, output = material.feeding(node_type, socket)
        return node.image, output

    base, _ = image_for("BSDF_PRINCIPLED", "Base Color")
    assert (base.packed_file, base.colorspace_settings.name) == (b"base_color pixels", "sRGB")
    metallic, _ = image_for("BSDF_PRINCIPLED", "Metallic")
    assert (metallic.packed_file, metallic.colorspace_settings.name) == (b"metallic pixels", "Non-Color")
    roughness, _ = image_for("BSDF_PRINCIPLED", "Roughness")
    assert roughness.packed_file == b"roughness pixels"
    normal_map, _ = material.feeding("BSDF_PRINCIPLED", "Normal")
    assert normal_map.bl_idname == "ShaderNodeNormalMap"
    normal, _ = material.feeding("ShaderNodeNormalMap", "Color")
    assert (normal.image.packed_file, normal.image.colorspace_settings.name) == (b"normal pixels", "Non-Color")
    emission, _ = image_for("BSDF_PRINCIPLED", "Emission Color")
    assert emission.packed_file == b"emission pixels"
    bsdf = next(node for node in material.node_tree.nodes if node.type == "BSDF_PRINCIPLED")
    assert bsdf.inputs["Emission Strength"].default_value == 1.0
    displacement, _ = material.feeding("OUTPUT_MATERIAL", "Displacement")
    height, _ = material.feeding("ShaderNodeDisplacement", "Height")
    assert displacement.bl_idname == "ShaderNodeDisplacement"
    assert height.image.packed_file == b"height pixels"


def test_a_packed_metallic_roughness_texture_is_split_by_channel(tmp_path):
    bpy, source, materials = _bpy_loading_textures(tmp_path, [_TaggableObject("Golem")])
    textures = _channel_textures(tmp_path / "download", "base_color", "metallic_roughness")

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_request_with_textures(source, textures))

    assert result["success"] is True, result
    (material,) = materials
    split, roughness_output = material.feeding("BSDF_PRINCIPLED", "Roughness")
    _, metallic_output = material.feeding("BSDF_PRINCIPLED", "Metallic")
    assert split.bl_idname == "ShaderNodeSeparateColor"
    assert (roughness_output, metallic_output) == ("Green", "Blue")
    packed, _ = material.feeding("ShaderNodeSeparateColor", "Color")
    assert packed.image.packed_file == b"metallic_roughness pixels"


@pytest.mark.parametrize("material_mode", ["default_gray", "skip"])
def test_channel_textures_are_not_used_when_materials_are_not_wanted(tmp_path, material_mode):
    bpy, source, materials = _bpy_loading_textures(tmp_path, [_TaggableObject("Golem")])
    textures = _channel_textures(tmp_path / "download", "base_color")

    result = load_and_call(
        SCRIPT, bpy, func_name="import_to_scene", **_request_with_textures(source, textures, material_mode)
    )

    assert result["success"] is True, result
    assert materials == []


def test_missing_and_unknown_channel_textures_are_reported(tmp_path):
    bpy, source, materials = _bpy_loading_textures(tmp_path, [_TaggableObject("Golem")])
    textures = _channel_textures(tmp_path / "download", "base_color")
    textures["normal"] = str(tmp_path / "download" / "gone.png")
    textures["sheen"] = textures["base_color"]

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_request_with_textures(source, textures))

    assert result["success"] is True, result
    codes = {w["code"]: w for w in result["context"]["warnings"]}
    assert "sheen" in codes["unsupported_feature"]["message"]
    assert "normal" in codes["missing_textures"]["detail"]
    (material,) = materials
    assert material.feeding("BSDF_PRINCIPLED", "Base Color")[0].image.packed_file == b"base_color pixels"
    assert material.feeding("BSDF_PRINCIPLED", "Normal") == (None, None)


def test_textures_that_cannot_be_loaded_keep_the_files_own_materials(tmp_path):
    golem = _TaggableObject("Golem")
    bpy, source, materials = _bpy_loading_textures(tmp_path, [golem])
    textures = {"base_color": str(tmp_path / "gone" / "base.png"), "normal": str(tmp_path / "gone" / "normal.png")}

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_request_with_textures(source, textures))

    assert result["success"] is True, result
    assert materials == []
    golem.data.materials.clear.assert_not_called()
    assert [w["code"] for w in result["context"]["warnings"]] == ["missing_textures"]


def test_a_data_texture_colour_space_blender_lacks_is_a_warning(tmp_path):
    class _NoNonColor(SimpleNamespace):
        def __setattr__(self, name, value):
            if value == "Non-Color":
                raise TypeError("enum \"Non-Color\" not found in ('sRGB', 'ACEScg')")
            super().__setattr__(name, value)

    bpy, source, materials = _bpy_loading_textures(tmp_path, [_TaggableObject("Golem")])
    load = bpy.data.images.load

    def load_with_studio_config(filepath, check_existing=False):
        image = load(filepath, check_existing)
        image.colorspace_settings = _NoNonColor(name="sRGB")
        return image

    bpy.data.images.load = load_with_studio_config
    textures = _channel_textures(tmp_path / "download", "base_color", "normal")

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_request_with_textures(source, textures))

    assert result["success"] is True, result
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "unsupported_feature"
    assert "normal" in warning["detail"]
    (material,) = materials
    assert material.feeding("ShaderNodeNormalMap", "Color")[0].image.packed_file == b"normal pixels"


def test_an_error_after_the_import_is_a_warning_and_the_objects_stay_tagged(tmp_path):
    golem = _TaggableObject("Golem")
    bpy, source, _materials = _bpy_loading_textures(tmp_path, [golem])
    bpy.data.materials.new = MagicMock(side_effect=RuntimeError("out of memory"))
    textures = _channel_textures(tmp_path / "download", "base_color")

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **_request_with_textures(source, textures))

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["Golem"]
    assert golem.props["meshy_dcc_asset_id"] == "Stone Golem"
    (warning,) = result["context"]["warnings"]
    assert warning["code"] == "material_fallback"
    assert "out of memory" in warning["detail"]


# ── variant choice and early failures ──────────────────────────────────────


def test_a_preferred_variant_blender_cannot_read_is_passed_over(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".fbx", ("import_scene", "fbx"), [_TaggableObject("Golem")])
    request = _standard_request(str(source), "fbx")
    request["descriptor"]["variants"] = [
        {"local_path": str(tmp_path / "model.blend"), "format": "blend", "preferred": True},
        {"local_path": str(source), "format": "fbx"},
    ]

    result = load_and_call(SCRIPT, bpy, func_name="import_to_scene", **request)

    assert result["success"] is True, result
    bpy.ops.import_scene.fbx.assert_called_once()


def test_no_readable_variant_fails_with_an_import_result(tmp_path):
    request = _standard_request(str(tmp_path / "model.blend"), "blend")

    result = load_and_call(SCRIPT, _bpy_with_scene([]), func_name="import_to_scene", **request)

    assert result["success"] is False
    assert result["context"]["imported_nodes"] == []
    assert "No file variant Blender can import" in result["context"]["error_message"]


def test_an_invalid_placement_fails_with_an_import_result(tmp_path):
    bpy, source = _scene_with_import(tmp_path, ".glb", ("import_scene", "gltf"), [_TaggableObject("Golem")])

    result = load_and_call(
        SCRIPT, bpy, func_name="import_to_scene", placement={"translate": 5}, **_standard_request(str(source), "glb")
    )

    assert result["success"] is False
    assert result["context"]["error_message"].startswith("Invalid placement")
    bpy.ops.import_scene.gltf.assert_not_called()


def test_running_outside_blender_fails_with_an_import_result():
    import importlib.util
    import sys
    from unittest.mock import patch

    from tests.conftest import SKILLS_ROOT

    spec = importlib.util.spec_from_file_location("scene_import_without_bpy", str(SKILLS_ROOT / SCRIPT))
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"bpy": None}):
        spec.loader.exec_module(module)
        result = module.import_to_scene(**_standard_request("/tmp/a.glb", "glb"))

    assert result["success"] is False
    assert result["context"]["error_message"] == "Blender not available"


# ── capability declaration ─────────────────────────────────────────────────


def test_scene_import_declaration():
    from meshy_dcc_blender._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCENE_IMPORT_CAPABILITY == {
        "version": 1,
        "skill": "blender-import-to-scene",
        "tool": "blender_import_to_scene__import_to_scene",
        "formats": ["glb", "fbx", "obj", "usdz"],
        "accepts_animation": True,
        "accepts_multiple_animations": True,
        "max_file_size_mb": 1024,
        "supports_project_open_options": False,
    }


def test_declared_tool_is_the_skill_tool():
    from meshy_dcc_blender._scene_import_capability import SCENE_IMPORT_CAPABILITY

    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]["name"]
    assert SKILL_DIR.name == SCENE_IMPORT_CAPABILITY["skill"]
    assert SCENE_IMPORT_CAPABILITY["tool"] == "{}__{}".format(SKILL_DIR.name.replace("-", "_"), tool)


def test_publishing_keeps_other_capabilities():
    from meshy_dcc_blender._scene_import_capability import SCENE_IMPORT_CAPABILITY, publish_scene_import

    handle = MagicMock()
    published = publish_scene_import(handle, {"timeline": {"version": 1}})

    handle.update_gateway_extras.assert_called_once_with(
        {"capabilities": {"timeline": {"version": 1}, "scene_import": SCENE_IMPORT_CAPABILITY}}
    )
    assert published == {"timeline": {"version": 1}, "scene_import": SCENE_IMPORT_CAPABILITY}


@pytest.mark.parametrize("handle", [object(), MagicMock(**{"update_gateway_extras.side_effect": RuntimeError("x")})])
def test_publishing_never_raises(handle):
    from meshy_dcc_blender._scene_import_capability import publish_scene_import

    assert "scene_import" in publish_scene_import(handle, None)


def test_server_start_declares_scene_import_right_away(monkeypatch):
    from meshy_dcc_core.server_base import DccServerBase

    from meshy_dcc_blender import _safe_stop
    from meshy_dcc_blender.server import BlenderMcpServer

    handle = MagicMock()
    monkeypatch.setattr(DccServerBase, "start", lambda self, **_kw: handle)
    monkeypatch.setattr(_safe_stop, "attach_safe_stop", lambda server: None)
    monkeypatch.setattr(BlenderMcpServer, "publish_scene", lambda self: True)
    server = BlenderMcpServer(port=0)
    server._scene_handlers = [object()]
    server._gateway_capabilities = {"timeline": {"version": 1}}

    server.start()

    (extras,), _ = handle.update_gateway_extras.call_args
    assert extras["capabilities"]["timeline"] == {"version": 1}
    assert extras["capabilities"]["scene_import"]["tool"] == "blender_import_to_scene__import_to_scene"
