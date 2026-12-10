"""Scene import through unreal_assets__import_asset, against a stand-in for the editor."""

from __future__ import annotations

import importlib
import json
import struct
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import jsonschema
import pytest
import yaml

from meshy_dcc_unreal import _scene_import_capability as capability
from meshy_dcc_unreal import scene_import

SKILLS = Path(__file__).resolve().parents[1] / "src" / "meshy_dcc_unreal" / "skills"


class FakeEditor:
    """Records what the import asks of the editor; assets live in memory like saved packages."""

    def __init__(self, level="/Game/Maps/Main", labels=(), mesh_kind="StaticMesh"):
        self.level = level
        self.labels = list(labels)
        self.folders = {}
        self.imports = []
        self.deleted = []
        self.materials = []
        self.assigned = []
        self.spawned = []
        self.saved = []
        self.mesh_kind = mesh_kind
        self.skeletal_meshes = True
        self.fail_spawn = None
        self.fail_material = None
        self.fail_labels = None
        self.mesh_names = ["SM_Golem"]

    # The same methods as scene_import.UnrealEditor.
    def level_path(self):
        return self.level

    def folder_has_assets(self, folder):
        return bool(self.folders.get(folder))

    def import_file(self, filename, folder, name, fbx=None):
        source = Path(filename)
        # Unreal reads the file while it imports: it must be there.
        self.imports.append(
            {
                "file": source,
                "exists": source.is_file(),
                "folder": folder,
                "name": name,
                "fbx": fbx,
                "siblings": sorted(p.name for p in source.parent.iterdir()),
            }
        )
        assets = self.folders.setdefault(folder, [])
        if source.suffix == ".png":
            path = f"{folder}/{name}.{name}"
            assets.append((path, "Texture2D"))
            return [path]
        if fbx is not None and fbx["skeletal"] and not self.skeletal_meshes:
            return []
        kind = "SkeletalMesh" if fbx is not None and fbx["skeletal"] else self.mesh_kind
        created = [(f"{folder}/{stem}.{stem}", kind) for stem in ([name] if name else self.mesh_names)]
        stem = created[0][0].rsplit(".", 1)[1]
        if kind == "SkeletalMesh":
            created.append((f"{folder}/{stem}_Anim.{stem}_Anim", "AnimSequence"))
        assets.extend(created)
        return [path for path, _kind in created]

    def assets(self, folder):
        return sorted(self.folders.get(folder, []))

    def delete_folder(self, folder):
        self.deleted.append(folder)
        self.folders.pop(folder, None)

    def build_material(self, folder, name, textures):
        if self.fail_material:
            raise RuntimeError(self.fail_material)
        self.materials.append(
            {
                "folder": folder,
                "name": name,
                "textures": dict(textures),
                "readable": {role: Path(path).is_file() for role, path in textures.items()},
            }
        )
        path = f"{folder}/M_{name}.M_{name}"
        self.folders[folder].append((path, "Material"))
        return path

    def assign_material(self, mesh, material):
        self.assigned.append((mesh, material))

    def save_folder(self, folder):
        self.saved.append(folder)
        return True

    def level_labels(self):
        if self.fail_labels:
            raise RuntimeError(self.fail_labels)
        return list(self.labels)

    def spawn(self, name, placements, base):
        if self.fail_spawn:
            raise RuntimeError(self.fail_spawn)
        self.spawned.append({"placements": list(placements), "base": list(base)})
        self.labels.extend(item["label"] for item in placements)
        return [item["label"] for item in placements]


def _glb(path: Path, document=None) -> Path:
    data = json.dumps(document or {"asset": {"version": "2.0"}}).encode()
    data += b" " * (-len(data) % 4)
    path.write_bytes(
        struct.pack("<4sII", b"glTF", 2, 20 + len(data)) + struct.pack("<II", len(data), 0x4E4F534A) + data
    )
    return path


def _ascii_fbx(path: Path, *names: str) -> Path:
    lines = ["; FBX 7.4.0 project file", "Objects:  {"]
    for name in names:
        lines.append(f'\tFileName: "{name}"')
        lines.append(f'\tRelativeFilename: "{name}"')
    lines.append("}")
    path.write_text("\n".join(lines) + "\n")
    return path


