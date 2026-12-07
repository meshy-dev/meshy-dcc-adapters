"""Scene import through the real executor path, plus the capability declaration."""

from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from meshy_dcc_3dsmax import _executor

SKILL_DIR = Path(__file__).resolve().parents[1] / "src" / "meshy_dcc_3dsmax" / "skills" / "3dsmax-import-to-scene"
SCRIPT = str(SKILL_DIR / "action_import_to_scene.py")


class _Node:
    def __init__(self, name: str, handle: int) -> None:
        self.name = name
        self.handle = handle
        self.pos = self.rotation = self.scale = self.material = self.parent = None


class _Interval:
    def __init__(self, start, end) -> None:
        self.start = start
        self.end = end


class _Runtime:
    """Just enough of pymxs.runtime for the FBX/OBJ import path."""

    def __init__(self, new_nodes, importer_sets_rate=None) -> None:
        self.objects = [_Node("existing_root", 1)]
        self.frameRate = 30.0
        self.animationRange = _Interval(0, 100)
        self.FBXIMP = "FBXIMP"
        self.OBJIMP = "OBJIMP"
        self.fbx_params = {}
        self.imported = []
        self._new_nodes = new_nodes
        self._importer_sets_rate = importer_sets_rate

    def Name(self, value):  # noqa: N802 - pymxs naming.
        return "#" + value

    def Interval(self, start, end):  # noqa: N802 - pymxs naming.
        return _Interval(start, end)

    def FbxImporterSetParam(self, key, value):  # noqa: N802 - pymxs naming.
        self.fbx_params[key] = value
        return True

    def getNodeByName(self, name):  # noqa: N802 - pymxs naming.
        return next((node for node in self.objects if node.name == name), None)

    def importFile(self, path, *_args, **_kwargs):  # noqa: N802 - pymxs naming.
        self.imported.append(path)
        if self._importer_sets_rate is not None:
            self.frameRate = self._importer_sets_rate
            self.animationRange = _Interval(0, 48)
        self.objects.extend(self._new_nodes)
        return True


@pytest.fixture
def runtime_factory(monkeypatch):
    def factory(new_nodes, **kwargs):
        runtime = _Runtime(new_nodes, **kwargs)
        monkeypatch.setitem(sys.modules, "pymxs", types.SimpleNamespace(runtime=runtime))
        return runtime

    return factory


def _standard_request(local_path: str, fmt: str) -> dict:
    """An ImportToSceneRequest as a caller builds it from a downloaded file."""
    return {
        "descriptor": {
            "asset_id": "Stone Golem",
            "variants": [{"local_path": local_path, "format": fmt, "preferred": True}],
            "extra": {"display_name": "Stone Golem", "textures": {"base_color": local_path}},
        },
        "material_mode": "as_authored",
        "extra": {"animation": True},
    }


def _model(tmp_path, suffix: str) -> str:
    path = tmp_path / ("golem" + suffix)
    path.write_bytes(b"model")
    return str(path)


def test_tool_schema_accepts_the_standard_request():
    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]

    # In a child process: other tests check that jsonschema is never imported here.
    check = "import jsonschema, json, sys; jsonschema.validate(json.loads(sys.argv[1]), json.loads(sys.argv[2]))"
    request, schema = json.dumps(_standard_request("C:/a.fbx", "fbx")), json.dumps(tool["input_schema"])
    subprocess.run([sys.executable, "-c", check, request, schema], check=True)


@pytest.mark.parametrize("suffix", [".fbx", ".obj"])
def test_standard_request_imports_through_the_executor(tmp_path, runtime_factory, suffix):
    runtime = runtime_factory([_Node("Golem", 7)])
    path = _model(tmp_path, suffix)

    result = _executor.run_skill_script(SCRIPT, _standard_request(path, suffix[1:]))

    assert result["success"] is True, result
    assert result["data"]["imported_nodes"] == ["Golem"]
    assert runtime.imported == [path]


def test_an_import_that_adds_nothing_is_a_failure(tmp_path, runtime_factory):
    runtime_factory([])

    result = _executor.run_skill_script(SCRIPT, _standard_request(_model(tmp_path, ".fbx"), "fbx"))

    assert result["success"] is False
    assert result["data"]["imported_nodes"] == []


def test_fbx_import_keeps_the_scene_timeline(tmp_path, runtime_factory):
    runtime = runtime_factory([_Node("Golem", 7)], importer_sets_rate=24.0)

    result = _executor.run_skill_script(SCRIPT, _standard_request(_model(tmp_path, ".fbx"), "fbx"))

    assert result["success"] is True, result
    assert runtime.frameRate == 30.0
    assert (runtime.animationRange.start, runtime.animationRange.end) == (0, 100)
    assert any("frame rate" in w["message"] for w in result["data"]["warnings"])
    assert not any("left it there" in w["message"] for w in result["data"]["warnings"])


