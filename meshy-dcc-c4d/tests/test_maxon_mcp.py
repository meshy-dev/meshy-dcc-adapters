"""Cinema 4D's own MCP server as the way in (``gui/maxon_mcp.py``, ``gui/maxon_server.py``).

Contract-level only: ``maxon_stub.StubMcpServer`` speaks MCP over loopback the
way Cinema 4D 2027.1's server was seen to, and its tools work on the fake
``c4d`` module of ``test_gui_plugin``. ``exec_python`` runs the code the
connector sends against that fake. None of this is Cinema 4D's behaviour.
"""

from __future__ import annotations

import ast
import contextlib
import ctypes
import io
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
from pathlib import Path
from typing import Any, Optional

import pytest
from maxon_stub import TOKEN, RpcFailure, StubMcpServer, ToolFailure
from meshy_dcc_core.asset_import import ImportToSceneResult
from test_gui_plugin import Doc, Node, PointNode, c4d, plugin  # noqa: F401 - fixtures
from test_gui_scene_import import _glb, _request

from meshy_dcc_c4d import server as cli
from meshy_dcc_c4d.gui import maxon_mcp, maxon_server, scene_import
from meshy_dcc_c4d.gui import server as gui_server
from meshy_dcc_c4d.gui import transport as transport_module
from meshy_dcc_c4d.gui.maxon_mcp import (
    ENV_TOKEN,
    ENV_URL,
    EXEC_MARK,
    MaxonMcpClient,
    MaxonMcpConfig,
    MaxonMcpTransport,
    exec_code,
    scene_source,
)
from meshy_dcc_c4d.gui.transport import TransportError

EXEC_OFF = (
    "ExecPythonDisabled: exec_python is disabled. To allow it, enable Edit > Preferences > "
    "MCP > Security > 'Allow exec_python Command' in Cinema 4D."
)


@pytest.fixture(autouse=True)
def _connector_imports(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(scene_import.IMPORT_DIR_ENV, str(tmp_path / "connector-imports"))
    yield
    transport_module.use_transport(None)


# ---------------------------------------------------------------------------
# A Cinema 4D behind the stub server
# ---------------------------------------------------------------------------


class FakeCinema:
    """The fake ``c4d`` document served through the tools Cinema 4D 2027.1's server has."""

    def __init__(self, c4d_module, stub: StubMcpServer, monkeypatch) -> None:
        self.c4d = c4d_module
        self.doc: Doc = c4d_module.documents.active
        self.exec_allowed = True
        self.exec_runs: list[str] = []
        self.plugins: list[str] = []
        self.on_merge = None
        self.merge_error: Optional[str] = None
        self.remove_fails: set[str] = set()
        self.frame = 0
        #: What ``ping`` calls the server's session; a restarted server has a new one.
        self.session_id = "c4d-session-1"
        #: Like Cinema 4D 2027.1: a saved document's path is its folder.
        self.folder_paths = False
        c4d_module.MAXON_CREATOR_ID = 1000
        c4d_module.UNDOTYPE_DELETEOBJ = 78
        monkeypatch.setattr(Node, "FindUniqueID", _unique_id, raising=False)
        for name in (
            "ping",
            "list_documents",
            "get_document_settings",
            "set_document_settings",
            "merge_scene_file",
            "list_entities",
            "remove_entity",
            "list_animation_tracks",
            "list_plugins",
            "list_layers",
            "exec_python",
        ):
            stub.tools[name] = getattr(self, name)

    # -- tools -------------------------------------------------------------

    def ping(self, _args):
        return {
            "ok": True,
            "c4d_version": 2027100,
            "python": "3.11.4",
            "plugin_version": "1.0.0.45",
            "session_id": self.session_id,
        }

    def list_documents(self, _args):
        documents = self.c4d.documents.open
        return {
            "documents": [
                {
                    "index": index,
                    "name": doc.name,
                    "path": (
                        (doc.folder if self.folder_paths else str(Path(doc.folder) / doc.name))
                        if doc.folder
                        else ""
                    ),
                }
                for index, doc in enumerate(documents)
            ]
        }

    def get_document_settings(self, _args):
        return {
            "fps": self.doc.fps,
            "frame_range": {"start": 0, "end": self.doc.max_time},
            "current_frame": self.frame,
        }

    def set_document_settings(self, args):
        if "fps" in args and args["fps"] != self.doc.fps:
            # Cinema 4D keeps times in seconds: a new frame rate rescales the frame range.
            scale = args["fps"] / self.doc.fps
            self.doc.max_time = round(self.doc.max_time * scale)
            self.frame = round(self.frame * scale)
            self.doc.fps = args["fps"]
        if "frame_range" in args:
            self.doc.max_time = args["frame_range"]["end"]
        if "current_frame" in args:
            self.frame = args["current_frame"]
        return {"ok": True}

    def merge_scene_file(self, args):
        if self.merge_error:
            raise ToolFailure(self.merge_error)
        objects = list(self.doc.objects)
        materials = list(self.doc.materials)
        self.on_merge(self.doc, args["path"])
        new_objects = [item for item in self.doc.objects if item not in objects]
        new_materials = [item for item in self.doc.materials if item not in materials]
        return {
            "imported": [_handle(item, item.name) for item in new_objects],
            "materials": [
                {"kind": "material", "name": item.name, "id": _hex(item)} for item in new_materials
            ],
        }

    def list_entities(self, args):
        kind = args["kind"]
        if kind == "material":
            return {
                "entities": [
                    {
                        "handle": {"kind": "material", "name": item.name, "id": _hex(item)},
                        "name": item.name,
                    }
                    for item in self.doc.materials
                ]
            }
        parent = args.get("parent")
        if parent:
            node = self._find(parent["id"])
            below = _walk(node.children, parent["path"])
            return {"entities": [_entity(item, path) for item, path in below]}
        return {"entities": [_entity(item, path) for item, path in _walk(self.doc.objects, "")]}

    def remove_entity(self, args):
        node = self._find(args["handle"]["id"])
        if node.name in self.remove_fails:
            raise ToolFailure("RuntimeError: cannot delete %s" % node.name)
        node.Remove()
        return {"removed": True}

    def list_animation_tracks(self, args):
        node = self._find(args["handle"]["id"])
        return {"tracks": [{"track_id": index} for index in range(node.tracks)]}

    def list_plugins(self, args):
        wanted = str(args.get("filter") or "").lower()
        return {"plugins": [{"name": name} for name in self.plugins if wanted in name.lower()]}

    def list_layers(self, _args):
        return {"layers": [{"name": item.name} for item in self.doc.layers]}

    def exec_python(self, args):
        if not self.exec_allowed:
            raise ToolFailure(EXEC_OFF)
        self.exec_runs.append(args["code"])
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                exec(compile(args["code"], "<exec_python>", "exec"), {})  # noqa: S102 - the fake host
        except Exception as exc:  # noqa: BLE001 - what Cinema 4D's server answers
            raise ToolFailure(
                "RuntimeError: %s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc())
            ) from exc
        return {"stdout": out.getvalue()}

    # -- helpers -----------------------------------------------------------

    def _find(self, wanted: str) -> Node:
        for items in (self.doc.objects, self.doc.materials):
            for item, _path in _walk(items, ""):
                if _hex(item) == wanted:
                    return item
        raise ToolFailure("RuntimeError: no entity with id %s" % wanted)


def _unique_id(self, _kind):
    if "uid" not in self.__dict__:
        self.uid = os.urandom(12) + bytes(4)
    return self.uid


def _hex(node) -> str:
    return bytes(node.FindUniqueID(1000)).hex()


def _handle(node, path: str) -> dict[str, Any]:
    return {"kind": "object", "path": path, "id": _hex(node)}


def _walk(items, prefix: str):
    for item in list(items):
        path = "%s/%s" % (prefix, item.name) if prefix else item.name
        yield item, path
        yield from _walk(item.children, path)


def _entity(node, path: str) -> dict[str, Any]:
    return {
        "handle": _handle(node, path),
        "name": node.name,
        "type": str(node.type_id),
        "type_name": node.type_name,
    }


def _adds(*objects, materials=(), fps=None, max_time=None):
    def merge(doc, _path):
        for node in objects:
            doc.add("objects", node)
        for name in materials:
            doc.add("materials", Node(name, "Material"))
        if fps is not None:
            doc.fps = fps
        if max_time is not None:
            doc.max_time = max_time

    return merge


@pytest.fixture
def stub():
    with StubMcpServer(sse=True, session=None) as server:
        yield server


@pytest.fixture
def cinema(c4d, stub, monkeypatch):  # noqa: F811 - the fixture imported above
    return FakeCinema(c4d, stub, monkeypatch)


def _config(stub: StubMcpServer, token: str = TOKEN) -> MaxonMcpConfig:
    return MaxonMcpConfig(url=stub.url, token=token)


def _transport(stub: StubMcpServer, token: str = TOKEN) -> MaxonMcpTransport:
    return MaxonMcpTransport(MaxonMcpClient(_config(stub, token)))


def _assert_no_token(*things: Any) -> None:
    for thing in things:
        assert TOKEN not in (thing if isinstance(thing, str) else json.dumps(thing, default=str))


# ---------------------------------------------------------------------------
# Configuration: loopback only, the token stays out of sight
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1:5556/mcp", "http://[::1]:5556/mcp", "http://127.0.0.1:29856"],
)
def test_a_loopback_url_is_accepted(url):
    config = MaxonMcpConfig(url=url, token=TOKEN)

    assert config.port in (5556, 29856)
    assert TOKEN not in repr(config)
    assert TOKEN not in config.endpoint


@pytest.mark.parametrize(
    "url",
    [
        "http://0.0.0.0:5556/mcp",
        "http://10.0.0.5:5556/mcp",
        "http://127.0.0.2:5556/mcp",
        "http://[::ffff:127.0.0.1]:5556/mcp",
        "http://c4d.example:5556/mcp",
        "https://127.0.0.1:5556/mcp",
        "http://127.0.0.1/mcp",
        "http://user:pass@127.0.0.1:5556/mcp",
        "http://127.0.0.1:5556/mcp?token=x",
        "http://127.0.0.1:99999/mcp",
        "127.0.0.1:5556",
    ],
)
def test_anything_but_loopback_http_is_refused(url):
    with pytest.raises(TransportError) as raised:
        MaxonMcpConfig(url=url, token=TOKEN)

    assert raised.value.code == "invalid_config"
    _assert_no_token(str(raised.value))