def _request(model: Path, display_name="Stone Golem", textures=None, **extra):
    descriptor_extra = {"display_name": display_name}
    if textures is not None:
        descriptor_extra["textures"] = textures
    return {
        "descriptor": {
            "asset_id": display_name,
            "variants": [{"local_path": str(model), "format": model.suffix.lstrip("."), "preferred": True}],
            "extra": descriptor_extra,
        },
        "material_mode": "as_authored",
        "extra": extra,
    }


@pytest.fixture
def downloads(tmp_path):
    folder = tmp_path / "downloads"
    folder.mkdir()
    return folder


def _codes(result):
    return [warning["code"] for warning in result["context"]["warnings"]]


# ── declaration ───────────────────────────────────────────────────────────────


def test_the_declaration_points_at_import_asset():
    assert capability.SCENE_IMPORT_CAPABILITY == {
        "version": 1,
        "skill": "unreal-assets",
        "tool": "unreal_assets__import_asset",
        "formats": ["glb", "fbx"],
        "accepts_animation": True,
        "max_file_size_mb": 256,
        "supports_project_open_options": False,
    }


def test_publishing_keeps_other_capabilities_and_never_raises():
    handle = MagicMock()
    merged = capability.publish_scene_import(handle, {"other": True})
    handle.update_gateway_extras.assert_called_once_with({"capabilities": merged})
    assert merged["other"] is True
    broken = MagicMock()
    broken.update_gateway_extras.side_effect = RuntimeError("registry down")
    assert capability.publish_scene_import(broken)["scene_import"]
    assert capability.publish_scene_import(object())["scene_import"]


def test_the_server_declares_scene_import_when_it_starts(monkeypatch):
    import meshy_dcc_unreal.server as server_module

    handle = MagicMock()
    monkeypatch.setattr(server_module.DccServerBase, "start", lambda _self, **_kwargs: handle)
    monkeypatch.setattr("meshy_dcc_unreal._safe_stop.attach_safe_stop", lambda _server: None)
    server = server_module.UnrealMcpServer(port=0)

    assert server.start(install_atexit_hook=False) is handle
    declared = handle.update_gateway_extras.call_args.args[0]["capabilities"]["scene_import"]
    assert declared == capability.SCENE_IMPORT_CAPABILITY


def test_the_import_tool_takes_the_standard_request_synchronously(downloads):
    tools = yaml.safe_load((SKILLS / "unreal-assets" / "tools.yaml").read_text())["tools"]
    tool = next(tool for tool in tools if tool["name"] == "import_asset")
    assert tool["execution"] == "sync"
    assert tool["timeout_hint_secs"] <= 120
    assert "required" not in tool["input_schema"]
    request = _request(_glb(downloads / "golem.glb"), textures={}, animation=True)
    jsonschema.validate(request, tool["input_schema"])
    jsonschema.validate({"source_path": "/a.fbx", "destination_path": "/Game/A"}, tool["input_schema"])


# ── the standard request ──────────────────────────────────────────────────────


def test_a_glb_is_imported_into_its_own_folder_and_placed_with_its_base_on_the_floor(downloads):
    editor = FakeEditor()
    model = _glb(downloads / "Stone_Golem.glb")

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["success"] is True, result
    context = result["context"]
    assert context["imported_nodes"] == ["Stone Golem"]
    assert context["warnings"] == []
    assert context["extra"]["folder"] == "/Game/Imports/Stone_Golem"
    imported = editor.imports[0]
    assert imported["folder"] == "/Game/Imports/Stone_Golem"
    assert imported["name"] == "" and imported["fbx"] is None
    placement = editor.spawned[0]["placements"][0]
    assert placement["label"] == "Stone Golem"
    assert editor.spawned[0]["base"] == [0.0, 0.0, 0.0]
    assert placement["folder"] == ""
    assert editor.saved == ["/Game/Imports/Stone_Golem"]


def test_unreal_imports_a_copy_and_nothing_depends_on_the_download_afterwards(downloads):
    editor = FakeEditor()
    model = _ascii_fbx(downloads / "golem.fbx", "golem.png")
    (downloads / "golem.png").write_bytes(b"png")
    (downloads / "unrelated.txt").write_text("x")

    result = scene_import.import_to_scene(_request(model, animation=False), editor)

    assert result["success"] is True
    imported = editor.imports[0]
    assert imported["exists"] is True
    assert downloads not in imported["file"].parents
    assert imported["siblings"] == ["golem.fbx", "golem.png"]
    # The work copy is gone once the call returns; the imported assets stay in the project.
    assert not imported["file"].parent.exists()
    for path in downloads.iterdir():
        path.unlink()
    downloads.rmdir()
    assert editor.assets("/Game/Imports/Stone_Golem")


