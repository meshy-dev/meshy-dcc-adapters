"""The Cinema 4D plugin (``c4d_plugin/meshy_dcc_c4d.pyp``) against a fake ``c4d`` module.

Contract-level only: the fake models the few ``c4d`` calls the plugin makes,
not Cinema 4D. Behavior on a real Cinema 4D is checked by hand.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import socket
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from meshy_dcc_c4d.gui.transport import BridgeConfig, PluginBridgeTransport, TransportError

PLUGIN = Path(__file__).parents[1] / "src" / "meshy_dcc_c4d" / "c4d_plugin" / "meshy_dcc_c4d.pyp"


class Node:
    def __init__(self, name, type_name="Null", children=(), tracks=0, type_id=None):
        self.name = name
        self.type_name = type_name
        self.type_id = type_id if type_id is not None else (5140 if type_name == "Null" else 5100)
        self.tracks = tracks
        self.siblings = None
        self.children = list(children)
        for child in self.children:
            child.siblings = self.children

    def GetName(self):  # noqa: N802 - Cinema 4D's API
        return self.name

    def GetTypeName(self):  # noqa: N802
        return self.type_name

    def GetNext(self):  # noqa: N802
        index = self.siblings.index(self)
        return self.siblings[index + 1] if index + 1 < len(self.siblings) else None

    def GetDown(self):  # noqa: N802
        return self.children[0] if self.children else None

    def GetCTracks(self):  # noqa: N802
        return [object()] * self.tracks

    def GetType(self):  # noqa: N802
        return self.type_id

    def Remove(self):  # noqa: N802
        self.siblings.remove(self)


class PointNode(Node):
    def __init__(self, name, points, type_name="Polygon", children=(), tracks=0):
        super().__init__(name, type_name, children, tracks)
        self.points = points

    def GetPointCount(self):  # noqa: N802
        return self.points


class LayerRoot:
    def __init__(self, layers):
        self.layers = layers

    def GetDown(self):  # noqa: N802
        return self.layers[0] if self.layers else None


class Doc:
    def __init__(self, name="Untitled 1", folder="", fps=25, changed=False):
        self.name = name
        self.folder = folder
        self.fps = fps
        self.max_time = 90
        self.changed = changed
        self.objects: list[Node] = []
        self.materials: list[Node] = []
        self.layers: list[Node] = []
        self.undo: list = []

    def add(self, kind, node):
        items = getattr(self, kind)
        node.siblings = items
        items.append(node)

    @staticmethod
    def _first(items):
        return items[0] if items else None

    def GetFirstObject(self):  # noqa: N802
        return self._first(self.objects)

    def GetFirstMaterial(self):  # noqa: N802
        return self._first(self.materials)

    def GetLayerObjectRoot(self):  # noqa: N802
        return LayerRoot(self.layers)

    def GetFps(self):  # noqa: N802
        return self.fps

    def SetFps(self, value):  # noqa: N802
        self.fps = value

    def GetMaxTime(self):  # noqa: N802
        return self.max_time

    def SetMaxTime(self, value):  # noqa: N802
        self.max_time = value

    def StartUndo(self):  # noqa: N802
        self.undo.append(("start",))

    def AddUndo(self, kind, item):  # noqa: N802
        self.undo.append(("add", kind, item.GetName()))

    def EndUndo(self):  # noqa: N802
        self.undo.append(("end",))

    def GetDocumentName(self):  # noqa: N802
        return self.name

    def GetDocumentPath(self):  # noqa: N802
        return self.folder

    def GetChanged(self):  # noqa: N802
        return self.changed

    def GetNext(self):  # noqa: N802
        listing = getattr(self, "listing", None) or [self]
        index = listing.index(self)
        return listing[index + 1] if index + 1 < len(listing) else None


@pytest.fixture
def c4d(monkeypatch):
    module = types.ModuleType("c4d")
    module.SCENEFILTER_OBJECTS = 1
    module.SCENEFILTER_MATERIALS = 2
    module.SCENEFILTER_DIALOGSALLOWED = 4
    module.SCENEFILTER_MERGESCENE = 8
    module.SCENEFILTER_NOUNDO = 16
    module.UNDOTYPE_NEWOBJ = 77
    module.ASSETDATA_FLAG_TEXTURESONLY = 2
    module.Onull = 5140
    module.C4DPL_PROGRAM_STARTED = 1
    module.C4DPL_ENDACTIVITY = 2
    module.VERSIONTYPE_C4DPY = 9
    module.events = []
    module.commands = []
    module.GetC4DVersion = lambda: 2027100
    module.GeGetVersionType = lambda: 0
    module.EventAdd = lambda *args: module.events.append("EventAdd")
    module.SpecialEventAdd = lambda *args: module.events.append(("special",) + args)
    module.CallCommand = lambda command: module.commands.append(command)

    storage = types.ModuleType("c4d.storage")
    storage.application = "C:/Program Files/Maxon Cinema 4D 2027/Cinema 4D.exe"
    storage.GeGetStartupApplication = lambda: storage.application
    module.storage = storage

    documents = types.ModuleType("c4d.documents")
    documents.active = Doc()
    documents.open = [documents.active]
    documents.blank_changed = False
    documents.killed = []
    documents.merges = []
    documents.on_merge = None
    documents.assets = []
    documents.GetAllAssetsNew = lambda doc, dialogs, last, flags, out: out.extend(
        dict(item) for item in documents.assets
    )

    def merge(doc, path, flags, thread):
        documents.merges.append((path, flags))
        return documents.on_merge(doc, path) if documents.on_merge else True

    def first_document():
        for doc in documents.open:
            doc.listing = documents.open
        return documents.open[0] if documents.open else None

    def kill(doc):
        documents.killed.append(doc.name)
        documents.open.remove(doc)
        if doc is documents.active:
            # What Cinema 4D 2027 did: a new document from the startup scene,
            # already marked as changed.
            documents.active = Doc("Untitled %d" % (len(documents.killed) + 1), changed=True)
            documents.open.append(documents.active)

    documents.GetActiveDocument = lambda: documents.active
    documents.GetFirstDocument = first_document
    documents.MergeDocument = merge
    documents.KillDocument = kill
    documents.BaseDocument = lambda: Doc("Blank", changed=documents.blank_changed)
    documents.InsertBaseDocument = documents.open.append
    documents.SetActiveDocument = lambda doc: setattr(documents, "active", doc)
    module.documents = documents

    plugins = types.ModuleType("c4d.plugins")

    class MessageData:
        pass

    plugins.MessageData = MessageData
    plugins.RegisterMessagePlugin = lambda **kwargs: True
    module.plugins = plugins

    monkeypatch.setitem(sys.modules, "c4d", module)
    monkeypatch.setitem(sys.modules, "c4d.storage", storage)
    monkeypatch.setitem(sys.modules, "c4d.documents", documents)
    monkeypatch.setitem(sys.modules, "c4d.plugins", plugins)
    return module


@pytest.fixture
def plugin(c4d, tmp_path):
    loader = importlib.machinery.SourceFileLoader("meshy_dcc_c4d_plugin_under_test", str(PLUGIN))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    module.LOG_FILE = str(tmp_path / "plugin.log")
    return module


def test_plugin_uses_the_development_plugin_id_from_one_constant(plugin):
    text = PLUGIN.read_text(encoding="utf-8")

    assert plugin.PLUGIN_ID == 1000001
    code = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    assert code.count("1000001") == 1
    assert "id=PLUGIN_ID" in code and "SpecialEventAdd(PLUGIN_ID)" in code


def test_plugin_runs_only_in_the_interactive_cinema4d(plugin, c4d, monkeypatch):
    assert plugin.runs_in_gui() is True

    for name in (
        "C:/Program Files/Maxon Cinema 4D 2027/c4dpy.exe",
        "C:/Program Files/Maxon Cinema 4D 2027/Commandline.exe",
        "/Applications/Maxon Cinema 4D 2027/Cinema 4D Team Render Client.app",
    ):
        c4d.storage.application = name
        assert plugin.runs_in_gui() is False, name

    c4d.storage.application = "C:/Program Files/Maxon Cinema 4D 2027/Cinema 4D.exe"
    monkeypatch.setenv("MESHY_DCC_C4D_PLUGIN", "off")
    assert plugin.runs_in_gui() is False


def test_host_version_label(plugin):
    assert plugin.host_version_label(2027100) == "2027.1.0"
    assert plugin.host_version_label(2026205) == "2026.2.5"
    assert plugin.host_version_label(25117) == "R25.117"


def _importer_adds(c4d, objects=("Scene",), materials=("Mat",), fps=None, max_time=None):
    def merge(doc, path):
        for name in objects:
            mesh = Node(name + "_mesh", "Polygon", tracks=3)
            doc.add("objects", Node(name, children=[mesh], tracks=1))
        for name in materials:
            doc.add("materials", Node(name, "Material"))
        if fps is not None:
            doc.fps = fps
        if max_time is not None:
            doc.max_time = max_time
        return True

    c4d.documents.on_merge = merge


def test_import_merges_without_dialogs_and_makes_one_undo_step(plugin, c4d, tmp_path):
    model = tmp_path / "chair.glb"
    model.write_bytes(b"glTF")
    doc = c4d.documents.active
    doc.add("objects", Node("Existing"))
    _importer_adds(c4d)

    result = plugin.import_file({"path": str(model), "materials": True})

    (path, flags), = c4d.documents.merges
    assert path == str(model)
    assert not flags & c4d.SCENEFILTER_DIALOGSALLOWED
    assert flags & c4d.SCENEFILTER_OBJECTS and flags & c4d.SCENEFILTER_MATERIALS
    assert flags & c4d.SCENEFILTER_MERGESCENE and flags & c4d.SCENEFILTER_NOUNDO
    assert [item["name"] for item in result["objects"]] == ["Scene"]
    assert result["objects"][0]["descendants"] == 1
    assert result["objects"][0]["tracks"] == 4
    assert result["materials"] == ["Mat"]
    assert doc.undo == [("start",), ("add", 77, "Scene"), ("add", 77, "Mat"), ("end",)]
    assert result["undo_step"] is True
    assert "EventAdd" in c4d.events


def test_import_without_materials_leaves_the_material_filter_out(plugin, c4d, tmp_path):
    model = tmp_path / "chair.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    _importer_adds(c4d, materials=())

    plugin.import_file({"path": str(model), "materials": False})

    (_path, flags), = c4d.documents.merges
    assert not flags & c4d.SCENEFILTER_MATERIALS


def test_import_keeps_the_document_frame_rate_and_range(plugin, c4d, tmp_path):
    model = tmp_path / "walk.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    doc = c4d.documents.active
    _importer_adds(c4d, fps=30, max_time=240)

    result = plugin.import_file({"path": str(model)})

    assert doc.fps == 25
    assert doc.max_time == 90
    settings = {item["setting"]: item for item in result["restored_settings"]}
    assert settings["fps"] == {"setting": "fps", "importer_set": 30, "kept": 25}
    assert "max_time" in settings


def test_import_that_adds_nothing_fails(plugin, c4d, tmp_path):
    model = tmp_path / "empty.obj"
    model.write_text("# nothing\n", encoding="utf-8")
    c4d.documents.on_merge = lambda doc, path: False

    with pytest.raises(plugin.BridgeFailure) as caught:
        plugin.import_file({"path": str(model)})

    assert caught.value.code == "merge_failed"
    assert c4d.documents.active.undo == []


def test_import_refuses_a_relative_or_missing_path(plugin, tmp_path):
    for path in ("chair.glb", str(tmp_path / "missing.glb"), None):
        with pytest.raises(plugin.BridgeFailure) as caught:
            plugin.import_file({"path": path})
        assert caught.value.code == "invalid_path"


def test_quit_refuses_unsaved_documents_unless_discarding(plugin, c4d):
    c4d.documents.active.changed = True

    with pytest.raises(plugin.BridgeFailure) as caught:
        plugin.request_quit({})
    assert caught.value.code == "unsaved_changes"
    assert caught.value.data["documents"] == ["Untitled 1"]

    assert c4d.documents.killed == []

    assert plugin.request_quit({"discard_unsaved": True}) == {
        "quitting": True,
        "discarded": ["Untitled 1"],
    }
    # A blank document took over first, so Cinema 4D opened no new modified one.
    assert [(doc.name, doc.changed) for doc in c4d.documents.open] == [("Blank", False)]
    assert c4d.documents.active.name == "Blank"


def test_quit_reports_a_discard_that_left_unsaved_changes(plugin, c4d):
    c4d.documents.active.changed = True
    c4d.documents.blank_changed = True

    with pytest.raises(plugin.BridgeFailure) as caught:
        plugin.request_quit({"discard_unsaved": True})

    assert caught.value.code == "discard_failed"
    assert caught.value.data["documents"] == ["Blank"]


def test_sidecar_environment_drops_python_settings_and_carries_the_bridge(plugin):
    environment = plugin.sidecar_environment(
        {"PYTHONPATH": "x", "PATH": "/bin", "g_prefsPath": "/prefs"}, 4567, "t" * 64, "2027.1.0"
    )

    assert "PYTHONPATH" not in environment
    assert environment["g_prefsPath"] == "/prefs"
    assert environment["MESHY_DCC_C4D_BRIDGE_PORT"] == "4567"
    assert environment["MESHY_DCC_C4D_BRIDGE_TOKEN"] == "t" * 64
    assert environment["MESHY_DCC_C4D_HOST_VERSION"] == "2027.1.0"


def test_sidecar_argv_must_name_an_existing_program(plugin, tmp_path):
    (tmp_path / "sidecar.json").write_text(json.dumps({"argv": ["python"]}), encoding="utf-8")
    with pytest.raises(ValueError):
        plugin.sidecar_argv(str(tmp_path))

    (tmp_path / "sidecar.json").write_text(
        json.dumps({"argv": [sys.executable, "-I", "-m", "meshy_dcc_c4d"]}), encoding="utf-8"
    )
    assert plugin.sidecar_argv(str(tmp_path))[0] == sys.executable


# ---------------------------------------------------------------------------
# The bridge and the sidecar's transport, over a real loopback socket
# ---------------------------------------------------------------------------


@pytest.fixture
def bridge(plugin, c4d, monkeypatch, tmp_path):
    monkeypatch.setattr(plugin.Bridge, "_launch_sidecar", lambda self: None)
    monkeypatch.setattr(plugin.Bridge, "_watch_sidecar", lambda self: None)
    instance = plugin.Bridge(str(tmp_path))
    instance.start()
    main_thread = {"run": True}

    def pump():
        # Stands in for Cinema 4D's main thread answering SpecialEventAdd.
        while main_thread["run"]:
            if c4d.events:
                c4d.events.clear()
                instance.drain()
            time.sleep(0.005)

    worker = threading.Thread(target=pump, daemon=True)
    worker.start()
    yield instance
    main_thread["run"] = False
    worker.join(timeout=2)
    instance.stop()


def _transport(bridge, token=None):
    return PluginBridgeTransport(
        BridgeConfig(host="127.0.0.1", port=bridge.port, token=token or bridge.token)
    )


def test_bridge_answers_health_on_the_main_thread(bridge):
    health = _transport(bridge).health()

    assert health["cinema4d_version"] == 2027100
    assert health["plugin_id"] == 1000001
    assert health["document"]["fps"] == 25


def test_bridge_rejects_a_wrong_token(bridge):
    with pytest.raises(TransportError) as caught:
        _transport(bridge, token="x" * 64).health()

    assert caught.value.code == "unauthorized"


def test_bridge_drops_a_request_the_main_thread_reaches_too_late(
    plugin, c4d, monkeypatch, tmp_path
):
    monkeypatch.setattr(plugin.Bridge, "_launch_sidecar", lambda self: None)
    monkeypatch.setattr(plugin.Bridge, "_watch_sidecar", lambda self: None)
    instance = plugin.Bridge(str(tmp_path))
    instance.start()
    ran = []
    monkeypatch.setitem(plugin.HANDLERS, "bridge.health", lambda params: ran.append(1) or {})
    try:
        transport = _transport(instance)
        with pytest.raises(TransportError) as caught:
            transport.call("bridge.health", timeout=0.3)
        # The main thread wakes only now, after the deadline.
        instance.drain()
    finally:
        instance.stop()

    assert caught.value.code == "timeout"
    assert caught.value.outcome_unknown is False
    assert ran == []


def test_bridge_reports_unsaved_changes_to_the_transport(bridge, c4d):
    c4d.documents.active.changed = True

    with pytest.raises(TransportError) as caught:
        _transport(bridge).request_quit(False)

    assert caught.value.code == "unsaved_changes"
    assert caught.value.data == {"documents": ["Untitled 1"]}
    assert c4d.commands == []


def test_bridge_quits_after_answering_a_discarding_stop(bridge, plugin, c4d):
    c4d.documents.active.changed = True

    result = _transport(bridge).request_quit(True)
    deadline = time.monotonic() + 2
    while not c4d.commands and time.monotonic() < deadline:
        time.sleep(0.01)

    assert result["discarded"] == ["Untitled 1"]
    assert c4d.documents.killed == ["Untitled 1"]
    assert c4d.commands == [12104]
    assert "quitting Cinema 4D" in Path(plugin.LOG_FILE).read_text(encoding="utf-8")


def test_quit_discards_again_when_a_document_changed_after_the_answer(plugin, c4d, tmp_path):
    instance = plugin.Bridge(str(tmp_path))
    blank = plugin.request_quit({"discard_unsaved": True}) and c4d.documents.active
    blank.changed = True

    instance._quit(True)

    assert blank.name in c4d.documents.killed
    assert c4d.commands == [12104]


def test_quit_without_discard_stays_open_when_a_document_changed(plugin, c4d, tmp_path):
    instance = plugin.Bridge(str(tmp_path))
    c4d.documents.active.changed = True

    instance._quit(False)

    assert c4d.commands == []
    assert "quit cancelled" in Path(plugin.LOG_FILE).read_text(encoding="utf-8")


def test_scene_read_back_lists_objects_tracks_and_textures(plugin, c4d):
    doc = c4d.documents.active
    doc.add("objects", Node("Rig", children=[Node("Hips", "Joint", tracks=9)]))

    scene = plugin.inspect_scene({})

    assert scene["objects"] == [{"name": "Rig", "type": "Null", "descendants": 1, "tracks": 9}]
    assert scene["textures"] == [] and scene["missing_textures"] == []
    assert scene["document"]["fps"] == 25


def test_import_reports_the_texture_files_the_merge_added(plugin, c4d, tmp_path):
    model = tmp_path / "chair.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    (tmp_path / "wood.png").write_bytes(b"png")
    old = Node("OldMat", "Material")
    c4d.documents.assets = [
        {"owner": old, "assetname": "old.png", "filename": "C:/x/old.png", "exists": False}
    ]

    def merge(doc, path):
        material = Node("Wood", "Material")
        doc.add("objects", Node("Chair", "Polygon"))
        doc.add("materials", material)
        c4d.documents.assets += [
            {"owner": material, "assetname": "wood.png", "filename": str(tmp_path / "wood.png"),
             "exists": True},
            {"owner": material, "assetname": "gone.png", "filename": "gone.png", "exists": False},
        ]
        return True

    c4d.documents.on_merge = merge

    result = plugin.import_file({"path": str(model)})

    assert result["textures"] == [
        {"owner": "Wood", "file": "wood.png", "resolved": str(tmp_path / "wood.png")}
    ]
    assert result["missing_textures"] == [{"owner": "Wood", "file": "gone.png"}]
    scene = plugin.inspect_scene({})
    assert [item["file"] for item in scene["missing_textures"]] == ["old.png", "gone.png"]


class Bitmap(Node):
    """A bitmap shader in a material: its file name is parameter 1000."""

    def __init__(self, material, filename):
        super().__init__("Bitmap", "Bitmap")
        self.material = material
        self.params = {1000: filename}

    def GetMain(self):  # noqa: N802
        return self.material

    def __getitem__(self, key):
        return self.params[key]

    def __setitem__(self, key, value):
        self.params[key] = value


def _bitmap_assets(c4d, shaders, resolve):
    """List *shaders* as Cinema 4D's asset list does; *resolve* finds a name or returns None."""

    def listing(doc, dialogs, last, flags, out):
        for shader in shaders:
            name = shader[1000]
            found = resolve(name)
            out.append(
                {
                    "owner": shader,
                    "assetname": name,
                    "filename": found or name,
                    "exists": found is not None,
                    "paramId": 1000,
                    "nodePath": "",
                    "nodeSpace": "",
                }
            )

    c4d.documents.GetAllAssetsNew = listing


