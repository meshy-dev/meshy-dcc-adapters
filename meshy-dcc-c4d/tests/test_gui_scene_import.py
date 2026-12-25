"""``cinema4d_scene__import_model`` and the GUI instance's declarations, with a fake transport.

Contract-level only: the transport stands in for the plugin inside Cinema 4D.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import struct
import sys
import threading
import types
from pathlib import Path
from typing import Any, Optional

import pytest
import yaml
from meshy_dcc_core.asset_import import (
    ImportToSceneRequest,
    ImportToSceneResult,
    ImportWarningCode,
)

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
        self.timeouts: list[Optional[float]] = []
        self.seen_files: list[str] = []
        self.merged = True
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

    def import_file(
        self, path: str, *, materials: bool = True, timeout: Optional[float] = None
    ) -> dict[str, Any]:
        self.imports.append((path, materials))
        self.timeouts.append(timeout)
        self.seen_files = sorted(
            str(item.relative_to(Path(path).parent)).replace("\\", "/")
            for item in Path(path).parent.rglob("*")
            if item.is_file()
        )
        if self.error is not None:
            raise self.error
        return {
            "merged": self.merged,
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


@pytest.fixture(autouse=True)
def _connector_imports(tmp_path: Path, monkeypatch) -> None:
    """Imports into an unsaved document land in the test's folder, not the real data folder."""
    monkeypatch.setenv(scene_import.IMPORT_DIR_ENV, str(tmp_path / "connector-imports"))


def _glb(document: Optional[dict[str, Any]] = None, text: Optional[bytes] = None) -> bytes:
    """A glTF 2.0 binary holding *document* (or the JSON *text*) and no binary chunk."""
    if text is None:
        text = json.dumps(document or {"asset": {"version": "2.0"}}).encode("utf-8")
    text += b" " * (-len(text) % 4)
    chunk = struct.pack("<II", len(text), 0x4E4F534A) + text
    return struct.pack("<4sII", b"glTF", 2, 12 + len(chunk)) + chunk


@pytest.fixture
def download(tmp_path: Path) -> Path:
    """A download folder like the one Core deletes after the import."""
    folder = tmp_path / "downloads" / "job-1"
    folder.mkdir(parents=True)
    (folder / "chair.glb").write_bytes(_glb())
    return folder


def _symlink(link: Path, target: Path, directory: bool = False) -> None:
    """Make a symbolic link, or skip where this account may not (Windows without the privilege)."""
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip("cannot make a symbolic link here: %s" % exc)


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
    details = [warning.detail for warning in context.warnings]
    assert "unsaved_document" not in details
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
    unsaved = [w for w in context["warnings"] if w.get("detail") == "unsaved_document"]
    assert [w["code"] for w in unsaved] == ["unknown"]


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
        (download / name).write_bytes(_glb() if name.endswith(".glb") else b"data")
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
    warnings = warned["context"]["warnings"]
    unverified = [w for w in warnings if w.get("detail") == "host_not_verified"]
    assert [w["code"] for w in unverified] == ["unknown"]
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
        "accepts_multiple_animations": False,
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
    transport.import_file = lambda path, materials=True, timeout=None: dict(
        original(path, materials=materials, timeout=timeout), textures=result_textures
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

    (tmp_path / "one.png").write_bytes(b"\x89PNG")
    (tmp_path / "two.png").write_bytes(b"\x89PNG")

    found = scene_import._obj_references(model)

    assert [relative.as_posix() for _source, relative in found.files] == [
        "a.mtl",
        "one.png",
        "b.mtl",
        "two.png",
    ]
    assert found.missing == []


# ---------------------------------------------------------------------------
# Rework: failed merges, what may be copied, the time budget, declarations
# ---------------------------------------------------------------------------


def _obj(download: Path, obj: str, mtl: Optional[str] = None, name: str = "chair.mtl") -> Path:
    (download / "chair.glb").unlink(missing_ok=True)
    model = download / "chair.obj"
    model.write_text(obj, encoding="utf-8")
    if mtl is not None:
        target = download / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(mtl, encoding="utf-8")
    return model


def test_a_merge_cinema4d_reports_as_failed_is_a_failure(download, tmp_path):
    transport = FakeTransport(folder=str(tmp_path), nodes=())
    transport.merged = False

    result = scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert result["success"] is False
    assert result["error"] == "merge_failed"
    assert not list((tmp_path / "tex" / "meshy_imports").iterdir())

    transport.nodes = ["Half"]
    half = scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert half["success"] is False
    assert half["error"] == "merge_failed"
    assert half["context"]["imported_nodes"] == []


def test_a_nothing_imported_refusal_from_cinema4d_leaves_no_copy(download, tmp_path):
    transport = FakeTransport(folder=str(tmp_path))
    transport.error = TransportError("no object", "nothing_imported")

    result = scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert result["error"] == "nothing_imported"
    assert not list((tmp_path / "tex" / "meshy_imports").iterdir())


def test_an_obj_cannot_make_the_import_read_files_outside_its_folder(
    download, tmp_path, monkeypatch
):
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "keys.mtl").write_text("newmtl x\nmap_Kd stolen.png\n", encoding="utf-8")
    (secret / "stolen.png").write_bytes(b"\x89PNG")
    (secret / "passwd").write_text("root:x:0:0", encoding="utf-8")
    model = _obj(
        download,
        "mtllib %s\nmtllib ../../secret/keys.mtl\nmtllib ../../secret/passwd\nv 0 0 0\n"
        % (secret / "keys.mtl"),
    )
    read: list[Path] = []
    real_open, real_read_text = Path.open, Path.read_text
    monkeypatch.setattr(
        Path, "open", lambda self, *a, **k: read.append(self) or real_open(self, *a, **k)
    )
    monkeypatch.setattr(
        Path, "read_text", lambda self, *a, **k: read.append(self) or real_read_text(self, *a, **k)
    )

    persisted = scene_import.persist_sources(model, {}, tmp_path / "kept", "a")

    assert all(secret not in path.resolve().parents for path in read)
    assert [path.name for path in persisted.files] == ["chair.obj"]


def test_symlinks_out_of_the_download_folder_are_not_followed(download, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.png").write_bytes(b"\x89PNG")
    _symlink(download / "linked", outside, directory=True)
    model = _obj(download, "mtllib chair.mtl\nv 0 0 0\n", "newmtl m\nmap_Kd linked/secret.png\n")

    persisted = scene_import.persist_sources(model, {}, tmp_path / "kept", "a")

    assert sorted(path.name for path in persisted.files) == ["chair.mtl", "chair.obj"]


def test_a_texture_path_with_dot_dot_is_kept_without_crashing(download, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "n.png").write_bytes(b"\x89PNG")
    request = _request(download / "chair.glb")
    request["descriptor"]["extra"] = {
        "textures": {"normal": str(download / ".." / ".." / "elsewhere" / "n.png")}
    }
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **request)

    assert result["success"] is True
    assert transport.seen_files == ["chair.glb", "textures/normal_n.png"]


def test_extra_textures_must_be_pictures(download, tmp_path):
    key = tmp_path / "id_rsa"
    key.write_text("PRIVATE", encoding="utf-8")
    request = _request(download / "chair.glb")
    request["descriptor"]["extra"] = {"textures": {"normal": str(key)}}
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **request)

    assert result["success"] is True
    assert transport.seen_files == ["chair.glb"]
    warnings = result["context"]["warnings"]
    assert any(w["code"] == "missing_textures" and "normal" in w["message"] for w in warnings)


def test_files_bound_for_the_same_name_are_all_kept(download, tmp_path):
    (download / "chair.glb").unlink()
    (download / "chair.fbx").write_bytes(b"Kaydara FBX Binary")
    (download / "textures").mkdir()
    (download / "textures" / "normal_wood.png").write_bytes(b"beside the model")
    other = tmp_path / "other"
    (other / "a").mkdir(parents=True)
    (other / "wood.png").write_bytes(b"extra normal")
    (other / "x.png").write_bytes(b"base color")
    (other / "a" / "x.png").write_bytes(b"base_color")
    textures = {
        "normal": str(other / "wood.png"),
        "base color": str(other / "x.png"),
        "base_color": str(other / "a" / "x.png"),
    }

    persisted = scene_import.persist_sources(
        download / "chair.fbx", textures, tmp_path / "kept", "a"
    )

    contents = sorted(path.read_bytes() for path in persisted.files)
    assert contents == sorted(
        [b"Kaydara FBX Binary", b"beside the model", b"extra normal", b"base color", b"base_color"]
    )
    assert len({str(path).casefold() for path in persisted.files}) == 5
    assert (persisted.folder / "textures" / "normal_wood.png").read_bytes() == b"beside the model"
    assert persisted.textures["normal"].read_bytes() == b"extra normal"