def test_a_taken_folder_and_a_taken_actor_label_get_a_number(downloads):
    editor = FakeEditor(labels=["Stone Golem", "Floor"])
    editor.folders["/Game/Imports/Stone_Golem"] = [("/Game/Imports/Stone_Golem/SM.SM", "StaticMesh")]
    model = _glb(downloads / "golem.glb")

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["context"]["extra"]["folder"] == "/Game/Imports/Stone_Golem_2"
    assert result["context"]["imported_nodes"] == ["Stone Golem_2"]
    assert _codes(result) == ["names_collided"]
    assert "Stone Golem -> Stone Golem_2" in result["context"]["warnings"][0]["message"]


def test_each_mesh_of_a_model_gets_its_own_actor_in_one_outliner_folder(downloads):
    editor = FakeEditor(labels=["Car_SM_Wheel"])
    editor.mesh_names = ["SM_Body", "SM_Wheel"]
    model = _glb(downloads / "car.glb")

    result = scene_import.import_to_scene(_request(model, display_name="Car"), editor)

    assert result["context"]["imported_nodes"] == ["Car_SM_Body", "Car_SM_Wheel_2"]
    assert {item["folder"] for item in editor.spawned[0]["placements"]} == {"Car"}
    message = result["context"]["warnings"][0]["message"]
    assert "Car_SM_Wheel -> Car_SM_Wheel_2" in message and "Car_SM_Body" not in message


def test_an_import_without_a_mesh_fails_and_leaves_no_folder(downloads):
    editor = FakeEditor(mesh_kind="Material")
    model = _glb(downloads / "golem.glb")

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["success"] is False
    assert result["error"] == "nothing_imported"
    assert result["context"]["imported_nodes"] == []
    assert editor.deleted == ["/Game/Imports/Stone_Golem"]
    assert editor.spawned == []


def test_an_editor_error_fails_the_import_and_removes_the_folder(downloads):
    editor = FakeEditor()

    def boom(*_args, **_kwargs):
        raise RuntimeError("Interchange failed")

    editor.import_file = boom
    model = _glb(downloads / "golem.glb")

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "import_failed"
    assert "Interchange failed" in result["context"]["error_message"]
    assert editor.deleted == ["/Game/Imports/Stone_Golem"]


def test_an_animated_fbx_is_imported_as_a_skeletal_mesh(downloads):
    editor = FakeEditor()
    model = _ascii_fbx(downloads / "rig.fbx")

    result = scene_import.import_to_scene(_request(model, display_name="Bending Rig", animation=True), editor)

    assert result["success"] is True
    assert editor.imports[0]["fbx"] == {"skeletal": True}
    assert editor.imports[0]["name"] == "Bending_Rig"
    assert result["context"]["extra"]["animations"] == ["/Game/Imports/Bending_Rig/Bending_Rig_Anim.Bending_Rig_Anim"]
    assert result["context"]["imported_nodes"] == ["Bending Rig"]


def test_an_fbx_without_a_skin_falls_back_to_a_static_mesh(downloads):
    editor = FakeEditor()
    editor.skeletal_meshes = False
    model = _ascii_fbx(downloads / "rock.fbx")

    result = scene_import.import_to_scene(_request(model, animation=True), editor)

    assert result["success"] is True
    assert [item["fbx"] for item in editor.imports] == [{"skeletal": True}, {"skeletal": False}]
    assert _codes(result) == ["animation_stripped"]


def test_animation_false_is_reported_when_unreal_imports_it_anyway(downloads):
    editor = FakeEditor(mesh_kind="SkeletalMesh")
    original = editor.import_file

    def with_animation(filename, folder, name, fbx=None):
        paths = original(filename, folder, name, fbx)
        editor.folders[folder].append((f"{folder}/Take.Take", "AnimSequence"))
        return paths

    editor.import_file = with_animation
    model = _glb(downloads / "rig.glb")

    result = scene_import.import_to_scene(_request(model, animation=False), editor)

    assert _codes(result) == ["unsupported_feature"]


def test_a_level_outside_the_project_gets_the_assets_but_no_actor(downloads):
    editor = FakeEditor(level="/Engine/Maps/Templates/OpenWorld")
    model = _glb(downloads / "golem.glb")

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["success"] is True
    assert result["context"]["imported_nodes"] == ["SM_Golem"]
    assert editor.spawned == []
    assert _codes(result) == ["unsupported_feature"]


