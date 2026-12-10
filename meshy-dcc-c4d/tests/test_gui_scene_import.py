"""``cinema4d_scene__import_model`` and the GUI instance's declarations, with a fake transport.

Contract-level only: the transport stands in for the plugin inside Cinema 4D.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
from pathlib import Path
from typing import Any, Optional

import pytest
import yaml
from meshy_dcc_core.asset_import import ImportToSceneRequest, ImportToSceneResult

from meshy_dcc_c4d import capability
from meshy_dcc_c4d.gui import scene_import, tools
from meshy_dcc_c4d.gui.server import handle_stop_request
from meshy_dcc_c4d.gui.transport import SceneTransport, TransportError

ROOT = Path(__file__).parents[1]
GUI_SKILL = ROOT / "src" / "meshy_dcc_c4d" / "gui" / "skills" / "cinema4d-scene"


class FakeTransport(SceneTransport):
    kind = "fake"

    def __init__(self, folder: str = "", build: int = 2027100, nodes=("Chair",)) -> None:
        self.document = {"name": "scene.c4d", "folder": folder, "changed": False, "fps": 25}
        self.build = build
        self.nodes = list(nodes)
        self.imports: list[tuple[str, bool]] = []
        self.seen_files: list[str] = []
        self.error: Optional[TransportError] = None
        self.quit_error: Optional[TransportError] = None

    def health(self) -> dict[str, Any]:
        return {
            "cinema4d_version": self.build,
            "python_version": "3.11.4",
            "document": self.document,
        }

    def inspect_scene(self) -> dict[str, Any]:
        return {"document": self.document, "objects": []}

    def import_file(self, path: str, *, materials: bool = True) -> dict[str, Any]:
        self.imports.append((path, materials))
        self.seen_files = sorted(
            str(item.relative_to(Path(path).parent)).replace("\\", "/")
            for item in Path(path).parent.rglob("*")
            if item.is_file()
        )
        if self.error is not None:
            raise self.error
        return {
            "merged": True,
            "objects": [
                {"name": name, "type": "Null", "descendants": 2} for name in self.nodes
            ],
            "materials": ["Chair_mat"] if self.nodes else [],
            "layers": [],
            "undo_step": bool(self.nodes),
            "restored_settings": [{"setting": "fps", "importer_set": 30, "kept": 25}],
            "textures": [],
            "missing_textures": [],
            "merge_secs": 0.2,
            "document": self.document,
        }

    def request_quit(self, discard_unsaved: bool) -> dict[str, Any]:
        if self.quit_error is not None:
            raise self.quit_error
        return {"quitting": True, "discarded": ["scene.c4d"] if discard_unsaved else []}


@pytest.fixture
def download(tmp_path: Path) -> Path:
    """A download folder like the one Core deletes after the import."""
    folder = tmp_path / "downloads" / "job-1"
    folder.mkdir(parents=True)
    (folder / "chair.glb").write_bytes(b"glTF\x02\x00\x00\x00")
    return folder


def _request(model: Path, **overrides: Any) -> dict[str, Any]:
    request = ImportToSceneRequest.from_dict(
        {
            "descriptor": {
                "asset_id": "task-123",
                "variants": [{"local_path": str(model), "format": model.suffix[1:]}],
            },
            "material_mode": "as_authored",
        }
    ).to_dict()
    request.update(overrides)
    return request


def test_standard_request_imports_and_returns_a_standard_result(download, tmp_path):
    document = tmp_path / "project"
    document.mkdir()
    transport = FakeTransport(folder=str(document))

    result = scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert result["success"] is True
    context = ImportToSceneResult.from_dict(result["context"])
    assert context.success is True
    assert context.imported_nodes == ["Chair"]
    (imported, materials), = transport.imports
    assert materials is True
    assert Path(imported).parent.parent == document / "tex" / "meshy_imports"
    assert context.extra["stored_in"] == "document_folder"
    assert context.extra["undo_step"] is True
    codes = [warning.code for warning in context.warnings]
    assert "unsaved_document" not in codes
    # The importer's frame-rate change was undone and is reported.
    assert any("fps" in warning.message for warning in context.warnings)


def test_imported_nodes_are_names_without_paths(download, tmp_path):
    transport = FakeTransport(folder=str(tmp_path), nodes=("Scene", "Chair_LOD0"))

    result = scene_import.import_model(transport, **_request(download / "chair.glb"))

    nodes = result["context"]["imported_nodes"]
    assert nodes == ["Scene", "Chair_LOD0"]
    assert all("/" not in node and "\\" not in node for node in nodes)


def test_textures_survive_deleting_the_download_folder(download, tmp_path):
    other = tmp_path / "downloads" / "textures-elsewhere"
    other.mkdir(parents=True)
    (other / "base.png").write_bytes(b"\x89PNG")
    (download / "chair.fbm").mkdir()
    (download / "chair.fbm" / "normal.png").write_bytes(b"\x89PNG")
    (download / "chair.fbx").write_bytes(b"Kaydara FBX Binary")
    (download / "chair.glb").unlink()
    document = tmp_path / "project"
    document.mkdir()
    transport = FakeTransport(folder=str(document))
    request = _request(download / "chair.fbx")
    request["descriptor"]["extra"] = {"textures": {"base_color": str(other / "base.png")}}

    result = scene_import.import_model(transport, **request)
    shutil.rmtree(tmp_path / "downloads")

    assert result["success"] is True
    folder = Path(result["context"]["extra"]["import_folder"])
    assert transport.seen_files == [
        "chair.fbm/normal.png",
        "chair.fbx",
        "textures/base_color_base.png",
    ]
    assert (folder / "chair.fbx").is_file()
    assert (folder / "chair.fbm" / "normal.png").is_file()
    assert (folder / "textures" / "base_color_base.png").is_file()


def test_obj_brings_its_mtl_and_maps_and_drops_absolute_source_paths(download, tmp_path):
    (download / "chair.glb").unlink()
    (download / "maps").mkdir()
    (download / "maps" / "albedo.jpg").write_bytes(b"\xff\xd8")
    (download / "chair.obj").write_text("mtllib chair.mtl\nv 0 0 0\n", encoding="utf-8")
    (download / "chair.mtl").write_text(
        "newmtl m\nmap_Kd %s\n" % (download / "maps" / "albedo.jpg"), encoding="utf-8"
    )
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **_request(download / "chair.obj"))

    folder = Path(result["context"]["extra"]["import_folder"])
    assert transport.seen_files == ["chair.mtl", "chair.obj", "maps/albedo.jpg"]
    mtl = (folder / "chair.mtl").read_text(encoding="utf-8")
    assert mtl == "newmtl m\nmap_Kd maps/albedo.jpg\n"


def test_unsaved_document_keeps_files_in_the_connector_data_folder(download, tmp_path):
    transport = FakeTransport(folder="")
    imports = tmp_path / "imports"

    result = scene_import.import_model(
        transport,
        environ={"MESHY_DCC_C4D_IMPORT_DIR": str(imports)},
        **_request(download / "chair.glb"),
    )

    context = result["context"]
    assert result["success"] is True
    assert context["extra"]["stored_in"] == "connector_data"
    assert Path(context["extra"]["import_folder"]).parent == imports
    assert "unsaved_document" in [warning["code"] for warning in context["warnings"]]


def test_unsaved_document_defaults_under_the_meshy_dcc_data_folder(tmp_path):
    root = scene_import.import_data_dir({"MESHY_DCC_DATA_DIR": str(tmp_path)})

    assert root == tmp_path / "c4d" / "imports"


def test_empty_import_is_a_failure_and_leaves_no_copy(download, tmp_path):
    transport = FakeTransport(folder=str(tmp_path), nodes=())

    result = scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert result["success"] is False
    assert result["error"] == "nothing_imported"
    assert result["context"]["success"] is False
    assert result["context"]["imported_nodes"] == []
    assert not list((tmp_path / "tex" / "meshy_imports").iterdir())


def test_a_refused_import_removes_the_copy_but_an_unknown_outcome_keeps_it(download, tmp_path):
    transport = FakeTransport(folder=str(tmp_path))
    transport.error = TransportError("could not merge", "merge_failed")

    refused = scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert refused["error"] == "merge_failed"
    assert not list((tmp_path / "tex" / "meshy_imports").iterdir())

    transport.error = TransportError("no answer", "timeout_running", outcome_unknown=True)
    unknown = scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert unknown["success"] is False
    assert "may still finish" in unknown["message"]
    assert Path(unknown["context"]["extra"]["import_folder"]).is_dir()


@pytest.mark.parametrize(
    ("variants", "expected"),
    [
        ([("chair.fbx", False), ("chair.glb", False)], "chair.glb"),
        ([("chair.glb", False), ("chair.obj", True)], "chair.obj"),
    ],
)
def test_variant_choice_prefers_the_flagged_one_else_glb(download, tmp_path, variants, expected):
    for name, _preferred in variants:
        (download / name).write_bytes(b"data")
    transport = FakeTransport(folder=str(tmp_path))
    request = _request(download / "chair.glb")
    request["descriptor"]["variants"] = [
        {"local_path": str(download / name), "preferred": preferred} for name, preferred in variants
    ]

    scene_import.import_model(transport, **request)

    assert Path(transport.imports[0][0]).name == expected


def test_unsupported_formats_and_bad_requests_fail_cleanly(download, tmp_path):
    transport = FakeTransport(folder=str(tmp_path))
    (download / "chair.usdz").write_bytes(b"PK")

    wrong = scene_import.import_model(transport, **_request(download / "chair.usdz"))
    relative = scene_import.import_model(
        transport, descriptor={"asset_id": "a", "variants": [{"local_path": "chair.glb"}]}
    )
    missing = scene_import.import_model(transport, descriptor=None)

    assert wrong["error"] == "unsupported_format"
    assert relative["error"] == "invalid_path"
    assert missing["error"] == "invalid_descriptor"
    assert transport.imports == []


def test_material_mode_skip_and_ignored_hints_are_reported(download, tmp_path):
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(
        transport,
        **_request(
            download / "chair.glb",
            material_mode="skip",
            placement={"position": [1, 2, 3]},
            target_collection="Props",
        ),
    )

    assert transport.imports[0][1] is False
    messages = [warning["message"] for warning in result["context"]["warnings"]]
    assert any(message.startswith("placement was ignored") for message in messages)
    assert any(message.startswith("target_collection was ignored") for message in messages)


def test_out_of_matrix_hosts_are_refused_or_warned(monkeypatch, download, tmp_path):
    old = FakeTransport(folder=str(tmp_path), build=20000)
    monkeypatch.setattr(tools, "transport_from_env", lambda: old)

    refused = tools.import_model(**_request(download / "chair.glb"))

    assert refused["success"] is False
    assert refused["error"] == "unsupported_host"
    assert old.imports == []

    newer = FakeTransport(folder=str(tmp_path), build=2028100)
    monkeypatch.setattr(tools, "transport_from_env", lambda: newer)

    warned = tools.import_model(**_request(download / "chair.glb"))
    status = tools.get_status()

    assert warned["success"] is True
    assert "host_not_verified" in [item["code"] for item in warned["context"]["warnings"]]
    assert status["context"]["ready"] is True
    assert status["context"]["host_matrix"]["status"] == "too_new"


# ---------------------------------------------------------------------------
# Declarations
# ---------------------------------------------------------------------------


class Handle:
    def __init__(self) -> None:
        self.extras: dict[str, Any] = {}

    def update_gateway_extras(self, extras: dict[str, Any]) -> None:
        self.extras.update(extras)


def test_gui_declaration_names_a_real_tool_and_the_standard_fields():
    handle = Handle()

    capability.publish_scene_import(handle)

    declared = handle.extras["capabilities"]["scene_import"]
    assert declared == {
        "version": 1,
        "skill": "cinema4d-scene",
        "tool": "cinema4d_scene__import_model",
        "formats": ["glb", "fbx", "obj"],
        "accepts_animation": True,
        "max_file_size_mb": 1024,
        "supports_project_open_options": False,
    }
    tools_yaml = yaml.safe_load((GUI_SKILL / "tools.yaml").read_text(encoding="utf-8"))
    tool = next(item for item in tools_yaml["tools"] if item["name"] == "import_model")
    assert declared["tool"] == "%s__%s" % (declared["skill"].replace("-", "_"), tool["name"])
    assert tool["execution"] == "sync"
    standard = {item.name for item in dataclasses.fields(ImportToSceneRequest)}
    assert set(tool["input_schema"]["properties"]) == standard
    json.dumps(declared)


def test_headless_declaration_is_false():
    handle = Handle()

    capability.publish_scene_import(handle, supported=False)

    assert handle.extras == {"capabilities": {"scene_import": False}}


def test_declaring_never_raises():
    class Broken:
        def update_gateway_extras(self, extras):
            raise RuntimeError("registry is down")

    assert capability.publish_scene_import(Broken())["scene_import"]["version"] == 1
    assert capability.publish_scene_import(object(), supported=False) == {"scene_import": False}


def test_headless_server_declares_no_scene_import(monkeypatch):
    from meshy_dcc_c4d import server

    handle = Handle()
    monkeypatch.setattr(server.DccServerBase, "start", lambda self, **kwargs: handle)
    monkeypatch.setattr(server.DccServerBase, "__init__", lambda self, options=None: None)
    monkeypatch.setattr(server.DccServerOptions, "from_env", lambda *args, **kwargs: None)

    assert server.Cinema4dMcpServer().start() is handle
    assert handle.extras == {"capabilities": {"scene_import": False}}


def test_gui_and_headless_instances_register_under_different_process_ids(monkeypatch, tmp_path):
    """The GUI row is Cinema 4D's process; the headless row is its own service process."""
    from meshy_dcc_c4d import server as headless
    from meshy_dcc_c4d.gui import server as gui

    captured = {}

    def from_env(dcc, skills, **kwargs):
        captured.setdefault(Path(skills).parent.name, kwargs)
        return None

    monkeypatch.setattr(headless.DccServerOptions, "from_env", from_env)
    monkeypatch.setattr(gui.DccServerOptions, "from_env", from_env)
    monkeypatch.setattr(headless.DccServerBase, "__init__", lambda self, options=None: None)
    monkeypatch.setattr(gui, "AdapterReadinessBinder", lambda server: None)

    headless.Cinema4dMcpServer()
    gui.Cinema4dGuiServer(FakeTransport(), host_pid=4242, host_version="2027.1.0")

    assert captured["gui"]["dcc_pid"] == 4242
    assert captured["gui"]["instance_type"] == "gui"
    assert captured["meshy_dcc_c4d"].get("dcc_pid") is None
    assert captured["meshy_dcc_c4d"]["instance_type"] == "standalone"