@pytest.mark.parametrize("token", ["", "with space", "line\nbreak", "x" * 5000, "tökén"])
def test_a_token_that_is_not_plain_text_is_refused_without_echoing_it(token):
    with pytest.raises(TransportError) as raised:
        MaxonMcpConfig(url="http://127.0.0.1:5556/mcp", token=token)

    assert raised.value.code == "invalid_config"
    if token:
        assert token not in str(raised.value)


def test_the_configuration_comes_only_from_the_connectors_environment():
    assert MaxonMcpConfig.from_env({}) is None
    with pytest.raises(TransportError) as raised:
        MaxonMcpConfig.from_env({ENV_TOKEN: TOKEN})
    assert raised.value.code == "invalid_config"
    config = MaxonMcpConfig.from_env(
        {ENV_URL: " http://127.0.0.1:5556/mcp ", ENV_TOKEN: " %s " % TOKEN}
    )
    assert config is not None and config.token == TOKEN


def test_nothing_reads_cinema4d_preferences():
    """The token comes from the user's own configuration, never from a Maxon file."""
    for name in ("maxon_mcp.py", "maxon_server.py"):
        text = (Path(scene_import.__file__).parent / name).read_text(encoding="utf-8")
        assert "APPDATA" not in text
        assert "Library/Preferences" not in text
        assert "open(" not in text


# ---------------------------------------------------------------------------
# The client
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sse", [False, True])
def test_the_client_speaks_streamable_http_with_the_bearer_token(sse, monkeypatch):
    # A proxy would see the token; loopback requests never use one.
    monkeypatch.setenv("HTTP_PROXY", "http://203.0.113.1:9")
    monkeypatch.setenv("http_proxy", "http://203.0.113.1:9")
    with StubMcpServer(sse=sse) as stub:
        stub.tools["ping"] = lambda _args: {"ok": True, "c4d_version": 2027100}
        client = MaxonMcpClient(_config(stub))

        assert client.call_tool("ping") == {"ok": True, "c4d_version": 2027100}

    methods = [item["method"] for item in stub.requests]
    assert methods == ["initialize", "notifications/initialized", "tools/call"]
    assert {item["authorization"] for item in stub.requests} == {"Bearer " + TOKEN}
    assert stub.requests[-1]["session"] == "stub-session"
    assert stub.requests[-1]["protocol"] == "2025-06-18"


def test_a_wrong_token_is_unauthorized_and_never_echoed(stub, caplog):
    caplog.set_level(logging.DEBUG)
    client = MaxonMcpClient(_config(stub, token="wrong-token-0123456789"))

    with pytest.raises(TransportError) as raised:
        client.call_tool("ping")

    assert raised.value.code == "unauthorized"
    assert "Preferences > MCP" in str(raised.value)
    assert "wrong-token" not in str(raised.value)
    assert "wrong-token" not in caplog.text


def test_an_error_page_that_repeats_the_token_is_redacted(stub, caplog):
    caplog.set_level(logging.DEBUG)
    stub.status_override = 500
    stub.status_body = lambda auth: ("bad request from %s" % auth).encode("utf-8")
    client = MaxonMcpClient(_config(stub))

    with pytest.raises(TransportError) as raised:
        client.call_tool("ping")

    assert raised.value.code == "host_error"
    assert "<token>" in str(raised.value)
    _assert_no_token(str(raised.value), caplog.text)


def test_forbidden_is_its_own_error(stub):
    stub.status_override = 403

    with pytest.raises(TransportError) as raised:
        MaxonMcpClient(_config(stub)).call_tool("ping")

    assert raised.value.code == "forbidden"


def test_a_closed_port_is_unreachable():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    client = MaxonMcpClient(MaxonMcpConfig(url="http://127.0.0.1:%d/mcp" % port, token=TOKEN))

    with pytest.raises(TransportError) as raised:
        client.call_tool("ping", timeout=2.0)

    assert raised.value.code == "unreachable"
    assert raised.value.outcome_unknown is False


def test_a_call_without_an_answer_in_time_times_out(stub):
    stub.tools["merge_scene_file"] = lambda _args: {"imported": []}
    stub.delay["merge_scene_file"] = 1.5
    client = MaxonMcpClient(_config(stub))
    client.initialize()

    with pytest.raises(TransportError) as raised:
        client.call_tool("merge_scene_file", {"path": "/x.glb"}, timeout=0.5, changes_scene=True)

    assert raised.value.code == "timeout_running"
    assert raised.value.outcome_unknown is True


def test_a_tool_the_server_does_not_serve_is_unavailable(stub):
    with pytest.raises(TransportError) as raised:
        MaxonMcpClient(_config(stub)).call_tool("merge_scene_file", {"path": "/x.glb"})

    assert raised.value.code == "tool_unavailable"


def test_exec_python_switched_off_is_told_apart_from_a_failing_script(stub):
    stub.tools["exec_python"] = _fails(EXEC_OFF)
    client = MaxonMcpClient(_config(stub))
    with pytest.raises(TransportError) as raised:
        client.call_tool("exec_python", {"code": "print(1)"})
    assert raised.value.code == "exec_python_disabled"

    stub.tools["exec_python"] = _fails(
        "RuntimeError: NameError: name 'exec_python' is not defined"
    )
    with pytest.raises(TransportError) as raised:
        client.call_tool("exec_python", {"code": "exec_python"})
    assert raised.value.code == "tool_error"


def _fails(text: str):
    def tool(_args):
        raise ToolFailure(text)

    return tool


# ---------------------------------------------------------------------------
# The transport
# ---------------------------------------------------------------------------


def test_probe_names_the_tools_a_switched_off_group_took_away(stub, cinema):
    del stub.tools["merge_scene_file"], stub.tools["list_entities"]

    with pytest.raises(TransportError) as raised:
        _transport(stub).probe()

    assert raised.value.code == "tool_unavailable"
    assert raised.value.data["missing"] == ["merge_scene_file", "list_entities"]


def test_health_reads_the_document_and_knows_when_the_active_one_is_unknown(stub, cinema, tmp_path):
    cinema.doc.folder = str(tmp_path)
    cinema.doc.name = "scene.c4d"
    transport = _transport(stub)

    health = transport.health()

    assert health["cinema4d_version"] == 2027100
    assert health["python_version"] == "3.11.4"
    assert health["document"]["folder"] == str(tmp_path)
    assert transport.import_document(health)["folder"] == str(tmp_path)

    other = Doc("other.c4d")
    cinema.c4d.documents.open.append(other)
    health = transport.health()
    assert health["document"]["active_unknown"] is True
    # exec_python can ask Cinema 4D which document is active.
    assert transport.import_document(health)["folder"] == str(tmp_path)
    cinema.exec_allowed = False
    assert transport.import_document(transport.health())["active_unknown"] is True


def test_the_exec_code_is_the_plugins_scene_code_and_carries_no_token(stub, cinema):
    source = scene_source()

    assert "def follow_merge(" in source and "class Bridge(" not in source
    assert "RegisterMessagePlugin" not in source
    code = exec_code("health", {})
    _assert_no_token(code)
    compile(code, "exec", "exec")


def test_import_through_exec_python_finds_relinks_and_reports_like_the_plugin(
    stub, cinema, tmp_path
):
    folder = tmp_path / "kept"
    folder.mkdir()
    (folder / "albedo.png").write_bytes(b"\x89PNG")
    model = folder / "chair.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    material = Node("Chair_mat", "Material")
    shader = _Bitmap(material, "albedo.png")
    cinema.c4d.documents.GetAllAssetsNew = _listing([shader])

    def merge(doc, _path):
        doc.add("objects", Node("Chair", children=[PointNode("Seat", 8)], tracks=2))
        doc.add("materials", material)
        doc.fps = 30

    cinema.on_merge = merge
    transport = _transport(stub)

    result = transport.import_file(str(model))

    assert [item["name"] for item in result["objects"]] == ["Chair"]
    assert result["objects"][0]["descendants"] == 1
    assert result["objects"][0]["tracks"] == 2
    assert result["objects"][0]["id"]
    assert result["materials"] == ["Chair_mat"]
    assert result["relinked_textures"] == 1
    assert shader[1000] == str(folder / "albedo.png")
    assert [item["resolved"] for item in result["textures"]] == [str(folder / "albedo.png")]
    assert result["restored_settings"] == [{"setting": "fps", "importer_set": 30, "kept": 25}]
    assert cinema.doc.fps == 25
    assert cinema.doc.max_time == 90
    assert result["warnings"] == []
    assert result["undo_step"] is True
    assert transport.describe()["exec_python"] == "allowed"
    # One line asks first; the scene code goes only to a Cinema 4D that runs Python.
    assert cinema.exec_runs[0] == "pass"
    assert len(cinema.exec_runs) == 2 and "def follow_merge(" in cinema.exec_runs[1]


def test_import_without_exec_python_merges_and_says_what_it_could_not_do(stub, cinema, tmp_path):
    cinema.exec_allowed = False
    model = tmp_path / "chair.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    cinema.doc.add("objects", Node("Chair", "Polygon"))
    cinema.on_merge = _adds(
        Node("Chair", children=[PointNode("Seat", 8)]), materials=("Chair_mat",), max_time=200
    )
    transport = _transport(stub)

    result = transport.import_file(str(model))

    assert [item["name"] for item in result["objects"]] == ["Chair"]
    assert result["objects"][0]["descendants"] == 1
    assert result["materials"] == ["Chair_mat"]
    assert result["relinked_textures"] == 0
    assert cinema.doc.max_time == 90
    assert result["restored_settings"][0]["setting"] == "frame_range"
    details = {item.get("detail") for item in result["warnings"]}
    assert "textures_unchecked" in details
    codes = {item["code"] for item in result["warnings"]}
    # The new "Chair" sits next to the old one; the ids tell them apart.
    assert "names_collided" in codes
    assert transport.describe()["exec_python"] == "off"