def test_a_placement_failure_is_a_warning(downloads):
    editor = FakeEditor()
    editor.fail_spawn = "no world"
    model = _glb(downloads / "golem.glb")

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["success"] is True
    assert result["context"]["imported_nodes"] == ["SM_Golem"]
    assert _codes(result) == ["unsupported_feature"]


def test_a_level_that_cannot_be_read_is_a_warning(downloads):
    editor = FakeEditor()
    editor.fail_labels = "the level is still loading"

    result = scene_import.import_to_scene(_request(_glb(downloads / "golem.glb")), editor)

    assert result["success"] is True
    assert result["context"]["imported_nodes"] == ["SM_Golem"]
    assert "the level is still loading" in result["context"]["warnings"][0]["message"]
    assert editor.spawned == [] and editor.saved == ["/Game/Imports/Stone_Golem"]


def test_placement_and_the_outliner_folder_are_applied(downloads):
    editor = FakeEditor()
    model = _glb(downloads / "golem.glb")
    request = _request(model)
    request["placement"] = {"translate": [100, 200, 0], "rotate": [0, 0, 90], "scale": [2, 2, 2]}
    request["target_collection"] = "Props"

    scene_import.import_to_scene(request, editor)

    placement = editor.spawned[0]["placements"][0]
    assert editor.spawned[0]["base"] == [100.0, 200.0, 0.0]
    assert placement["rotation"] == [0.0, 0.0, 90.0]
    assert placement["scale"] == [2.0, 2.0, 2.0]
    assert placement["folder"] == "Props"


def test_control_characters_are_stripped_from_names(downloads):
    editor = FakeEditor()
    model = _glb(downloads / "golem.glb")

    result = scene_import.import_to_scene(_request(model, display_name="Stone\x07 Golem\n"), editor)

    assert result["context"]["imported_nodes"] == ["Stone Golem"]
    assert result["context"]["extra"]["folder"] == "/Game/Imports/Stone_Golem"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("Stone Golem", "Stone_Golem"), ("石头 人", "石头_人"), ("3d-model", "M_3d_model"), ("../..", "Model")],
)
def test_content_names_are_valid_package_names(raw, expected):
    assert scene_import.content_name(raw) == expected


# ── textures ──────────────────────────────────────────────────────────────────


def test_listed_textures_become_one_material_on_every_mesh(downloads, tmp_path):
    editor = FakeEditor()
    model = _ascii_fbx(downloads / "golem.fbx")
    textures = {}
    for role in ("base_color", "normal", "metallic_roughness", "emission", "height"):
        image = tmp_path / "maps" / f"golem_{role}.png"
        image.parent.mkdir(exist_ok=True)
        image.write_bytes(b"png")
        textures[role] = str(image)

    result = scene_import.import_to_scene(_request(model, textures=textures), editor)

    assert result["success"] is True
    built = editor.materials[0]
    assert sorted(built["textures"]) == ["base_color", "emission", "metallic_roughness", "normal"]
    # The material imports the copies while they exist.
    assert all(built["readable"].values())
    assert all(tmp_path / "maps" not in Path(path).parents for path in built["textures"].values())
    assert editor.assigned == [
        ("/Game/Imports/Stone_Golem/Stone_Golem.Stone_Golem", result["context"]["extra"]["material"])
    ]
    assert _codes(result) == ["unsupported_feature"]
    assert "height" in result["context"]["warnings"][0]["message"]


def test_the_packed_map_feeds_roughness_and_metallic_unless_separate_maps_do():
    assert scene_import.material_wiring({"base_color": "a", "metallic_roughness": "b"}) == [
        ("base_color", [("RGB", "MP_BASE_COLOR")]),
        ("metallic_roughness", [("G", "MP_ROUGHNESS"), ("B", "MP_METALLIC")]),
    ]
    assert scene_import.material_wiring({"roughness": "r", "metallic_roughness": "b"}) == [
        ("roughness", [("R", "MP_ROUGHNESS")]),
        ("metallic_roughness", [("B", "MP_METALLIC")]),
    ]
    assert scene_import.material_wiring({"metallic": "m", "roughness": "r", "metallic_roughness": "b"}) == [
        ("metallic", [("R", "MP_METALLIC")]),
        ("roughness", [("R", "MP_ROUGHNESS")]),
    ]