def test_an_mtl_in_a_subfolder_brings_the_maps_it_names(download, tmp_path):
    (download / "mtl").mkdir()
    (download / "mtl" / "wood.png").write_bytes(b"\x89PNG")
    (download / "custom").mkdir()
    (download / "custom" / "bump.png").write_bytes(b"\x89PNG")
    model = _obj(
        download,
        "mtllib mtl/chair.mtl\nv 0 0 0\n",
        "newmtl m\nmap_Kd wood.png\nmap_Bump ../custom/bump.png\n",
        name="mtl/chair.mtl",
    )
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **_request(model))

    assert result["success"] is True
    assert transport.seen_files == ["chair.obj", "custom/bump.png", "mtl/chair.mtl", "mtl/wood.png"]
    # Cinema 4D reads an OBJ's map names from the OBJ's folder, not the MTL's.
    folder = Path(result["context"]["extra"]["import_folder"])
    assert (folder / "mtl" / "chair.mtl").read_text(encoding="utf-8") == (
        "newmtl m\nmap_Kd mtl/wood.png\nmap_Bump custom/bump.png\n"
    )


def test_an_mtl_in_a_subfolder_may_name_maps_from_the_obj_folder(download, tmp_path):
    (download / "maps").mkdir()
    (download / "maps" / "wood.png").write_bytes(b"\x89PNG")
    (download / "mtl").mkdir()
    model = _obj(
        download,
        "mtllib mtl/chair.mtl\nv 0 0 0\n",
        "newmtl m\nmap_Kd maps\\wood.png\nmap_Ks maps/gone.png\n",
        name="mtl/chair.mtl",
    )
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **_request(model))

    assert transport.seen_files == ["chair.obj", "maps/wood.png", "mtl/chair.mtl"]
    folder = Path(result["context"]["extra"]["import_folder"])
    assert (folder / "mtl" / "chair.mtl").read_text(encoding="utf-8") == (
        "newmtl m\nmap_Kd maps/wood.png\nmap_Ks maps/gone.png\n"
    )
    missing = [w for w in result["context"]["warnings"] if w["code"] == "missing_textures"]
    assert missing and "gone.png" in missing[0]["message"]


def test_absolute_and_backslashed_map_paths_inside_the_download_are_kept(download, tmp_path):
    (download / "custom").mkdir()
    (download / "custom" / "albedo.png").write_bytes(b"\x89PNG")
    (download / "win").mkdir()
    (download / "win" / "rough.png").write_bytes(b"\x89PNG")
    model = _obj(
        download,
        "mtllib chair.mtl\nv 0 0 0\n",
        "newmtl m\nmap_Kd %s\nmap_Pr win\\rough.png\n" % (download / "custom" / "albedo.png"),
    )
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **_request(model))

    assert transport.seen_files == ["chair.mtl", "chair.obj", "custom/albedo.png", "win/rough.png"]
    folder = Path(result["context"]["extra"]["import_folder"])
    assert (folder / "chair.mtl").read_text(encoding="utf-8") == (
        "newmtl m\nmap_Kd custom/albedo.png\nmap_Pr win/rough.png\n"
    )


def test_maps_the_mtl_names_but_the_download_lacks_are_reported(download, tmp_path):
    model = _obj(
        download,
        "mtllib chair.mtl\nv 0 0 0\n",
        "newmtl m\nmap_Kd gone.png\nmap_Ks notes.txt\n",
    )
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **_request(model))

    assert transport.seen_files == ["chair.mtl", "chair.obj"]
    missing = [w for w in result["context"]["warnings"] if w["code"] == "missing_textures"]
    assert missing and "gone.png" in missing[0]["message"]


def test_textures_left_in_a_symlinked_download_folder_are_noticed(tmp_path):
    real = tmp_path / "private"
    (real / "dl").mkdir(parents=True)
    link = tmp_path / "var"
    _symlink(link, real, directory=True)
    result = {"textures": [{"file": "a.png", "resolved": str(real / "dl" / "a.png")}]}

    warnings = scene_import._texture_warnings(result, link / "dl", link / "kept")

    assert any("download folder" in warning.message for warning in warnings)


def test_the_import_gives_cinema4d_only_what_is_left_of_cores_budget(download, tmp_path):
    import time

    transport = FakeTransport(folder=str(tmp_path))

    scene_import.import_model(
        transport, deadline=time.monotonic() + 30, **_request(download / "chair.glb")
    )
    scene_import.import_model(transport, **_request(download / "chair.glb"))

    first, second = transport.timeouts
    assert first is not None and 0 < first <= 30
    assert second is not None and 0 < second <= 110


def test_an_import_out_of_time_before_the_merge_does_not_reach_cinema4d(download, tmp_path):
    import time

    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(
        transport, deadline=time.monotonic() + 1, **_request(download / "chair.glb")
    )

    assert result["success"] is False
    assert result["error"] == "timeout"
    assert transport.imports == []
    assert not list((tmp_path / "tex" / "meshy_imports").iterdir())


def test_the_import_tool_stays_inside_cores_120_second_budget(download, monkeypatch):
    tools_yaml = yaml.safe_load((GUI_SKILL / "tools.yaml").read_text(encoding="utf-8"))
    hints = {item["name"]: item["timeout_hint_secs"] for item in tools_yaml["tools"]}
    assert hints["import_model"] <= 120

    transport = FakeTransport()
    monkeypatch.setattr(tools, "transport_from_env", lambda: transport)
    tools.import_model(**_request(download / "chair.glb"))

    (timeout,) = transport.timeouts
    assert timeout is not None and 0 < timeout <= 110


def test_every_warning_code_is_a_standard_one(download, tmp_path, monkeypatch):
    standard = {
        value for key, value in vars(ImportWarningCode).items() if key.isupper()
    }
    newer = FakeTransport(folder="", build=2028100)
    monkeypatch.setattr(tools, "transport_from_env", lambda: newer)
    request = _request(download / "chair.glb", placement={"position": [1, 2, 3]})
    request["descriptor"]["extra"] = {"textures": {"normal": str(tmp_path / "missing.png")}}

    result = tools.import_model(
        environ={"MESHY_DCC_C4D_IMPORT_DIR": str(tmp_path / "imports")}, **request
    )

    codes = {warning["code"] for warning in result["context"]["warnings"]}
    assert len(codes) >= 3
    assert codes <= standard


def test_an_object_without_a_name_is_reported_by_its_type(download, tmp_path):
    transport = FakeTransport(folder=str(tmp_path), nodes=("",))

    result = scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert result["context"]["imported_nodes"] == ["Null"]


def test_the_lifeline_counts_a_broken_stdin_as_closed(monkeypatch):
    from meshy_dcc_c4d.gui import server as gui

    class Broken:
        def read(self, size):
            raise OSError("the pipe broke")

    monkeypatch.setattr(gui.sys, "stdin", types.SimpleNamespace(buffer=Broken()))
    stopped = threading.Event()

    gui._watch_stdin(stopped)

    assert stopped.is_set()


def test_headless_server_keeps_the_other_capabilities(monkeypatch):
    from meshy_dcc_c4d import server

    handle = Handle()
    monkeypatch.setattr(server.DccServerBase, "start", lambda self, **kwargs: handle)
    monkeypatch.setattr(server.DccServerBase, "__init__", lambda self, options=None: None)
    monkeypatch.setattr(server.DccServerOptions, "from_env", lambda *args, **kwargs: None)
    instance = server.Cinema4dMcpServer()
    instance._gateway_capabilities = {"timeline": {"version": 1}}

    instance.start()

    assert handle.extras["capabilities"] == {"timeline": {"version": 1}, "scene_import": False}
    assert instance._gateway_capabilities == handle.extras["capabilities"]


def _gui_server(monkeypatch, transport):
    from meshy_dcc_c4d.gui import server as gui

    monkeypatch.setattr(gui.DccServerOptions, "from_env", lambda *args, **kwargs: None)
    monkeypatch.setattr(gui.DccServerBase, "__init__", lambda self, options=None: None)
    monkeypatch.setattr(gui, "AdapterReadinessBinder", lambda server: None)
    instance = gui.Cinema4dGuiServer(transport, host_pid=4242, host_version="2027.1.0")
    states = []

    def set_ready(self, ready):
        states.append(ready)
        self.ready = ready

    monkeypatch.setattr(gui.Cinema4dGuiServer, "_set_ready", set_ready)
    instance.update_gateway_metadata = lambda **kwargs: None
    return instance, states