# ---------------------------------------------------------------------------
# Safe stop
# ---------------------------------------------------------------------------


def test_safe_stop_refuses_unsaved_changes_without_discard():
    transport = FakeTransport()
    transport.quit_error = TransportError(
        "unsaved", "unsaved_changes", {"documents": ["scene.c4d"]}
    )

    status, body = handle_stop_request({"instance_id": "abc"}, "abc", transport)

    assert status == 409
    assert body["reason"] == "unsaved_changes"
    assert body["documents"] == ["scene.c4d"]
    assert "discard" in body["detail"]


def test_safe_stop_with_discard_quits_and_says_what_was_dropped():
    status, body = handle_stop_request(
        {"instance_id": "abc", "discard_unsaved": True}, "abc", FakeTransport()
    )

    assert status == 202
    assert body == {"stopping": True, "discarded_unsaved": True}


def test_safe_stop_reports_a_discard_that_left_unsaved_changes():
    transport = FakeTransport()
    transport.quit_error = TransportError(
        "still unsaved after discarding", "discard_failed", {"documents": ["Untitled 2"]}
    )

    status, body = handle_stop_request(
        {"instance_id": "abc", "discard_unsaved": True}, "abc", transport
    )

    assert status == 409
    assert body["stopping"] is False
    assert (body["reason"], body["documents"]) == ("discard_failed", ["Untitled 2"])