def _unsaved_resolve(name):
    """An unsaved document finds only an absolute path that exists."""
    return name if Path(name).is_absolute() and Path(name).is_file() else None


def _kept_import(tmp_path, *files):
    kept = tmp_path / "imports" / "QA_FBX-1"
    kept.mkdir(parents=True)
    (kept / "fbx_cube.fbx").write_bytes(b"Kaydara FBX Binary")
    for name in files:
        (kept / name).parent.mkdir(parents=True, exist_ok=True)
        (kept / name).write_bytes(b"\x89PNG")
    return kept


def test_a_bare_texture_name_points_at_the_kept_copy_in_an_unsaved_document(
    plugin, c4d, tmp_path
):
    kept = _kept_import(tmp_path, "albedo.png", "textures/wood.png")
    (tmp_path / "secret.png").write_bytes(b"outside the import folder")
    shaders = []

    def merge(doc, path):
        material = Node("FbxCube_mat", "Material")
        doc.add("objects", Node("FbxCube", "Polygon"))
        doc.add("materials", material)
        shaders.extend(
            [
                Bitmap(material, "albedo.png"),
                Bitmap(material, "C:\\Users\\artist\\textures\\wood.png"),
                Bitmap(material, "gone.png"),
                Bitmap(material, "..\\..\\secret.png"),
                Bitmap(material, "fbx_cube.fbx"),
            ]
        )
        return True

    c4d.documents.on_merge = merge
    _bitmap_assets(c4d, shaders, _unsaved_resolve)

    result = plugin.import_file({"path": str(kept / "fbx_cube.fbx")})

    assert [shader[1000] for shader in shaders] == [
        str(kept / "albedo.png"),
        str(kept / "textures" / "wood.png"),
        "gone.png",
        "..\\..\\secret.png",
        "fbx_cube.fbx",
    ]
    assert result["relinked_textures"] == 2
    assert [item["file"] for item in result["missing_textures"]] == [
        "gone.png",
        "..\\..\\secret.png",
        "fbx_cube.fbx",
    ]
    assert {item["resolved"] for item in result["textures"]} == {
        str(kept / "albedo.png"),
        str(kept / "textures" / "wood.png"),
    }