def test_an_instance_whose_plugin_stopped_answering_is_no_longer_ready(monkeypatch):
    transport = FakeTransport()
    instance, states = _gui_server(monkeypatch, transport)
    instance._check_host()
    assert states == [True]

    def refused():
        raise TransportError("refused", "unreachable")

    transport.health = refused
    for _ in range(5):
        instance._check_host()

    assert states == [True, False]

    transport.health = FakeTransport().health
    instance._check_host()
    assert states == [True, False, True]


def test_a_busy_cinema4d_keeps_its_instance_ready(monkeypatch):
    transport = FakeTransport()
    instance, states = _gui_server(monkeypatch, transport)
    instance._check_host()

    def busy():
        raise TransportError("no answer", "timeout_running")

    transport.health = busy
    for _ in range(5):
        instance._check_host()

    assert states == [True]


def test_a_latin1_mtl_still_gets_its_map_paths_fixed(download, tmp_path):
    (download / "custom").mkdir()
    (download / "custom" / "albedo.png").write_bytes(b"\x89PNG")
    model = _obj(download, "mtllib chair.mtl\nv 0 0 0\n")
    (download / "chair.mtl").write_bytes(
        b"newmtl Mat\xe9riau\nmap_Kd " + str(download / "custom" / "albedo.png").encode() + b"\n"
    )

    persisted = scene_import.persist_sources(model, {}, tmp_path / "kept", "a")

    copied = (persisted.folder / "chair.mtl").read_bytes()
    assert copied == b"newmtl Mat\xe9riau\nmap_Kd custom/albedo.png\n"


def test_a_copy_that_fails_halfway_leaves_no_folder(download, tmp_path, monkeypatch):
    (download / "chair.glb").unlink()
    (download / "chair.fbx").write_bytes(b"Kaydara FBX Binary")
    (download / "wood.png").write_bytes(b"\x89PNG")
    real_copy = shutil.copy2
    copies = []

    def disk_full(source, target):
        copies.append(source)
        if len(copies) == 2:
            raise OSError(28, "No space left on device")
        return real_copy(source, target)

    monkeypatch.setattr(scene_import.shutil, "copy2", disk_full)
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **_request(download / "chair.fbx"))

    assert result["error"] == "copy_failed"
    assert not list((tmp_path / "tex" / "meshy_imports").iterdir())


def test_get_scene_refuses_a_build_the_matrix_rules_out(monkeypatch):
    old = FakeTransport(build=20000)
    monkeypatch.setattr(tools, "transport_from_env", lambda: old)

    result = tools.get_scene()

    assert result["success"] is False
    assert result["error"] == "unsupported_host"


# ---------------------------------------------------------------------------
# Paths that must never reach the file system
# ---------------------------------------------------------------------------


class FileSystemSpy:
    """Records the paths the file system is asked about.

    ``followed`` holds the ``stat`` calls that follow a link; ``touched`` holds
    every call (stat, lstat, readlink, realpath, listing, open).
    """

    def __init__(self, monkeypatch) -> None:
        import io
        import os

        self.touched: list[str] = []
        self.followed: list[str] = []
        real_stat = os.stat

        def stat(path, *args, follow_symlinks=True, **kwargs):
            self.touched.append(os.fspath(path) if not isinstance(path, int) else "")
            if follow_symlinks:
                self.followed.append(os.fspath(path) if not isinstance(path, int) else "")
            return real_stat(path, *args, follow_symlinks=follow_symlinks, **kwargs)

        monkeypatch.setattr(os, "stat", stat)
        for module, name in (
            (os, "lstat"),
            (os, "readlink"),
            (os, "scandir"),
            (os, "listdir"),
            (os.path, "realpath"),
            (os.path, "exists"),
            (os.path, "isfile"),
            (os.path, "isdir"),
            (io, "open"),
        ):
            monkeypatch.setattr(module, name, self._recording(getattr(module, name)))

    def _recording(self, function):
        import os

        def call(path=".", *args, **kwargs):
            self.touched.append(str(os.fspath(path)) if not isinstance(path, int) else "")
            return function(path, *args, **kwargs)

        return call

    def saw(self, needle: str) -> list[str]:
        return [path for path in self.touched if needle in path.replace("\\", "/")]


NETWORK_REFERENCES = [
    "\\\\attacker.invalid\\share\\a.png",
    "//attacker.invalid/share/a.png",
    "\\\\?\\UNC\\attacker.invalid\\share\\a.png",
    "\\\\.\\attacker.invalid\\a.png",
    "\\\\?\\Volume{0b1c2d3e-0000-0000-0000-000000000000}\\attacker.invalid\\a.png",
    "smb://attacker.invalid/share/a.png",
    "file://attacker.invalid/a.png",
]
# The extended form of a drive path: Core sends a model's path like this, but an
# OBJ or MTL has no reason to name a file so.
EXTENDED_DRIVE_REFERENCES = [
    "\\\\?\\C:\\attacker.invalid\\a.png",
    "//?/C:/attacker.invalid/a.png",
]


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("reference", NETWORK_REFERENCES + EXTENDED_DRIVE_REFERENCES)
def test_a_network_or_device_reference_never_reaches_the_file_system(
    download, monkeypatch, windows, reference
):
    monkeypatch.setattr(scene_import, "_WINDOWS", windows)
    spy = FileSystemSpy(monkeypatch)

    assert scene_import._inside(reference, download, download) is None
    assert spy.saw("attacker.invalid") == []


@pytest.mark.parametrize("windows", [False, True])
def test_an_obj_naming_network_paths_imports_without_touching_them(
    download, tmp_path, monkeypatch, windows
):
    monkeypatch.setattr(scene_import, "_WINDOWS", windows)
    (download / "wood.png").write_bytes(b"\x89PNG")
    model = _obj(
        download,
        "mtllib \\\\attacker.invalid\\share\\evil.mtl\n"
        "mtllib //attacker.invalid/share/evil2.mtl\n"
        "mtllib chair.mtl\nv 0 0 0\n",
        "newmtl m\n"
        "map_Kd \\\\attacker.invalid\\share\\a.png\n"
        "map_Ks //attacker.invalid/share/b.png\n"
        "map_Ka smb://attacker.invalid/share/c.png\n"
        "map_d \\\\?\\UNC\\attacker.invalid\\share\\d.png\n"
        "map_Bump wood.png\n",
    )
    transport = FakeTransport(folder=str(tmp_path))
    spy = FileSystemSpy(monkeypatch)

    result = scene_import.import_model(transport, **_request(model))

    assert spy.saw("attacker.invalid") == []
    assert result["success"] is True
    assert transport.seen_files == ["chair.mtl", "chair.obj", "wood.png"]
    folder = Path(result["context"]["extra"]["import_folder"])
    # Cinema 4D reads the copies, so they name no network path it would open.
    for kept in ("chair.obj", "chair.mtl"):
        lines = (folder / kept).read_text(encoding="utf-8").splitlines()
        assert all("attacker.invalid" not in line for line in lines if not line.startswith("#"))
    assert "map_Bump wood.png" in (folder / "chair.mtl").read_text(encoding="utf-8")
    assert "mtllib chair.mtl" in (folder / "chair.obj").read_text(encoding="utf-8")
    warnings = [w for w in result["context"]["warnings"] if w["code"] == "missing_textures"]
    assert any("network" in warning["message"] for warning in warnings)


def test_listed_textures_on_a_network_share_are_skipped_without_touching_them(
    download, tmp_path, monkeypatch
):
    request = _request(download / "chair.glb")
    request["descriptor"]["extra"] = {
        "textures": {"channel_%d" % index: value for index, value in enumerate(NETWORK_REFERENCES)}
    }
    transport = FakeTransport(folder=str(tmp_path))
    spy = FileSystemSpy(monkeypatch)

    result = scene_import.import_model(transport, **request)

    assert spy.saw("attacker.invalid") == []
    assert result["success"] is True
    assert transport.seen_files == ["chair.glb"]
    skipped = [w for w in result["context"]["warnings"] if w["code"] == "missing_textures"]
    assert len(skipped) == len(NETWORK_REFERENCES)


@pytest.mark.parametrize("reference", NETWORK_REFERENCES[:3])
def test_a_model_on_a_network_share_is_refused_without_touching_it(
    tmp_path, monkeypatch, reference
):
    spy = FileSystemSpy(monkeypatch)
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(
        transport, **_request(Path(reference.replace("a.png", "chair.glb")))
    )

    assert spy.saw("attacker.invalid") == []
    assert result["error"] == "invalid_path"
    assert transport.imports == []


@pytest.mark.parametrize(
    ("given", "local"),
    [
        ("\\\\?\\C:\\Users\\artist\\chair.glb", "C:\\Users\\artist\\chair.glb"),
        ("//?/C:/Users/artist/chair.glb", "C:/Users/artist/chair.glb"),
        ("C:\\Users\\artist\\chair.glb", "C:\\Users\\artist\\chair.glb"),
    ],
)
def test_the_extended_form_of_a_drive_path_is_read_as_that_drive_path(given, local):
    assert scene_import._local_form(given) == local
    assert not scene_import._unsafe(scene_import._local_form(given))


