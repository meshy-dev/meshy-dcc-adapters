"""Scene import through unreal_assets__import_asset, against a stand-in for the editor."""

from __future__ import annotations

import importlib
import json
import os
import shutil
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


def _symlink(link: Path, target, directory: bool = False) -> None:
    """Make a symbolic link; skip where this account may not (Windows without the privilege)."""
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if os.name == "nt":
            pytest.skip(f"symbolic links are unavailable: {exc}")
        raise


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
        self.animations = ["Walk"]
        self.fail_rename = None
        self.fail_spawn = None
        self.fail_material = None
        self.fail_labels = None
        self.mesh_names = ["SM_Golem"]
        self.sourced = []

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
                "files": sorted(
                    p.relative_to(source.parent).as_posix() for p in source.parent.rglob("*") if p.is_file()
                ),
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
        if kind == "SkeletalMesh" and (fbx is None or fbx["animation"]):
            # The way Unreal 5.7 names them: the model's name, and "_Anim" for an animation on its own.
            model = name or source.stem
            names = [model + take for take in self.animations] if len(self.animations) > 1 else [f"{model}_Anim"]
            created.extend((f"{folder}/{take}.{take}", "AnimSequence") for take in names)
        assets.extend(created)
        return [path for path, _kind in created]

    def assets(self, folder):
        return sorted(self.folders.get(folder, []))

    def rename_assets(self, names):
        if self.fail_rename:
            raise self.fail_rename
        for folder, assets in self.folders.items():
            self.folders[folder] = [
                (f"{folder}/{names[path]}.{names[path]}" if path in names else path, kind) for path, kind in assets
            ]
        return True

    def delete_assets(self, paths):
        for folder, assets in self.folders.items():
            self.folders[folder] = [item for item in assets if item[0] not in paths]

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

    def name_sources(self, folder, sources):
        # Each work file is still there to be read, and the assets are not saved yet.
        self.sourced.append(
            {
                "folder": folder,
                "sources": dict(sources),
                "there": all(Path(work).is_file() for work in sources),
                "saved": folder in self.saved,
            }
        )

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
        "accepts_multiple_animations": True,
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
        raise RuntimeError("Interchange failed /Users/alice/private.fbx")

    editor.import_file = boom
    model = _glb(downloads / "golem.glb")

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["_meta"] == {"dcc.error": {"type": "RuntimeError"}}
    assert result["error"] == "import_failed"
    assert "Interchange failed" in result["context"]["error_message"]
    assert editor.deleted == ["/Game/Imports/Stone_Golem"]


def test_a_lower_case_exception_class_is_named_after_its_module():
    result = scene_import.failed("cut short", "import_failed", exc=struct.error("cut short"))

    assert result["_meta"] == {"dcc.error": {"type": "StructError"}}


def test_an_animated_fbx_is_imported_as_a_skeletal_mesh(downloads):
    editor = FakeEditor()
    model = _ascii_fbx(downloads / "rig.fbx")

    result = scene_import.import_to_scene(_request(model, display_name="Bending Rig", animation=True), editor)

    assert result["success"] is True
    assert editor.imports[0]["fbx"] == {"skeletal": True, "animation": True}
    assert editor.imports[0]["name"] == "Bending_Rig"
    assert result["context"]["extra"]["animations"] == ["/Game/Imports/Bending_Rig/Bending_Rig_Anim.Bending_Rig_Anim"]
    assert result["context"]["imported_nodes"] == ["Bending Rig"]


def test_an_fbx_without_a_skin_falls_back_to_a_static_mesh(downloads):
    editor = FakeEditor()
    editor.skeletal_meshes = False
    model = _ascii_fbx(downloads / "rock.fbx")

    result = scene_import.import_to_scene(_request(model, animation=True), editor)

    assert result["success"] is True
    assert [item["fbx"] for item in editor.imports] == [
        {"skeletal": True, "animation": True},
        {"skeletal": False, "animation": False},
    ]
    assert _codes(result) == ["animation_stripped"]


def test_a_rigged_fbx_without_animation_is_still_a_skeletal_mesh(downloads):
    editor = FakeEditor()
    model = _ascii_fbx(downloads / "rig.fbx")

    result = scene_import.import_to_scene(_request(model, skeletal=True, animation=False, animation_names=[]), editor)

    assert editor.imports[0]["fbx"] == {"skeletal": True, "animation": False}
    extra = result["context"]["extra"]
    assert [kind for _path, kind in editor.assets(extra["folder"])] == ["SkeletalMesh"]
    assert (extra["imported_animation_count"], extra["expected_animation_count"]) == (0, 0)
    assert _codes(result) == []


def test_an_animation_nobody_wants_is_removed(downloads):
    editor = FakeEditor(mesh_kind="SkeletalMesh")
    model = _glb(downloads / "rig.glb")

    result = scene_import.import_to_scene(_request(model, animation=False), editor)

    assert result["context"]["extra"]["animations"] == []
    assert _codes(result) == []


def test_an_animation_that_cannot_be_removed_is_reported(downloads):
    editor = FakeEditor(mesh_kind="SkeletalMesh")
    editor.delete_assets = lambda paths: None
    model = _glb(downloads / "rig.glb")

    result = scene_import.import_to_scene(_request(model, animation=False, animation_names=[]), editor)

    extra = result["context"]["extra"]
    assert [path.rsplit(".", 1)[-1] for path in extra["animations"]] == ["rig_Anim"]
    assert extra["imported_animations"] == ["rig_Anim"]
    assert _codes(result) == ["unsupported_feature"]


@pytest.mark.parametrize("suffix", [".fbx", ".glb"])
def test_every_animation_gets_the_name_it_has_in_the_file(downloads, suffix):
    editor = FakeEditor(mesh_kind="SkeletalMesh")
    editor.animations = ["Walk", "Dance_Moves"]
    model = {".fbx": _ascii_fbx, ".glb": _glb}[suffix](downloads / f"biped-all{suffix}")

    result = scene_import.import_to_scene(
        _request(model, skeletal=True, animation=True, animation_names=["Dance Moves", "Walk"]), editor
    )

    extra = result["context"]["extra"]
    assert sorted(extra["imported_animations"]) == ["Dance Moves", "Walk"]
    assert extra["imported_animation_count"] == 2
    assert extra["animations"] == [
        "/Game/Imports/Stone_Golem/Dance_Moves.Dance_Moves",
        "/Game/Imports/Stone_Golem/Walk.Walk",
    ]
    assert _codes(result) == []


def test_a_missing_animation_is_reported_without_its_name(downloads):
    editor = FakeEditor()
    editor.animations = ["Walk", "Run"]
    model = _ascii_fbx(downloads / "rig.fbx")

    result = scene_import.import_to_scene(
        _request(model, animation=True, animation_names=["Walk", "Run", "Secret"]), editor
    )

    assert _codes(result) == ["missing_animations"]
    assert "Secret" not in str(result)


@pytest.mark.parametrize("names", [["Walk", 1], ["Walk", None], ["Walk", {"bad": 1}], [["Walk"]], "Walk", 7])
def test_names_that_are_not_a_list_of_text_count_as_not_given(downloads, names):
    editor = FakeEditor()
    model = _ascii_fbx(downloads / "rig.fbx")

    result = scene_import.import_to_scene(_request(model, animation=True, animation_names=names), editor)

    extra = result["context"]["extra"]
    assert extra["imported_animations"] == ["Stone_Golem_Anim"]
    assert "expected_animation_count" not in extra
    assert _codes(result) == []


