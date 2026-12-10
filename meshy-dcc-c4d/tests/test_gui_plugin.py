"""The Cinema 4D plugin (``c4d_plugin/meshy_dcc_c4d.pyp``) against a fake ``c4d`` module.

Contract-level only: the fake models the few ``c4d`` calls the plugin makes,
not Cinema 4D. Behavior on a real Cinema 4D is checked by hand.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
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
        doc.add("objects", Node("Chair"))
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


def test_import_drops_the_empty_root_of_a_gltf_file_without_content(plugin, c4d, tmp_path):
    model = tmp_path / "empty.glb"
    model.write_bytes(b"glTF")
    c4d.documents.active.add("objects", Node("Kept"))
    c4d.documents.on_merge = lambda doc, path: doc.add("objects", Node("Scene")) or True

    result = plugin.import_file({"path": str(model)})

    assert result["objects"] == [] and result["undo_step"] is False
    assert [node.name for node in c4d.documents.active.objects] == ["Kept"]


def test_import_keeps_a_gltf_root_that_holds_the_model(plugin, c4d, tmp_path):
    model = tmp_path / "chair.glb"
    model.write_bytes(b"glTF")
    c4d.documents.on_merge = lambda doc, path: doc.add(
        "objects", Node("Scene", children=[Node("Chair", "Polygon")])
    ) or True

    result = plugin.import_file({"path": str(model)})

    assert [item["name"] for item in result["objects"]] == ["Scene"]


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