def test_without_a_base_color_the_model_keeps_its_materials(downloads):
    editor = FakeEditor()
    model = _glb(downloads / "golem.glb")
    normal = downloads / "golem_normal.png"
    normal.write_bytes(b"png")

    result = scene_import.import_to_scene(_request(model, textures={"normal": str(normal)}), editor)

    assert editor.materials == []
    assert _codes(result) == ["material_fallback"]


def test_a_material_failure_is_a_warning(downloads):
    editor = FakeEditor()
    editor.fail_material = "compile error"
    model = _glb(downloads / "golem.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"png")

    result = scene_import.import_to_scene(_request(model, textures={"base_color": str(image)}), editor)

    assert result["success"] is True
    assert _codes(result) == ["material_fallback"]


def test_textures_that_are_links_on_shares_or_not_images_are_left_out(downloads, tmp_path):
    editor = FakeEditor()
    model = _glb(downloads / "golem.glb")
    image = downloads / "golem.png"
    image.write_bytes(b"png")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"png")
    (downloads / "linked.png").symlink_to(outside)
    notes = downloads / "notes.txt"
    notes.write_text("x")
    textures = {
        "base_color": str(image),
        "normal": str(downloads / "linked.png"),
        "roughness": "//server/share/rough.png",
        "metallic": str(notes),
        "emission": str(downloads / "nul\x00.png"),
    }

    result = scene_import.import_to_scene(_request(model, textures=textures), editor)

    assert sorted(editor.materials[0]["textures"]) == ["base_color"]
    warning = result["context"]["warnings"][0]
    assert warning["code"] == "missing_textures"
    for role in ("normal", "roughness", "metallic", "emission"):
        assert role in warning["message"]


# ── refusals ──────────────────────────────────────────────────────────────────


def test_a_glb_that_refers_outside_its_folder_is_refused(downloads):
    editor = FakeEditor()
    for uri in ("../private.bin", "//server/share/a.bin", "file:///etc/passwd", "C:/x.bin", "a\\b.bin"):
        model = _glb(downloads / "golem.glb", {"asset": {"version": "2.0"}, "buffers": [{"uri": uri}]})
        result = scene_import.import_to_scene(_request(model), editor)
        assert result["error"] == "external_reference", uri
    assert editor.imports == []


def test_a_gltf_buffer_and_image_beside_it_are_copied(downloads):
    editor = FakeEditor()
    (downloads / "golem.bin").write_bytes(b"\0" * 8)
    (downloads / "tex").mkdir()
    (downloads / "tex" / "albedo.png").write_bytes(b"png")
    model = downloads / "golem.gltf"
    model.write_text(
        json.dumps(
            {"asset": {"version": "2.0"}, "buffers": [{"uri": "golem.bin"}], "images": [{"uri": "tex/albedo.png"}]}
        )
    )

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["success"] is True
    assert editor.imports[0]["siblings"] == ["golem.bin", "golem.gltf", "tex"]


def test_a_gltf_buffer_may_have_any_file_name(downloads):
    editor = FakeEditor()
    (downloads / "golem_geometry.buf").write_bytes(b"\0" * 8)
    model = downloads / "golem.gltf"
    model.write_text(json.dumps({"asset": {"version": "2.0"}, "buffers": [{"uri": "golem_geometry.buf"}]}))

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["success"] is True, result
    assert editor.imports[0]["siblings"] == ["golem.gltf", "golem_geometry.buf"]


def test_an_fbx_naming_a_texture_on_another_host_is_refused(downloads):
    editor = FakeEditor()
    for name in ("\\\\server\\share\\t.png", "//server/share/t.png", "https://example.com/t.png"):
        model = _ascii_fbx(downloads / "golem.fbx", name)
        result = scene_import.import_to_scene(_request(model), editor)
        assert result["error"] == "external_reference", name
    assert editor.imports == []


def test_a_model_on_a_network_share_is_never_opened(monkeypatch):
    editor = FakeEditor()
    opened = []
    monkeypatch.setattr(Path, "is_file", lambda self: opened.append(self) or True)

    result = scene_import.import_to_scene(_request(Path("//server/share/golem.glb")), editor)

    assert result["error"] == "file_not_found"
    assert opened == []