@pytest.mark.parametrize("name", ["", "Walk\x07"])
def test_a_name_no_asset_can_have_leaves_unreals_name(downloads, name):
    editor = FakeEditor()
    model = _ascii_fbx(downloads / "rig.fbx")

    result = scene_import.import_to_scene(_request(model, animation=True, animation_names=[name]), editor)

    extra = result["context"]["extra"]
    assert [path.rsplit(".", 1)[-1] for path in extra["animations"]] == ["Stone_Golem_Anim"]
    assert _codes(result) == []


def test_names_that_differ_only_in_case_are_not_given_to_two_assets(downloads):
    editor = FakeEditor()
    editor.animations = ["Walk", "walk"]
    model = _ascii_fbx(downloads / "rig.fbx")

    result = scene_import.import_to_scene(_request(model, animation=True, animation_names=["Walk", "walk"]), editor)

    leaves = sorted(path.rsplit(".", 1)[-1] for path in result["context"]["extra"]["animations"])
    assert leaves == ["Stone_Golemwalk", "Walk"]
    assert _codes(result) == ["unsupported_feature"]


def test_an_error_after_the_assets_are_saved_removes_them(downloads, monkeypatch):
    editor = FakeEditor()
    model = _ascii_fbx(downloads / "rig.fbx")

    def fail(*_args):
        raise TypeError("unhashable type")

    monkeypatch.setattr(scene_import, "check_imported_animations", fail)
    result = scene_import.import_to_scene(_request(model, animation=True), editor)

    assert (result["success"], result["error"]) == (False, "import_failed")
    assert editor.deleted == ["/Game/Imports/Stone_Golem"]
    assert editor.folders == {}


def _kept_names(result):
    return [warning["message"] for warning in result["context"]["warnings"]]


def test_a_failed_rename_keeps_the_animations_and_logs_no_name(downloads, caplog):
    editor = FakeEditor()
    editor.animations = ["Walk", "Secret"]
    editor.fail_rename = RuntimeError("Secret")
    model = _ascii_fbx(downloads / "rig.fbx")

    result = scene_import.import_to_scene(_request(model, animation=True, animation_names=["Walk", "Secret"]), editor)

    assert result["success"] is True
    assert result["context"]["extra"]["imported_animation_count"] == 2
    assert _codes(result) == ["unsupported_feature"]
    assert _kept_names(result) == ["2 of 2 animations keep the names Unreal gave them, not the names in the file"]
    assert "RuntimeError" in caplog.text and "Secret" not in caplog.text


@pytest.mark.parametrize("renamed_first, kept", [(0, 2), (1, 1)])
def test_a_rename_unreal_turns_down_is_reported_by_count(downloads, renamed_first, kept):
    editor = FakeEditor()
    editor.animations = ["Walk", "Secret"]
    rename = editor.rename_assets

    def turn_down(names):
        rename(dict(list(names.items())[:renamed_first]))
        return False

    editor.rename_assets = turn_down
    model = _ascii_fbx(downloads / "rig.fbx")

    result = scene_import.import_to_scene(_request(model, animation=True, animation_names=["Walk", "Secret"]), editor)

    assert result["success"] is True
    assert _codes(result) == ["unsupported_feature"]
    assert _kept_names(result) == [f"{kept} of 2 animations keep the names Unreal gave them, not the names in the file"]


def test_an_import_stays_when_the_names_cannot_be_read_after_a_failed_rename(downloads):
    editor = FakeEditor()
    editor.animations = ["Walk", "Secret"]
    listing = editor.assets

    def turn_down(names):
        def fail_once(folder):
            editor.assets = listing
            raise RuntimeError("Secret")

        editor.assets = fail_once
        return False

    editor.rename_assets = turn_down
    model = _ascii_fbx(downloads / "rig.fbx")

    result = scene_import.import_to_scene(_request(model, animation=True, animation_names=["Walk", "Secret"]), editor)

    assert result["success"] is True
    assert editor.deleted == []
    assert _codes(result) == ["unsupported_feature"]
    assert _kept_names(result) == ["Could not check which of 2 animations got the names in the file"]


def test_an_animation_named_like_the_mesh_keeps_unreals_name(downloads):
    editor = FakeEditor()
    editor.animations = ["Walk", "Stone_Golem"]
    model = _ascii_fbx(downloads / "rig.fbx")

    result = scene_import.import_to_scene(
        _request(model, animation=True, animation_names=["Walk", "Stone_Golem"]), editor
    )

    extra = result["context"]["extra"]
    assert extra["imported_animation_count"] == 2
    assert [path.rsplit(".", 1)[-1] for path in extra["animations"]] == ["Stone_GolemStone_Golem", "Walk"]
    assert _kept_names(result) == ["1 of 2 animations keep the names Unreal gave them, not the names in the file"]


def test_an_animation_that_has_the_files_name_already_is_not_reported(downloads):
    editor = FakeEditor()
    model = _ascii_fbx(downloads / "rig.fbx")

    result = scene_import.import_to_scene(_request(model, animation=True, animation_names=["Stone_Golem_Anim"]), editor)

    assert _codes(result) == []


def test_an_asset_is_renamed_within_its_folder():
    renamed = []
    unreal = SimpleNamespace(
        EditorAssetLibrary=SimpleNamespace(load_asset=lambda path: f"loaded {path}"),
        AssetRenameData=lambda *data: data,
        AssetToolsHelpers=SimpleNamespace(get_asset_tools=lambda: SimpleNamespace(rename_assets=renamed.extend)),
    )

    scene_import.UnrealEditor(unreal).rename_assets({"/Game/I/Rig/RigWalk.RigWalk": "Walk"})

    assert renamed == [("loaded /Game/I/Rig/RigWalk.RigWalk", "/Game/I/Rig", "Walk")]


@pytest.mark.parametrize(
    "assets, requested, names",
    [
        (["GolemRun", "GolemGolemRun"], ["Run", "GolemRun"], ["Run", "GolemRun"]),  # 5.7
        (["Golem_Anim_Run", "Golem_Anim_Walk"], ["Run", "Walk"], ["Run", "Walk"]),  # older FBX importer
        (["Golem", "GolemRun"], ["Golem", "GolemRun"], ["Golem", "GolemRun"]),  # 5.4, no prefix
        (["GolemRun", "GolemWalk"], ["GolemRun", "GolemWalk", "Run", "Walk"], ["GolemRun", "GolemWalk"]),
        (["GolemRun", "GolemWalk"], [], [None, None]),  # "Golem" may be part of the names
        (["Golem_Anim"], ["Run"], ["Run"]),  # one animation on its own loses its name
        (["Golem_Anim"], ["Run", "Walk"], [None]),
        (["Golem_Anim"], ["Run", "Anim"], [None]),
        (["Golem_Anim"], [], [None]),
    ],
)
def test_the_names_unreal_gives_animations(assets, requested, names):
    found = scene_import.file_animations(assets, ["Golem", "golem_file"], requested)

    assert [found.get(asset) for asset in assets] == names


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
    _symlink(downloads / "linked.png", outside)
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
        def __init__(self):
            self.props = {}

        def set_editor_property(self, key, value):
            self.props[key] = value

    material = SimpleNamespace(get_path_name=lambda: created["material"])
    created = {"material": None, "deleted": [], "names": [], "nodes": [], "links": []}

    def expression(*_args):
        node = Node()
        created["nodes"].append(node)
        return node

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
            create_material_expression=expression,
            connect_material_property=lambda node, output, prop: created["links"].append((node, output, prop)),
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


# ── review follow-ups ─────────────────────────────────────────────────────────


def _record_isfile(monkeypatch, module):
    seen = []
    real = os.path.isfile
    monkeypatch.setattr(module.os.path, "isfile", lambda path: seen.append(str(path)) or real(path))
    return seen