def test_safe_stop_ignores_another_instance():
    status, body = handle_stop_request({"instance_id": "other"}, "abc", FakeTransport())

    assert (status, body["reason"]) == (409, "instance_mismatch")



def test_a_glb_does_not_take_the_files_beside_it(download, tmp_path):
    (download / "holiday.jpg").write_bytes(b"\xff\xd8")
    (download / "textures").mkdir()
    (download / "textures" / "other.png").write_bytes(b"\x89PNG")
    transport = FakeTransport(folder=str(tmp_path / "project"))
    (tmp_path / "project").mkdir()

    scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert transport.seen_files == ["chair.glb"]


def test_a_model_in_the_document_folder_does_not_copy_earlier_imports(tmp_path):
    project = tmp_path / "project"
    earlier = project / "tex" / "meshy_imports" / "chair-1"
    earlier.mkdir(parents=True)
    (earlier / "wood.png").write_bytes(b"\x89PNG")
    (project / "tex" / "own.png").write_bytes(b"\x89PNG")
    (project / "chair.fbx").write_bytes(b"Kaydara FBX Binary")
    transport = FakeTransport(folder=str(project))

    scene_import.import_model(transport, **_request(project / "chair.fbx"))

    assert transport.seen_files == ["chair.fbx", "tex/own.png"]