def test_a_relative_name_found_elsewhere_points_at_the_kept_copy(plugin, c4d, tmp_path):
    kept = _kept_import(tmp_path, "albedo.png")
    elsewhere = tmp_path / "project" / "tex" / "albedo.png"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_bytes(b"another picture")
    shaders = []

    def merge(doc, path):
        material = Node("FbxCube_mat", "Material")
        doc.add("objects", Node("FbxCube", "Polygon"))
        doc.add("materials", material)
        shaders.extend([Bitmap(material, "albedo.png"), Bitmap(material, str(elsewhere))])
        return True

    def saved_resolve(name):
        # A saved document looks in its own tex folder.
        if not Path(name).is_absolute():
            name = str(tmp_path / "project" / "tex" / name)
        return name if Path(name).is_file() else None

    c4d.documents.on_merge = merge
    _bitmap_assets(c4d, shaders, saved_resolve)

    result = plugin.import_file({"path": str(kept / "fbx_cube.fbx")})

    # The model's own albedo.png, not the project's; an absolute name that works stays.
    assert [shader[1000] for shader in shaders] == [str(kept / "albedo.png"), str(elsewhere)]
    assert result["relinked_textures"] == 1


def test_in_a_saved_document_each_import_keeps_its_own_picture(plugin, c4d, tmp_path):
    project = tmp_path / "project"
    imports = project / "tex" / "meshy_imports"
    first, second = imports / "a-1", imports / "b-2"
    for folder, picture in ((first, b"red"), (second, b"blue")):
        folder.mkdir(parents=True)
        (folder / "cube.fbx").write_bytes(b"Kaydara FBX Binary")
        (folder / "albedo.png").write_bytes(picture)
    c4d.documents.active.folder = str(project)
    shaders = []

    def merge(doc, path):
        material = Node("Cube_mat", "Material")
        doc.add("objects", Node("Cube", "Polygon"))
        doc.add("materials", material)
        shaders.append(Bitmap(material, "albedo.png"))
        return True

    def saved_resolve(name):
        # Cinema 4D finds a bare name anywhere under the document's tex folder; the first wins.
        path = project / name
        if path.is_file():
            return str(path)
        found = sorted((project / "tex").rglob(Path(name).name))
        return str(found[0]) if found else None

    c4d.documents.on_merge = merge
    _bitmap_assets(c4d, shaders, saved_resolve)

    plugin.import_file({"path": str(second / "cube.fbx")})
    plugin.import_file({"path": str(first / "cube.fbx")})

    assert [shader[1000] for shader in shaders] == [
        "tex/meshy_imports/b-2/albedo.png",
        "tex/meshy_imports/a-1/albedo.png",
    ]
    assert [saved_resolve(shader[1000]) for shader in shaders] == [
        str(second / "albedo.png"),
        str(first / "albedo.png"),
    ]