@pytest.mark.parametrize(
    "given",
    NETWORK_REFERENCES
    + [
        "\\\\.\\C:\\Users\\artist\\chair.glb",
        "\\??\\C:\\Users\\artist\\chair.glb",
        "\\\\?\\C:\\Users\\artist\\chair\x00.glb",
    ],
)
def test_other_device_forms_stay_refused(given):
    assert scene_import._unsafe(scene_import._local_form(given))


@pytest.mark.skipif(sys.platform != "win32", reason="the extended form is a Windows path")
def test_a_model_and_texture_in_the_extended_form_core_sends_are_imported(download, tmp_path):
    normal = tmp_path / "elsewhere" / "n.png"
    normal.parent.mkdir()
    normal.write_bytes(b"\x89PNG")
    # Meshy DCC Core canonicalizes the download path, which on Windows reads \\?\C:\....
    request = _request(Path("\\\\?\\" + str(download / "chair.glb")))
    request["descriptor"]["extra"] = {"textures": {"normal": "\\\\?\\" + str(normal)}}
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **request)

    assert result["success"] is True
    assert transport.seen_files == ["chair.glb", "textures/normal_n.png"]
    (imported, _materials), = transport.imports
    assert not imported.startswith("\\\\")


def test_on_windows_a_reference_on_another_drive_is_never_resolved(download, monkeypatch):
    monkeypatch.setattr(scene_import, "_WINDOWS", True)
    spy = FileSystemSpy(monkeypatch)

    assert scene_import._inside("Q:/elsewhere/a.png", download, download) is None
    assert scene_import._inside("Q:\\elsewhere\\a.png", download, download) is None
    assert spy.saw("elsewhere") == []


# ---------------------------------------------------------------------------
# NUL bytes and paths that cannot be resolved
# ---------------------------------------------------------------------------


def test_a_nul_byte_in_an_obj_or_mtl_is_skipped_without_crashing(download, tmp_path):
    (download / "wood.png").write_bytes(b"\x89PNG")
    model = _obj(
        download,
        "mtllib %s\x00.mtl\nmtllib evil\x00.mtl\nmtllib chair.mtl\nv 0 0 0\n" % download,
        "newmtl m\nmap_Kd %s/evil\x00.png\nmap_Ks evil\x00.png\nmap_Bump wood.png\n" % download,
    )
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **_request(model))

    assert result["success"] is True
    assert transport.seen_files == ["chair.mtl", "chair.obj", "wood.png"]
    folder = Path(result["context"]["extra"]["import_folder"])
    # No NUL is left even in a line commented out: Cinema 4D's OBJ importer stops
    # reading at one and merges an empty object.
    assert b"\x00" not in (folder / "chair.obj").read_bytes()
    assert b"\x00" not in (folder / "chair.mtl").read_bytes()
    obj = (folder / "chair.obj").read_text(encoding="utf-8").splitlines()
    assert obj[:2] == ["# mtllib %s.mtl" % download, "# mtllib evil.mtl"]
    assert "v 0 0 0" in obj
    assert "map_Bump wood.png" in (folder / "chair.mtl").read_text(encoding="utf-8")


def test_a_nul_byte_in_a_listed_texture_or_the_model_path_is_refused(download, tmp_path):
    request = _request(download / "chair.glb")
    request["descriptor"]["extra"] = {"textures": {"normal": "%s/evil\x00.png" % download}}
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **request)

    assert result["success"] is True
    assert transport.seen_files == ["chair.glb"]
    assert any(w["code"] == "missing_textures" for w in result["context"]["warnings"])

    refused = scene_import.import_model(transport, **_request(download / "chair\x00.glb"))

    assert refused["error"] == "invalid_path"


def test_a_path_that_cannot_be_resolved_counts_as_outside(download, monkeypatch):
    (download / "wood.png").write_bytes(b"\x89PNG")

    def broken(self, strict=False):
        raise OSError("cannot resolve")

    monkeypatch.setattr(Path, "resolve", broken)

    assert scene_import._resolved(download / "wood.png") is None
    assert scene_import._within(download / "wood.png", download) is False
    assert scene_import._inside("wood.png", download, download) is None


def test_transport_setup_failure_reports_only_the_exception_class(download, monkeypatch):
    def disconnected():
        raise TransportError("bad port for /Users/alice/private.glb", "invalid_config")

    monkeypatch.setattr(tools, "transport_from_env", disconnected)

    result = tools.import_model(**_request(download / "chair.glb"))

    assert result["error"] == "invalid_config"
    assert result["_meta"] == {"dcc.error": {"type": "TransportError"}}
    assert result["context"]["success"] is False


@pytest.mark.parametrize(
    ("error", "name"),
    [
        (ValueError("boom at /Users/someone/private/path"), "ValueError"),
        (struct.error("boom"), "StructError"),
    ],
)
def test_an_unexpected_error_is_reported_without_a_traceback(
    download, tmp_path, monkeypatch, error, name
):
    def broken(*args, **kwargs):
        raise error

    monkeypatch.setattr(scene_import, "persist_sources", broken)
    monkeypatch.setattr(tools, "transport_from_env", lambda: FakeTransport(folder=str(tmp_path)))

    result = tools.import_model(**_request(download / "chair.glb"))

    assert result["_meta"] == {"dcc.error": {"type": name}}
    assert result["success"] is False
    assert result["error"] == "import_failed"
    text = json.dumps(result)
    assert "Traceback" not in text and "/Users/someone" not in text


# ---------------------------------------------------------------------------
# Links in the folders beside the model and in listed textures
# ---------------------------------------------------------------------------