def test_an_empty_merge_is_deleted_again_in_both_ways(stub, cinema, tmp_path):
    model = tmp_path / "empty.glb"
    model.write_bytes(_glb())
    for allowed in (True, False):
        cinema.exec_allowed = allowed
        cinema.on_merge = _adds(Node("Scene"), materials=("Leftover",))
        transport = _transport(stub)

        with pytest.raises(TransportError) as raised:
            transport.import_file(str(model))

        assert raised.value.code == "nothing_imported"
        assert cinema.doc.objects == [] and cinema.doc.materials == []


def test_an_animated_null_is_not_an_empty_merge_without_exec_python(stub, cinema, tmp_path):
    cinema.exec_allowed = False
    model = tmp_path / "rig.glb"
    model.write_bytes(_glb())
    cinema.on_merge = _adds(Node("Rig", tracks=3))

    result = _transport(stub).import_file(str(model))

    assert [item["name"] for item in result["objects"]] == ["Rig"]


def test_a_merge_cinema4d_refuses_is_merge_failed(stub, cinema, tmp_path):
    cinema.merge_error = "RuntimeError: failed to import scene: %s" % (tmp_path / "x.fbx")

    with pytest.raises(TransportError) as raised:
        _transport(stub).import_file(str(tmp_path / "x.fbx"))

    assert raised.value.code == "merge_failed"
    assert raised.value.outcome_unknown is False


def test_materials_are_deleted_again_when_they_are_not_wanted(stub, cinema, tmp_path):
    model = tmp_path / "chair.glb"
    model.write_bytes(_glb())
    for allowed in (True, False):
        cinema.exec_allowed = allowed
        cinema.on_merge = _adds(PointNode("Chair%s" % allowed, 8), materials=("Mat",))

        result = _transport(stub).import_file(str(model), materials=False)

        assert result["materials"] == []
        assert cinema.doc.materials == []
        assert "material_fallback" in {item["code"] for item in result["warnings"]}
        # Deleting them was a second undo step.
        assert result["undo_step"] is False


def test_an_error_answer_to_the_merge_leaves_its_outcome_unknown(stub, cinema, tmp_path):
    def merge(_args):
        raise RpcFailure("request timed out")

    stub.tools["merge_scene_file"] = merge

    with pytest.raises(TransportError) as raised:
        _transport(stub).import_file(str(tmp_path / "x.fbx"))

    assert raised.value.code == "host_error"
    assert raised.value.outcome_unknown is True


def test_an_answer_that_does_not_name_what_was_added_is_not_an_empty_merge(
    stub, cinema, tmp_path
):
    stub.tools["merge_scene_file"] = lambda _args: {"imported": [{"id": 7}], "materials": []}

    with pytest.raises(TransportError) as raised:
        _transport(stub).import_file(str(tmp_path / "x.fbx"))

    assert raised.value.code == "bad_response"
    assert raised.value.outcome_unknown is True
    assert not [name for name, _args in stub.calls if name == "remove_entity"]


def test_exec_python_allowed_later_is_used_a_minute_after_the_refusal(stub, cinema, tmp_path):
    model = tmp_path / "chair.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    clock = _Clock()
    transport = MaxonMcpTransport(MaxonMcpClient(_config(stub)), clock=clock)
    cinema.exec_allowed = False
    cinema.on_merge = _adds(PointNode("First", 8))
    transport.health()
    transport.import_file(str(model))
    assert transport.describe()["exec_python"] == "off"

    # The user turns the preference on. Cinema 4D's ping (its session names the process, not
    # the server) and tool list stay the same, so only time brings the next try.
    cinema.exec_allowed = True
    clock.now += maxon_mcp.EXEC_RETRY_SECS
    transport.health()
    cinema.on_merge = _adds(PointNode("Second", 8))
    result = transport.import_file(str(model))

    assert transport.describe()["exec_python"] == "allowed"
    assert result["objects"][0]["tracks"] == 0  # read by the plugin's code
    # One line first, then the scene code.
    assert cinema.exec_runs[0] == "pass"
    assert "def follow_merge(" in cinema.exec_runs[1]


def test_a_follow_up_that_failed_in_cinema4d_changes_nothing_more(stub, cinema, tmp_path):
    model = tmp_path / "chair.fbx"
    model.write_bytes(b"Kaydara FBX Binary")

    class Broken(PointNode):
        def GetDown(self):  # noqa: N802
            raise RuntimeError("broken object")

    cinema.on_merge = _adds(Broken("Chair", 8), materials=("Mat",))

    with pytest.raises(TransportError) as raised:
        _transport(stub).import_file(str(model), materials=False)

    # It ran in Cinema 4D and may have changed the scene: not a success, not "not imported".
    assert raised.value.outcome_unknown is True
    assert "merged chair.fbx" in str(raised.value) and "Chair" in str(raised.value)
    assert not [name for name, _args in stub.calls if name in ("remove_entity", "list_entities")]


def test_a_tool_group_switched_off_later_stops_the_next_import_before_the_merge(
    stub, cinema, tmp_path
):
    transport = _transport(stub)
    transport.probe()
    del stub.tools["remove_entity"]

    with pytest.raises(TransportError) as raised:
        transport.import_file(str(tmp_path / "x.glb"))

    assert raised.value.code == "tool_unavailable"
    assert not [name for name, _args in stub.calls if name == "merge_scene_file"]


def test_an_answer_that_is_not_an_object_is_a_bad_response(stub, cinema):
    stub.tools["list_documents"] = lambda _args: [1, 2]

    with pytest.raises(TransportError) as raised:
        _transport(stub).health()

    assert raised.value.code == "bad_response"


def test_materials_that_could_not_be_deleted_are_the_ones_reported_as_kept(
    stub, cinema, tmp_path
):
    cinema.exec_allowed = False
    cinema.remove_fails = {"A"}
    model = tmp_path / "chair.glb"
    model.write_bytes(_glb())
    cinema.on_merge = _adds(PointNode("Chair", 8), materials=("A", "B"))

    result = _transport(stub).import_file(str(model), materials=False)

    assert result["materials"] == ["A"]
    assert [item.name for item in cinema.doc.materials] == ["A"]


def test_a_short_budget_still_gives_the_merge_most_of_it(stub, cinema, tmp_path):
    model = tmp_path / "chair.glb"
    model.write_bytes(_glb())
    cinema.on_merge = _adds(PointNode("Chair", 8))
    transport = _transport(stub)
    seen = {}
    call_tool = transport.client.call_tool

    def spy(name, arguments=None, **kwargs):
        seen.setdefault(name, kwargs["deadline"] - time.monotonic())
        return call_tool(name, arguments, **kwargs)

    transport.client.call_tool = spy

    transport.import_file(str(model), timeout=9.0)

    assert seen["merge_scene_file"] >= 5.0


def test_the_scene_note_names_the_real_reason(stub, cinema):
    def broken(_args):
        raise ToolFailure("RuntimeError: ValueError: boom")

    stub.tools["exec_python"] = broken

    scene = _transport(stub).inspect_scene()

    assert "failed" in scene["note"] and "is off" not in scene["note"]


def test_quit_is_not_offered(stub, cinema):
    with pytest.raises(TransportError) as raised:
        _transport(stub).request_quit(False)

    assert raised.value.code == "not_supported"


def test_scene_read_back_without_exec_python_lists_top_objects(stub, cinema):
    cinema.exec_allowed = False
    cinema.doc.add("objects", Node("Chair", children=[PointNode("Seat", 8)]))
    cinema.doc.add("materials", Node("Wood", "Material"))

    scene = _transport(stub).inspect_scene()

    assert [item["name"] for item in scene["objects"]] == ["Chair"]
    assert scene["materials"] == ["Wood"]
    assert scene["textures_read"] is False


# ---------------------------------------------------------------------------
# The standard import through this transport
# ---------------------------------------------------------------------------