@pytest.mark.parametrize("source", ["//server/share/orb.glb", "\\\\server\\share\\orb.fbx", "/models/orb\x00.glb", 7])
def test_the_older_meshy_tool_never_opens_a_network_or_broken_model_path(scripts, monkeypatch, source):
    monkeypatch.setattr(scripts.model, "import_to_scene", lambda request: pytest.fail("forwarded"))
    seen = _record_isfile(monkeypatch, scripts.model)

    result = scripts.model.import_model(source_path=source)

    assert result["success"] is False
    assert seen == []


def test_the_older_meshy_tool_never_opens_a_network_texture_path(scripts, monkeypatch, downloads):
    monkeypatch.setattr(scripts.model, "import_to_scene", lambda request: pytest.fail("forwarded"))
    model = _glb(downloads / "orb.glb")
    seen = _record_isfile(monkeypatch, scripts.model)

    for path in ("//server/share/orb.png", "\\\\server\\share\\orb.png", str(downloads / "orb\x00.png")):
        result = scripts.model.import_model(source_path=str(model), textures={"base_color": path})
        assert result["success"] is False, path
    assert all("server" not in path and "\x00" not in path for path in seen)


def test_the_older_meshy_tool_does_not_follow_a_sibling_link_to_a_share(scripts, monkeypatch, downloads):
    seen_requests = []
    monkeypatch.setattr(scripts.model, "import_to_scene", lambda request: seen_requests.append(request) or {"ok": 1})
    model = downloads / "orb.fbx"
    model.write_bytes(b"fbx")
    (downloads / "orb.png").write_bytes(b"png")
    _symlink(downloads / "orb_normal.png", "//server/share/normal.png")
    seen = _record_isfile(monkeypatch, scripts.model)

    scripts.model.import_model(source_path=str(model))

    assert seen_requests[0]["descriptor"]["extra"]["textures"] == {"base_color": str(downloads / "orb.png")}
    assert str(downloads / "orb_normal.png") not in seen


def test_path_separators_leave_actor_labels(downloads):
    editor = FakeEditor()
    editor.mesh_names = ["SM_Body", "SM_Leg"]
    model = _glb(downloads / "desk.glb")

    result = scene_import.import_to_scene(_request(model, display_name="arch/city-bank\\desk"), editor)

    assert result["context"]["imported_nodes"] == ["arch_city-bank_desk_SM_Body", "arch_city-bank_desk_SM_Leg"]
    assert {item["folder"] for item in editor.spawned[0]["placements"]} == {"arch_city-bank_desk"}


@pytest.mark.parametrize(
    "fbx",
    [
        # A file URL to a share: the host is in the path, not in the URL's host part.
        '\tFileName: "file:////server/share/t.png"\n',
        '\tFileName: "smb://server/share/t.png"\n',
        # FBX 7 keeps a video's path in a KString XRefUrl property too.
        '\tP: "Path", "KString", "XRefUrl", "", "\\\\server\\share\\t.png"\n',
        # ... and its value may follow on the next line.
        '\tP: "Path", "KString", "XRefUrl", "",\n\t\t"\\\\server\\share\\t.png"\n',
    ],
)
def test_an_fbx_naming_another_host_in_any_form_is_refused(downloads, fbx):
    editor = FakeEditor()
    model = downloads / "golem.fbx"
    model.write_text("; FBX 7.4.0 project file\nObjects:  {\n" + fbx + "}\n")

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "external_reference"
    assert editor.imports == []


def test_a_binary_fbx_that_does_not_parse_is_still_checked(downloads):
    editor = FakeEditor()
    name = b"\\\\server\\share\\t.png"
    prop = b"S" + struct.pack("<I", len(name)) + name
    # A node whose end offset points past the file: the node walk gives up on it.
    node = struct.pack("<IIIB", 10**6, 1, len(prop), 8) + b"FileName" + prop
    model = downloads / "golem.fbx"
    model.write_bytes(b"Kaydara FBX Binary  \x00\x1a\x00" + struct.pack("<I", 7400) + node)

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "external_reference"
    assert editor.imports == []


def test_a_device_path_is_not_a_local_path():
    from meshy_dcc_unreal import _model_files

    assert _model_files.network_path("\\\\.\\C:\\models\\orb.fbx")
    assert _model_files.network_path("//./C:/models/orb.fbx")
    assert not _model_files.network_path("\\\\?\\C:\\models\\orb.fbx")


def test_a_listed_texture_elsewhere_that_is_a_junction_is_left_out(monkeypatch, downloads, tmp_path):
    from meshy_dcc_unreal import _model_files

    image = tmp_path / "maps" / "golem.png"
    image.parent.mkdir()
    image.write_bytes(b"png")
    # os.path.islink does not report a Windows junction; is_link does.
    monkeypatch.setattr(_model_files, "is_link", lambda path: Path(path).name == "golem.png")

    assert _model_files.placed(downloads, image, _model_files.TEXTURE_SUFFIXES, anywhere=True) is None


def test_a_failing_folder_removal_does_not_hide_the_import_error():
    def refuse(_folder):
        raise RuntimeError("asset registry busy")

    unreal = SimpleNamespace(
        EditorAssetLibrary=SimpleNamespace(does_directory_exist=lambda _folder: True, delete_directory=refuse)
    )

    scene_import.UnrealEditor(unreal).delete_folder("/Game/Imports/Golem")


def test_the_height_map_is_reported_as_not_used(downloads):
    editor = FakeEditor()
    model = _glb(downloads / "golem.glb")
    textures = {}
    for role in ("base_color", "height"):
        image = downloads / f"golem_{role}.png"
        image.write_bytes(b"png")
        textures[role] = str(image)

    result = scene_import.import_to_scene(_request(model, textures=textures), editor)

    message = result["context"]["warnings"][0]["message"]
    assert "height map was not used" in message


def test_a_material_that_reaches_only_some_meshes_says_which_keep_their_own(downloads):
    editor = FakeEditor()
    editor.mesh_names = ["SM_Body", "SM_Leg"]

    def assign(mesh, material):
        if mesh.endswith("SM_Leg"):
            raise RuntimeError("slot locked")
        editor.assigned.append((mesh, material))

    editor.assign_material = assign
    model = _glb(downloads / "desk.glb")
    image = downloads / "desk.png"
    image.write_bytes(b"png")

    result = scene_import.import_to_scene(_request(model, textures={"base_color": str(image)}), editor)

    assert result["context"]["extra"]["material"] == "/Game/Imports/Stone_Golem/M_Stone_Golem.M_Stone_Golem"
    assert [mesh for mesh, _material in editor.assigned] == ["/Game/Imports/Stone_Golem/SM_Body.SM_Body"]
    warning = result["context"]["warnings"][0]
    assert warning["code"] == "material_fallback"
    assert "SM_Leg" in warning["message"] and "slot locked" in warning["message"]
    assert "SM_Body" not in warning["message"]


def test_the_material_reads_each_map_as_its_kind():
    editor, created = _material_unreal()
    textures = {
        "base_color": "/w/a.png",
        "normal": "/w/n.png",
        "metallic_roughness": "/w/mr.png",
        "emission": "/w/e.png",
    }

    editor.build_material("/Game/Imports/Golem", "Golem", textures)

    by_role = {}
    for node in created["nodes"]:
        role = node.props["texture"].path.rsplit("T_Golem_", 1)[1]
        by_role[role] = (node.props["texture"].props, node.props["sampler_type"])
    # (sRGB, compression, sampler): 0/1/2 are TC_DEFAULT/TC_NORMALMAP/TC_MASKS and COLOR/NORMAL/MASKS.
    assert {
        role: (props["srgb"], props["compression_settings"], sampler) for role, (props, sampler) in by_role.items()
    } == {
        "base_color": (True, 0, 0),
        "normal": (False, 1, 1),
        "metallic_roughness": (False, 2, 2),
        "emission": (True, 0, 0),
    }
    assert by_role["normal"][0]["flip_green_channel"] is True
    assert all("flip_green_channel" not in props for role, (props, _s) in by_role.items() if role != "normal")
    wired = {
        (node.props["texture"].path.rsplit("T_Golem_", 1)[1], output, prop) for node, output, prop in created["links"]
    }
    assert wired == {
        ("base_color", "RGB", 0),
        ("normal", "RGB", 1),
        ("metallic_roughness", "G", 3),
        ("metallic_roughness", "B", 2),
        ("emission", "RGB", 4),
    }