def test_extra_textures_are_kept_and_reported_as_not_assigned(download, tmp_path):
    normal = tmp_path / "elsewhere" / "n.png"
    normal.parent.mkdir()
    normal.write_bytes(b"\x89PNG")
    request = _request(download / "chair.glb")
    request["descriptor"]["extra"] = {"textures": {"normal": str(normal)}}

    transport = FakeTransport()
    result = scene_import.import_model(transport, **request)

    assert "textures/normal_n.png" in transport.seen_files
    codes = {(w["code"], "normal" in w["message"]) for w in result["context"]["warnings"]}
    assert ("unsupported_feature", True) in codes


def test_textures_copied_next_to_the_document_are_not_reported_as_left_behind(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "chair.fbx").write_bytes(b"Kaydara FBX Binary")
    transport = FakeTransport(folder=str(project))
    kept = project / "tex" / "meshy_imports" / "chair-1" / "wood.png"
    result_textures = [{"owner": "Wood", "file": "wood.png", "resolved": str(kept)}]
    original = transport.import_file
    transport.import_file = lambda path, materials=True: dict(
        original(path, materials=materials), textures=result_textures
    )

    result = scene_import.import_model(transport, **_request(project / "chair.fbx"))

    assert not [w for w in result["context"]["warnings"] if "download folder" in w["message"]]