def test_bad_requests_are_refused_before_the_editor_is_touched(downloads):
    editor = FakeEditor()
    model = _glb(downloads / "golem.glb")
    usd = downloads / "golem.usdz"
    usd.write_bytes(b"usd")
    mixed = dict(_request(model), source_path=str(model))
    root = _request(model, content_root="/Engine/Stuff")
    newline = _request(model, content_root="/Game/Props\n")
    placement = dict(_request(model), placement={"translate": [1, "x", 3]})

    assert scene_import.import_to_scene(mixed, editor)["error"] == "invalid_arguments"
    assert scene_import.import_to_scene(root, editor)["error"] == "invalid_arguments"
    assert scene_import.import_to_scene(newline, editor)["error"] == "invalid_arguments"
    assert scene_import.import_to_scene(placement, editor)["error"] == "invalid_arguments"
    assert scene_import.import_to_scene(_request(usd), editor)["error"] == "unsupported_format"
    assert scene_import.import_to_scene({"descriptor": {"variants": []}}, editor)["error"] == "invalid_descriptor"
    assert editor.imports == []


# ── the tool entries ──────────────────────────────────────────────────────────


@pytest.fixture
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(SKILLS / "unreal-assets" / "scripts"))
    monkeypatch.syspath_prepend(str(SKILLS / "meshy-unreal" / "scripts"))
    monkeypatch.setitem(sys.modules, "unreal", SimpleNamespace())
    for name in ("import_asset", "import_model", "_meshy", "_asset_import"):
        sys.modules.pop(name, None)
    return SimpleNamespace(asset=importlib.import_module("import_asset"), model=importlib.import_module("import_model"))


def test_import_asset_hands_a_standard_request_to_the_scene_import(scripts, monkeypatch, downloads):
    seen = []
    monkeypatch.setattr(scripts.asset, "import_to_scene", lambda arguments: seen.append(arguments) or {"ok": 1})
    request = _request(_glb(downloads / "golem.glb"))

    assert scripts.asset.import_asset(**request) == {"ok": 1}
    assert seen[0] == request

    mixed = scripts.asset.import_asset(destination_path="/Game/Props", import_as_skeletal=True, **request)
    assert mixed["error"] == "invalid_arguments"
    assert "destination_path, import_as_skeletal" in mixed["message"]
    assert len(seen) == 1


def test_the_older_meshy_tool_forwards_with_its_arguments(scripts, monkeypatch, downloads):
    seen = []
    monkeypatch.setattr(scripts.model, "import_to_scene", lambda request: seen.append(request) or {"ok": 1})
    model = downloads / "orb.fbx"
    model.write_bytes(b"fbx")
    (downloads / "orb.png").write_bytes(b"png")
    (downloads / "orb_normal.png").write_bytes(b"png")

    assert scripts.model.import_model(source_path=str(model), name="Orb", place=False, location=[1, 2, 3]) == {"ok": 1}
    request = seen[0]
    assert request["descriptor"]["variants"] == [{"local_path": str(model), "format": "fbx", "preferred": True}]
    assert request["descriptor"]["extra"] == {
        "display_name": "Orb",
        "textures": {"base_color": str(downloads / "orb.png"), "normal": str(downloads / "orb_normal.png")},
    }
    assert request["extra"] == {"content_root": "/Game/Meshy", "place": False}
    assert request["placement"] == {"translate": [1, 2, 3]}


def test_the_older_meshy_tool_puts_the_model_under_game_meshy(scripts, downloads):
    editor = FakeEditor()
    model = _glb(downloads / "orb.glb")
    request = {
        "descriptor": {"asset_id": "Orb", "variants": [{"local_path": str(model), "format": "glb"}]},
        "extra": {"content_root": "/Game/Meshy", "place": True},
    }

    result = scene_import.import_to_scene(request, editor)

    assert result["context"]["extra"]["folder"] == "/Game/Meshy/Orb"