def test_a_picture_kept_deeper_is_found_by_its_unique_name(plugin, c4d, tmp_path):
    kept = _kept_import(
        tmp_path, "textures/2k/albedo.png", "textures/2k/rough.png", "textures/4k/rough.png"
    )
    shaders = []

    def merge(doc, path):
        material = Node("FbxCube_mat", "Material")
        doc.add("objects", Node("FbxCube", "Polygon"))
        doc.add("materials", material)
        shaders.extend([Bitmap(material, "albedo.png"), Bitmap(material, "rough.png")])
        return True

    c4d.documents.on_merge = merge
    _bitmap_assets(c4d, shaders, _unsaved_resolve)

    result = plugin.import_file({"path": str(kept / "fbx_cube.fbx")})

    # Two rough.png: which one the model meant cannot be told, so it stays as it was.
    assert [shader[1000] for shader in shaders] == [
        str(kept / "textures" / "2k" / "albedo.png"),
        "rough.png",
    ]
    assert result["relinked_textures"] == 1


def test_textures_of_materials_already_in_the_scene_are_left_alone(plugin, c4d, tmp_path):
    kept = _kept_import(tmp_path, "albedo.png")
    old = Node("OldMat", "Material")
    c4d.documents.active.add("materials", old)
    shaders = [Bitmap(old, "albedo.png")]

    def merge(doc, path):
        material = Node("FbxCube_mat", "Material")
        doc.add("objects", Node("FbxCube", "Polygon"))
        doc.add("materials", material)
        shaders.append(Bitmap(material, "ramdisk://ABC/tex/albedo.png"))
        return True

    c4d.documents.on_merge = merge
    _bitmap_assets(c4d, shaders, _unsaved_resolve)

    result = plugin.import_file({"path": str(kept / "fbx_cube.fbx")})

    assert [shader[1000] for shader in shaders] == ["albedo.png", "ramdisk://ABC/tex/albedo.png"]
    assert result["relinked_textures"] == 0


def test_a_network_texture_name_is_matched_only_against_the_kept_files(plugin, c4d, tmp_path):
    kept = _kept_import(tmp_path, "albedo.png")
    shaders = []
    looked_up = []

    def merge(doc, path):
        material = Node("FbxCube_mat", "Material")
        doc.add("objects", Node("FbxCube", "Polygon"))
        doc.add("materials", material)
        shaders.extend(
            [
                Bitmap(material, "\\\\attacker.invalid\\share\\albedo.png"),
                Bitmap(material, "//attacker.invalid/share/missing.png"),
            ]
        )
        return True

    def resolve(name):
        looked_up.append(name)
        return _unsaved_resolve(name) if "attacker" not in name else None

    c4d.documents.on_merge = merge
    _bitmap_assets(c4d, shaders, resolve)
    real_isfile = plugin.os.path.isfile
    checked = []

    def isfile(path):
        checked.append(path)
        return real_isfile(path)

    plugin.os.path.isfile = isfile
    try:
        result = plugin.import_file({"path": str(kept / "fbx_cube.fbx")})
    finally:
        plugin.os.path.isfile = real_isfile

    assert shaders[0][1000] == str(kept / "albedo.png")
    assert shaders[1][1000] == "//attacker.invalid/share/missing.png"
    assert result["relinked_textures"] == 1
    assert not [path for path in checked if "attacker" in path]