def test_the_material_goes_on_every_slot_of_a_static_or_skeletal_mesh():
    class StaticMesh:
        def __init__(self):
            self.set = []

        def get_editor_property(self, key):
            assert key == "static_materials"
            return ["slot0", "slot1"]

        def set_material(self, index, material):
            self.set.append((index, material))

    class Slot:
        def __init__(self):
            self.material = None

        def set_editor_property(self, key, value):
            assert key == "material_interface"
            self.material = value

    class SkeletalMesh:
        def __init__(self):
            self.slots = [Slot(), Slot()]
            self.stored = None

        def get_editor_property(self, key):
            assert key == "materials"
            return self.slots

        def set_editor_property(self, key, value):
            assert key == "materials"
            self.stored = value

    static, skeletal = StaticMesh(), SkeletalMesh()
    assets = {"/m/static": static, "/m/skeletal": skeletal, "/m/material": "M"}
    unreal = SimpleNamespace(
        StaticMesh=StaticMesh,
        SkeletalMesh=SkeletalMesh,
        EditorAssetLibrary=SimpleNamespace(load_asset=assets.get),
    )
    editor = scene_import.UnrealEditor(unreal)

    editor.assign_material("/m/static", "/m/material")
    editor.assign_material("/m/skeletal", "/m/material")

    assert static.set == [(0, "M"), (1, "M")]
    assert [slot.material for slot in skeletal.stored] == ["M", "M"]


def test_an_ascii_fbx_path_on_the_line_after_its_key_is_refused(downloads):
    editor = FakeEditor()
    model = downloads / "golem.fbx"
    model.write_text('Texture: 1 {\n  FileName:\n  "\\\\server\\share\\a.png"\n}\n')

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "external_reference"
    assert editor.imports == []


@pytest.mark.parametrize("gap", ["\n  ", "\r\n\t", " \r \n"], ids=["lf", "crlf", "cr"])
def test_an_ascii_fbx_texture_on_the_line_after_its_key_is_copied(downloads, gap):
    editor = FakeEditor()
    model = downloads / "golem.fbx"
    model.write_text(
        f'Texture: 1 {{\n  FileName:{gap}"maps/albedo.png" ; the colour\n'
        f'  RelativeFilename:{gap}"maps/albedo.png"\n  FileName:{gap}"maps/gone.png"\n}}\n',
        newline="",
    )
    (downloads / "maps").mkdir()
    (downloads / "maps" / "albedo.png").write_bytes(b"png")

    result = scene_import.import_to_scene(_request(model, animation=False), editor)

    assert result["success"] is True, result
    assert editor.imports[0]["files"] == ["golem.fbx", "maps/albedo.png"]
    missing = [w["message"] for w in result["context"]["warnings"] if w["code"] == "missing_textures"]
    assert len(missing) == 1 and "gone.png" in missing[0] and "albedo" not in missing[0]


def test_imported_assets_name_the_files_they_were_copied_from(downloads, tmp_path):
    editor = FakeEditor()
    model = _ascii_fbx(downloads / "golem.fbx", "golem.png")
    (downloads / "golem.png").write_bytes(b"png")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "base.png").write_bytes(b"png")

    result = scene_import.import_to_scene(
        _request(model, textures={"base_color": str(elsewhere / "base.png")}, animation=False), editor
    )

    assert result["success"] is True, result
    (named,) = editor.sourced
    assert named["folder"] == "/Game/Imports/Stone_Golem"
    assert named["there"] is True and named["saved"] is False
    work = editor.imports[0]["file"].parent
    # Unreal's Reimport reads what an asset names; the work copies are deleted once the call returns.
    assert {os.path.basename(key): value for key, value in named["sources"].items()} == {
        "golem.fbx": str(model),
        "golem.png": os.path.realpath(downloads / "golem.png"),
        "base.png": os.path.realpath(elsewhere / "base.png"),
    }
    assert all(os.path.normcase(os.path.realpath(work)) in key for key in named["sources"])
    assert editor.saved == ["/Game/Imports/Stone_Golem"]


def _import_data(names, labels=None, fail=False):
    added = []

    class Data:
        def extract_filenames(self):
            if fail:
                raise RuntimeError("unreadable")
            return list(names)

        def extract_display_labels(self):
            return list(labels or [""] * len(names))

        def scripted_add_filename(self, path, index, label):
            added.append((path, index, label))

    return Data(), added


class _ImportedAsset:
    def __init__(self, data):
        self.data = data
        self.modified = 0

    def get_editor_property(self, name):
        if self.data is None:
            raise Exception(f"no property {name}")  # noqa: TRY002 - what the editor raises
        return self.data

    def modify(self, always_mark_dirty=True):
        self.modified += 1
        return True


def test_the_editor_points_each_asset_at_the_file_it_was_copied_from(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    for name in ("golem.fbx", "golem.png"):
        (work / name).write_bytes(b"x")
    mesh_data, mesh_added = _import_data(
        [str(work / "golem.fbx").replace("\\", "/"), str(work / "golem.fbx")], ["Geometry", "Skinning"]
    )
    texture_data, texture_added = _import_data([str(work / "golem.png")])
    other_data, other_added = _import_data(["/elsewhere/a.png"])
    broken_data, _broken_added = _import_data([], fail=True)
    assets = {
        "/Game/I/SM_Golem": _ImportedAsset(mesh_data),
        "/Game/I/T_Golem": _ImportedAsset(texture_data),
        "/Game/I/M_Golem": _ImportedAsset(None),
        "/Game/I/T_Other": _ImportedAsset(other_data),
        "/Game/I/T_Broken": _ImportedAsset(broken_data),
    }
    unreal = SimpleNamespace(
        EditorAssetLibrary=SimpleNamespace(
            list_assets=lambda folder, recursive=True: sorted(assets), load_asset=assets.get
        )
    )
    sources = scene_import.copied_from({work / "golem.fbx": "/downloads/golem.fbx", work / "golem.png": "/d/golem.png"})

    scene_import.UnrealEditor(unreal).name_sources("/Game/I", sources)

    assert mesh_added == [("/downloads/golem.fbx", 0, "Geometry"), ("/downloads/golem.fbx", 1, "Skinning")]
    assert texture_added == [("/d/golem.png", 0, "")]
    assert other_added == []
    assert [assets[path].modified for path in sorted(assets)] == [0, 1, 0, 1, 0]


def test_an_fbx_path_through_a_link_to_a_share_is_refused(downloads):
    editor = FakeEditor()
    _symlink(downloads / "textures", "//server/share")
    # Unreal's FBX importer opens the absolute path the FBX gives before it looks beside the copy.
    model = _ascii_fbx(downloads / "golem.fbx", str(downloads / "textures" / "a.png"))

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "external_reference"
    assert editor.imports == []


def test_the_static_fallback_needs_an_empty_folder(downloads):
    editor = FakeEditor()
    editor.skeletal_meshes = False
    imported = editor.import_file

    def import_file(filename, folder, name, fbx=None):
        if fbx and fbx["skeletal"]:
            editor.folders.setdefault(folder, []).append((f"{folder}/SK_Left.SK_Left", "Skeleton"))
        return imported(filename, folder, name, fbx)

    editor.import_file = import_file
    removed = []
    # The removal of the skeletal import's leftovers fails (and is only logged).
    editor.delete_folder = removed.append
    model = _ascii_fbx(downloads / "golem.fbx")
    request = _request(model, animation=True)

    result = scene_import.import_to_scene(request, editor)

    assert result["error"] == "import_failed"
    assert [item["fbx"] for item in editor.imports] == [{"skeletal": True, "animation": True}]


# ── qa follow-ups ─────────────────────────────────────────────────────────────


def _glb_bytes(document, binary: bytes = b"", length=None) -> bytes:
    """A GLB with a JSON chunk (*document*, or raw JSON text) and, given *binary*, a BIN chunk."""
    data = (document if isinstance(document, str) else json.dumps(document)).encode()
    data += b" " * (-len(data) % 4)
    body = struct.pack("<II", len(data), 0x4E4F534A) + data
    if binary:
        body += struct.pack("<II", len(binary), 0x004E4942) + binary
    return struct.pack("<4sII", b"glTF", 2, 12 + len(body) if length is None else length) + body


def _cut(content: bytes, size: int, header: bool = False) -> bytes:
    """*content* cut to *size* bytes; with *header*, the GLB header gives the new size too."""
    content = content[:size]
    return content[:8] + struct.pack("<I", size) + content[12:] if header else content


def _record_readlink(monkeypatch):
    """os.readlink, recorded; a path under /net is never read (that would ask the network)."""
    seen = []
    real = os.readlink

    def readlink(path, *args, **kwargs):
        seen.append(str(path))
        if str(path).replace("\\", "/").lower().startswith(("/net", "/network")):
            raise OSError(22, "not read in a test")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "readlink", readlink)
    return seen