def test_the_import_tool_asks_cinema4d_for_its_health_once(download, monkeypatch):
    from meshy_dcc_c4d.gui import tools

    transport = FakeTransport()
    calls = []
    original = transport.health
    transport.health = lambda: calls.append(1) or original()
    monkeypatch.setattr(tools, "transport_from_env", lambda: transport)

    result = tools.import_model(**_request(download / "chair.glb"))

    assert result["success"] is True
    assert calls == [1]


@pytest.mark.parametrize(
    "line, name",
    [
        ("map_Kd -clamp on maps2/diffuse.png", "maps2/diffuse.png"),
        ("map_Kd -blendu off -s 1 1 1 maps2/d.png", "maps2/d.png"),
        ("map_Bump -imfchan l -bm 0.5 maps2/bump.png", "maps2/bump.png"),
        ("map_Kd maps2/plain.png", "maps2/plain.png"),
    ],
)
def test_mtl_texture_options_with_words_are_skipped(line, name):
    match = scene_import._MTL_MAP.match(line)

    assert match is not None and match.group(2) == name


def test_mtllib_may_name_several_libraries(tmp_path):
    (tmp_path / "a.mtl").write_text("newmtl a\nmap_Kd one.png\n", encoding="utf-8")
    (tmp_path / "b.mtl").write_text("newmtl b\nmap_Kd two.png\n", encoding="utf-8")
    model = tmp_path / "chair.obj"
    model.write_text("mtllib a.mtl b.mtl\nv 0 0 0\n", encoding="utf-8")

    assert scene_import._obj_references(model) == ["a.mtl", "one.png", "b.mtl", "two.png"]