REDSHIFT = "com.redshift3d.redshift4c4d.class.nodespace"
SAMPLER = "com.redshift3d.redshift4c4d.nodes.core.texturesampler"


@pytest.fixture
def maxon(monkeypatch):
    """The few ``maxon`` calls a node-material relink makes."""
    module = types.ModuleType("maxon")

    class Url:
        def __init__(self, text):
            text = str(text).replace("\\", "/")
            if "://" not in text:
                text = ("file:///" if Path(text).is_absolute() else "relative:///") + text
            self.text = text

        def __str__(self):
            return self.text

        __repr__ = __str__

        def __eq__(self, other):
            return isinstance(other, Url) and other.text == self.text

    class DataDictionary(dict):
        def Set(self, key, value):  # noqa: N802
            self[key] = value

    nodes = types.SimpleNamespace(
        UndoMode="net.maxon.nodes.undomode",
        UNDO_MODE=types.SimpleNamespace(NONE="none", ADD="add", START="start"),
    )
    module.Url = Url
    module.DataDictionary = DataDictionary
    module.NodePath = str
    module.nodes = nodes
    monkeypatch.setitem(sys.modules, "maxon", module)
    return module


class Port:
    def __init__(self, name, value=None, children=()):
        self.name = name
        self.value = value
        self.children = list(children)
        self.graph = None

    def GetChildren(self):  # noqa: N802
        return list(self.children)

    def GetPortValue(self):  # noqa: N802
        return self.value

    def SetPortValue(self, value):  # noqa: N802
        assert self.graph.open, "a port is only set inside a transaction"
        self.value = value


class Graph:
    """One node of a node material, with its input ports."""

    def __init__(self, node_path, inputs):
        self.node_path = node_path
        self.inputs = Port("<", children=inputs)
        self.open = False
        self.transactions = []
        for port in self._ports(self.inputs):
            port.graph = self

    def _ports(self, port):
        for child in port.children:
            yield child
            yield from self._ports(child)

    def GetNode(self, path):  # noqa: N802
        return self if path == self.node_path else None

    def GetInputs(self):  # noqa: N802
        return self.inputs

    def BeginTransaction(self, data=None):  # noqa: N802
        graph = self

        class Transaction:
            committed = False

            def __enter__(self):
                graph.open = True
                graph.transactions.append(self)
                self.data = dict(data or {})
                return self

            def __exit__(self, *exc):
                graph.open = False
                return False

            def Commit(self):  # noqa: N802
                self.committed = True

        return Transaction()


class NodeMaterial(Node):
    def __init__(self, name, graphs):
        super().__init__(name, "Material", type_id=5703)
        self.graphs = graphs

    def GetNodeMaterialReference(self):  # noqa: N802
        material = self
        return types.SimpleNamespace(GetGraph=lambda space: material.graphs[space])


def _node_assets(c4d, materials, resolve):
    """List the texture samplers of *materials* as Cinema 4D's asset list does."""

    def listing(doc, dialogs, last, flags, out):
        for material in materials:
            for space, graph in material.graphs.items():
                for port in graph._ports(graph.inputs):
                    if port.name != "path" or port.value is None:
                        continue
                    name = str(port.value).split(":///", 1)[1]
                    found = resolve(name)
                    out.append(
                        {
                            "owner": material,
                            "assetname": name,
                            "filename": found or name,
                            "exists": found is not None,
                            "paramId": -1,
                            "nodePath": graph.node_path,
                            "nodeSpace": space,
                        }
                    )

    c4d.documents.GetAllAssetsNew = listing


def _sampler(*pictures):
    return Graph(
        "texturesampler@Z1g32xJqDpogcWjwc-iVKv",
        [
            Port(
                "%s.tex%d" % (SAMPLER, index),
                children=[Port("path", picture), Port("colorspace", "auto")],
            )
            for index, picture in enumerate(pictures)
        ]
        + [Port("%s.scale" % SAMPLER, 1.0)],
    )


def test_a_node_material_texture_points_at_the_kept_copy(plugin, c4d, maxon, tmp_path):
    kept = _kept_import(tmp_path, "albedo.png")
    sampler = _sampler(maxon.Url("albedo.png"), maxon.Url("gone.png"))
    made = []

    def merge(doc, path):
        # What Cinema 4D 2027's FBX importer makes in the GUI: a Redshift node material.
        material = NodeMaterial("FbxCube_mat", {REDSHIFT: sampler})
        doc.add("objects", Node("FbxCube", "Polygon"))
        doc.add("materials", material)
        made.append(material)
        return True

    c4d.documents.on_merge = merge
    _node_assets(c4d, made, _unsaved_resolve)

    result = plugin.import_file({"path": str(kept / "fbx_cube.fbx")})

    paths = [port.value for port in sampler._ports(sampler.inputs) if port.name == "path"]
    assert paths == [maxon.Url(str(kept / "albedo.png")), maxon.Url("gone.png")]
    assert result["relinked_textures"] == 1
    assert [item["file"] for item in result["missing_textures"]] == ["gone.png"]
    # One transaction, committed, with no undo entry of its own: the import stays one step.
    [transaction] = sampler.transactions
    assert transaction.committed
    assert transaction.data == {maxon.nodes.UndoMode: maxon.nodes.UNDO_MODE.NONE}


def test_a_node_material_in_a_saved_document_gets_a_path_from_its_folder(
    plugin, c4d, maxon, tmp_path
):
    project = tmp_path / "project"
    kept = project / "tex" / "meshy_imports" / "a-1"
    kept.mkdir(parents=True)
    (kept / "cube.fbx").write_bytes(b"Kaydara FBX Binary")
    (kept / "albedo.png").write_bytes(b"\x89PNG")
    c4d.documents.active.folder = str(project)
    sampler = _sampler(maxon.Url("albedo.png"))
    made = []

    def merge(doc, path):
        material = NodeMaterial("Cube_mat", {REDSHIFT: sampler})
        doc.add("objects", Node("Cube", "Polygon"))
        doc.add("materials", material)
        made.append(material)
        return True

    c4d.documents.on_merge = merge
    _node_assets(c4d, made, lambda name: None)

    result = plugin.import_file({"path": str(kept / "cube.fbx")})

    paths = [port.value for port in sampler._ports(sampler.inputs) if port.name == "path"]
    assert paths == [maxon.Url("tex/meshy_imports/a-1/albedo.png")]
    assert result["relinked_textures"] == 1