_DOCUMENT = {"asset": {"version": "2.0"}, "buffers": [{"byteLength": 64}]}
_WHOLE = _glb_bytes(_DOCUMENT, b"\0" * 64)


@pytest.mark.parametrize(
    "content",
    [
        # The binary chunk cut short; the header still gives the whole length.
        _cut(_WHOLE, len(_WHOLE) - 40),
        # The header gives a length that does not even hold the JSON chunk.
        _glb_bytes(_DOCUMENT, b"\0" * 64, length=24),
        # The header was rewritten to the cut size, but the binary chunk still runs past it.
        _cut(_WHOLE, len(_WHOLE) - 40, header=True),
        # Cut inside the JSON chunk.
        _cut(_WHOLE, 30),
        # Not a GLB at all.
        b"not a glb at all",
    ],
    ids=["binary-cut", "short-header", "chunk-past-end", "json-cut", "not-glb"],
)
def test_a_glb_that_cannot_be_read_whole_is_refused_before_the_import(downloads, content):
    editor = FakeEditor()
    model = downloads / "golem.glb"
    model.write_bytes(content)

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "model_unreadable", result
    assert editor.imports == []


def test_a_whole_glb_with_a_binary_chunk_is_imported(downloads):
    editor = FakeEditor()
    model = downloads / "golem.glb"
    model.write_bytes(_WHOLE)

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["success"] is True, result


@pytest.mark.parametrize(
    "text",
    [
        '{"asset":{"version":"2.0"},"images":[{"uri":"//server/share/a.png"}],"images":[]}',
        '{"asset":{"version":"2.0"},"images":[{"uri":"//server/share/a.png","uri":"a.png"}]}',
        '{"asset":{"version":"2.0"},"buffers":[{"uri":"../hidden.bin"}],"buffers":[]}',
    ],
)
@pytest.mark.parametrize("suffix", [".glb", ".gltf"])
def test_a_gltf_giving_a_key_twice_is_refused(downloads, text, suffix):
    # Readers differ on which of the two counts; Python's json keeps the last.
    editor = FakeEditor()
    model = downloads / f"golem{suffix}"
    model.write_bytes(_glb_bytes(text) if suffix == ".glb" else text.encode())

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "model_unreadable", result
    assert editor.imports == []


def test_a_gltf_cut_short_is_refused(downloads):
    editor = FakeEditor()
    model = downloads / "golem.gltf"
    model.write_text('{"asset": {"version": "2.0"}, "buffers": [{"uri": "golem.b')

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "model_unreadable", result
    assert editor.imports == []


@pytest.mark.parametrize("target", ["outside", "//server/share"])
def test_a_glb_buffer_through_a_link_out_of_its_folder_is_an_external_reference(downloads, tmp_path, target):
    editor = FakeEditor()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data.bin").write_bytes(b"bin")
    _symlink(downloads / "sub", outside if target == "outside" else target, directory=True)
    model = _glb(downloads / "golem.glb", {"asset": {"version": "2.0"}, "buffers": [{"uri": "sub/data.bin"}]})

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "external_reference", result
    assert editor.imports == []


def test_a_missing_glb_buffer_is_still_a_missing_file(downloads):
    editor = FakeEditor()
    model = _glb(downloads / "golem.glb", {"asset": {"version": "2.0"}, "buffers": [{"uri": "gone.bin"}]})

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "file_not_found", result


def _hidden_below_a_link(tmp_path) -> Path:
    """tmp_path/maps/mj/hidden.png, where mj is a link to a folder elsewhere."""
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "hidden.png").write_bytes(b"hidden")
    maps = tmp_path / "maps"
    maps.mkdir()
    _symlink(maps / "mj", hidden, directory=True)
    return maps / "mj" / "hidden.png"


def test_a_listed_texture_below_a_linked_folder_elsewhere_is_left_out(downloads, tmp_path):
    editor = FakeEditor()
    image = downloads / "golem.png"
    image.write_bytes(b"png")
    model = _glb(downloads / "golem.glb")
    textures = {"base_color": str(image), "normal": str(_hidden_below_a_link(tmp_path))}

    result = scene_import.import_to_scene(_request(model, textures=textures), editor)

    assert sorted(editor.materials[0]["textures"]) == ["base_color"]
    warning = result["context"]["warnings"][0]
    assert warning["code"] == "missing_textures" and "normal" in warning["message"]


def test_the_older_meshy_tool_leaves_out_a_texture_below_a_linked_folder(scripts, monkeypatch, downloads, tmp_path):
    editor = FakeEditor()
    monkeypatch.setattr(scripts.model, "import_to_scene", lambda request: scene_import.import_to_scene(request, editor))
    model = _glb(downloads / "orb.glb")
    image = downloads / "orb.png"
    image.write_bytes(b"png")

    result = scripts.model.import_model(
        source_path=str(model), textures={"base_color": str(image), "normal": str(_hidden_below_a_link(tmp_path))}
    )

    assert result["success"] is True, result
    assert sorted(editor.materials[0]["textures"]) == ["base_color"]