def test_the_older_meshy_tool_keeps_its_older_result_fields(scripts, monkeypatch):
    found = SimpleNamespace(label="Orb")
    monkeypatch.setitem(
        sys.modules, "unreal", SimpleNamespace(EditorAssetLibrary=SimpleNamespace(load_asset=lambda path: path))
    )
    monkeypatch.setattr(scripts.model, "mesh_info", lambda _unreal, mesh: {"asset": mesh})
    monkeypatch.setattr(scripts.model, "actor_info", lambda _unreal, actor: {"label": actor.label})
    monkeypatch.setattr(scripts.model, "find_actor", lambda _unreal, label: found if label == "Orb" else None)
    monkeypatch.setattr(scripts.model, "unsaved_packages", lambda _unreal: ["/Game/Maps/Main"])
    extra = {
        "folder": "/Game/Meshy/Orb",
        "assets": ["/Game/Meshy/Orb/SM_Orb.SM_Orb", "/Game/Meshy/Orb/M_Orb.M_Orb"],
        "meshes": ["/Game/Meshy/Orb/SM_Orb.SM_Orb"],
        "material": "/Game/Meshy/Orb/M_Orb.M_Orb",
        "actors": [{"label": "Orb", "mesh": "/Game/Meshy/Orb/SM_Orb.SM_Orb"}],
    }
    result = {"success": True, "context": {"imported_nodes": ["Orb"], "warnings": [], "extra": extra}}

    context = scripts.model._with_older_fields(result, {"base_color": "/d/orb.png"})["context"]

    assert context["folder"] == "/Game/Meshy/Orb"
    assert context["imported_assets"] == extra["assets"]
    assert context["pbr"] == {"material": "/Game/Meshy/Orb/M_Orb.M_Orb", "textures": {"base_color": "/d/orb.png"}}
    assert context["meshes"] == [{"asset": "/Game/Meshy/Orb/SM_Orb.SM_Orb"}]
    assert context["actor"] == {"label": "Orb"}
    assert context["unsaved"] == ["/Game/Maps/Main"]
    assert context["imported_nodes"] == ["Orb"]


# ── the editor calls, against a stand-in unreal module ───────────────────────


class _Vector:
    def __init__(self, x=0.0, y=0.0, z=0.0):
        self.x, self.y, self.z = float(x), float(y), float(z)

    def __add__(self, other):
        return _Vector(self.x + other.x, self.y + other.y, self.z + other.z)


class _Actor:
    def __init__(self, mesh, location):
        self.mesh, self.location, self.scale, self.label, self.folder = mesh, location, _Vector(1, 1, 1), "", ""
        self.destroyed = False

    def set_actor_rotation(self, rotation, teleport):
        self.rotation = rotation

    def set_actor_scale3d(self, scale):
        self.scale = scale

    def set_actor_label(self, label):
        self.label = label

    def get_actor_label(self):
        return self.label

    def set_folder_path(self, folder):
        self.folder = folder

    def get_actor_location(self):
        return self.location

    def set_actor_location(self, location, sweep, teleport):
        self.location = location

    def get_actor_bounds(self, only_colliding):
        # A mesh centred on its origin, 100 cm on a side, scaled with the actor.
        half = _Vector(50 * self.scale.x, 50 * self.scale.y, 50 * self.scale.z)
        return _Vector(self.location.x, self.location.y, self.location.z), half


def _unreal(fail_on=None, fail_destroy=None):
    spawned = []

    def spawn(mesh, location):
        if mesh == fail_on:
            return None
        actor = _Actor(mesh, location)
        spawned.append(actor)
        return actor

    class Transaction:
        def __init__(self, description):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def destroy(actor):
        if actor.mesh == fail_destroy:
            raise RuntimeError("already pending kill")
        actor.destroyed = True

    subsystem = SimpleNamespace(spawn_actor_from_object=spawn, destroy_actor=destroy)
    return SimpleNamespace(
        Vector=_Vector,
        Rotator=lambda roll, pitch, yaw: (roll, pitch, yaw),
        ScopedEditorTransaction=Transaction,
        EditorActorSubsystem="actors",
        get_editor_subsystem=lambda _kind: subsystem,
        EditorAssetLibrary=SimpleNamespace(load_asset=lambda path: path),
        spawned=spawned,
    )


def test_the_base_lands_on_the_location_after_rotation_and_scale():
    unreal = _unreal()
    editor = scene_import.UnrealEditor(unreal)
    placements = [{"mesh": "/Game/A/SM.SM", "label": "Golem", "rotation": [0, 0, 90], "scale": [2, 2, 2]}]

    assert editor.spawn("Golem", placements, [100.0, 200.0, 0.0]) == ["Golem"]

    actor = unreal.spawned[0]
    # Scaled 2x, the 100 cm cube is 200 cm tall: its centre goes 100 cm above the location.
    assert (actor.location.x, actor.location.y, actor.location.z) == (100.0, 200.0, 100.0)
    assert actor.rotation == (0, 0, 90)


def test_a_failed_placement_removes_the_actors_already_placed():
    unreal = _unreal(fail_on="/Game/A/SM_Wheel.SM_Wheel")
    editor = scene_import.UnrealEditor(unreal)
    placements = [
        {"mesh": "/Game/A/SM_Body.SM_Body", "label": "Car_SM_Body"},
        {"mesh": "/Game/A/SM_Wheel.SM_Wheel", "label": "Car_SM_Wheel"},
    ]

    with pytest.raises(RuntimeError):
        editor.spawn("Car", placements, [0.0, 0.0, 0.0])

    assert [actor.destroyed for actor in unreal.spawned] == [True]