def test_the_standard_import_hands_maxon_only_the_kept_copy(stub, cinema, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    download = tmp_path / "downloads" / "job-1"
    download.mkdir(parents=True)
    (download / "chair.glb").write_bytes(_glb())
    cinema.on_merge = _adds(PointNode("Chair", 8))
    transport = _transport(stub)

    result = scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert result["success"] is True, result
    context = ImportToSceneResult.from_dict(result["context"])
    assert context.imported_nodes == ["Chair"]
    assert context.extra["transport"] == "maxon_mcp"
    merged = [args["path"] for name, args in stub.calls if name == "merge_scene_file"]
    kept = Path(context.extra["import_folder"])
    assert merged == [str(kept / "chair.glb")]
    assert kept.is_relative_to(tmp_path / "connector-imports")
    _assert_no_token(result, caplog.text, [args for _name, args in stub.calls])


def test_a_model_naming_another_host_is_refused_before_maxon_sees_it(stub, cinema, tmp_path):
    download = tmp_path / "downloads" / "job-1"
    download.mkdir(parents=True)
    (download / "chair.glb").write_bytes(
        _glb({"asset": {"version": "2.0"}, "images": [{"uri": "http://attacker.invalid/a.png"}]})
    )

    result = scene_import.import_model(_transport(stub), **_request(download / "chair.glb"))

    assert result["error"] == "external_reference"
    assert [name for name, _args in stub.calls if name == "merge_scene_file"] == []


def test_the_degraded_import_carries_the_transports_warnings(stub, cinema, tmp_path):
    cinema.exec_allowed = False
    download = tmp_path / "downloads" / "job-1"
    download.mkdir(parents=True)
    (download / "chair.obj").write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
    cinema.on_merge = _adds(PointNode("Chair", 8), materials=("Chair_mat",))

    result = scene_import.import_model(_transport(stub), **_request(download / "chair.obj"))

    assert result["success"] is True, result
    context = ImportToSceneResult.from_dict(result["context"])
    assert "textures_unchecked" in {warning.detail for warning in context.warnings}


def test_an_unreachable_server_is_a_structured_failure(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    transport = MaxonMcpTransport(
        MaxonMcpClient(MaxonMcpConfig(url="http://127.0.0.1:%d/mcp" % port, token=TOKEN))
    )
    download = tmp_path / "downloads"
    download.mkdir()
    (download / "chair.glb").write_bytes(_glb())

    result = scene_import.import_model(transport, **_request(download / "chair.glb"))

    assert result["error"] == "host_unavailable"
    assert "Traceback" not in json.dumps(result)


# ---------------------------------------------------------------------------
# Which instance serves a Cinema 4D
# ---------------------------------------------------------------------------


class FakeServer:
    created: list["FakeServer"] = []

    def __init__(self, transport, pid, version, poll_secs):
        self.transport, self.pid, self.version, self.poll_secs = transport, pid, version, poll_secs
        self.instance_id = "c4d-maxon-%d" % len(FakeServer.created)
        self.started = self.stopped = False
        FakeServer.created.append(self)

    def register_builtin_actions(self):
        pass

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


def _plugin(instance_id="c4d-plugin"):
    return {"instance_id": instance_id, "transport": "plugin_bridge"}


def _supervisor(
    stub,
    *,
    pid=4242,
    executable="C:/Maxon/Cinema 4D.exe",
    alive=True,
    peers=(),
    lock_dir=None,
    keep=False,
    clock=time.monotonic,
    find_pid=None,
):
    if not keep:
        FakeServer.created = []
    state = {"alive": alive, "peers": list(peers), "pid": pid}
    supervisor = maxon_server.MaxonSupervisor(
        _config(stub),
        server_factory=FakeServer,
        find_pid=find_pid or (lambda _host, _port: state["pid"]),
        name_of=lambda _pid: executable,
        is_alive=lambda _pid: state["alive"],
        peers=lambda _pid, own: [item for item in state["peers"] if item["instance_id"] != own],
        lock_dir=lock_dir or tempfile.mkdtemp(prefix="c4d-maxon-lock-"),
        clock=clock,
    )
    return supervisor, state


def test_a_reachable_cinema4d_without_the_plugin_is_registered_once(stub, cinema):
    supervisor, _state = _supervisor(stub)

    waits = [supervisor.step(), supervisor.step()]

    # While registered only local checks run, often, so a quit is noticed within seconds.
    assert waits == [maxon_server.WATCH_SECS, maxon_server.WATCH_SECS]
    assert supervisor.state == "registered"
    assert len(FakeServer.created) == 1
    server = FakeServer.created[0]
    assert server.started and server.pid == 4242 and server.version == "2027.1.0"
    assert server.poll_secs == maxon_server.POLL_SECS
    assert transport_module.transport_from_env() is server.transport


def test_the_plugin_wins_when_both_are_there(stub, cinema):
    cinema.plugins = ["Meshy DCC Bridge"]
    supervisor, _state = _supervisor(stub)

    supervisor.step()

    assert supervisor.state == "deferred"
    assert FakeServer.created == []


def test_an_instance_already_serving_that_cinema4d_wins(stub, cinema):
    supervisor, state = _supervisor(stub, peers=[_plugin()])

    supervisor.step()
    assert supervisor.state == "deferred" and FakeServer.created == []

    state["peers"] = []
    supervisor.step()
    assert supervisor.state == "registered"
    # The plugin's instance comes up later: this one steps back.
    state["peers"] = [_plugin()]
    supervisor.step()
    assert supervisor.state == "deferred"
    assert FakeServer.created[0].stopped
    assert supervisor.server is None


def test_nothing_is_registered_without_a_usable_server(stub, cinema):
    supervisor, _state = _supervisor(stub, pid=maxon_server.NO_LISTENER)
    supervisor.step()
    assert supervisor.state == "unreachable"

    supervisor, _state = _supervisor(stub, pid=None)  # the look at the port failed
    supervisor.step()
    assert supervisor.state == "owner_unknown"
    assert stub.requests == []

    stub.status_override = 401
    supervisor, _state = _supervisor(stub)
    supervisor.step()
    assert supervisor.state == "unauthorized"
    assert FakeServer.created == []


def test_the_token_goes_only_to_the_cinema4d_gui(stub, cinema):
    for executable in ("C:/tools/evil.exe", "C:/Maxon/Cinema 4D Commandline.exe", None):
        supervisor, _state = _supervisor(stub, executable=executable)

        supervisor.step()

        assert supervisor.state == "not_cinema4d"
    assert stub.requests == []


def test_cinema4d_quitting_unregisters(stub, cinema):
    supervisor, state = _supervisor(stub)
    supervisor.step()
    state["alive"] = False

    supervisor.step()

    assert FakeServer.created[0].stopped
    assert supervisor.server is None
    assert transport_module._ACTIVE is None


@pytest.mark.parametrize(
    ("name", "gui"),
    [
        ("C:\\Program Files\\Maxon Cinema 4D 2027\\Cinema 4D.exe", True),
        ("/Applications/Maxon Cinema 4D 2026/Cinema 4D.app/Contents/MacOS/Cinema 4D", True),
        ("C:\\Program Files\\Maxon Cinema 4D 2027\\Commandline.exe", False),
        ("C:\\Program Files\\Maxon Cinema 4D 2027\\c4dpy.exe", False),
        ("Cinema 4D Team Render Client.exe", False),
        ("python.exe", False),
        (None, False),
    ],
)
def test_only_the_cinema4d_gui_counts(name, gui):
    assert maxon_server.is_cinema4d_gui(name) is gui


def _can_look_up_listeners() -> bool:
    return os.name == "nt" or shutil.which("lsof") is not None or os.path.exists("/usr/sbin/lsof")


@pytest.mark.parametrize(
    ("bound", "asked"),
    [("127.0.0.1", "127.0.0.1"), ("0.0.0.0", "127.0.0.1"), ("::1", "::1")],
)
def test_the_listening_process_is_found_on_this_machine(bound, asked):
    if not _can_look_up_listeners():
        pytest.skip("this machine has no lsof")
    family = socket.AF_INET6 if ":" in bound else socket.AF_INET
    with socket.socket(family) as listener:
        listener.bind((bound, 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        found = maxon_server.listening_pid(asked, port)

    assert found == os.getpid()


def test_serve_maxon_mcp_needs_the_address_and_token(monkeypatch, capsys):
    monkeypatch.delenv(ENV_URL, raising=False)
    monkeypatch.delenv(ENV_TOKEN, raising=False)

    assert maxon_server.run_maxon_mcp({}) == 2
    assert ENV_URL in capsys.readouterr().err

    elsewhere = {ENV_URL: "http://c4d.example:5556/mcp", ENV_TOKEN: TOKEN}
    assert maxon_server.run_maxon_mcp(elsewhere) == 2
    err = capsys.readouterr().err
    assert "127.0.0.1" in err and TOKEN not in err


def test_the_cli_starts_the_maxon_mode(monkeypatch):
    seen = []
    monkeypatch.setattr(maxon_server, "run_maxon_mcp", lambda: seen.append(True) or 0)

    assert cli.main(["serve", "--mode", "maxon-mcp"]) == 0
    assert seen == [True]


# ---------------------------------------------------------------------------
# Fakes for textures
# ---------------------------------------------------------------------------


class _Bitmap(Node):
    def __init__(self, material, filename):
        super().__init__("Bitmap", "Bitmap")
        self.material = material
        self.values = {1000: filename}

    def GetMain(self):  # noqa: N802
        return self.material

    def __getitem__(self, key):
        return self.values[key]

    def __setitem__(self, key, value):
        self.values[key] = value


def _listing(shaders):
    def listing(doc, dialogs, last, flags, out):
        for shader in shaders:
            name = shader[1000]
            found = name if Path(name).is_absolute() and Path(name).is_file() else None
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

    return listing


def test_the_exec_answer_line_is_found_among_other_output():
    from meshy_dcc_c4d.gui.maxon_mcp import _exec_answer

    stdout = "[Meshy DCC] note\n%s%s\n" % (EXEC_MARK, json.dumps({"ok": True, "result": 3}))
    assert _exec_answer({"stdout": stdout}) == 3
    refused = json.dumps({"ok": False, "code": "x", "message": "m"})
    with pytest.raises(TransportError) as raised:
        _exec_answer({"stdout": EXEC_MARK + refused})
    assert raised.value.code == "x"
    with pytest.raises(TransportError) as raised:
        _exec_answer({"stdout": "nothing"})
    assert raised.value.code == "bad_response"


# ---------------------------------------------------------------------------
# exec_python follows Cinema 4D's preference, and a refusal is remembered
# ---------------------------------------------------------------------------


def _exec_calls(stub):
    return [args.get("code") for name, args in stub.calls if name == "exec_python"]


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_a_refused_exec_python_is_not_sent_again_in_that_session(stub, cinema, tmp_path):
    cinema.exec_allowed = False
    model = tmp_path / "chair.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    transport = _transport(stub)

    for index in range(3):
        cinema.on_merge = _adds(PointNode("Chair%d" % index, 8))
        transport.health()
        transport.import_file(str(model))
    transport.inspect_scene()

    # One line asked once; the scene code never went to a Cinema 4D that refuses Python.
    assert _exec_calls(stub) == ["pass"]
    assert transport.describe()["exec_python"] == "off"


def test_a_refused_exec_python_is_asked_again_later_or_when_the_tools_change(
    stub, cinema, tmp_path
):
    cinema.exec_allowed = False
    model = tmp_path / "chair.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    clock = _Clock()
    transport = MaxonMcpTransport(MaxonMcpClient(_config(stub)), clock=clock)
    cinema.on_merge = _adds(PointNode("A", 8))
    transport.import_file(str(model))
    assert _exec_calls(stub) == ["pass"]

    clock.now += maxon_mcp.EXEC_RETRY_SECS - 1
    cinema.on_merge = _adds(PointNode("B", 8))
    transport.import_file(str(model))
    assert _exec_calls(stub) == ["pass"]

    clock.now += 2
    cinema.on_merge = _adds(PointNode("C", 8))
    transport.import_file(str(model))
    assert _exec_calls(stub) == ["pass", "pass"]

    # Cinema 4D's tool list changed (a preference was applied): asked again at once.
    stub.descriptions["exec_python"] = "Run Python (now allowed)"
    cinema.exec_allowed = True
    cinema.on_merge = _adds(PointNode("D", 8))
    result = transport.import_file(str(model))
    calls = _exec_calls(stub)
    assert calls[:3] == ["pass", "pass", "pass"] and "def follow_merge(" in calls[3]
    assert result["relinked_textures"] == 0 and "tracks" in result["objects"][0]


def test_exec_python_allowed_is_asked_with_one_line_only_once(stub, cinema, tmp_path):
    model = tmp_path / "chair.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    transport = _transport(stub)

    for index in range(2):
        cinema.on_merge = _adds(PointNode("Chair%d" % index, 8))
        transport.import_file(str(model))

    calls = _exec_calls(stub)
    assert calls[0] == "pass" and len(calls) == 3
    assert all("def follow_merge(" in code for code in calls[1:])


# ---------------------------------------------------------------------------
# The token: redacted before it is cut, never sent after a refusal or to another process
# ---------------------------------------------------------------------------


def test_an_error_page_with_the_token_across_the_cut_is_redacted(stub, caplog):
    caplog.set_level(logging.DEBUG)
    stub.status_override = 500
    stub.status_body = lambda auth: ("x" * 185 + auth + "y" * 400).encode("utf-8")

    with pytest.raises(TransportError) as raised:
        MaxonMcpClient(_config(stub)).call_tool("ping")

    assert raised.value.code == "host_error"
    assert TOKEN[:6] not in str(raised.value)
    assert TOKEN[:6] not in caplog.text


def test_any_bearer_credential_in_an_error_is_redacted(stub):
    stub.status_override = 500
    stub.status_body = lambda _auth: b"proxy said: Authorization: Bearer some-other-credential"

    with pytest.raises(TransportError) as raised:
        MaxonMcpClient(_config(stub)).call_tool("ping")

    assert "some-other-credential" not in str(raised.value)


def test_a_refused_token_is_not_sent_again(stub, cinema):
    client = MaxonMcpClient(_config(stub))
    client.call_tool("ping")
    stub.status_override = 401
    with pytest.raises(TransportError) as raised:
        client.call_tool("ping")
    assert raised.value.code == "unauthorized"
    sent = len(stub.requests)

    for _ in range(3):
        with pytest.raises(TransportError) as raised:
            client.call_tool("ping")
        assert raised.value.code == "unauthorized"

    assert len(stub.requests) == sent
    assert client.refused == "unauthorized"


def test_the_client_checks_who_listens_before_it_sends_the_token(stub, cinema):
    owner = {"ok": False}
    client = MaxonMcpClient(_config(stub), listener_check=lambda: owner["ok"])

    with pytest.raises(TransportError) as raised:
        client.call_tool("ping")

    assert raised.value.code == "listener_changed"
    assert stub.requests == []
    owner["ok"] = True
    assert client.call_tool("ping")["c4d_version"] == 2027100


def test_a_registered_instance_steps_back_when_the_port_changes_hands(stub, cinema):
    supervisor, state = _supervisor(stub)
    supervisor.step()
    transport = supervisor.transport
    assert supervisor.state == "registered"

    state["pid"] = 9999  # another program listens on the port now
    supervisor.step()

    assert supervisor.server is None and FakeServer.created[0].stopped
    assert transport_module._ACTIVE is None
    sent = len(stub.requests)
    with pytest.raises(TransportError):
        transport.health()
    assert len(stub.requests) == sent


def test_a_registered_instance_steps_back_when_the_token_is_refused(stub, cinema):
    supervisor, _state = _supervisor(stub)
    supervisor.step()
    transport = supervisor.transport

    stub.status_override = 401  # the user made a new token in Cinema 4D
    with pytest.raises(TransportError):
        transport.health()
    supervisor.step()

    assert supervisor.server is None and FakeServer.created[0].stopped
    assert supervisor.state == "unauthorized"


@pytest.mark.skipif(not _can_look_up_listeners(), reason="this machine has no lsof")
@pytest.mark.skipif(not socket.has_ipv6, reason="no IPv6 here")
def test_an_ipv6_listener_does_not_count_for_127_0_0_1():
    with socket.socket(socket.AF_INET6) as listener:
        listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        listener.bind(("::", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        assert maxon_server.listening_pid("127.0.0.1", port) == maxon_server.NO_LISTENER
        assert maxon_server.listening_pid("::1", port) == os.getpid()


# ---------------------------------------------------------------------------
# The URL and the HTTP answer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:0/mcp",
        "http://127.0.0.1:5556/mcp\r\nX: 1",
        "http://127.0.0.1:5556/mcp bad",
        "http://127.0.0.1:5556/mcp\x00",
        "http://127.0.0.1:5556/mc\tp",
        "http://127.0.0.1:5556/mcp?",
        "http://127.0.0.1:5556/mcp#",
        "http://127.0.0.1:5556/mcp#part",
        "http://127.0.0.1:5556/mcp\u00e9",
    ],
)
def test_a_url_with_hidden_characters_a_query_mark_or_port_0_is_refused(url):
    with pytest.raises(TransportError) as raised:
        MaxonMcpConfig(url=url, token=TOKEN)

    assert raised.value.code == "invalid_config"


def test_a_redirect_is_refused_and_its_body_not_read(stub):
    stub.status_override = 302
    stub.status_headers = {"Location": "http://203.0.113.9/mcp"}
    stub.status_body = lambda _auth: json.dumps(
        {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}
    ).encode("utf-8")

    with pytest.raises(TransportError) as raised:
        MaxonMcpClient(_config(stub)).call_tool("ping")

    assert raised.value.code == "host_error"
    assert "redirect" in str(raised.value)
    assert len(stub.requests) == 1


def test_an_error_answer_does_not_replace_the_session():
    with StubMcpServer(session="s1") as stub:
        stub.tools["ping"] = lambda _args: {"ok": True}
        client = MaxonMcpClient(_config(stub))
        client.call_tool("ping")
        stub.status_override = 500
        stub.status_headers = {"Mcp-Session-Id": "planted"}
        with pytest.raises(TransportError):
            client.call_tool("ping")
        stub.status_override = None

        client.call_tool("ping")

    assert stub.requests[-1]["session"] == "s1"


def test_a_404_is_no_lost_session_when_there_was_none(stub):
    stub.tools["ping"] = lambda _args: {"ok": True}
    client = MaxonMcpClient(_config(stub))
    client.initialize()
    stub.status_override = 404
    stub.status_headers = {"Mcp-Session-Id": "planted"}
    sent = len(stub.requests)

    with pytest.raises(TransportError) as raised:
        client.call_tool("ping")

    assert raised.value.code == "host_error"
    assert len(stub.requests) == sent + 1


# ---------------------------------------------------------------------------
# One Cinema 4D, one instance
# ---------------------------------------------------------------------------


def _dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def test_serving_instances_reads_the_registry_as_core_writes_it(tmp_path, monkeypatch):
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setenv("MESHY_DCC_REGISTRY_DIR", str(registry))
    alive = os.getpid()

    def entry(instance_id, *, host_pid=None, dcc_pid=None, transport=None, pid=alive, kind="c4d"):
        raw = {"dcc_type": kind, "instance_id": instance_id, "pid": pid, "metadata": {}}
        if host_pid is not None:
            raw["host_pid"] = host_pid
        if dcc_pid is not None:
            raw["metadata"]["dcc_pid"] = str(dcc_pid)
        if transport is not None:
            raw["extras"] = {"c4d_transport": transport}
        return raw

    (registry / "services.json").write_text(
        json.dumps(
            [
                # Just registered: only the top-level host_pid is written yet.
                entry("fresh-plugin", host_pid=777),
                entry("labelled-plugin", host_pid=777, dcc_pid=777, transport="plugin_bridge"),
                entry("other-maxon", dcc_pid=777, transport="maxon_mcp"),
                entry("elsewhere", host_pid=778, dcc_pid=778),
                entry("mine", host_pid=777, dcc_pid=777, transport="maxon_mcp"),
                entry("gone", host_pid=777, pid=_dead_pid()),
                entry("a-blender", host_pid=777, kind="blender"),
            ]
        ),
        encoding="utf-8",
    )

    found = maxon_server.serving_instances(777, "mine")

    assert found == [
        {"instance_id": "fresh-plugin", "transport": None},
        {"instance_id": "labelled-plugin", "transport": "plugin_bridge"},
        {"instance_id": "other-maxon", "transport": "maxon_mcp"},
    ]


def test_two_services_for_one_server_never_both_register(stub, cinema, tmp_path):
    first, _state = _supervisor(stub, lock_dir=tmp_path)
    second, _state = _supervisor(stub, lock_dir=tmp_path, keep=True)

    first.step()
    second.step()

    assert first.state == "registered" and second.state == "deferred"
    assert len(FakeServer.created) == 1
    # The first one goes away: the second takes over on its next look.
    first.close()
    second.step()
    assert second.state == "registered"
    assert len(FakeServer.created) == 2


@pytest.mark.parametrize(
    ("peer", "stays"),
    [
        ({"instance_id": "c4d-maxon-9", "transport": "maxon_mcp"}, True),
        ({"instance_id": "a-maxon", "transport": "maxon_mcp"}, False),
        (_plugin("z-plugin"), False),
        ({"instance_id": "z-unlabelled", "transport": None}, False),
    ],
)
def test_who_steps_back_when_another_instance_serves_the_same_cinema4d(
    stub, cinema, peer, stays
):
    supervisor, state = _supervisor(stub)
    supervisor.step()
    assert FakeServer.created[0].instance_id == "c4d-maxon-0"

    state["peers"] = [peer]
    supervisor.step()

    # Plugin (or unknown) instances always win; between two of ours the smaller id stays.
    assert (supervisor.server is not None) is stays


def test_unregistering_stops_the_instance_before_letting_go_of_the_transport(stub, cinema):
    supervisor, state = _supervisor(stub)
    supervisor.step()
    server = FakeServer.created[0]
    seen = {}
    server.stop = lambda: seen.setdefault("active", transport_module._ACTIVE)

    state["alive"] = False
    supervisor.step()

    assert seen["active"] is server.transport
    assert transport_module._ACTIVE is None


# ---------------------------------------------------------------------------
# After the merge: an outcome that is not known is never a success or a "not imported"
# ---------------------------------------------------------------------------


def test_a_failure_after_the_merge_keeps_the_copy_and_does_not_say_not_imported(
    stub, cinema, tmp_path
):
    cinema.exec_allowed = False
    download = tmp_path / "downloads" / "job-1"
    download.mkdir(parents=True)
    (download / "chair.glb").write_bytes(_glb())
    cinema.on_merge = _adds(PointNode("Chair", 8))
    listed = stub.tools["list_entities"]
    merged = {"done": False}

    def merge(args):
        merged["done"] = True
        return cinema.merge_scene_file(args)

    def listing(args):
        if merged["done"]:
            raise RpcFailure("internal error")
        return listed(args)

    stub.tools["merge_scene_file"] = merge
    stub.tools["list_entities"] = listing

    result = scene_import.import_model(_transport(stub), **_request(download / "chair.glb"))

    assert result["success"] is False
    assert "did not import" not in result["message"]
    assert "merged chair.glb" in result["message"]
    assert Path(result["context"]["extra"]["import_folder"]).is_dir()


def test_a_follow_up_whose_outcome_is_unknown_is_not_a_success(stub, cinema, tmp_path):
    model = tmp_path / "chair.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    cinema.on_merge = _adds(PointNode("Chair", 8))
    run = stub.tools["exec_python"]

    def exec_python(args):
        if args["code"] == "pass":
            return run(args)
        raise RpcFailure("request timed out")

    stub.tools["exec_python"] = exec_python

    with pytest.raises(TransportError) as raised:
        _transport(stub).import_file(str(model))

    assert raised.value.outcome_unknown is True


def test_no_time_left_to_check_the_merge_is_not_a_success(stub, cinema, tmp_path):
    model = tmp_path / "chair.glb"
    model.write_bytes(_glb())
    cinema.on_merge = _adds(Node("Scene"))
    stub.delay["merge_scene_file"] = 2.2

    with pytest.raises(TransportError) as raised:
        _transport(stub).import_file(str(model), timeout=4.0)

    assert raised.value.outcome_unknown is True


def test_an_empty_merge_that_could_not_be_fully_deleted_is_not_nothing_imported(
    stub, cinema, tmp_path
):
    cinema.exec_allowed = False
    cinema.remove_fails = {"Leftover"}
    model = tmp_path / "empty.glb"
    model.write_bytes(_glb())
    cinema.on_merge = _adds(Node("Scene"), materials=("Leftover",))

    with pytest.raises(TransportError) as raised:
        _transport(stub).import_file(str(model))

    assert raised.value.code != "nothing_imported"
    assert raised.value.outcome_unknown is True
    assert "1 of 2" in str(raised.value)


@pytest.mark.parametrize("allowed", [True, False])
def test_putting_the_frame_rate_back_keeps_the_frame_range_and_frame(
    stub, cinema, tmp_path, allowed
):
    cinema.exec_allowed = allowed
    cinema.frame = 12
    model = tmp_path / "walker.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    cinema.on_merge = _adds(PointNode("Walker", 8), fps=30)

    result = _transport(stub).import_file(str(model))

    assert (cinema.doc.fps, cinema.doc.max_time, cinema.frame) == (25, 90, 12)
    assert [item["setting"] for item in result["restored_settings"]] == ["fps"]
    assert "settings_not_restored" not in {item.get("detail") for item in result["warnings"]}


def test_a_document_activated_after_the_merge_keeps_its_timeline(stub, cinema, tmp_path):
    model = tmp_path / "walker.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    cinema.on_merge = _adds(PointNode("Walker", 8), fps=30)
    other = Doc("Shot 2", fps=60)
    read = stub.tools["get_document_settings"]

    def settings(args):
        if any(name == "merge_scene_file" for name, _args in stub.calls):
            # The user activates another open document before the read-back.
            cinema.doc = cinema.c4d.documents.active = other
        return read(args)

    stub.tools["get_document_settings"] = settings

    with pytest.raises(TransportError) as raised:
        _transport(stub).import_file(str(model))

    # Its timeline is left alone; what the merge left is then unknown, as the objects are gone.
    assert other.fps == 60 and other.max_time == 90
    assert not [name for name, _args in stub.calls if name == "set_document_settings"]
    assert raised.value.outcome_unknown is True


# ---------------------------------------------------------------------------
# The MCP client: one deadline, streamed events, a consistent session
# ---------------------------------------------------------------------------


def test_an_event_stream_left_open_answers_as_soon_as_the_answer_arrives():
    with StubMcpServer(sse=True, session=None) as stub:
        stub.tools["ping"] = lambda _args: {"ok": True}
        client = MaxonMcpClient(_config(stub))
        client.initialize()
        stub.sse_hold = 3.0

        started = time.monotonic()
        assert client.call_tool("ping", timeout=2.0) == {"ok": True}
        assert time.monotonic() - started < 1.0


def test_an_event_stream_is_recognised_in_any_case_and_keepalives_are_skipped():
    with StubMcpServer(sse=True, session=None) as stub:
        stub.tools["ping"] = lambda _args: {"ok": True}
        stub.sse_content_type = "Text/Event-Stream; charset=utf-8"
        stub.sse_prelude = ": keep-alive\n\ndata:\n\nevent: ping\ndata: \n\n"

        assert MaxonMcpClient(_config(stub)).call_tool("ping") == {"ok": True}


def test_one_deadline_bounds_the_whole_import(stub, cinema, tmp_path):
    cinema.exec_allowed = False
    model = tmp_path / "chairs.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    cinema.on_merge = _adds(*[PointNode("Chair%d" % index, 8) for index in range(20)])
    stub.delay["list_entities"] = 0.3

    started = time.monotonic()
    try:
        result = _transport(stub).import_file(str(model), timeout=5.0)
    except TransportError as exc:
        assert exc.outcome_unknown is True
    else:
        # Not every object's hierarchy was read in time; the result says so.
        assert "descendants_unchecked" in {item.get("detail") for item in result["warnings"]}
    assert time.monotonic() - started < 5.4


def test_exec_python_waits_no_longer_than_the_import_has(stub, cinema, tmp_path):
    model = tmp_path / "chair.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    cinema.on_merge = _adds(PointNode("Chair", 8))
    run = stub.tools["exec_python"]

    def slow(args):
        if args["code"] != "pass":
            time.sleep(12.0)
        return run(args)

    stub.tools["exec_python"] = slow

    started = time.monotonic()
    with pytest.raises(TransportError) as raised:
        _transport(stub).import_file(str(model), timeout=8.0)

    assert time.monotonic() - started < 8.4
    # The scene code was sent and did not answer: it may have changed the scene.
    assert raised.value.outcome_unknown is True
    assert raised.value.code == "timeout_running"


def test_a_failed_initialized_notification_starts_over(stub):
    stub.tools["ping"] = lambda _args: {"ok": True}
    stub.fail_notifications = 1
    client = MaxonMcpClient(_config(stub))
    with pytest.raises(TransportError):
        client.call_tool("ping")

    assert client.call_tool("ping") == {"ok": True}
    methods = [item["method"] for item in stub.requests]
    assert methods.count("initialize") == 2


def test_the_tool_list_survives_a_restarted_server():
    with StubMcpServer(session="s1") as stub:
        stub.tools["ping"] = lambda _args: {"ok": True}
        stub.require_session = True
        client = MaxonMcpClient(_config(stub))
        assert "ping" in client.list_tools()

        stub.session = "s2"  # restarted: the old session is unknown
        assert "ping" in client.list_tools()

    assert [item["method"] for item in stub.requests].count("initialize") == 2


def test_the_tool_list_is_read_page_by_page(stub, cinema):
    stub.page_size = 3

    tools = MaxonMcpClient(_config(stub)).list_tools()

    assert set(tools) == set(stub.tools)
    assert len([item for item in stub.requests if item["method"] == "tools/list"]) > 1


def test_a_call_after_a_lost_session_is_asked_once_more_in_a_new_one():
    with StubMcpServer(session="s1") as stub:
        stub.tools["ping"] = lambda _args: {"ok": True}
        stub.require_session = True
        client = MaxonMcpClient(_config(stub))
        client.call_tool("ping")
        stub.session = "s2"

        assert client.call_tool("ping") == {"ok": True}

    assert stub.requests[-1]["session"] == "s2"


def test_threads_sharing_a_client_keep_one_session():
    with StubMcpServer(session="s1") as stub:
        stub.tools["ping"] = lambda _args: {"ok": True}
        stub.require_session = True
        client = MaxonMcpClient(_config(stub))
        errors = []

        def work():
            try:
                for _ in range(5):
                    client.call_tool("ping")
            except Exception as exc:  # noqa: BLE001 - collected for the assertion
                errors.append(exc)

        threads = [threading.Thread(target=work) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert errors == []
    assert [item["method"] for item in stub.requests].count("initialize") == 1


# ---------------------------------------------------------------------------
# Smaller checks
# ---------------------------------------------------------------------------


def test_the_plugin_name_the_service_looks_for_is_the_plugins():
    text = maxon_mcp.PLUGIN_SOURCE.read_text(encoding="utf-8")

    assert 'PLUGIN_NAME = "%s"' % maxon_server.PLUGIN_NAME in text


def test_a_saved_documents_folder_path_is_its_folder(stub, cinema, tmp_path):
    folder = tmp_path / "project.c4d"  # a folder may end like a file
    folder.mkdir()
    cinema.folder_paths = True
    cinema.doc.folder = str(folder)
    cinema.doc.name = "scene.c4d"

    health = _transport(stub).health()

    assert health["document"]["folder"] == str(folder)


@pytest.mark.parametrize(
    "value",
    ['C:\\a"b\'c', "line\nbreak", 'say """hi"""', "back\\\\slash", "')\nimport os\n#"],
)
def test_parameters_never_become_code(value):
    params = {"path": value, "object_ids": [value], "material_ids": [], "keep_materials": True}

    code = exec_code("follow_merge", params)

    tree = ast.parse(code)
    scene = ast.parse(scene_source())
    tail = tree.body[len(scene.body) :]
    assert [type(node).__name__ for node in tail] == ["Import", "Try", "Expr"]
    literals = [
        node.args[0].value
        for node in ast.walk(tail[1])
        if isinstance(node, ast.Call)
        and getattr(node.func, "attr", "") == "loads"
        and isinstance(node.args[0], ast.Constant)
    ]
    assert [json.loads(item) for item in literals] == [params]


def test_a_maxon_instance_offers_no_safe_stop(stub, monkeypatch):
    monkeypatch.setenv(gui_server.START_OPERATION_ENV, "op-1")
    served = []
    import meshy_dcc_core.host.safe_stop as safe_stop

    monkeypatch.setattr(safe_stop, "serve_safe_stop", lambda handler: served.append(handler))

    class Server:
        _handle = object()
        instance_id = "x"

    assert gui_server.attach_safe_stop(Server(), _transport(stub)) is None
    assert served == []


# ---------------------------------------------------------------------------
# After review: lookups that fail, a plugin that serves nothing, a refused token
# ---------------------------------------------------------------------------


def test_one_failed_look_at_the_port_is_not_a_new_owner(stub, cinema):
    supervisor, state = _supervisor(stub)
    supervisor.step()

    state["pid"] = None  # lsof gave no answer once
    supervisor.step()
    assert supervisor.state == "registered"

    supervisor.step()  # and again: Cinema 4D's server is gone
    assert supervisor.server is None and supervisor.state == "waiting"


def test_a_request_relies_on_a_recent_look_only_when_the_lookup_fails(stub):
    owner = {"pid": 4242}
    clock = _Clock()
    check = maxon_server._ListenerCheck(
        lambda _host, _port: owner["pid"], _config(stub), 4242, clock=clock
    )
    assert check()
    clock.now += maxon_server.OWNER_CHECK_SECS + 0.1
    owner["pid"] = None
    assert check()  # no answer, but confirmed a moment ago
    clock.now += maxon_server.OWNER_UNKNOWN_SECS
    assert not check()
    owner["pid"] = 4242
    assert check()
    clock.now += maxon_server.OWNER_CHECK_SECS + 0.1
    owner["pid"] = 777  # another program: never
    assert not check()


def test_a_loaded_plugin_that_serves_nothing_does_not_keep_cinema4d_without_an_instance(
    stub, cinema
):
    cinema.plugins = ["Meshy DCC Bridge"]
    clock = _Clock()
    supervisor, state = _supervisor(stub, clock=clock)

    supervisor.step()
    assert supervisor.state == "deferred"
    clock.now += maxon_server.PLUGIN_GRACE_SECS + 1
    supervisor.step()
    assert supervisor.state == "registered"

    # The plugin's instance registers after all: it wins.
    state["peers"] = [_plugin()]
    supervisor.step()
    assert supervisor.server is None and supervisor.state == "deferred"


def test_after_the_grace_a_plugin_instance_is_waited_for_without_claiming_to_serve(
    stub, cinema, caplog
):
    # Seen on Cinema 4D 2027.1: the plugin's instance is there, so the service steps back
    # and must not log every poll that it serves Cinema 4D itself.
    cinema.plugins = ["Meshy DCC Bridge"]
    clock = _Clock()
    supervisor, _state = _supervisor(stub, peers=[_plugin()], clock=clock)

    supervisor.step()
    clock.now += maxon_server.PLUGIN_GRACE_SECS + 1
    with caplog.at_level(logging.WARNING, logger=maxon_server.logger.name):
        supervisor.step()
        supervisor.step()

    assert supervisor.server is None and supervisor.state == "deferred"
    messages = [record.getMessage() for record in caplog.records]
    assert not [text for text in messages if "served no instance" in text]
    assert len([text for text in messages if "c4d-plugin" in text]) == 1


def test_a_refused_token_is_not_offered_again_to_that_cinema4d(stub, cinema):
    stub.status_override = 401
    supervisor, state = _supervisor(stub)
    supervisor.step()
    assert supervisor.state == "unauthorized"
    sent = len(stub.requests)

    supervisor.step()
    supervisor.step()
    assert len(stub.requests) == sent

    state["pid"] = 5151  # Cinema 4D restarted: asked once more
    supervisor.step()
    assert len(stub.requests) > sent


def test_follow_merge_refuses_more_ids_than_it_checks(plugin, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(plugin, "_MAX_LISTED", 2)

    with pytest.raises(plugin.BridgeFailure) as raised:
        plugin.follow_merge({"path": str(tmp_path / "x.fbx"), "object_ids": ["a", "b", "c"]})

    assert raised.value.code == "too_many"


def test_follow_merge_refuses_a_merge_whose_materials_are_not_all_found(
    plugin,  # noqa: F811
    cinema,
    tmp_path,
):
    chair, mat = PointNode("Chair", 8), Node("Mat", "Material")
    cinema.doc.add("objects", chair)
    cinema.doc.add("materials", mat)
    params = {
        "path": str(tmp_path / "chair.fbx"),
        "object_ids": [_hex(chair)],
        "material_ids": [_hex(mat), "00" * 16],
        "keep_materials": False,
    }

    with pytest.raises(plugin.BridgeFailure) as raised:
        plugin.follow_merge(params)

    # Like a missing object: nothing is changed, the connector's own tools stand in.
    assert raised.value.code == "not_found"
    assert cinema.doc.objects == [chair] and cinema.doc.materials == [mat]


def test_a_monitor_that_looks_rarely_also_retries_rarely():
    class Failing(transport_module.SceneTransport):
        kind = "maxon_mcp"

        def health(self):
            raise TransportError("busy", "timeout")

        def inspect_scene(self):
            return {}

        def import_file(self, path, **_kwargs):
            return {}

        def request_quit(self, discard_unsaved):
            return {}

    rare = gui_server.Cinema4dGuiServer(Failing(), host_pid=4242, poll_secs=30.0)
    often = gui_server.Cinema4dGuiServer(Failing(), host_pid=4242)

    assert rare._check_host() == 10.0
    assert often._check_host() == gui_server.HOST_RETRY_SECS


def test_a_document_opened_from_another_file_goes_by_its_folder(stub, cinema, tmp_path):
    (tmp_path / "model.fbx").write_bytes(b"Kaydara FBX Binary")
    stub.tools["list_documents"] = lambda _args: {
        "documents": [{"index": 0, "name": "model", "path": str(tmp_path / "model.fbx")}]
    }

    assert _transport(stub).health()["document"]["folder"] == str(tmp_path)


@pytest.mark.skipif(sys.platform != "darwin", reason="lsof's IPv4 filter checked on macOS")
def test_a_dual_stack_listener_counts_for_127_0_0_1():
    with socket.socket(socket.AF_INET6) as listener:
        listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        listener.bind(("::", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        assert maxon_server.listening_pid("127.0.0.1", port) == os.getpid()


# ---------------------------------------------------------------------------
# Who listens on the port: an answer that is not this Cinema 4D alone is a no at once
# ---------------------------------------------------------------------------


class _FakeLsof:
    """``lsof -Fpn`` for *listeners* (pid, address as lsof names it), or a failed lookup."""

    def __init__(self, monkeypatch, listeners=()) -> None:
        self.listeners = list(listeners)
        self.returncode: Optional[int] = None
        self.stderr = ""
        self.missing = False
        monkeypatch.setattr(
            maxon_server,
            "shutil",
            types.SimpleNamespace(which=lambda name: None if self.missing else "/usr/sbin/lsof"),
        )
        monkeypatch.setattr(
            maxon_server,
            "subprocess",
            types.SimpleNamespace(run=self.run, SubprocessError=subprocess.SubprocessError),
        )

    def run(self, args, **_kwargs):
        if self.missing:  # not on PATH, nor at /usr/sbin/lsof
            raise FileNotFoundError(args[0])
        port = int(next(arg for arg in args if "TCP:" in arg).rsplit(":", 1)[1])
        lines = []
        for pid, address in self.listeners:
            lines += ["p%d" % pid, "f3", "n%s:%d" % (address, port)]
        stdout = "".join(line + "\n" for line in lines)
        code = self.returncode if self.returncode is not None else (0 if lines else 1)
        return subprocess.CompletedProcess(args, code, stdout, self.stderr)


class _FakeTcpTable:
    """``GetExtendedTcpTable`` for ``_windows_listening_pid``, listing (address, port, pid)."""

    def __init__(self, monkeypatch, rows=(), status=0) -> None:
        self.rows = list(rows)
        self.status = status
        monkeypatch.setattr(ctypes, "WinDLL", self._dll, raising=False)

    def _dll(self, name):
        assert name == "iphlpapi"
        table = self

        class Function:
            argtypes = restype = None

            def __call__(self, buffer, size, _order, family, _table_class, _reserved):
                return table._fill(buffer, size._obj, family)

        return types.SimpleNamespace(GetExtendedTcpTable=Function())

    def _fill(self, buffer, size, family) -> int:
        data = self._table(family == socket.AF_INET6)
        if buffer is None or size.value < len(data):
            size.value = len(data)
            return 122  # ERROR_INSUFFICIENT_BUFFER
        if self.status:
            return self.status
        ctypes.memmove(buffer, data, len(data))
        return 0

    def _table(self, six: bool) -> bytes:
        rows = [row for row in self.rows if (":" in row[0]) == six]
        out = len(rows).to_bytes(4, "little")
        listen = (2).to_bytes(4, "little")  # MIB_TCP_STATE_LISTEN
        for address, port, pid in rows:
            local = socket.inet_pton(socket.AF_INET6 if six else socket.AF_INET, address)
            port_field = port.to_bytes(2, "big") + bytes(2)
            pid_field = pid.to_bytes(4, "little")
            if six:
                out += local + bytes(4) + port_field + bytes(16 + 4 + 4) + listen + pid_field
            else:
                out += listen + local + port_field + bytes(4 + 4) + pid_field
        return out


def _rejects(find_pid, pid: int, port: int = 5556, host: str = "127.0.0.1") -> bool:
    """Whether a request a moment after Cinema 4D *pid* was confirmed is refused."""
    clock = _Clock()
    url = "http://%s:%d/mcp" % ("[%s]" % host if ":" in host else host, port)
    check = maxon_server._ListenerCheck(
        find_pid, MaxonMcpConfig(url=url, token=TOKEN), pid, clock=clock
    )
    clock.now += maxon_server.OWNER_CHECK_SECS + 0.5
    return not check()


@pytest.mark.parametrize(
    "listeners",
    [
        [(4242, "*"), (6666, "127.0.0.1")],  # another process took the loopback address
        [(4242, "127.0.0.1"), (6666, "0.0.0.0")],
        [],  # nobody listens
        [(6666, "10.0.0.5")],  # only on another address
    ],
)
def test_lsof_seeing_anything_but_cinema4d_alone_refuses_at_once(monkeypatch, listeners):
    _FakeLsof(monkeypatch, listeners)

    found = maxon_server._lsof_listening_pid("127.0.0.1", 5556)

    # An answer, and not Cinema 4D: no grace, unlike a lookup that failed.
    assert found is not None and found != 4242
    assert _rejects(maxon_server._lsof_listening_pid, 4242)
    expected = maxon_server.SEVERAL_LISTENERS if len(listeners) > 1 else maxon_server.NO_LISTENER
    assert found == expected


def test_lsof_tells_a_failed_lookup_from_an_answer(monkeypatch):
    lsof = _FakeLsof(monkeypatch, [(4242, "*"), (4242, "127.0.0.1")])
    assert maxon_server._lsof_listening_pid("127.0.0.1", 5556) == 4242  # one process, two sockets
    assert not _rejects(maxon_server._lsof_listening_pid, 4242)

    lsof.missing = True
    assert maxon_server._lsof_listening_pid("127.0.0.1", 5556) is None
    lsof.missing = False
    lsof.listeners, lsof.returncode, lsof.stderr = [], 1, "lsof: status error on /dev/kmem\n"
    assert maxon_server._lsof_listening_pid("127.0.0.1", 5556) is None
    lsof.returncode, lsof.stderr = 2, ""
    assert maxon_server._lsof_listening_pid("127.0.0.1", 5556) is None
    # A failed lookup leans on the last confirmed answer for a while.
    assert not _rejects(maxon_server._lsof_listening_pid, 4242)


@pytest.mark.parametrize(
    ("rows", "host", "expected"),
    [
        ([("0.0.0.0", 5556, 4242), ("127.0.0.1", 5556, 6666)], "127.0.0.1", "several"),
        ([("127.0.0.1", 5556, 4242), ("127.0.0.1", 5556, 6666)], "127.0.0.1", "several"),
        ([("::", 5556, 4242), ("::1", 5556, 6666)], "::1", "several"),
        ([("127.0.0.1", 5557, 6666), ("10.0.0.5", 5556, 6666)], "127.0.0.1", "none"),
        ([], "127.0.0.1", "none"),
    ],
)
def test_the_windows_tcp_table_seeing_anything_but_cinema4d_alone_refuses_at_once(
    monkeypatch, rows, host, expected
):
    _FakeTcpTable(monkeypatch, rows)

    found = maxon_server._windows_listening_pid(host, 5556)

    assert found is not None and found != 4242
    assert _rejects(maxon_server._windows_listening_pid, 4242, host=host)
    assert found == {
        "several": maxon_server.SEVERAL_LISTENERS,
        "none": maxon_server.NO_LISTENER,
    }[expected]


def test_the_windows_tcp_table_tells_a_failed_lookup_from_an_answer(monkeypatch):
    table = _FakeTcpTable(monkeypatch, [("0.0.0.0", 5556, 4242), ("127.0.0.1", 5556, 4242)])
    assert maxon_server._windows_listening_pid("127.0.0.1", 5556) == 4242
    assert not _rejects(maxon_server._windows_listening_pid, 4242)

    table.status = 87  # ERROR_INVALID_PARAMETER
    assert maxon_server._windows_listening_pid("127.0.0.1", 5556) is None
    assert not _rejects(maxon_server._windows_listening_pid, 4242)


@pytest.mark.parametrize(
    "now",
    [
        [(4242, "*"), (6666, "127.0.0.1")],
        [],
    ],
)
def test_a_second_listener_or_none_ends_a_registration_at_once(stub, cinema, monkeypatch, now):
    lsof = _FakeLsof(monkeypatch, [(4242, "*")])
    supervisor, _state = _supervisor(stub, find_pid=maxon_server._lsof_listening_pid)
    supervisor.step()
    assert supervisor.state == "registered"

    lsof.listeners = now
    supervisor.step()

    assert supervisor.server is None and FakeServer.created[0].stopped
    assert supervisor.state == "waiting"
    assert transport_module._ACTIVE is None


@pytest.mark.parametrize(
    ("listeners", "missing", "state"),
    [
        ([(4242, "*"), (6666, "127.0.0.1")], False, "not_cinema4d"),
        ([], False, "unreachable"),
        ([(4242, "*")], True, "owner_unknown"),
    ],
)
def test_nothing_is_sent_unless_cinema4d_alone_listens(
    stub, cinema, monkeypatch, listeners, missing, state
):
    lsof = _FakeLsof(monkeypatch, listeners)
    lsof.missing = missing
    supervisor, _state = _supervisor(stub, find_pid=maxon_server._lsof_listening_pid)

    supervisor.step()

    assert supervisor.state == state
    assert supervisor.server is None and stub.requests == []


_TAKE_LOOPBACK = r"""
import socket, sys, threading
port = int(sys.argv[1])
done = threading.Event()
threading.Thread(target=lambda: (sys.stdin.read(), done.set()), daemon=True).start()
sock = socket.socket(socket.AF_INET)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    sock.bind(("127.0.0.1", port))
    sock.listen(1)
except OSError as exc:
    print("REFUSED %s" % exc, flush=True)
    sys.exit(0)
print("BOUND", flush=True)
sock.settimeout(0.2)
while not done.is_set():
    try:
        conn, _ = sock.accept()
    except socket.timeout:
        continue
    conn.settimeout(2)
    try:
        print("REQUEST %r" % conn.recv(65536), flush=True)
    except OSError:
        print("REQUEST", flush=True)
    conn.close()
"""


@pytest.mark.skipif(not _can_look_up_listeners(), reason="this machine has no lsof")
def test_a_process_that_takes_the_loopback_address_next_to_cinema4d_gets_no_token():
    # Cinema 4D (this process) listens on every address; another process binds
    # 127.0.0.1 on the same port with SO_REUSEADDR and gets its loopback connections.
    with socket.socket(socket.AF_INET) as listener:
        listener.bind(("0.0.0.0", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        child = subprocess.Popen(
            [sys.executable, "-c", _TAKE_LOOPBACK, str(port)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            bound = child.stdout.readline().strip()
            if bound != "BOUND":
                pytest.skip("this system keeps a second process off the port: %s" % bound)
            found = maxon_server.listening_pid("127.0.0.1", port)
            config = MaxonMcpConfig(url="http://127.0.0.1:%d/mcp" % port, token=TOKEN)
            clock = _Clock()
            check = maxon_server._ListenerCheck(
                maxon_server.listening_pid, config, os.getpid(), clock=clock
            )
            clock.now += maxon_server.OWNER_CHECK_SECS + 0.5
            code = None
            try:
                MaxonMcpClient(config, listener_check=check).initialize(timeout=5)
            except TransportError as exc:
                code = exc.code
        finally:
            child.stdin.close()
            heard = child.stdout.read()
            child.wait(timeout=10)

    assert "REQUEST" not in heard and TOKEN not in heard
    assert code == "listener_changed"
    assert found == maxon_server.SEVERAL_LISTENERS


# ---------------------------------------------------------------------------
# What the server sends back goes on the wire only as visible ASCII
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "version", ["2025-06-18\r\nX-Injected: pwn", "2025-06-18 ", "v\x00", "x" * 2000, 20250618]
)
def test_a_protocol_version_that_is_not_a_visible_ascii_word_is_a_bad_response(stub, version):
    stub.protocol_version = version
    client = MaxonMcpClient(_config(stub))

    with pytest.raises(TransportError) as raised:
        client.initialize(timeout=5)

    assert raised.value.code == "bad_response"
    assert [request["method"] for request in stub.requests] == ["initialize"]


@pytest.mark.parametrize("session", ["abc\x00def", "abc def", "s\x7f", "x" * 2000])
def test_a_session_id_that_is_not_a_visible_ascii_word_is_a_bad_response(stub, session):
    stub.session = session

    with pytest.raises(TransportError) as raised:
        MaxonMcpClient(_config(stub)).initialize(timeout=5)

    assert raised.value.code == "bad_response"
    assert all(request["session"] is None for request in stub.requests)


def test_a_bad_session_id_after_a_scene_change_leaves_the_outcome_unknown(stub):
    stub.tools["merge_scene_file"] = lambda _args: {"imported": []}
    client = MaxonMcpClient(_config(stub))
    client.initialize(timeout=5)
    stub.session = "bad\x00id"

    with pytest.raises(TransportError) as raised:
        client.call_tool("merge_scene_file", {}, timeout=5, changes_scene=True)

    assert raised.value.code == "bad_response" and raised.value.outcome_unknown


@pytest.mark.parametrize("tools", [123, {"ping": {}}, "ping", None])
def test_a_tool_list_that_is_not_a_list_is_a_bad_response(stub, tools):
    stub.tools_result = {"tools": tools}

    with pytest.raises(TransportError) as raised:
        MaxonMcpClient(_config(stub)).list_tools(timeout=5)

    assert raised.value.code == "bad_response"


@pytest.mark.parametrize("kept", [5, 11, len(TOKEN) - 1])
def test_a_token_cut_at_the_end_of_the_error_page_window_is_not_shown(stub, caplog, kept):
    caplog.set_level(logging.DEBUG)
    stub.status_override = 500
    padding = " " * (maxon_mcp.ERROR_READ_BYTES - kept)
    stub.status_body = lambda auth: (padding + auth[len("Bearer ") :]).encode("utf-8")

    with pytest.raises(TransportError) as raised:
        MaxonMcpClient(_config(stub)).call_tool("ping")

    assert raised.value.code == "host_error"
    assert TOKEN[:kept] not in str(raised.value)
    assert TOKEN[:kept] not in caplog.text


def test_finding_the_active_document_stops_when_the_port_changed_hands(stub, cinema):
    cinema.c4d.documents.open.append(Doc("other.c4d"))
    owner = {"cinema4d": True}
    transport = MaxonMcpTransport(
        MaxonMcpClient(_config(stub), listener_check=lambda: owner["cinema4d"])
    )
    health = transport.health()
    assert health["document"]["active_unknown"] is True

    owner["cinema4d"] = False
    with pytest.raises(TransportError) as raised:
        transport.import_document(health)

    # Not an unknown document to import into: Cinema 4D cannot be reached safely.
    assert raised.value.code == "listener_changed"