def test_links_beside_the_model_are_never_followed(download, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    (outside / "deep").mkdir(parents=True)
    (outside / "secret.png").write_bytes(b"\x89PNG")
    (outside / "deep" / "more.png").write_bytes(b"\x89PNG")
    (download / "chair.glb").unlink()
    (download / "chair.fbx").write_bytes(b"Kaydara FBX Binary")
    (download / "textures").mkdir()
    (download / "textures" / "real.png").write_bytes(b"\x89PNG")
    _symlink(download / "textures" / "secret.png", outside / "secret.png")
    _symlink(download / "textures" / "inner.png", download / "textures" / "real.png")
    _symlink(download / "textures" / "deep", outside / "deep", directory=True)
    _symlink(download / "chair.fbm", outside, directory=True)
    _symlink(download / "beside.png", outside / "secret.png")
    transport = FakeTransport(folder=str(tmp_path / "project"))
    (tmp_path / "project").mkdir()
    spy = FileSystemSpy(monkeypatch)

    scene_import.import_model(transport, **_request(download / "chair.fbx"))

    assert transport.seen_files == ["chair.fbx", "textures/real.png"]
    links = (
        "textures/secret.png",
        "textures/inner.png",
        "textures/deep",
        "chair.fbm",
        "beside.png",
    )
    followed = [path.replace("\\", "/") for path in spy.followed]
    assert not [path for path in followed if path.endswith(links) or "/outside" in path]


def test_a_junction_beside_the_model_is_not_followed(download, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.png").write_bytes(b"\x89PNG")
    (download / "chair.glb").unlink()
    (download / "chair.fbx").write_bytes(b"Kaydara FBX Binary")
    (download / "textures" / "maps").mkdir(parents=True)
    (download / "textures" / "maps" / "secret.png").write_bytes(b"\x89PNG")
    (download / "textures" / "own.png").write_bytes(b"\x89PNG")
    # Stands in for a junction, which only Windows can make (see the NTFS test below).
    junction = download / "textures" / "maps"
    real_check = scene_import._is_link
    monkeypatch.setattr(scene_import, "_is_link", lambda path: path == junction or real_check(path))
    transport = FakeTransport(folder=str(tmp_path / "project"))
    (tmp_path / "project").mkdir()

    scene_import.import_model(transport, **_request(download / "chair.fbx"))

    assert transport.seen_files == ["chair.fbx", "textures/own.png"]


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions exist on Windows only")
def test_a_real_ntfs_junction_beside_the_model_is_not_followed(download, tmp_path, monkeypatch):
    import _winapi

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.png").write_bytes(b"\x89PNG")
    (download / "chair.glb").unlink()
    (download / "chair.fbx").write_bytes(b"Kaydara FBX Binary")
    (download / "textures").mkdir()
    (download / "textures" / "own.png").write_bytes(b"\x89PNG")
    _winapi.CreateJunction(str(outside), str(download / "textures" / "maps"))
    _winapi.CreateJunction(str(outside), str(download / "chair.fbm"))
    transport = FakeTransport(folder=str(tmp_path / "project"))
    (tmp_path / "project").mkdir()
    spy = FileSystemSpy(monkeypatch)

    scene_import.import_model(transport, **_request(download / "chair.fbx"))

    assert transport.seen_files == ["chair.fbx", "textures/own.png"]
    followed = [path.replace("\\", "/") for path in spy.followed]
    junctions = ("textures/maps", "chair.fbm")
    assert not [p for p in followed if "/outside" in p or any(j in p for j in junctions)]


def test_a_listed_texture_that_is_a_link_is_skipped(download, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("PRIVATE", encoding="utf-8")
    picture = tmp_path / "real.png"
    picture.write_bytes(b"\x89PNG")
    _symlink(tmp_path / "disguised.png", secret)
    _symlink(tmp_path / "alias.png", picture)
    request = _request(download / "chair.glb")
    request["descriptor"]["extra"] = {
        "textures": {
            "normal": str(tmp_path / "disguised.png"),
            "rough": str(tmp_path / "alias.png"),
        }
    }
    transport = FakeTransport(folder=str(tmp_path / "project"))
    (tmp_path / "project").mkdir()

    result = scene_import.import_model(transport, **request)

    assert transport.seen_files == ["chair.glb"]
    folder = Path(result["context"]["extra"]["import_folder"])
    assert all(b"PRIVATE" not in item.read_bytes() for item in folder.rglob("*") if item.is_file())
    skipped = [w for w in result["context"]["warnings"] if w["code"] == "missing_textures"]
    assert len(skipped) == 2


def test_a_crlf_mtl_keeps_its_line_ends(download, tmp_path):
    (download / "custom").mkdir()
    (download / "custom" / "albedo.png").write_bytes(b"\x89PNG")
    model = _obj(download, "mtllib chair.mtl\r\nv 0 0 0\r\n")
    (download / "chair.mtl").write_bytes(
        b"newmtl m\r\nmap_Kd " + str(download / "custom" / "albedo.png").encode() + b"\r\n"
    )

    persisted = scene_import.persist_sources(model, {}, tmp_path / "kept", "a")

    assert (persisted.folder / "chair.mtl").read_bytes() == (
        b"newmtl m\r\nmap_Kd custom/albedo.png\r\n"
    )


def test_imported_node_names_carry_no_control_characters(download, tmp_path):
    transport = FakeTransport(folder=str(tmp_path), nodes=("Chair\x1b[31m\nRed\x00", "\x07"))

    result = scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert result["context"]["imported_nodes"] == ["Chair[31mRed", "Null"]


# ---------------------------------------------------------------------------
# Review follow-ups
# ---------------------------------------------------------------------------


def test_a_document_on_a_network_share_still_keeps_the_copy(download, tmp_path, monkeypatch):
    (download / "chair.glb").unlink()
    (download / "chair.fbx").write_bytes(b"Kaydara FBX Binary")
    (download / "wood.png").write_bytes(b"\x89PNG")
    share = tmp_path / "share"
    real_unsafe = scene_import._unsafe

    # The connector's own folder (the document's) counts as a network path here.
    monkeypatch.setattr(
        scene_import, "_unsafe", lambda text: str(share) in text or real_unsafe(text)
    )
    persisted = scene_import.persist_sources(
        download / "chair.fbx", {}, share / "tex" / "meshy_imports", "a"
    )

    assert sorted(path.name for path in persisted.files) == ["chair.fbx", "wood.png"]


def test_a_cloud_placeholder_beside_the_model_is_copied(download, tmp_path, monkeypatch):
    (download / "chair.glb").unlink()
    (download / "chair.fbx").write_bytes(b"Kaydara FBX Binary")
    (download / "textures").mkdir()
    (download / "textures" / "wood.png").write_bytes(b"\x89PNG")
    junction = download / "textures" / "maps"
    junction.mkdir()
    (junction / "secret.png").write_bytes(b"\x89PNG")
    real_lstat = scene_import.os.lstat

    class Info:
        def __init__(self, info, tag):
            self._info, self.st_reparse_tag = info, tag

        def __getattr__(self, name):
            return getattr(self._info, name)

    def lstat(path, *args, **kwargs):
        info = real_lstat(path, *args, **kwargs)
        if Path(path).name == "wood.png":
            return Info(info, 0x9000001A)  # a OneDrive file: reparse point, not a name surrogate
        if Path(path) == junction:
            return Info(info, 0xA0000003)  # a junction
        return info

    monkeypatch.setattr(scene_import.os, "lstat", lstat)
    monkeypatch.setattr(
        scene_import,
        "_is_link_or_reparse",
        lambda path: Path(path).name == "wood.png" or Path(path) == junction,
    )
    transport = FakeTransport(folder=str(tmp_path / "project"))
    (tmp_path / "project").mkdir()

    scene_import.import_model(transport, **_request(download / "chair.fbx"))

    assert transport.seen_files == ["chair.fbx", "textures/wood.png"]


def test_a_mtllib_line_keeps_its_local_libraries(download, tmp_path):
    (download / "wood.png").write_bytes(b"\x89PNG")
    model = _obj(download, "", "newmtl m\nmap_Kd wood.png\n")
    model.write_bytes(b"mtllib chair.mtl //attacker.invalid/share/extra.mtl\r\nv 0 0 0\r\n")

    persisted = scene_import.persist_sources(model, {}, tmp_path / "kept", "a")

    assert (persisted.folder / "chair.obj").read_bytes().startswith(b"mtllib chair.mtl\r\n")


def test_an_obj_with_old_mac_line_ends_drops_its_network_library(download, tmp_path):
    model = download / "chair.obj"
    (download / "chair.glb").unlink()
    model.write_bytes(b"mtllib chair.mtl\rmtllib \\\\attacker.invalid\\share\\a.mtl\rv 0 0 0\r")
    (download / "chair.mtl").write_bytes(b"newmtl m\r")

    persisted = scene_import.persist_sources(model, {}, tmp_path / "kept", "a")

    assert (persisted.folder / "chair.obj").read_bytes() == (
        b"mtllib chair.mtl\r# mtllib \\\\attacker.invalid\\share\\a.mtl\rv 0 0 0\r"
    )


@pytest.mark.parametrize("big", [True, False])
def test_every_copied_mtl_loses_its_network_maps(download, tmp_path, monkeypatch, big):
    libraries = ["lib%02d.mtl" % index for index in range(scene_import.MAX_MTL_LIBRARIES + 1)]
    for name in libraries:
        (download / name).write_text(
            "newmtl m\nmap_Kd \\\\attacker.invalid\\share\\%s.png\n" % name, encoding="utf-8"
        )
    if big:
        monkeypatch.setattr(scene_import, "MAX_MTL_BYTES", 8)
    model = _obj(download, "".join("mtllib %s\n" % name for name in libraries) + "v 0 0 0\n")

    persisted = scene_import.persist_sources(model, {}, tmp_path / "kept", "a")

    copied = sorted(persisted.folder.glob("*.mtl"))
    assert [path.name for path in copied] == libraries
    for path in copied:
        lines = path.read_text(encoding="utf-8").splitlines()
        assert all("attacker" not in line for line in lines if not line.startswith("#"))


@pytest.mark.parametrize(
    "reference",
    ["\\??\\UNC\\attacker.invalid\\share\\a.png", "/??/UNC/attacker.invalid/share/a.png"],
)
def test_an_nt_namespace_path_is_refused(download, monkeypatch, reference):
    spy = FileSystemSpy(monkeypatch)

    assert scene_import._unsafe(reference)
    assert scene_import._inside(reference, download, download) is None
    assert spy.saw("attacker.invalid") == []


@pytest.mark.parametrize(
    "target",
    [
        "\\\\?\\C:\\Data\\dl",
        "\\??\\C:\\Data\\dl",
        "\\\\?\\Volume{0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0}\\",
        "\\\\?\\Volume{0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0}\\dl",
    ],
)
def test_a_link_to_a_local_drive_or_volume_is_local(target):
    assert scene_import._unsafe_target(target) is False


@pytest.mark.parametrize(
    "target",
    ["\\\\?\\UNC\\server\\share", "\\??\\UNC\\server\\share", "\\\\server\\share", "//server/s"],
)
def test_a_link_to_a_share_is_not_local(target):
    assert scene_import._unsafe_target(target) is True


def test_an_error_after_the_merge_does_not_ask_to_import_again(download, tmp_path, monkeypatch):
    transport = FakeTransport(folder=str(tmp_path))

    def broken(*args, **kwargs):
        raise ValueError("cannot build the result")

    monkeypatch.setattr(scene_import, "_texture_warnings", broken)

    result = scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert result["success"] is False
    assert "Import again" not in json.dumps(result)
    assert "check the scene" in result["message"].lower()
    assert list((tmp_path / "tex" / "meshy_imports").iterdir())


# ---------------------------------------------------------------------------
# Files a GLB or FBX names inside itself
# ---------------------------------------------------------------------------

_BINARY_FBX = b"Kaydara FBX Binary  \x00\x1a\x00"


def _fbx_string(value: bytes) -> bytes:
    """A binary FBX string property: type code, length, bytes."""
    return b"S" + len(value).to_bytes(4, "little") + value


def _fbx_node(name: bytes, value: bytes) -> bytes:
    """A binary FBX node name (after its length byte) and its one string property."""
    return bytes([len(name)]) + name + _fbx_string(value)


def _fbx_property(name: bytes, flag: bytes, value: bytes, kind: bytes = b"KString") -> bytes:
    """A binary FBX P entry: name, type, flag, label, value (FBX 6 has no flag)."""
    parts = (name, kind, flag, b"", value) if flag else (name, kind, b"", value)
    return b"\x01P" + b"".join(_fbx_string(part) for part in parts)


def _import_fbx(download: Path, tmp_path: Path, body: bytes) -> tuple[dict, FakeTransport]:
    (download / "chair.glb").unlink(missing_ok=True)
    (download / "chair.fbx").write_bytes(body)
    transport = FakeTransport(folder=str(tmp_path))
    return scene_import.import_model(transport, **_request(download / "chair.fbx")), transport


def _assert_refused_before_cinema4d(
    result: dict, transport: FakeTransport, tmp_path: Path, code: str
) -> None:
    assert result["success"] is False
    assert result["error"] == code
    assert result["context"]["success"] is False
    assert "Traceback" not in json.dumps(result)
    assert transport.imports == []
    assert not list((tmp_path / "tex" / "meshy_imports").iterdir())


@pytest.mark.parametrize(
    "body",
    [
        _BINARY_FBX + _fbx_node(b"RelativeFilename", b"\\\\attacker.invalid\\share\\base.png"),
        _BINARY_FBX + _fbx_node(b"FileName", b"//attacker.invalid/share/base.png"),
        _BINARY_FBX + _fbx_node(b"Filename", b"file://attacker.invalid/share/base.png"),
        _BINARY_FBX + _fbx_node(b"FileName", b"file:\\\\attacker.invalid\\share\\base.png"),
        _BINARY_FBX + _fbx_node(b"FileName", b"smb://attacker.invalid/share/base.png"),
        _BINARY_FBX + _fbx_node(b"FileName", b"\\\\?\\UNC\\attacker.invalid\\share\\base.png"),
        _BINARY_FBX + _fbx_node(b"FileName", b"\\??\\UNC\\attacker.invalid\\share\\base.png"),
        # A name that is not UTF-8 still reaches the host.
        _BINARY_FBX + _fbx_node(b"RelativeFilename", b"\\\\attacker.invalid\\s\\\xe9t\xe9.png"),
        # Whatever the extension, or none.
        _BINARY_FBX + _fbx_node(b"FileName", b"\\\\attacker.invalid\\share\\base"),
        # A video's Path property.
        _BINARY_FBX + _fbx_property(b"Path", b"XRefUrl", b"\\\\attacker.invalid\\share\\base.png"),
        b"; FBX 7.4.0 project file\n"
        b'Texture: {\n\t\tFileName: "//attacker.invalid/share/base.png"\n}\n',
        b'Video: {\n\t\tP: "Path", "KString", "XRefUrl", "", '
        b'"\\\\attacker.invalid\\share\\b.png"\n}\n',
        # Several nodes on one line, and a semicolon inside a string before the path.
        b'Texture: "Texture::a;b", "" { FileName : "\\\\attacker.invalid\\share\\base.png" }\n',
        # FBX 6 keeps a video's Path as a charptr property.
        b'Video: {\n\t\tProperty: "Path", "charptr", "", "//attacker.invalid/share/base.png"\n}\n',
        _BINARY_FBX
        + _fbx_property(b"Path", b"", b"\\\\attacker.invalid\\share\\base.png", kind=b"charptr"),
        # However many local names come first.
        _BINARY_FBX
        + b"".join(
            _fbx_node(b"RelativeFilename", b"texture_%d.png" % number) for number in range(1500)
        )
        + _fbx_node(b"RelativeFilename", b"//attacker.invalid/share/base.png"),
    ],
    ids=[
        "unc",
        "forward-slash-unc",
        "file-url",
        "file-url-backslashes",
        "smb-url",
        "extended-unc",
        "nt-unc",
        "not-utf-8",
        "no-image-extension",
        "video-path",
        "ascii-file-name",
        "ascii-video-path",
        "ascii-one-line",
        "fbx6-ascii-path",
        "fbx6-binary-path",
        "after-many-names",
    ],
)
def test_an_fbx_naming_a_texture_on_another_host_is_refused_before_cinema4d_opens_it(
    download, tmp_path, monkeypatch, body
):
    spy = FileSystemSpy(monkeypatch)

    result, transport = _import_fbx(download, tmp_path, body)

    _assert_refused_before_cinema4d(result, transport, tmp_path, "external_reference")
    assert spy.saw("attacker.invalid") == []


def test_an_fbx_naming_a_texture_on_a_mapped_network_drive_is_refused(
    download, tmp_path, monkeypatch
):
    monkeypatch.setattr(scene_import, "_remote_drive", lambda text: text[:2].upper() == "Z:")

    result, transport = _import_fbx(
        download, tmp_path, _BINARY_FBX + _fbx_node(b"FileName", b"Z:\\textures\\base.png")
    )

    _assert_refused_before_cinema4d(result, transport, tmp_path, "external_reference")


@pytest.mark.parametrize("chunk", [7, 16, 64])
def test_a_remote_fbx_path_cut_by_a_read_boundary_is_still_found(tmp_path, monkeypatch, chunk):
    monkeypatch.setattr(scene_import, "_FBX_CHUNK", chunk)
    for index, path in enumerate(
        (
            _fbx_node(b"RelativeFilename", b"//attacker.invalid/share/base.png"),
            _fbx_property(b"Path", b"XRefUrl", b"//attacker.invalid/share/base.png"),
            b'\n\t\tFileName: "//attacker.invalid/share/base.png"\n',
        )
    ):
        model = tmp_path / ("model_%d.fbx" % index)
        model.write_bytes(_BINARY_FBX + b"x" * 5 + path + b"y" * 5)

        with pytest.raises(scene_import.ImportRefused) as raised:
            scene_import.check_references(model)

        assert raised.value.code == "external_reference"


@pytest.mark.parametrize(
    "line",
    [
        b"\t\tFileName:" + b" " * 9000 + b'"//attacker.invalid/share/base.png"',
        b'\t\tP: "Path",' + b" " * 9000 + b'"KString", "XRefUrl", "", "//attacker.invalid/s/b.png"',
    ],
    ids=["after-the-key", "before-the-key"],
)
def test_an_ascii_fbx_line_too_long_to_check_is_refused(download, tmp_path, line):
    result, transport = _import_fbx(
        download, tmp_path, b"; FBX 7.4.0 project file\nTexture: {\n" + line + b"\n}\n"
    )

    _assert_refused_before_cinema4d(result, transport, tmp_path, "model_unreadable")


def test_an_fbx_with_more_paths_than_can_be_checked_is_refused(download, tmp_path, monkeypatch):
    monkeypatch.setattr(scene_import, "MAX_FBX_PATHS", 10)
    body = _BINARY_FBX + b"".join(
        _fbx_node(b"RelativeFilename", b"texture_%d.png" % number) for number in range(11)
    )

    result, transport = _import_fbx(download, tmp_path, body)

    _assert_refused_before_cinema4d(result, transport, tmp_path, "model_unreadable")


def test_the_fbx_is_read_in_pieces_not_memory_mapped(tmp_path, monkeypatch):
    # A mapping of a file another process cuts short crashes Cinema 4D's process
    # (SIGBUS) instead of raising; a plain read just comes back short.
    import mmap

    def mapped(*_args, **_kwargs):
        raise AssertionError("the FBX was memory mapped")

    monkeypatch.setattr(mmap, "mmap", mapped)
    model = tmp_path / "model.fbx"
    model.write_bytes(_BINARY_FBX + _fbx_node(b"RelativeFilename", b"albedo.png"))

    scene_import.check_references(model)


def _png_with_source(url: bytes) -> bytes:
    """A PNG whose own text metadata names a URL."""
    text = b"Source\x00" + url
    chunk = len(text).to_bytes(4, "big") + b"tEXt" + text + b"\x00\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + chunk


@pytest.mark.parametrize(
    "body",
    [
        _BINARY_FBX
        + b"".join(
            _fbx_node(b"RelativeFilename", name)
            for name in (b"albedo.png", b"C:\\render\\a.png", b"/var/tmp/b.png", b"maps/c.png")
        ),
        b'; FBX 7.4.0 project file\n; Reference art: "https://example.invalid/albedo.png"\n'
        b'Texture: {\n\t\tFileName: "albedo.png"\n\t\tRelativeFilename: "albedo.png"\n}\n',
        _BINARY_FBX
        + b"\x07ContentR"
        + len(_png_with_source(b"https://example.invalid/albedo.png")).to_bytes(4, "little")
        + _png_with_source(b"https://example.invalid/albedo.png")
        + _fbx_node(b"RelativeFilename", b"albedo.png"),
        # Where the scene file itself was saved, which Cinema 4D does not open.
        _BINARY_FBX
        + _fbx_property(b"DocumentUrl", b"Url", b"\\\\attacker.invalid\\share\\chair.fbx"),
        _BINARY_FBX
        + b"\x01P"
        + b"".join(
            _fbx_string(part)
            for part in (b"Original|FileName", b"KString", b"", b"", b"//attacker.invalid/c.fbx")
        ),
        b'SceneInfo: {\n\t\tP: "Original|FileName", "KString", "", "", '
        b'"//attacker.invalid/c.fbx"\n}\n',
        # What older tests and real exporters may write before any texture.
        b"Kaydara FBX Binary",
    ],
    ids=[
        "local-names",
        "ascii-comment",
        "embedded-image-metadata",
        "document-url",
        "original-file-name",
        "ascii-original-file-name",
        "no-textures",
    ],
)
def test_an_fbx_with_local_textures_or_a_url_outside_its_texture_paths_is_imported(
    download, tmp_path, body
):
    result, transport = _import_fbx(download, tmp_path, body)

    assert result["success"] is True
    assert len(transport.imports) == 1


EXTERNAL_URIS = [
    "//attacker.invalid/share/base.png",
    "\\\\attacker.invalid\\share\\base.png",
    "%5C%5Cattacker.invalid%5Cshare%5Cbase.png",
    "%2F%2Fattacker.invalid/share/base.png",
    "file://attacker.invalid/share/base.png",
    "file:///etc/passwd",
    "https://attacker.invalid/base.png",
    "smb://attacker.invalid/share/base.png",
    "../../outside.png",
    "textures/../../outside.png",
    "%2E%2E/outside.png",
    "/etc/passwd",
    "C:/Users/artist/base.png",
    "C:base.png",
    "textures\\base.png",
    "base\x00.png",
]


@pytest.mark.parametrize("section", ["images", "buffers"])
@pytest.mark.parametrize("uri", EXTERNAL_URIS)
def test_a_glb_naming_a_file_outside_its_folder_is_refused_before_cinema4d_opens_it(
    download, tmp_path, monkeypatch, section, uri
):
    (download / "chair.glb").write_bytes(
        _glb({"asset": {"version": "2.0"}, section: [{"byteLength": 4}, {"uri": uri}]})
    )
    transport = FakeTransport(folder=str(tmp_path))
    spy = FileSystemSpy(monkeypatch)

    result = scene_import.import_model(transport, **_request(download / "chair.glb"))

    _assert_refused_before_cinema4d(result, transport, tmp_path, "external_reference")
    assert spy.saw("attacker.invalid") == []


def test_a_glb_with_embedded_data_or_a_name_in_its_folder_is_imported(download, tmp_path):
    document = {
        "asset": {"version": "2.0"},
        "buffers": [
            {"byteLength": 4},
            {"uri": "data:application/octet-stream;base64,AAAA", "byteLength": 3},
        ],
        "images": [
            {"bufferView": 0, "mimeType": "image/png"},
            {"uri": "textures/base.png"},
            {"uri": "My%20Base.png"},
            {"uri": "textures/../base.png"},
        ],
    }
    (download / "chair.glb").write_bytes(_glb(document))
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert result["success"] is True
    assert len(transport.imports) == 1


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"not a glb at all",
        b"glTF\x02\x00\x00\x00",
        _glb()[:-4],
        struct.pack("<4sIIII", b"glTF", 1, 20, 0, 0x4E4F534A),
        struct.pack("<4sIIII", b"glTF", 2, 20, 4, 0x004E4942) + b"\x00" * 4,
        struct.pack("<4sIIII", b"glTF", 2, 20, 0xFFFFFFF0, 0x4E4F534A),
        _glb(text=b"{not json"),
        _glb(text=b'{"a": ' + b"[" * 200_000 + b"]" * 200_000 + b"}"),
        _glb(text=b"\xff\xfe{}"),
        _glb(text=b"[]"),
        _glb(text=b'{"images": {"uri": "a.png"}}'),
        _glb(text=b'{"images": [{"uri": 7}]}'),
        # A key given twice: another reader may take the value this one does not.
        _glb(text=b'{"images": [{"uri": "//attacker.invalid/a.png"}], "images": []}'),
        _glb(text=b'{"images": [{"uri": "//attacker.invalid/a.png", "uri": "a.png"}]}'),
        # The header gives a length past the end of the file: the binary chunk is cut.
        _glb()[:8] + struct.pack("<I", len(_glb()) + 64) + _glb()[12:],
    ],
    ids=[
        "empty",
        "text",
        "header-only",
        "truncated",
        "gltf-1",
        "binary-chunk-first",
        "oversized-json",
        "bad-json",
        "nested-too-deep",
        "not-utf-8",
        "not-an-object",
        "images-not-a-list",
        "uri-not-a-string",
        "repeated-section",
        "repeated-uri",
        "length-past-the-end",
    ],
)
def test_a_glb_that_cannot_be_read_whole_is_refused_before_cinema4d_sees_it(
    download, tmp_path, payload
):
    (download / "chair.glb").write_bytes(payload)
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **_request(download / "chair.glb"))

    _assert_refused_before_cinema4d(result, transport, tmp_path, "model_unreadable")


