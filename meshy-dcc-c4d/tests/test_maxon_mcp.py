"""Cinema 4D's own MCP server as the way in (``gui/maxon_mcp.py``, ``gui/maxon_server.py``).

Contract-level only: ``maxon_stub.StubMcpServer`` speaks MCP over loopback the
way Cinema 4D 2027.1's server was seen to, and its tools work on the fake
``c4d`` module of ``test_gui_plugin``. ``exec_python`` runs the code the
connector sends against that fake. None of this is Cinema 4D's behaviour.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import socket
import traceback
from pathlib import Path
from typing import Any, Optional

import pytest
from maxon_stub import TOKEN, RpcFailure, StubMcpServer, ToolFailure
from meshy_dcc_core.asset_import import ImportToSceneResult
from test_gui_plugin import Doc, Node, PointNode, c4d  # noqa: F401 - c4d is a fixture
from test_gui_scene_import import _glb, _request

from meshy_dcc_c4d import server as cli
from meshy_dcc_c4d.gui import maxon_server, scene_import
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
        }

    def list_documents(self, _args):
        documents = self.c4d.documents.open
        return {
            "documents": [
                {
                    "index": index,
                    "name": doc.name,
                    "path": str(Path(doc.folder) / doc.name) if doc.folder else "",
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
        if "fps" in args:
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
    assert result["warnings"] == []
    assert result["undo_step"] is True
    assert transport.describe()["exec_python"] == "allowed"
    assert len(cinema.exec_runs) == 1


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


def test_exec_python_allowed_later_is_used_without_restarting(stub, cinema, tmp_path):
    model = tmp_path / "chair.fbx"
    model.write_bytes(b"Kaydara FBX Binary")
    transport = _transport(stub)
    cinema.exec_allowed = False
    cinema.on_merge = _adds(PointNode("First", 8))
    transport.import_file(str(model))
    assert transport.describe()["exec_python"] == "off"

    cinema.exec_allowed = True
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

    result = _transport(stub).import_file(str(model), materials=False)

    assert [item["name"] for item in result["objects"]] == ["Chair"]
    assert "follow_up_failed" in {item.get("detail") for item in result["warnings"]}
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
        seen.setdefault(name, kwargs["timeout"])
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


def _supervisor(stub, *, pid=4242, executable="C:/Maxon/Cinema 4D.exe", alive=True, peers=()):
    FakeServer.created = []
    state = {"alive": alive, "peers": list(peers)}
    supervisor = maxon_server.MaxonSupervisor(
        _config(stub),
        server_factory=FakeServer,
        find_pid=lambda _host, _port: pid,
        name_of=lambda _pid: executable,
        is_alive=lambda _pid: state["alive"],
        peers=lambda _pid, own: [item for item in state["peers"] if item != own],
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
    supervisor, state = _supervisor(stub, peers=["c4d-plugin"])

    supervisor.step()
    assert supervisor.state == "deferred" and FakeServer.created == []

    state["peers"] = []
    supervisor.step()
    assert supervisor.state == "registered"
    # The plugin's instance comes up later: this one steps back.
    state["peers"] = ["c4d-plugin"]
    supervisor.step()
    assert supervisor.state == "deferred"
    assert FakeServer.created[0].stopped
    assert supervisor.server is None


def test_nothing_is_registered_without_a_usable_server(stub, cinema):
    supervisor, _state = _supervisor(stub, pid=None)
    supervisor.step()
    assert supervisor.state == "unreachable"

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


def test_the_listening_process_is_found_on_this_machine():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        found = maxon_server.listening_pid("127.0.0.1", port)

    if found is None and os.name != "nt":
        pytest.skip("lsof is not available here")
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