def test_node_ports_with_the_same_file_name_each_get_their_own_copy(
    plugin, c4d, maxon, tmp_path
):
    kept = _kept_import(tmp_path, "a/albedo.png", "b/albedo.png")
    sampler = _sampler(maxon.Url("a/albedo.png"), maxon.Url("b\\albedo.png"))
    made = []

    def merge(doc, path):
        material = NodeMaterial("FbxCube_mat", {REDSHIFT: sampler})
        doc.add("objects", Node("FbxCube", "Polygon"))
        doc.add("materials", material)
        made.append(material)
        return True

    c4d.documents.on_merge = merge
    _node_assets(c4d, made, _unsaved_resolve)

    result = plugin.import_file({"path": str(kept / "fbx_cube.fbx")})

    paths = [port.value for port in sampler._ports(sampler.inputs) if port.name == "path"]
    assert paths == [
        maxon.Url(str(kept / "a" / "albedo.png")),
        maxon.Url(str(kept / "b" / "albedo.png")),
    ]
    assert result["relinked_textures"] == 2


def test_a_node_material_is_left_as_it_is_when_its_change_would_be_an_undo_step(
    plugin, c4d, maxon, tmp_path
):
    kept = _kept_import(tmp_path, "albedo.png")
    del maxon.nodes.UNDO_MODE
    sampler = _sampler(maxon.Url("albedo.png"))
    made = []

    def merge(doc, path):
        material = NodeMaterial("FbxCube_mat", {REDSHIFT: sampler})
        doc.add("objects", Node("FbxCube", "Polygon"))
        doc.add("materials", material)
        made.append(material)
        return True

    c4d.documents.on_merge = merge
    _node_assets(c4d, made, _unsaved_resolve)

    result = plugin.import_file({"path": str(kept / "fbx_cube.fbx")})

    # Relinked, the import would take two undo steps; it stays one, the texture is reported.
    assert sampler.transactions == []
    assert result["relinked_textures"] == 0
    assert [item["file"] for item in result["missing_textures"]] == ["albedo.png"]
    assert "without an undo entry" in (tmp_path / "plugin.log").read_text(encoding="utf-8")


def test_a_node_material_is_left_as_it_is_without_the_maxon_module(
    plugin, c4d, monkeypatch, tmp_path
):
    kept = _kept_import(tmp_path, "albedo.png")
    monkeypatch.setitem(sys.modules, "maxon", None)
    sampler = _sampler("relative:///albedo.png")
    made = []

    def merge(doc, path):
        material = NodeMaterial("FbxCube_mat", {REDSHIFT: sampler})
        doc.add("objects", Node("FbxCube", "Polygon"))
        doc.add("materials", material)
        made.append(material)
        return True

    c4d.documents.on_merge = merge
    _node_assets(c4d, made, _unsaved_resolve)

    result = plugin.import_file({"path": str(kept / "fbx_cube.fbx")})

    assert result["undo_step"] is True
    assert result["relinked_textures"] == 0
    assert [item["file"] for item in result["missing_textures"]] == ["albedo.png"]
    assert "could not point FbxCube_mat" in (tmp_path / "plugin.log").read_text(encoding="utf-8")


def test_import_drops_the_empty_root_of_a_gltf_file_without_content(plugin, c4d, tmp_path):
    model = tmp_path / "empty.glb"
    model.write_bytes(b"glTF")
    c4d.documents.active.add("objects", Node("Kept"))
    c4d.documents.on_merge = lambda doc, path: doc.add("objects", Node("Scene")) or True

    with pytest.raises(plugin.BridgeFailure) as caught:
        plugin.import_file({"path": str(model)})

    assert caught.value.code == "nothing_imported"
    assert c4d.documents.active.undo == []
    assert [node.name for node in c4d.documents.active.objects] == ["Kept"]


def test_import_keeps_a_gltf_root_that_holds_the_model(plugin, c4d, tmp_path):
    model = tmp_path / "chair.glb"
    model.write_bytes(b"glTF")
    c4d.documents.on_merge = lambda doc, path: doc.add(
        "objects", Node("Scene", children=[Node("Chair", "Polygon")])
    ) or True

    result = plugin.import_file({"path": str(model)})

    assert [item["name"] for item in result["objects"]] == ["Scene"]


@pytest.mark.parametrize(
    "made",
    [
        lambda: PointNode("Default", 0),
        lambda: Node("Scene", children=[Node("Group", children=[PointNode("Mesh", 0)])]),
    ],
    ids=["pointless-polygon", "nulls-over-a-pointless-polygon"],
)
def test_a_merge_that_adds_only_objects_without_points_fails(plugin, c4d, tmp_path, made):
    # What Cinema 4D's OBJ importer leaves for a file with faces but no vertices.
    model = tmp_path / "junk.obj"
    model.write_text("f 1 2 3\n", encoding="utf-8")
    doc = c4d.documents.active
    doc.add("objects", Node("Kept"))

    def merge(doc, path):
        doc.add("objects", made())
        doc.add("materials", Node("Default", "Material"))
        return True

    c4d.documents.on_merge = merge

    with pytest.raises(plugin.BridgeFailure) as caught:
        plugin.import_file({"path": str(model)})

    assert caught.value.code == "nothing_imported"
    assert [node.name for node in doc.objects] == ["Kept"]
    assert doc.materials == [] and doc.undo == []


@pytest.mark.parametrize(
    "made",
    [
        lambda: PointNode("Chair", 8),
        lambda: Node("Scene", children=[PointNode("Empty", 0), PointNode("Chair", 8)]),
        lambda: PointNode("Animated", 0, tracks=1),
    ],
    ids=["polygon", "one-filled-child", "animated"],
)
def test_objects_with_points_or_animation_are_kept(plugin, c4d, tmp_path, made):
    model = tmp_path / "chair.obj"
    model.write_text("v 0 0 0\n", encoding="utf-8")
    c4d.documents.on_merge = lambda doc, path: doc.add("objects", made()) or True

    result = plugin.import_file({"path": str(model)})

    assert result["undo_step"] is True


def test_texture_report_keeps_in_memory_textures_as_they_are(plugin, c4d):
    material = Node("ChairWood", "Material")
    c4d.documents.assets = [
        {"owner": material, "assetname": "ramdisk://ABC/tex/wood.png",
         "filename": "ramdisk://ABC/tex/wood.png", "exists": True}
    ]

    scene = plugin.inspect_scene({})

    assert scene["textures"] == [
        {"owner": "ChairWood", "file": "ramdisk://ABC/tex/wood.png",
         "resolved": "ramdisk://ABC/tex/wood.png"}
    ]


def test_the_sidecar_watcher_does_not_restart_after_stop(plugin, c4d, monkeypatch, tmp_path):
    instance = plugin.Bridge(str(tmp_path))
    launched = []
    monkeypatch.setattr(plugin.Bridge, "_launch_sidecar", lambda self: launched.append(1))

    class Exited:
        returncode = 1

        def poll(self):
            return 1

    class StopLandsAfterTheWait:
        """stop() runs right after the watcher's wait() returned False."""

        stopped = False

        def wait(self, timeout):
            was, self.stopped = self.stopped, True
            return was

        def is_set(self):
            return self.stopped

    instance.process = Exited()
    instance.stopping = StopLandsAfterTheWait()
    instance._watch_sidecar()

    assert launched == []


# ---------------------------------------------------------------------------
# Rework: failed merges, budgets, the loopback protocol's limits, shutdown
# ---------------------------------------------------------------------------