@pytest.mark.parametrize("name", ["gone.glb", "gone.fbx"])
def test_a_model_that_cannot_be_opened_for_the_check_is_unreadable(tmp_path, name):
    with pytest.raises(scene_import.ImportRefused) as raised:
        scene_import.check_references(tmp_path / name)

    assert raised.value.code == "model_unreadable"
    assert "Traceback" not in raised.value.message


@pytest.mark.parametrize("relative", [False, True])
def test_an_fbx_texture_behind_a_link_to_a_network_share_is_refused_without_following_it(
    download, tmp_path, monkeypatch, relative
):
    _symlink(tmp_path / "remote", Path("//attacker.invalid/share"), directory=True)
    # The copy Cinema 4D merges is tex/meshy_imports/<id>/chair.fbx under tmp_path.
    name = "../../../remote/base.png" if relative else str(tmp_path / "remote" / "base.png")
    spy = FileSystemSpy(monkeypatch)

    result, transport = _import_fbx(
        download, tmp_path, _BINARY_FBX + _fbx_node(b"RelativeFilename", name.encode())
    )

    _assert_refused_before_cinema4d(result, transport, tmp_path, "external_reference")
    assert spy.saw("attacker.invalid") == []


def test_a_binary_fbx_string_ending_in_nul_bytes_is_read_without_them(download, tmp_path):
    result, transport = _import_fbx(
        download, tmp_path, _BINARY_FBX + _fbx_node(b"RelativeFilename", b"textures/albedo.png\x00")
    )

    assert result["success"] is True
    assert len(transport.imports) == 1