def test_scene_timeline_is_restored_when_the_importer_raises(tmp_path, runtime_factory, monkeypatch):
    runtime = runtime_factory([_Node("Golem", 7)])

    def importer_changes_rate_then_fails(*_args, **_kwargs):
        runtime.frameRate = 24.0
        runtime.animationRange = _Interval(0, 48)
        raise RuntimeError("unreadable file")

    monkeypatch.setattr(runtime, "importFile", importer_changes_rate_then_fails)

    result = _executor.run_skill_script(SCRIPT, _standard_request(_model(tmp_path, ".fbx"), "fbx"))

    assert result["success"] is False
    assert runtime.frameRate == 30.0
    assert (runtime.animationRange.start, runtime.animationRange.end) == (0, 100)


def test_fbx_import_adopts_the_file_timeline_only_when_asked(tmp_path, runtime_factory, monkeypatch):
    from meshy_dcc_3dsmax import _fbx_time

    runtime = runtime_factory([_Node("Golem", 7)])
    seen = {}

    def fake_apply(rt, path, options):
        seen["mode"] = options.get("timeline_mode")
        return {"mode": options.get("timeline_mode"), "applied": False, "warnings": []}

    monkeypatch.setattr(_fbx_time, "apply_source_timeline", fake_apply)
    monkeypatch.setattr("meshy_dcc_3dsmax._geometry_io.apply_source_timeline", fake_apply)
    request = _standard_request(_model(tmp_path, ".fbx"), "fbx")

    _executor.run_skill_script(SCRIPT, request)
    assert seen["mode"] == "off"

    request["extra"]["timeline_mode"] = "source"
    _executor.run_skill_script(SCRIPT, request)
    assert seen["mode"] == "source"
    assert runtime.imported


def test_skip_existing_reports_the_nodes_already_in_the_scene(tmp_path, runtime_factory):
    runtime = runtime_factory([_Node("Golem", 7)])
    runtime.objects.append(_Node("Stone Golem", 3))
    request = dict(_standard_request(_model(tmp_path, ".fbx"), "fbx"), skip_existing=True)

    result = _executor.run_skill_script(SCRIPT, request)

    assert result["success"] is True, result
    assert result["data"]["imported_nodes"] == ["Stone Golem"]
    assert result["data"]["extra"]["skipped"] is True
    assert runtime.imported == []


# ── capability declaration ─────────────────────────────────────────────────


def test_scene_import_declaration():
    from meshy_dcc_3dsmax._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCENE_IMPORT_CAPABILITY == {
        "version": 1,
        "skill": "3dsmax-import-to-scene",
        "tool": "3dsmax_import_to_scene__import_to_scene",
        "formats": ["fbx", "obj"],
        "accepts_animation": True,
        "max_file_size_mb": 1024,
        "supports_project_open_options": False,
    }


def test_declared_tool_is_the_skill_tool():
    from meshy_dcc_3dsmax._scene_import_capability import SCENE_IMPORT_CAPABILITY

    tool = yaml.safe_load((SKILL_DIR / "tools.yaml").read_text(encoding="utf-8"))["tools"][0]["name"]
    assert SKILL_DIR.name == SCENE_IMPORT_CAPABILITY["skill"]
    assert SCENE_IMPORT_CAPABILITY["tool"] == "{}__{}".format(SKILL_DIR.name.replace("-", "_"), tool)


def test_publishing_keeps_other_capabilities():
    from meshy_dcc_3dsmax._scene_import_capability import SCENE_IMPORT_CAPABILITY, publish_scene_import

    handle = MagicMock()
    published = publish_scene_import(handle, {"timeline": {"version": 1}})

    expected = {"timeline": {"version": 1}, "scene_import": SCENE_IMPORT_CAPABILITY}
    handle.update_gateway_extras.assert_called_once_with({"capabilities": expected})
    assert published == expected


@pytest.mark.parametrize("handle", [object(), MagicMock(**{"update_gateway_extras.side_effect": RuntimeError("x")})])
def test_publishing_never_raises(handle):
    from meshy_dcc_3dsmax._scene_import_capability import publish_scene_import

    assert "scene_import" in publish_scene_import(handle, None)


def test_server_start_declares_scene_import_right_away(monkeypatch):
    from meshy_dcc_core.server_base import DccServerBase

    from meshy_dcc_3dsmax.server import MaxMcpServer

    handle = MagicMock()
    monkeypatch.setattr(DccServerBase, "start", lambda self, **_kw: handle)
    server = MaxMcpServer(port=0)
    server._gateway_capabilities = {"timeline": {"version": 1}}

    server.start()

    (extras,), _ = handle.update_gateway_extras.call_args
    assert extras["capabilities"]["timeline"] == {"version": 1}
    assert extras["capabilities"]["scene_import"]["tool"] == "3dsmax_import_to_scene__import_to_scene"