def test_a_failed_merge_removes_what_it_left_and_makes_no_undo_step(plugin, c4d, tmp_path):
    model = tmp_path / "broken.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    doc = c4d.documents.active
    doc.add("objects", Node("Existing"))
    doc.add("materials", Node("OldMat", "Material"))

    def merge(doc, path):
        # A truncated file: the importer got part of the way, then gave up.
        doc.add("objects", Node("Half", children=[Node("Half_mesh", "Polygon")]))
        doc.add("materials", Node("HalfMat", "Material"))
        doc.add("layers", Node("HalfLayer", "Layer"))
        doc.fps = 30
        return False

    c4d.documents.on_merge = merge

    with pytest.raises(plugin.BridgeFailure) as caught:
        plugin.import_file({"path": str(model)})

    assert caught.value.code == "merge_failed"
    assert [node.name for node in doc.objects] == ["Existing"]
    assert [node.name for node in doc.materials] == ["OldMat"]
    assert doc.layers == []
    assert doc.undo == []
    assert doc.fps == 25


@pytest.mark.parametrize("objects", [(), ("Scene",)], ids=["no-object", "empty-gltf-root"])
def test_a_merge_that_adds_no_object_removes_stray_materials_and_fails(
    plugin, c4d, tmp_path, objects
):
    model = tmp_path / "empty.glb"
    model.write_bytes(b"glTF")
    doc = c4d.documents.active
    doc.add("objects", Node("Kept"))

    def merge(doc, path):
        for name in objects:
            doc.add("objects", Node(name))
        doc.add("materials", Node("Stray", "Material"))
        doc.add("layers", Node("StrayLayer", "Layer"))
        return True

    c4d.documents.on_merge = merge

    with pytest.raises(plugin.BridgeFailure) as caught:
        plugin.import_file({"path": str(model)})

    assert caught.value.code == "nothing_imported"
    assert [node.name for node in doc.objects] == ["Kept"]
    assert doc.materials == [] and doc.layers == []
    assert doc.undo == []


def test_a_second_import_of_the_same_material_reports_its_textures(plugin, c4d, tmp_path):
    model = tmp_path / "chair.fbx"
    model.write_bytes(b"Kaydara FBX Binary")

    def merge(doc, path):
        material = Node("Wood", "Material")
        doc.add("objects", Node("Chair", "Polygon"))
        doc.add("materials", material)
        c4d.documents.assets.append(
            {"owner": material, "assetname": "wood.png", "filename": "wood.png", "exists": False}
        )
        return True

    c4d.documents.on_merge = merge
    plugin.import_file({"path": str(model)})

    again = plugin.import_file({"path": str(model)})

    assert again["missing_textures"] == [{"owner": "Wood", "file": "wood.png"}]


def test_every_bridge_request_ends_inside_cores_import_budget(plugin, c4d, monkeypatch, bridge):
    from meshy_dcc_c4d.gui import transport as transport_module

    assert plugin.MAX_REQUEST_SECS <= 120
    assert transport_module.IMPORT_TIMEOUT_SECS + 5 < 120
    queued = []
    original = plugin._Pending
    monkeypatch.setattr(
        plugin,
        "_Pending",
        lambda method, params, deadline: queued.append(deadline - time.monotonic())
        or original(method, params, deadline),
    )

    _transport(bridge).call("bridge.health", timeout=3600)

    assert queued and queued[0] <= 120


def test_an_import_the_main_thread_reaches_after_the_deadline_never_runs(
    plugin, c4d, monkeypatch, tmp_path
):
    monkeypatch.setattr(plugin.Bridge, "_launch_sidecar", lambda self: None)
    monkeypatch.setattr(plugin.Bridge, "_watch_sidecar", lambda self: None)
    instance = plugin.Bridge(str(tmp_path))
    instance.start()
    ran = []
    monkeypatch.setitem(plugin.HANDLERS, "scene.import", lambda params: ran.append(1) or {})
    try:
        with pytest.raises(TransportError) as caught:
            _transport(instance).import_file(str(tmp_path / "chair.glb"), timeout=0.3)
        # Cinema 4D's main thread comes back only now, twice.
        instance.drain()
        instance.drain()
    finally:
        instance.stop()

    assert caught.value.code == "timeout"
    assert caught.value.outcome_unknown is False
    assert ran == []


class _Chunks:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    def settimeout(self, value):
        pass

    def recv(self, size):
        return self.chunks.pop(0) if self.chunks else b""


def test_a_request_one_byte_over_the_limit_is_refused(plugin):
    limit = plugin.MAX_MESSAGE_BYTES
    head = b"x" * (limit - 10)

    with pytest.raises(ValueError):
        plugin._read_line(_Chunks([head, b"y" * 11 + b"\n"]))
    assert len(plugin._read_line(_Chunks([head, b"y" * 10 + b"\n"]))) == limit


def test_an_answer_one_byte_over_the_limit_is_refused():
    from meshy_dcc_c4d.gui import transport as transport_module

    limit = transport_module.MAX_MESSAGE_BYTES
    head = b"x" * (limit - 10)

    with pytest.raises(TransportError):
        transport_module._read_line(_Chunks([head, b"y" * 11 + b"\n"]))
    assert len(transport_module._read_line(_Chunks([head, b"y" * 10 + b"\n"]))) == limit


def test_a_connection_that_trickles_its_request_is_dropped(plugin, monkeypatch):
    monkeypatch.setattr(plugin, "READ_TIMEOUT_SECS", 0.3)

    class Trickle:
        calls = 0

        def settimeout(self, value):
            pass

        def recv(self, size):
            self.calls += 1
            if self.calls > 60:
                raise AssertionError("still reading a request that never ends")
            time.sleep(0.02)
            return b"x"

    started = time.monotonic()
    with pytest.raises(socket.timeout):
        plugin._read_line(Trickle())
    assert time.monotonic() - started < 1.0


def test_a_token_with_non_ascii_characters_is_unauthorized(bridge):
    with pytest.raises(TransportError) as caught:
        _transport(bridge, token="é" * 64).health()

    assert caught.value.code == "unauthorized"


def test_an_answer_with_a_non_ascii_id_is_a_bad_response():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def answer():
        connection, _ = listener.accept()
        with connection:
            connection.recv(65536)
            connection.sendall(b'{"jsonrpc":"2.0","id":"\xc3\xa9","result":{}}\n')

    server = threading.Thread(target=answer, daemon=True)
    server.start()
    transport = PluginBridgeTransport(
        BridgeConfig(host="127.0.0.1", port=listener.getsockname()[1], token="t" * 64)
    )
    try:
        with pytest.raises(TransportError) as caught:
            transport.health()
    finally:
        server.join(5)
        listener.close()

    assert caught.value.code == "bad_response"


def _serve_one(instance, envelope):
    """Run one ``_serve`` over a socket pair and return the answer."""
    server_side, client_side = socket.socketpair()
    client_side.sendall(json.dumps(envelope).encode("utf-8") + b"\n")
    instance._admit(server_side)
    worker = threading.Thread(target=instance._serve, args=(server_side,), daemon=True)
    worker.start()
    client_side.settimeout(10)
    reply = client_side.makefile("rb").readline()
    worker.join(timeout=5)
    client_side.close()
    return json.loads(reply)


def _envelope(instance, method="bridge.health", secs=5.0):
    return {
        "jsonrpc": "2.0",
        "id": "r1",
        "token": instance.token,
        "method": method,
        "params": {},
        "deadline_unix_ms": int((time.time() + secs) * 1000),
    }