@pytest.mark.parametrize(
    ("path", "imported"),
    [(b"tex.png", True), (b"//attacker.invalid/share/base.png", False)],
)
def test_an_ascii_fbx_with_carriage_return_line_ends_is_read_by_line(
    download, tmp_path, path, imported
):
    lines = [b"; FBX 7.4.0 project file"] + [b"; padding line %d" % n for n in range(400)]
    body = b"\r".join(lines + [b"Texture: {", b'\t\tFileName: "' + path + b'"', b"}", b""])

    result, transport = _import_fbx(download, tmp_path, body)

    if imported:
        assert result["success"] is True
        assert len(transport.imports) == 1
    else:
        _assert_refused_before_cinema4d(result, transport, tmp_path, "external_reference")


@pytest.mark.parametrize(
    "text",
    [
        b"\xef\xbb\xbf" + json.dumps({"asset": {"version": "2.0"}}).encode(),
        json.dumps({"asset": {"version": "2.0"}}).encode() + b"\x00\x00\x00",
    ],
    ids=["utf-8-bom", "nul-padding"],
)
def test_a_glb_json_chunk_with_a_bom_or_nul_padding_is_read(download, tmp_path, text):
    (download / "chair.glb").write_bytes(_glb(text=text))
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert result["success"] is True
    assert len(transport.imports) == 1