def test_a_failed_removal_still_removes_the_others_and_reports_the_placement_error():
    unreal = _unreal(fail_on="/Game/A/SM_Wheel.SM_Wheel", fail_destroy="/Game/A/SM_Body.SM_Body")
    editor = scene_import.UnrealEditor(unreal)
    placements = [
        {"mesh": "/Game/A/SM_Body.SM_Body", "label": "Car_SM_Body"},
        {"mesh": "/Game/A/SM_Door.SM_Door", "label": "Car_SM_Door"},
        {"mesh": "/Game/A/SM_Wheel.SM_Wheel", "label": "Car_SM_Wheel"},
    ]

    with pytest.raises(RuntimeError, match="did not place"):
        editor.spawn("Car", placements, [0.0, 0.0, 0.0])

    assert [actor.destroyed for actor in unreal.spawned] == [False, True]


def _material_unreal(existing=(), texture_fails=None):
    """Enough of the unreal module for UnrealEditor.build_material."""

    class Texture2D:
        def __init__(self, path):
            self.path, self.props = path, {}

        def set_editor_property(self, key, value):
            self.props[key] = value

    class Node:
        def set_editor_property(self, key, value):
            pass

    material = SimpleNamespace(get_path_name=lambda: created["material"])
    created = {"material": None, "deleted": [], "names": []}

    def create_asset(name, folder, _cls, _factory):
        created["material"] = f"{folder}/{name}.{name}"
        return material

    unreal = SimpleNamespace(
        Material="Material",
        MaterialFactoryNew=lambda: None,
        Texture2D=Texture2D,
        AssetToolsHelpers=SimpleNamespace(get_asset_tools=lambda: SimpleNamespace(create_asset=create_asset)),
        EditorAssetLibrary=SimpleNamespace(
            does_asset_exist=lambda path: path.rsplit("/", 1)[1] in existing,
            delete_asset=lambda path: created["deleted"].append(path) or True,
            load_asset=lambda path: None if path.endswith("_broken") else Texture2D(path),
        ),
        MaterialEditingLibrary=SimpleNamespace(
            create_material_expression=lambda *args: Node(),
            connect_material_property=lambda *args: None,
            recompile_material=lambda _material: None,
        ),
        MaterialExpressionTextureSample="sample",
        TextureCompressionSettings=SimpleNamespace(TC_DEFAULT=0, TC_NORMALMAP=1, TC_MASKS=2),
        MaterialSamplerType=SimpleNamespace(SAMPLERTYPE_COLOR=0, SAMPLERTYPE_NORMAL=1, SAMPLERTYPE_MASKS=2),
        MaterialProperty=SimpleNamespace(
            MP_BASE_COLOR=0, MP_NORMAL=1, MP_METALLIC=2, MP_ROUGHNESS=3, MP_EMISSIVE_COLOR=4
        ),
    )
    editor = scene_import.UnrealEditor(unreal)

    def import_file(filename, folder, name, fbx=None):
        created["names"].append(name)
        return [f"{folder}/{name}_broken" if texture_fails and texture_fails in filename else f"{folder}/{name}"]

    editor.import_file = import_file
    return editor, created


def test_the_generated_material_and_textures_take_free_names():
    editor, created = _material_unreal(existing=("M_Golem", "T_Golem_normal"))

    path = editor.build_material("/Game/Imports/Golem", "Golem", {"base_color": "/w/a.png", "normal": "/w/n.png"})

    assert path == "/Game/Imports/Golem/M_Golem_2.M_Golem_2"
    assert created["names"] == ["T_Golem_base_color", "T_Golem_normal_2"]
    assert created["deleted"] == []


def test_a_failed_material_build_removes_what_it_made():
    editor, created = _material_unreal(texture_fails="n.png")

    with pytest.raises(RuntimeError, match="did not import as a texture"):
        editor.build_material("/Game/Imports/Golem", "Golem", {"base_color": "/w/a.png", "normal": "/w/n.png"})

    assert created["deleted"] == [
        "/Game/Imports/Golem/M_Golem.M_Golem",
        "/Game/Imports/Golem/T_Golem_base_color",
        "/Game/Imports/Golem/T_Golem_normal_broken",
    ]