def test_a_model_folder_named_through_a_link_keeps_a_linked_texture_out(downloads, tmp_path):
    # The same folder under two names, as /tmp and /private/tmp on macOS or \\?\C:\ and C:\ on Windows.
    alias = tmp_path / "alias"
    _symlink(alias, downloads, directory=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.png").write_bytes(b"private")
    _symlink(downloads / "sub", outside, directory=True)
    (downloads / "golem.png").write_bytes(b"png")
    _glb(downloads / "golem.glb")
    textures = {
        "base_color": str(alias / "golem.png"),
        "normal": str(downloads / "sub" / "private.png"),
        "roughness": str(alias / "sub" / "private.png"),
    }

    for given in (alias / "golem.glb", downloads / "golem.glb"):
        editor = FakeEditor()
        result = scene_import.import_to_scene(_request(given, textures=textures), editor)
        assert sorted(editor.materials[0]["textures"]) == ["base_color"], given
        message = result["context"]["warnings"][0]["message"]
        assert "normal" in message and "roughness" in message


def test_a_model_folder_named_in_another_case_keeps_a_linked_texture_out(downloads, tmp_path):
    upper = downloads.parent / downloads.name.upper()
    if not upper.is_dir():
        pytest.skip("this file system tells upper and lower case apart")
    editor = FakeEditor()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.png").write_bytes(b"private")
    _symlink(downloads / "sub", outside, directory=True)
    (downloads / "golem.png").write_bytes(b"png")
    _glb(downloads / "golem.glb")
    textures = {"base_color": str(downloads / "golem.png"), "normal": str(downloads / "sub" / "private.png")}

    scene_import.import_to_scene(_request(upper / "golem.glb", textures=textures), editor)

    assert sorted(editor.materials[0]["textures"]) == ["base_color"]


@pytest.mark.parametrize(
    "name",
    ["\\??\\UNC\\server\\share\\a.png", "/??/UNC/server/share/a.png", "\\??\\GLOBALROOT\\Device\\Mup\\server\\a.png"],
)
def test_an_nt_path_is_refused_before_anything_reads_it(monkeypatch, downloads, name):
    editor = FakeEditor()
    seen = _record_readlink(monkeypatch)
    model = _ascii_fbx(downloads / "golem.fbx", name)

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "external_reference"
    assert editor.imports == []
    assert not any("server" in path for path in seen)


def test_the_older_meshy_tool_never_opens_an_nt_path(scripts, monkeypatch):
    monkeypatch.setattr(scripts.model, "import_to_scene", lambda request: pytest.fail("forwarded"))
    # On Windows, \??\UNC\... counts as an absolute path.
    monkeypatch.setattr(scripts.model.os.path, "isabs", lambda path: True)
    seen = _record_isfile(monkeypatch, scripts.model)

    result = scripts.model.import_model(source_path="\\??\\UNC\\server\\share\\orb.glb")

    assert result["success"] is False
    assert seen == []


_NOT_ON_WINDOWS = pytest.mark.skipif(os.name == "nt", reason="the automounted /net is a macOS and Linux folder")


@pytest.mark.parametrize(
    "path",
    [
        "\\??\\UNC\\server\\share\\a.png",
        "\\??\\C:\\textures\\a.png",
        "/??/UNC/server/share/a.png",
        pytest.param("/net/server/share/a.png", marks=_NOT_ON_WINDOWS),
        pytest.param("/Network/Servers/server/a.png", marks=_NOT_ON_WINDOWS),
        pytest.param("/NET/server/a.png", marks=_NOT_ON_WINDOWS),
        pytest.param("/./net/server/a.png", marks=_NOT_ON_WINDOWS),
        pytest.param("/Users/../net/server/a.png", marks=_NOT_ON_WINDOWS),
        pytest.param("//net/server/a.png", marks=_NOT_ON_WINDOWS),
    ],
)
def test_nt_and_automounted_paths_are_network_paths(path):
    from meshy_dcc_unreal import _model_files

    assert _model_files.network_path(path)


@pytest.mark.parametrize("path", ["\\\\?\\C:\\models\\a.png", "/Users/me/net/a.png", "/network-drive/a.png", "/netx"])
def test_local_paths_that_look_alike_are_not_network_paths(path):
    from meshy_dcc_unreal import _model_files

    assert not _model_files.network_path(path)


@_NOT_ON_WINDOWS
@pytest.mark.parametrize(
    ("target", "written"), [("/net/server/share", "textures/a.png"), ("/", "textures/net/server/a.png")]
)
def test_a_link_into_an_automounted_folder_is_never_followed(monkeypatch, downloads, target, written):
    editor = FakeEditor()
    _symlink(downloads / "textures", target, directory=True)
    seen = _record_readlink(monkeypatch)
    model = _ascii_fbx(downloads / "golem.fbx", str(downloads / written))

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "external_reference"
    assert editor.imports == []
    assert not any(path.lower().startswith("/net") for path in seen)


def test_a_model_that_cannot_be_read_names_no_local_folder(downloads):
    editor = FakeEditor()
    model = _glb(downloads / "golem.glb")
    model.chmod(0)
    try:
        if os.access(model, os.R_OK):
            pytest.skip("this account reads the file anyway")
        result = scene_import.import_to_scene(_request(model), editor)
    finally:
        model.chmod(0o644)

    assert result["error"] == "model_unreadable"
    assert "golem.glb" in result["message"]
    assert str(downloads) not in repr(result)


def test_a_model_path_with_a_nul_byte_is_not_echoed(downloads):
    result = scene_import.import_to_scene(_request(downloads / "golem\x00.glb"), FakeEditor())

    assert result["error"] == "file_not_found"
    assert "\x00" not in result["message"] and "\x00" not in result["context"]["error_message"]


def test_an_editor_error_naming_the_work_copy_names_only_the_file(downloads):
    editor = FakeEditor()
    model = _glb(downloads / "golem.glb")

    def import_file(filename, folder, name, fbx=None):
        raise RuntimeError(f"Failed to import {filename}")

    editor.import_file = import_file

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "import_failed"
    assert "golem.glb" in result["message"]
    assert "meshy-dcc-unreal-import-" not in result["message"]


def test_a_copy_error_names_no_local_folder(monkeypatch, downloads):
    editor = FakeEditor()
    model = _glb(downloads / "golem.glb")

    def denied(source, destination, *_args, **_kwargs):
        raise PermissionError(13, "Permission denied", str(destination))

    monkeypatch.setattr(scene_import.shutil, "copyfile", denied)

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "copy_failed"
    assert "Permission denied" in result["message"]
    assert "meshy-dcc-unreal-import-" not in repr(result) and str(downloads) not in repr(result)


@pytest.mark.parametrize("kind", ["glb", "gltf"])
def test_a_copy_error_quoting_both_paths_names_only_the_files(monkeypatch, downloads, kind):
    editor = FakeEditor()
    if kind == "glb":
        model = _glb(downloads / "golem.glb")
    else:
        (downloads / "golem.bin").write_bytes(b"\0" * 8)
        model = downloads / "golem.gltf"
        model.write_text(json.dumps({"asset": {"version": "2.0"}, "buffers": [{"uri": "golem.bin"}]}))

    def same(source, destination, *_args, **_kwargs):
        # As shutil writes it: both paths quoted with repr.
        raise shutil.SameFileError(f"{str(source)!r} and {str(destination)!r} are the same file")

    monkeypatch.setattr(scene_import.shutil, "copyfile", same)

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "copy_failed", result
    for text in (result["message"], result["context"]["error_message"]):
        assert "golem" in text and "are the same file" in text, text
        # Neither the model's folder nor the copy folder, in any spelling.
        assert "downloads" not in text and downloads.parent.name not in text, text
        assert "meshy-dcc-unreal-import-" not in text, text
    assert editor.imports == []


def test_the_older_meshy_tool_names_no_local_folder(scripts, monkeypatch, downloads):
    monkeypatch.setattr(scripts.model, "import_to_scene", lambda request: pytest.fail("forwarded"))
    model = _glb(downloads / "orb.glb")

    for arguments in (
        {"source_path": str(downloads / "missing.glb")},
        {"source_path": str(model), "textures": {"base_color": str(downloads / "missing.png")}},
    ):
        result = scripts.model.import_model(**arguments)
        assert result["success"] is False
        assert "missing." in repr(result) and str(downloads) not in repr(result)


def test_an_ascii_fbx_with_old_mac_line_ends_is_read_line_by_line(downloads):
    editor = FakeEditor()
    model = downloads / "golem.fbx"
    head = b"; FBX 7.4.0 project file\r" + b"; padding line\r" * 2000
    model.write_bytes(head + b'Texture: 1 {\r\tFileName: "C:\\\\work\\\\a.png"\r}\r')

    assert scene_import.import_to_scene(_request(model), editor)["success"] is True
    model.write_bytes(head + b'Texture: 1 {\r\tFileName: "\\\\\\\\server\\\\share\\\\a.png"\r}\r')
    assert scene_import.import_to_scene(_request(model), editor)["error"] == "external_reference"


@pytest.mark.parametrize(
    "line",
    [
        '; FileName: "https://host/a.png"',
        '\t; RelativeFilename:\n\t"https://host/a.png"',
        'Original|FileName: "https://host/a.png"',
        '\tP: "Original|FileName", "KString", "", "", "https://host/a.png"',
    ],
)
def test_a_url_in_an_fbx_comment_or_original_file_name_is_not_a_texture_path(downloads, line):
    editor = FakeEditor()
    model = downloads / "golem.fbx"
    model.write_text(f"; FBX 7.4.0 project file\nObjects:  {{\n{line}\n}}\n", encoding="utf-8")

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["success"] is True, result


def test_a_comment_between_an_fbx_key_and_its_path_does_not_hide_the_path(downloads):
    editor = FakeEditor()
    model = downloads / "golem.fbx"
    model.write_text('Texture: 1 {\n  FileName: ; the texture\n  "\\\\server\\share\\a.png"\n}\n', encoding="utf-8")

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "external_reference"
    assert editor.imports == []


def test_an_error_quoting_a_path_in_another_spelling_names_only_the_file():
    from meshy_dcc_unreal import _model_files

    error = RuntimeError("Could not load C:\\Users\\me\\dl\\chair.glb from C:/Users/me/dl\x00")

    said = _model_files.reason(error, "\\\\?\\C:\\Users\\me\\dl\\chair.glb", "\\\\?\\C:\\Users\\me\\dl")

    assert said == "Could not load chair.glb from dl"


@pytest.mark.skipif(os.name != "nt", reason="how Windows writes where a junction leads")
@pytest.mark.parametrize(
    ("target", "network"),
    [
        ("\\\\?\\C:\\Windows", False),
        ("\\??\\C:\\Windows", False),
        ("\\\\?\\UNC\\server\\share", True),
        ("\\\\?\\Volume{12345678-0000-0000-0000-000000000000}\\data", True),
    ],
)
def test_a_junction_is_followed_only_to_a_local_drive(monkeypatch, target, network):
    from meshy_dcc_unreal import _model_files

    link = "C:\\meshy-test-link"
    monkeypatch.setattr(
        _model_files.os, "readlink", lambda path, *a, **k: target if str(path) == link else _no_link(path)
    )

    assert _model_files.link_reaches_network(link + "\\a.png") is network


def _no_link(path):
    raise OSError(22, "not a link")


def test_the_fbm_folder_keeps_the_name_the_fbx_reads_it_by(downloads):
    # A long stem is cut for the model copy; the FBX's relative texture paths still name the whole one.
    editor = FakeEditor()
    stem = "golem_" + "x" * 70
    (downloads / f"{stem}.fbm").mkdir()
    (downloads / f"{stem}.fbm" / "a.png").write_bytes(b"png")
    model = _ascii_fbx(downloads / f"{stem}.fbx", f"{stem}.fbm/a.png")

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["success"] is True, result
    assert f"{stem}.fbm" in editor.imports[0]["siblings"]


# ── more preflight cases ──────────────────────────────────────────────────────


_FAR = "\n" * 9000


@pytest.mark.parametrize(
    "line",
    [
        f'\tP: "Path", "KString", "XRefUrl", "",{_FAR}"\\\\server\\share\\a.png"',
        f'\tP: "Path", "KString", "XRefUrl",{_FAR}"", "\\\\server\\share\\a.png"',
        f'\tP: "Path", "KString", "XRefUrl"{_FAR}, "", "\\\\server\\share\\a.png"',
        f'\tP: "RelPath", "charptr", "",{_FAR}"\\\\server\\share\\a.png"',
        f'\tP: "RelPath", "charptr"{_FAR}, "", "\\\\server\\share\\a.png"',
        f'\tFileName{_FAR}: "\\\\server\\share\\a.png"',
        f'\tRelativeFilename{_FAR}: "\\\\server\\share\\a.png"',
        f'\tFilename:{_FAR}"\\\\server\\share\\a.png"',
        "\tFileName:" + "\n; padding" * 1200 + '\n"\\\\server\\share\\a.png"',
    ],
    ids=[
        "xrefurl-value",
        "xrefurl-flag",
        "xrefurl-comma",
        "charptr-value",
        "charptr-comma",
        "filename-colon",
        "relativefilename-colon",
        "filename-value",
        "filename-comments",
    ],
)
def test_an_fbx_path_too_far_from_its_key_to_read_is_refused(downloads, line):
    editor = FakeEditor()
    model = downloads / "golem.fbx"
    model.write_text(f"; FBX 7.4.0 project file\nObjects:  {{\n{line}\n}}\n", encoding="utf-8")

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "model_unreadable", result
    assert editor.imports == []


@pytest.mark.parametrize("trailing", [1, 4, 7])
def test_a_glb_with_a_few_bytes_after_its_last_chunk_is_refused(downloads, trailing):
    # The header's length takes them in, so they are a chunk cut short, not padding after the file.
    editor = FakeEditor()
    whole = _glb_bytes({"asset": {"version": "2.0"}})
    model = downloads / "golem.glb"
    model.write_bytes(whole[:8] + struct.pack("<I", len(whole) + trailing) + whole[12:] + b"\0" * trailing)

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "model_unreadable", result
    assert editor.imports == []


def _simulated_root(monkeypatch, links, aliases=()):
    """through_link on paths of the given flavour, with *links* the only links, and *aliases* the root folders
    the system keeps as links."""
    from pathlib import PurePosixPath, PureWindowsPath

    from meshy_dcc_unreal import _model_files

    flavour = PureWindowsPath if any(":" in link for link in links) else PurePosixPath
    monkeypatch.setattr(_model_files, "Path", flavour)
    monkeypatch.setattr(_model_files, "local_form", lambda text: text)
    monkeypatch.setattr(_model_files, "is_link", lambda path: str(path) in links)
    monkeypatch.setattr(_model_files, "_ROOT_ALIASES", frozenset(aliases), raising=False)
    return lambda text: _model_files.through_link(flavour(text))


@pytest.mark.parametrize(
    ("path", "links"),
    [
        # A junction right below a drive: a user may make one there.
        ("C:\\junc\\a.png", {"C:\\junc"}),
        ("D:\\junc\\maps\\a.png", {"D:\\junc"}),
        # A link that is itself the file, right below the root.
        ("C:\\evil.png", {"C:\\evil.png"}),
        ("/evil.png", {"/evil.png"}),
        # A folder right below the root that the system does not keep as a link.
        ("/junc/a.png", {"/junc"}),
    ],
)
def test_a_link_right_below_the_root_counts(monkeypatch, path, links):
    through_link = _simulated_root(monkeypatch, links, aliases=("tmp", "var", "etc"))

    assert through_link(path) is True


@pytest.mark.parametrize("path", ["/tmp/a.png", "/var/folders/x/a.png", "/private/var/a.png", "/TMP/a.png"])
def test_the_system_folders_macos_keeps_as_links_do_not_count(monkeypatch, path):
    through_link = _simulated_root(monkeypatch, {"/tmp", "/var", "/etc", "/TMP"}, aliases=("tmp", "var", "etc"))

    assert through_link(path) is False


def test_a_system_folder_link_counts_where_the_system_keeps_none(monkeypatch):
    through_link = _simulated_root(monkeypatch, {"/tmp"}, aliases=())

    assert through_link("/tmp/a.png") is True


def test_the_system_folder_itself_still_counts_as_the_file(monkeypatch):
    through_link = _simulated_root(monkeypatch, {"/tmp"}, aliases=("tmp", "var", "etc"))

    assert through_link("/tmp") is True


@pytest.mark.skipif(sys.platform != "darwin", reason="the root folders macOS keeps as links into /private")
def test_macos_temporary_folders_are_not_links_on_the_way():
    from meshy_dcc_unreal import _model_files

    assert _model_files.through_link(Path("/tmp/meshy-dcc-no-such-file.png")) is False
    assert _model_files.through_link(Path("/var/folders/meshy-dcc-no-such-file.png")) is False


def _no_control_characters(text: str) -> bool:
    return not any(ord(character) < 0x20 or character == "\x7f" for character in text)


# Windows file names cannot hold control characters, so these models cannot exist there.
_CONTROL_NAMES = pytest.mark.skipif(os.name == "nt", reason="Windows file names cannot hold control characters")


@_CONTROL_NAMES
def test_control_characters_in_a_model_name_are_not_echoed(downloads):
    editor = FakeEditor()
    model = downloads / "golem\x1b[31m\x07.glb"
    model.write_bytes(b"glTF")

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "model_unreadable", result
    for text in (result["message"], result["context"]["error_message"]):
        assert "golem" in text and _no_control_characters(text), text
    assert editor.imports == []


@pytest.mark.parametrize("name", ["golem.gltf", pytest.param("golem\x1b.gltf", marks=_CONTROL_NAMES)])
def test_control_characters_in_a_missing_image_name_are_not_echoed(downloads, name):
    editor = FakeEditor()
    model = downloads / name
    model.write_text(json.dumps({"asset": {"version": "2.0"}, "images": [{"uri": "bad%07%1b.png"}]}))

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["success"] is True, result
    messages = [warning["message"] for warning in result["context"]["warnings"]]
    assert any("bad" in message for message in messages), messages
    assert all(_no_control_characters(message) for message in messages), messages


@_CONTROL_NAMES
def test_control_characters_in_an_editor_error_are_not_echoed(downloads):
    editor = FakeEditor()
    model = _glb(downloads / "golem\x1b[31m.glb")

    def refuse(*_args, **_kwargs):
        raise RuntimeError("the importer stopped")

    editor.import_file = refuse

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "import_failed", result
    assert "golem" in result["message"] and _no_control_characters(result["message"]), result["message"]


def test_a_line_end_in_an_editor_error_reads_as_a_space(downloads):
    editor = FakeEditor()
    model = _glb(downloads / "golem.glb")

    def refuse(_folder):
        raise RuntimeError("Failed to save\nPackage /Game/Imports/Stone_Golem")

    editor.save_folder = refuse

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["success"] is True, result
    messages = [warning["message"] for warning in result["context"]["warnings"]]
    assert any("Failed to save Package" in message for message in messages), messages


@pytest.mark.parametrize(
    "folder",
    [
        "C:\\Users\\me\\AppData\\Local\\Temp\\meshy-dcc-copy",
        "\\\\?\\C:\\Temp\\meshy-dcc-copy",
        "/tmp/meshy-dcc-copy",
        # repr escapes these, so the quoted path is not written as the path is.
        "C:\\Users\\Jo\xa0Doe\\meshy-dcc-copy",
        "C:\\Users\\Jo\u200bDoe\\meshy-dcc-copy",
        "/home/me/golem\x1b/meshy-dcc-copy",
        "/home/o'neil/meshy-dcc-copy",
        '/home/o\'neil "q"/meshy-dcc-copy',
    ],
)
def test_an_error_quoting_a_path_names_only_the_file(folder):
    from meshy_dcc_unreal import _model_files

    sep = "/" if folder.startswith("/") else "\\"
    source, destination = folder + sep + "a" + sep + "base_color.png", folder + sep + "base_color.png"
    # shutil quotes both paths with repr, which doubles each backslash.
    said = _model_files.reason(
        shutil.SameFileError(f"{source!r} and {destination!r} are the same file"), source, destination
    )

    assert "meshy-dcc-copy" not in said and said.count("base_color.png") == 2, said
    assert said.endswith(" are the same file"), said


# ── an FBX Unreal could not read ──────────────────────────────────────────────

_FBX_HEAD = b"Kaydara FBX Binary  \x00\x1a\x00"


def _binary_fbx(*names: bytes, version: int = 7400) -> bytes:
    """A binary FBX with one empty top-level node per name."""
    record = struct.Struct("<QQQB" if version >= 7500 else "<IIIB")
    data = _FBX_HEAD + struct.pack("<I", version)
    for name in names:
        data += record.pack(len(data) + record.size + len(name), 0, 0, len(name)) + name
    return data + b"\0" * record.size


@pytest.mark.parametrize("animation", [False, True])
@pytest.mark.parametrize(
    ("content", "said"),
    [
        (b"", "is empty"),
        (_FBX_HEAD, "is cut short"),
        (_FBX_HEAD + struct.pack("<I", 7400) + b"\xff" * 512, "is cut short"),
        (_binary_fbx(b"Objects", b"Connections")[:60], "is cut short"),
        (_binary_fbx(b"Objects", b"Connections", version=7700)[:70], "is cut short"),
        # Between the last node and the end of the record that closes the list.
        (_binary_fbx(b"Objects", b"Connections")[:-13], "is cut short"),
        (_binary_fbx(b"Objects", b"Connections")[:-12], "is cut short"),
        (_binary_fbx(b"Objects", b"Connections", version=7700)[:-1], "is cut short"),
        # After an inner block.
        (b"; FBX 7.4.0 project file\nObjects:  {\n  Vertices: *9 {\n  }\n  LayerElementUV: 0 {\n  }\n", "is cut short"),
        (bytes(range(256)) * 64, "is not an FBX file"),
        (b"; FBX 7.4.0 project file\nObjects:  {\n  Geometry: 1 {\n    Vertices: *9 {\n      a: 0,0", "is cut short"),
    ],
)
def test_a_damaged_fbx_that_gave_no_mesh_is_a_failed_import(downloads, content, said, animation):
    editor = FakeEditor(mesh_kind="Material")
    editor.skeletal_meshes = False
    model = downloads / "golem.fbx"
    model.write_bytes(content)

    result = scene_import.import_to_scene(_request(model, animation=animation), editor)

    assert result["error"] == "model_unreadable"
    assert said in result["message"]
    assert result["_meta"] == {"dcc.error": {"type": "ModelFileError"}}
    assert str(downloads) not in json.dumps(result)
    assert editor.deleted[-1] == "/Game/Imports/Stone_Golem"


@pytest.mark.parametrize(
    "content",
    [
        _binary_fbx(b"Objects"),
        _binary_fbx(b"Objects", version=7700),
        b"; FBX 7.4.0 project file\nObjects:  {\n}\n",
        b'; FBX 7.4.0 project file\nObjects:  {\n  Note: "{"\n}\nCreator: "x"\n; the { end\n',
    ],
)
def test_a_whole_fbx_without_a_mesh_still_imports_nothing(downloads, content):
    editor = FakeEditor(mesh_kind="Material")
    model = downloads / "golem.fbx"
    model.write_bytes(content)

    result = scene_import.import_to_scene(_request(model), editor)

    assert result["error"] == "nothing_imported"


def test_an_fbx_unreal_took_a_mesh_from_is_imported_whatever_it_looks_like(downloads):
    model = downloads / "golem.fbx"
    model.write_bytes(_binary_fbx(b"Objects", b"Connections")[:60])

    assert scene_import.import_to_scene(_request(model), FakeEditor())["success"] is True