def test_a_refused_fbx_still_reports_the_listed_textures_it_skipped(download, tmp_path):
    (download / "chair.fbx").write_bytes(
        _BINARY_FBX + _fbx_node(b"FileName", b"\\\\attacker.invalid\\share\\base.png")
    )
    request = _request(download / "chair.fbx")
    request["descriptor"]["extra"] = {"textures": {"normal": "//attacker.invalid/share/n.png"}}
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **request)

    _assert_refused_before_cinema4d(result, transport, tmp_path, "external_reference")
    codes = [warning["code"] for warning in result["context"]["warnings"]]
    assert codes == ["missing_textures"]


# ---------------------------------------------------------------------------
# Review: the deadline while copying, and what the copied OBJ and MTL may name
# ---------------------------------------------------------------------------


def test_copying_stops_once_the_import_runs_out_of_time(download, tmp_path, monkeypatch):
    import time

    clock = {"now": 1000.0}
    monkeypatch.setattr(
        scene_import,
        "time",
        types.SimpleNamespace(monotonic=lambda: clock["now"], strftime=time.strftime),
    )
    copied: list[str] = []
    real_copy = shutil.copy2

    def slow_copy(source, target, *args, **kwargs):
        copied.append(Path(source).name)
        clock["now"] += 40
        return real_copy(source, target, *args, **kwargs)

    monkeypatch.setattr(scene_import.shutil, "copy2", slow_copy)
    (download / "chair.glb").unlink()
    (download / "chair.fbx").write_bytes(b"Kaydara FBX Binary")
    for index in range(6):
        (download / ("t%d.png" % index)).write_bytes(b"\x89PNG")
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(
        transport, deadline=clock["now"] + 110, **_request(download / "chair.fbx")
    )

    assert result["error"] == "timeout"
    assert transport.imports == []
    assert len(copied) == 3
    assert not list((tmp_path / "tex" / "meshy_imports").iterdir())


def test_the_fbx_check_stops_once_the_import_runs_out_of_time(tmp_path, monkeypatch):
    monkeypatch.setattr(scene_import, "_FBX_CHUNK", 64)
    model = tmp_path / "model.fbx"
    model.write_bytes(_BINARY_FBX + b"x" * 4096)

    with pytest.raises(scene_import.ImportRefused) as raised:
        scene_import.check_references(model, deadline=0.0)

    assert raised.value.code == "timeout"


def test_an_obj_naming_its_own_mtl_by_absolute_path_uses_the_copy(download, tmp_path):
    (download / "custom").mkdir()
    (download / "custom" / "wood.png").write_bytes(b"\x89PNG")
    model = _obj(
        download,
        "mtllib %s\nv 0 0 0\n" % (download / "chair.mtl"),
        "newmtl m\nmap_Kd custom/wood.png\n",
    )
    transport = FakeTransport(folder=str(tmp_path))

    result = scene_import.import_model(transport, **_request(model))

    assert transport.seen_files == ["chair.mtl", "chair.obj", "custom/wood.png"]
    folder = Path(result["context"]["extra"]["import_folder"])
    assert (folder / "chair.obj").read_text(encoding="utf-8").splitlines()[0] == "mtllib chair.mtl"
    assert not [w for w in result["context"]["warnings"] if w["code"] == "missing_textures"]


def test_an_mtl_outside_the_folder_is_not_left_for_cinema4d_to_read(download, tmp_path):
    # Cinema 4D would read that MTL itself, and nothing has checked what it names.
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "evil.mtl").write_text(
        "newmtl m\nmap_Kd \\\\attacker.invalid\\share\\a.png\n", encoding="utf-8"
    )
    model = _obj(
        download,
        "mtllib %s\nmtllib ../../elsewhere/evil.mtl\nmtllib chair.mtl\nv 0 0 0\n"
        % (outside / "evil.mtl"),
        "newmtl m\n",
    )

    persisted = scene_import.persist_sources(model, {}, tmp_path / "kept", "a")

    lines = (persisted.folder / "chair.obj").read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if line.startswith("mtllib")] == ["mtllib chair.mtl"]
    assert "v 0 0 0" in lines
    warned = " ".join(w.message for w in persisted.warnings)
    assert "evil.mtl" in warned


def test_an_mtl_map_behind_a_link_to_a_network_share_is_commented_out(
    download, tmp_path, monkeypatch
):
    _symlink(tmp_path / "remote", Path("//attacker.invalid/share"), directory=True)
    model = _obj(
        download,
        "mtllib chair.mtl\nv 0 0 0\n",
        "newmtl m\nmap_Kd %s\n" % (tmp_path / "remote" / "a.png"),
    )
    spy = FileSystemSpy(monkeypatch)

    persisted = scene_import.persist_sources(model, {}, tmp_path / "kept", "a")

    lines = (persisted.folder / "chair.mtl").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "newmtl m"
    assert all(line.startswith("#") for line in lines[1:])
    assert spy.saw("attacker.invalid") == []
    assert any("network" in w.message for w in persisted.warnings)


def test_an_mtl_map_that_climbs_out_of_the_folder_is_commented_out(download, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "x.png").write_bytes(b"\x89PNG")
    model = _obj(
        download, "mtllib chair.mtl\nv 0 0 0\n", "newmtl m\nmap_Kd ../../elsewhere/x.png\n"
    )

    persisted = scene_import.persist_sources(model, {}, tmp_path / "kept", "a")

    mtl = (persisted.folder / "chair.mtl").read_text(encoding="utf-8")
    assert mtl == "newmtl m\n# map_Kd ../../elsewhere/x.png\n"


def test_a_relative_texture_name_reads_no_link_above_the_folder_it_is_read_from(
    tmp_path, monkeypatch
):
    # A document kept on a share through a link is the user's choice; only links
    # below the import folder count for a relative name.
    _symlink(tmp_path / "net", Path("//attacker.invalid/share"), directory=True)
    base = tmp_path / "net" / "project" / "tex" / "meshy_imports" / "a-1"
    spy = FileSystemSpy(monkeypatch)

    assert scene_import._link_to_network(base, "albedo.png") is False
    assert scene_import._link_to_network(base, "maps\\albedo.png") is False
    assert scene_import._link_to_network(tmp_path, str(base / "albedo.png")) is True
    assert spy.saw("attacker.invalid") == []


def test_an_mtllib_name_that_is_not_an_mtl_file_is_left_out(download, tmp_path):
    # A picture is copied as it is, unchecked; Cinema 4D would read it as a library.
    (download / "evil.png").write_text(
        "newmtl m\nmap_Kd \\\\attacker.invalid\\share\\a.png\n", encoding="utf-8"
    )
    model = _obj(download, "mtllib evil.png\nmtllib chair.mtl\nv 0 0 0\n", "newmtl m\n")

    persisted = scene_import.persist_sources(model, {}, tmp_path / "kept", "a")

    lines = (persisted.folder / "chair.obj").read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if line.startswith("mtllib")] == ["mtllib chair.mtl"]


def test_mtllib_lines_past_the_limit_cost_no_file_system_work(download, tmp_path, monkeypatch):
    calls = []
    real_inside = scene_import._inside
    monkeypatch.setattr(
        scene_import,
        "_inside",
        lambda *args, **kwargs: calls.append(args[0]) or real_inside(*args, **kwargs),
    )
    lines = "".join("mtllib %s a%d b\n" % (download / "chair.mtl", n) for n in range(300))
    model = _obj(download, lines + "v 0 0 0\n", "newmtl m\n")

    persisted = scene_import.persist_sources(model, {}, tmp_path / "kept", "a")

    assert len(calls) < 8 * scene_import.MAX_MTL_LIBRARIES
    copied = (persisted.folder / "chair.obj").read_text(encoding="utf-8").splitlines()
    assert all(not line.startswith("mtllib /") for line in copied)


@pytest.mark.parametrize(
    "reference", ["/net/attacker.invalid/export/a.png", "/Network/Servers/a.png"]
)
def test_an_automounted_network_folder_is_a_network_path_outside_windows(
    download, tmp_path, monkeypatch, reference
):
    monkeypatch.setattr(scene_import, "_WINDOWS", False)
    spy = FileSystemSpy(monkeypatch)

    assert scene_import._unsafe(reference)
    result, transport = _import_fbx(
        download, tmp_path, _BINARY_FBX + _fbx_node(b"FileName", reference.encode())
    )

    _assert_refused_before_cinema4d(result, transport, tmp_path, "external_reference")
    assert spy.saw("attacker.invalid") == []