def test_a_request_that_arrives_while_stopping_is_refused_at_once(plugin, c4d, tmp_path):
    instance = plugin.Bridge(str(tmp_path))
    instance.stopping.set()

    started = time.monotonic()
    reply = _serve_one(instance, _envelope(instance, secs=5.0))

    assert reply["error"]["code"] == "host_stopping"
    assert time.monotonic() - started < 2.0
    assert instance.queue == []


def test_a_stop_landing_at_the_deadline_is_not_reported_as_still_running(
    plugin, c4d, tmp_path
):
    instance = plugin.Bridge(str(tmp_path))

    class StopAfterTheDeadlineCheck:
        """Runs ``stop()`` right after the request side's second use of the lock."""

        def __init__(self):
            self.inner = threading.RLock()
            self.releases = 0

        def __enter__(self):
            self.inner.acquire()
            return self

        def __exit__(self, *exc):
            self.releases += 1
            self.inner.release()
            if self.releases == 2:
                instance.stop()

    instance.lock = StopAfterTheDeadlineCheck()

    reply = _serve_one(instance, _envelope(instance, method="scene.import", secs=0.3))

    assert reply["error"]["code"] == "timeout"


def test_restarting_the_sidecar_needs_no_call_into_cinema4d(plugin, c4d, monkeypatch, tmp_path):
    (tmp_path / "sidecar.json").write_text(
        json.dumps({"argv": [sys.executable, "-I", "-m", "meshy_dcc_c4d"]}), encoding="utf-8"
    )
    started = []

    class Process:
        pid = 4242

        def __init__(self, argv, **options):
            started.append(options["env"]["MESHY_DCC_C4D_HOST_VERSION"])

    monkeypatch.setattr(plugin.subprocess, "Popen", Process)
    instance = plugin.Bridge(str(tmp_path))
    instance.log_path = str(tmp_path / "sidecar.log")
    instance.port = 4567
    instance.host_version = "2027.1.0"

    def main_thread_only():
        raise AssertionError("c4d called from the watcher thread")

    c4d.GetC4DVersion = main_thread_only
    instance._launch_sidecar()

    assert started == ["2027.1.0"]


def test_restarting_closes_the_old_sidecars_stdin(plugin, c4d, monkeypatch, tmp_path):
    instance = plugin.Bridge(str(tmp_path))
    monkeypatch.setattr(plugin.Bridge, "_launch_sidecar", lambda self: None)

    class Stdin:
        closed = False

        def close(self):
            self.closed = True

    class Exited:
        returncode = 1
        stdin = Stdin()

        def poll(self):
            return 1

    old = Exited()
    instance.process = old
    instance._restart_exited_sidecar()

    assert old.stdin.closed is True


def test_a_sidecar_that_will_not_stop_is_killed_and_reaped(plugin, c4d, monkeypatch, tmp_path):
    monkeypatch.setattr(plugin, "SIDECAR_STOP_SECS", 0.1)
    instance = plugin.Bridge(str(tmp_path))
    calls = []

    class Stuck:
        class stdin:  # noqa: N801
            @staticmethod
            def close():
                calls.append("close")

        def poll(self):
            return None

        def kill(self):
            calls.append("kill")

        def wait(self, timeout=None):
            calls.append("wait")
            return -9

    instance.process = Stuck()
    instance._stop_sidecar()

    assert calls == ["close", "kill", "wait"]


# ---------------------------------------------------------------------------
# Rework, from the code review
# ---------------------------------------------------------------------------


def _one_shot_server(reply: bytes):
    """A loopback server that reads one request line and answers *reply* (then closes)."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve():
        connection, _ = listener.accept()
        with connection:
            connection.makefile("rb").readline()
            if reply:
                connection.sendall(reply)
        listener.close()

    threading.Thread(target=serve, daemon=True).start()
    return listener.getsockname()[1]


@pytest.mark.parametrize(
    "reply",
    [b"", b"not json\n", b'{"jsonrpc":"2.0","id":"someone-else","result":{}}\n'],
    ids=["closed", "invalid-json", "other-id"],
)
def test_an_import_whose_answer_is_lost_after_sending_has_an_unknown_outcome(reply):
    port = _one_shot_server(reply)
    transport = PluginBridgeTransport(BridgeConfig(host="127.0.0.1", port=port, token="t" * 64))

    with pytest.raises(TransportError) as caught:
        transport.import_file("/tmp/chair.glb", timeout=5)

    assert caught.value.outcome_unknown is True


def test_an_answer_too_large_for_the_wire_is_trimmed_to_fit(plugin, c4d, bridge):
    doc = c4d.documents.active
    long = "x" * 900
    for index in range(1500):
        doc.add("materials", Node("Material %d %s" % (index, long), "Material"))

    scene = _transport(bridge).inspect_scene()

    assert scene["truncated"] is True
    assert 0 < len(scene["materials"]) < 1500


def test_new_textures_past_the_listing_limit_are_still_reported(plugin, c4d, tmp_path):
    model = tmp_path / "chair.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    old = Node("Old", "Material")
    c4d.documents.assets = [
        {"owner": old, "assetname": "old%d.png" % index, "filename": "old.png", "exists": False}
        for index in range(plugin._MAX_LISTED * 4 + 10)
    ]

    def merge(doc, path):
        material = Node("Wood", "Material")
        doc.add("objects", Node("Chair", "Polygon"))
        doc.add("materials", material)
        c4d.documents.assets.append(
            {"owner": material, "assetname": "gone.png", "filename": "gone.png", "exists": False}
        )
        return True

    c4d.documents.on_merge = merge

    result = plugin.import_file({"path": str(model)})

    assert result["missing_textures"] == [{"owner": "Wood", "file": "gone.png"}]


def test_a_quit_leaves_the_bridge_to_cinema4ds_own_shutdown(plugin, c4d, tmp_path):
    instance = plugin.Bridge(str(tmp_path))
    stopped = []
    instance.stop = lambda: stopped.append(1)

    instance._quit(True)

    assert c4d.commands == [12104]
    # Stopped by C4DPL_ENDACTIVITY once Cinema 4D really ends; a cancelled quit keeps it.
    assert stopped == []


def test_connections_that_never_send_a_request_do_not_lock_the_sidecar_out(bridge, plugin):
    idle = []
    try:
        for _ in range(plugin.MAX_CONNECTIONS * 3):
            idle.append(socket.create_connection(("127.0.0.1", bridge.port)))
        time.sleep(0.3)

        health = _transport(bridge).health()
    finally:
        for connection in idle:
            connection.close()

    assert health["cinema4d_version"] == 2027100


def test_a_connection_dropped_for_a_newer_one_is_not_answered(plugin, c4d, monkeypatch, tmp_path):
    monkeypatch.setattr(plugin, "MAX_UNVERIFIED", 1)
    instance = plugin.Bridge(str(tmp_path))
    first, first_peer = socket.socketpair()
    second, second_peer = socket.socketpair()
    try:
        instance._admit(first)
        instance._admit(second)

        # Its request line may already be read: it still does not run.
        assert instance._verified(first) is False
        assert instance._verified(second) is True
    finally:
        for connection in (first, first_peer, second, second_peer):
            connection.close()
