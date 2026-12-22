"""Scene import contract: roblox_scene__import_model, the older tool and the declaration."""

from __future__ import annotations

import importlib.util
import json
import math
import struct
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from jsonschema import Draft202012Validator
from meshy_dcc_core.bridge import BridgeConnectionError, BridgeRpcError, BridgeTimeoutError
from PIL import Image
from test_meshy_import import make_glb

from meshy_dcc_roblox import model_import

SKILLS = Path(__file__).parents[1] / "src" / "meshy_dcc_roblox" / "skills"
SCENE = SKILLS / "roblox-scene"
LEGACY = SKILLS / "meshy-roblox"


class FakeStudio:
    """The plugin's answers: a Workspace with some children and the import handlers."""

    def __init__(self, children=("Baseplate",), mesh_parts=1, truncated=False):
        self.children = list(children)
        self.mesh_parts = mesh_parts
        self.truncated = truncated
        self.calls = []

    def __call__(self, method, params):
        self.calls.append((method, params))
        if method == "get_scene_tree":
            nodes = [
                {"path": f"Workspace/{name}", "name": name, "class": "Model"}
                for name in self.children
            ]
            return {"root": "Workspace", "nodes": nodes, "truncated": self.truncated}
        if method == "meshy.import_finish":
            meta = params["meta"]
            if meta["name"] in self.children:
                raise RuntimeError(
                    f"Workspace already has a child named {meta['name']}; pick another name"
                )
            self.children.append(meta["name"])
            parts = [
                {"path": f"{meta['parent']}/{meta['name']}", "vertices": 4, "triangles": 2}
            ] * self.mesh_parts
            return {
                "path": f"{meta['parent']}/{meta['name']}",
                "class": "Model",
                "mesh_parts": parts,
                "persistent": bool(meta["publish"]),
            }
        return {}

    def methods(self):
        return [method for method, _ in self.calls]

    def finish_meta(self):
        return next(
            params["meta"] for method, params in self.calls if method == "meshy.import_finish"
        )


@pytest.fixture
def studio(monkeypatch):
    fake = FakeStudio()
    monkeypatch.setattr(model_import, "call_host", fake)
    return fake


def _tool(skill: Path):
    spec = importlib.util.spec_from_file_location(
        f"roblox_import_{skill.name}", skill / "scripts" / "import_model.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main


def _request(path: Path, fmt: str = "glb", **overrides):
    request = {
        "descriptor": {
            "asset_id": "Stone Golem",
            "variants": [{"local_path": str(path), "format": fmt, "preferred": True}],
            "extra": {"display_name": "Stone Golem"},
        },
        "material_mode": "as_authored",
        "extra": {},
    }
    request.update(overrides)
    return request


def _schema():
    tools = yaml.safe_load((SCENE / "tools.yaml").read_text(encoding="utf-8"))["tools"]
    return next(tool for tool in tools if tool["name"] == "import_model")


# ── the standard request ─────────────────────────────────────────────────────


def test_tool_schema_accepts_the_standard_request_and_the_older_path(tmp_path):
    validator = Draft202012Validator(_schema()["input_schema"])

    assert validator.is_valid(_request(tmp_path / "golem.glb"))
    assert validator.is_valid(
        {"path": str(tmp_path / "golem.glb"), "name": "Golem", "position": [0, 5, 0]}
    )
    assert _schema()["execution"] == "sync"


def test_standard_request_builds_the_model_and_reports_its_path(tmp_path, studio):
    model = make_glb(tmp_path / "golem.glb")

    result = _tool(SCENE)(**_request(model))

    assert result["success"] is True, result
    context = result["context"]
    assert context["success"] is True
    assert context["imported_nodes"] == ["Workspace/Stone Golem"]
    assert all(set(warning) == {"code", "message"} for warning in context["warnings"])
    # The model lives in this Studio session; the result says so.
    assert [warning["code"] for warning in context["warnings"]] == ["unsupported_feature"]
    assert context["warnings"][0]["message"] == model_import.SESSION_ONLY_WARNING
    assert "not saved with the place (.rbxl)" in model_import.SESSION_ONLY_WARNING
    meta = studio.finish_meta()
    assert (meta["name"], meta["parent"], meta["publish"]) == ("Stone Golem", "Workspace", False)
    # Only the scene tree is read and the import handlers run: nothing place-wide is set.
    assert set(studio.methods()) == {
        "get_scene_tree",
        "meshy.import_begin",
        "meshy.import_data",
        "meshy.import_finish",
    }


def test_the_file_is_not_needed_once_the_model_is_built(tmp_path, studio):
    model = make_glb(tmp_path / "golem.glb")

    result = _tool(SCENE)(**_request(model))
    model.unlink()

    # Every byte went to Studio before the import finished: nothing refers to the file.
    assert result["success"] is True
    assert str(tmp_path) not in str(studio.finish_meta())
    assert not any(str(tmp_path) in node for node in result["context"]["imported_nodes"])


def test_a_taken_name_gets_a_number(tmp_path, studio):
    studio.children += ["Stone Golem", "Stone Golem_2"]
    model = make_glb(tmp_path / "golem.glb")

    result = _tool(SCENE)(**_request(model))

    assert result["context"]["imported_nodes"] == ["Workspace/Stone Golem_3"]


def test_a_workspace_too_large_to_list_still_gets_a_free_name(tmp_path, studio):
    studio.truncated = True
    model = make_glb(tmp_path / "golem.glb")

    node = _tool(SCENE)(**_request(model))["context"]["imported_nodes"][0]

    assert (
        node.startswith("Workspace/Stone Golem_") and len(node) == len("Workspace/Stone Golem_") + 4
    )


def test_an_import_that_builds_no_mesh_part_is_a_failure(tmp_path, studio):
    studio.mesh_parts = 0
    model = make_glb(tmp_path / "golem.glb")

    result = _tool(SCENE)(**_request(model))

    assert result["error"] == "nothing_imported"
    assert result["success"] is False
    assert result["context"]["success"] is False
    assert result["context"]["imported_nodes"] == []
    assert "built no MeshPart" in result["context"]["error_message"]
    # The empty model is taken out again.
    assert ("delete_instance", {"path": "Workspace/Stone Golem"}) in studio.calls


@pytest.mark.parametrize(
    "error",
    [
        BridgeTimeoutError("Method 'meshy.import_finish' timed out after 120s."),
        BridgeConnectionError("The plugin disconnected."),
    ],
)
def test_a_lost_answer_to_the_build_is_an_unknown_outcome(tmp_path, monkeypatch, error):
    studio = FakeStudio()

    def lost(method, params):
        studio(method, params)
        if method == "meshy.import_finish":
            raise error
        return {}

    monkeypatch.setattr(model_import, "call_host", lost)
    model = make_glb(tmp_path / "golem.glb")

    result = _tool(SCENE)(**_request(model))

    assert (result["success"], result["error"]) == (False, "outcome_unknown")
    message = result["context"]["error_message"]
    assert "Workspace/Stone Golem" in message and "read Workspace back" in message


@pytest.mark.parametrize(
    "error, method",
    [
        (BridgeRpcError(-32000, "Studio refused the mesh"), "meshy.import_finish"),
        (BridgeTimeoutError("Method 'meshy.import_begin' timed out."), "meshy.import_begin"),
        (
            BridgeConnectionError("No DCC plugin is connected.", outcome="not_dispatched"),
            "meshy.import_finish",
        ),
    ],
)
def test_a_confirmed_or_early_bridge_failure_is_an_import_failure(
    tmp_path, monkeypatch, error, method
):
    def failing(name, params):
        if name == method:
            raise error
        return FakeStudio()(name, params)

    monkeypatch.setattr(model_import, "call_host", failing)
    model = make_glb(tmp_path / "golem.glb")

    result = _tool(SCENE)(**_request(model))

    assert (result["success"], result["error"]) == (False, "import_failed")


def test_a_plugin_error_is_a_failure_with_an_error_message(tmp_path, monkeypatch):
    def broken(method, params):
        if method == "meshy.import_finish":
            raise RuntimeError(
                "Studio has no memory left for an editable mesh /Users/alice/private.fbx"
            )
        return FakeStudio()(method, params)

    monkeypatch.setattr(model_import, "call_host", broken)
    model = make_glb(tmp_path / "golem.glb")

    result = _tool(SCENE)(**_request(model))

    assert result["_meta"] == {"dcc.error": {"type": "RuntimeError"}}
    assert (result["success"], result["error"]) == (False, "import_failed")
    assert "no memory left" in result["context"]["error_message"]


def test_an_unreadable_glb_is_a_failure_with_an_error_message(tmp_path, studio):
    model = make_glb(tmp_path / "golem.glb", extensions=["KHR_draco_mesh_compression"])

    result = _tool(SCENE)(**_request(model))

    assert (result["success"], result["error"]) == (False, "import_failed")
    assert "uncompressed" in result["context"]["error_message"]
    assert "meshy.import_finish" not in studio.methods()


def test_a_glb_cut_short_reports_the_error_class_without_the_file(tmp_path, studio):
    model = tmp_path / "golem.glb"
    model.write_bytes(b"glTF\x02\x00\x00\x00")

    result = _tool(SCENE)(**_request(model))

    assert (result["success"], result["error"]) == (False, "import_failed")
    # The class itself is struct.error, in lower case.
    assert result["_meta"] == {"dcc.error": {"type": "StructError"}}
    assert "meshy.import_finish" not in studio.methods()


def test_a_lower_case_exception_class_of_another_module_is_left_out():
    alice = type("alice", (Exception,), {})

    result = model_import._failed("failed", "import_failed", exc=alice())

    assert "dcc.error" not in (result.get("_meta") or {})


def test_placement_translate_is_the_origin_in_studs(tmp_path, studio):
    model = make_glb(tmp_path / "golem.glb")

    result = _tool(SCENE)(
        **_request(model, placement={"translate": [1, 2, 3], "rotate": [0, 90, 0]})
    )

    assert studio.finish_meta()["position"] == [1.0, 2.0, 3.0]
    assert "placement rotate was ignored" in result["context"]["warnings"][0]["message"]


@pytest.mark.parametrize("mode", ["default_gray", "skip"])
def test_material_modes_without_authored_materials_leave_textures_out(tmp_path, studio, mode):
    model = make_glb(tmp_path / "golem.glb", image=Image.new("RGBA", (4, 4), (255, 0, 0, 255)))

    assert _tool(SCENE)(**_request(model, material_mode=mode))["success"] is True

    assert studio.finish_meta()["textures"] == {}
    staged = {params["key"] for method, params in studio.calls if method == "meshy.import_data"}
    assert not any(key.startswith("t.") for key in staged)


def test_textures_left_out_on_purpose_are_not_reported_missing(tmp_path, studio, monkeypatch):
    model = make_glb(tmp_path / "golem.glb", image=Image.new("RGBA", (4, 4), (255, 0, 0, 255)))
    # Without Pillow the textures cannot be decoded; that only matters when they are used.
    monkeypatch.setitem(sys.modules, "PIL", None)

    skipped = _tool(SCENE)(**_request(model, material_mode="skip"))
    authored = _tool(SCENE)(**_request(model))

    assert "missing_textures" not in [w["code"] for w in skipped["context"]["warnings"]]
    assert "missing_textures" in [w["code"] for w in authored["context"]["warnings"]]


def _two_materials(path: Path) -> Path:
    """The GLB with its primitive repeated under a second material."""
    data = path.read_bytes()
    (length,) = struct.unpack_from("<I", data, 12)
    document = json.loads(data[20 : 20 + length])
    primitive = document["meshes"][0]["primitives"][0]
    document["meshes"][0]["primitives"].append({**primitive, "material": 1})
    document["materials"].append({"pbrMetallicRoughness": {}})
    payload = json.dumps(document).encode("utf-8")
    payload += b" " * (-len(payload) % 4)
    body = struct.pack("<II", len(payload), 0x4E4F534A) + payload + data[20 + length :]
    path.write_bytes(struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body)
    return path


@pytest.mark.parametrize("mode", ["default_gray", "skip"])
def test_material_modes_without_textures_never_decode_them(tmp_path, studio, monkeypatch, mode):
    from meshy_dcc_roblox import meshy_import

    def decode(*_args, **_kwargs):
        raise AssertionError("the textures were decoded")

    monkeypatch.setattr(meshy_import, "_textures", decode)
    image = Image.new("RGBA", (4, 4), (255, 0, 0, 255))
    model = _two_materials(make_glb(tmp_path / "golem.glb", image=image))

    result = _tool(SCENE)(**_request(model, material_mode=mode))

    assert result["success"] is True, result
    context = result["context"]
    assert context["extra"]["source"]["textures"] == []
    # Which material the textures come from does not matter when none are used.
    assert "material_fallback" not in [w["code"] for w in context["warnings"]]


def test_several_materials_are_reported_when_the_textures_are_used(tmp_path, studio):
    image = Image.new("RGBA", (4, 4), (255, 0, 0, 255))
    model = _two_materials(make_glb(tmp_path / "golem.glb", image=image))

    result = _tool(SCENE)(**_request(model))

    assert result["success"] is True, result
    assert "material_fallback" in [w["code"] for w in result["context"]["warnings"]]


@pytest.mark.parametrize(
    "translate",
    [
        [True, 0, 0],
        [0, False, 1],
        [math.nan, 0, 0],
        [0, math.inf, 0],
        [0, 0, -math.inf],
        [1, 2],
        "1,2,3",
    ],
)
def test_a_translate_that_is_not_three_finite_numbers_is_not_applied(tmp_path, studio, translate):
    model = make_glb(tmp_path / "golem.glb")

    result = _tool(SCENE)(**_request(model, placement={"translate": translate}))

    assert result["success"] is True, result
    assert "position" not in studio.finish_meta()
    messages = [w["message"] for w in result["context"]["warnings"]]
    assert any("placement translate was ignored" in message for message in messages)


@pytest.mark.parametrize("extra", [[], "", False, 0])
def test_an_extra_that_is_not_an_object_is_refused(tmp_path, studio, extra):
    result = _tool(SCENE)(**_request(make_glb(tmp_path / "golem.glb"), extra=extra))

    assert (result["success"], result["error"]) == (False, "invalid_arguments")
    assert studio.calls == []


def test_the_older_arguments_carry_no_schema_default():
    # A client that fills in schema defaults must still be able to send a standard request.
    properties = _schema()["input_schema"]["properties"]
    assert not any("default" in properties[key] for key in model_import.LEGACY_KEYS)


def test_authored_materials_keep_the_glb_textures(tmp_path, studio):
    model = make_glb(tmp_path / "golem.glb", image=Image.new("RGBA", (4, 4), (255, 0, 0, 255)))

    assert _tool(SCENE)(**_request(model))["success"] is True

    assert set(studio.finish_meta()["textures"]) == {"color", "normal", "roughness", "metalness"}


def test_options_studio_cannot_apply_are_reported(tmp_path, studio):
    model = make_glb(tmp_path / "golem.glb")
    request = _request(
        model, target_collection="Props", skip_existing=True, extra={"animation": True}
    )
    request["descriptor"]["extra"]["textures"] = {"base_color": str(tmp_path / "base.png")}

    result = _tool(SCENE)(**request)

    codes = [warning["code"] for warning in result["context"]["warnings"]]
    assert codes == ["unsupported_feature"] * 3 + ["animation_stripped", "unsupported_feature"]


def test_the_glb_readers_notes_become_coded_warnings():
    assert model_import._warning(
        "The GLB has several materials; textures come from the first one."
    ).code == ("material_fallback")
    assert model_import._warning("Textures were skipped: bad").code == "missing_textures"
    assert (
        model_import._warning("mesh 0: a non-triangle primitive was skipped").code
        == "degenerate_geometry_skipped"
    )


def test_a_format_studio_cannot_import_fails_with_an_error_message(tmp_path, studio):
    fbx = tmp_path / "golem.fbx"
    fbx.write_bytes(b"fbx")

    result = _tool(SCENE)(**_request(fbx, "fbx"))

    assert (result["success"], result["error"]) == (False, "unsupported_format")
    assert result["context"]["error_message"] == "Roblox Studio imports glb, not fbx"
    assert studio.calls == []


def test_mixing_the_standard_request_with_path_is_refused(tmp_path, studio):
    model = make_glb(tmp_path / "golem.glb")

    result = _tool(SCENE)(path=str(model), publish=True, **_request(model))

    assert (result["success"], result["error"]) == (False, "invalid_arguments")
    assert studio.calls == []


@pytest.mark.parametrize("descriptor", [None, {"variants": []}, {"asset_id": "x", "variants": []}])
def test_an_invalid_descriptor_is_refused(descriptor, studio):
    result = _tool(SCENE)(descriptor=descriptor, extra={})

    assert (result["success"], result["error"]) == (False, "invalid_descriptor")
    assert result["context"]["error_message"]


# ── the older arguments and the older tool name ──────────────────────────────


@pytest.mark.parametrize("skill", [SCENE, LEGACY], ids=["roblox-scene", "meshy-roblox"])
def test_the_older_path_arguments_still_build_the_model(tmp_path, studio, skill):
    model = make_glb(tmp_path / "golem.glb")

    result = _tool(skill)(path=str(model), name="Golem", position=[0, 5, 0])

    assert result["success"] is True, result
    context = result["context"]
    assert context["path"] == "Workspace/Golem"
    assert context["imported_nodes"] == ["Workspace/Golem"]
    assert context["source"]["triangles"] == 2
    # The older result keeps the reader's notes as text in warnings.
    assert context["warnings"] == []
    assert context["import_warnings"] == [
        {"code": "unsupported_feature", "message": model_import.SESSION_ONLY_WARNING}
    ]
    meta = studio.finish_meta()
    assert (meta["name"], meta["position"], meta["publish"]) == ("Golem", [0, 5, 0], False)
    assert "get_scene_tree" not in studio.methods()


def test_a_published_model_carries_no_session_only_warning(tmp_path, studio):
    model = make_glb(tmp_path / "golem.glb")

    result = _tool(SCENE)(path=str(model), name="Golem", publish=True)

    assert result["success"] is True
    assert result["context"]["persistent"] is True
    assert result["context"]["import_warnings"] == []


def test_the_older_call_keeps_the_readers_notes_as_text(tmp_path, studio, monkeypatch):
    real_prepare = model_import.prepare

    def noted(*args, **kwargs):
        payload = real_prepare(*args, **kwargs)
        payload["warnings"].append("mesh 0: a non-triangle primitive was skipped")
        return payload

    monkeypatch.setattr(model_import, "prepare", noted)
    model = make_glb(tmp_path / "golem.glb")

    context = _tool(LEGACY)(path=str(model), name="Golem")["context"]

    assert context["warnings"] == ["mesh 0: a non-triangle primitive was skipped"]
    assert context["import_warnings"][0]["code"] == "degenerate_geometry_skipped"


def test_a_call_without_path_or_descriptor_is_refused(studio):
    result = _tool(SCENE)(name="Golem")

    assert (result["success"], result["error"]) == (False, "invalid_arguments")
    assert "meshy.import_finish" not in studio.methods()


def test_the_older_call_still_refuses_a_taken_name(tmp_path, studio):
    model = make_glb(tmp_path / "golem.glb")

    result = _tool(LEGACY)(path=str(model), name="Baseplate")

    assert result["success"] is False
    assert "already has a child named Baseplate" in result["message"]


# ── capability declaration ───────────────────────────────────────────────────


def test_scene_import_declaration():
    from meshy_dcc_roblox._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCENE_IMPORT_CAPABILITY == {
        "version": 1,
        "skill": "roblox-scene",
        "tool": "roblox_scene__import_model",
        "formats": ["glb"],
        "accepts_animation": False,
        "max_file_size_mb": 512,
        "supports_project_open_options": False,
    }


def test_declared_tool_is_the_skill_tool():
    from meshy_dcc_roblox._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCENE.name == SCENE_IMPORT_CAPABILITY["skill"]
    assert SCENE_IMPORT_CAPABILITY["tool"] == "{}__{}".format(
        SCENE.name.replace("-", "_"), _schema()["name"]
    )


def test_publishing_keeps_other_capabilities():
    from meshy_dcc_roblox._scene_import_capability import (
        SCENE_IMPORT_CAPABILITY,
        publish_scene_import,
    )

    handle = MagicMock()
    published = publish_scene_import(handle, {"timeline": {"version": 1}})

    expected = {"timeline": {"version": 1}, "scene_import": SCENE_IMPORT_CAPABILITY}
    handle.update_gateway_extras.assert_called_once_with({"capabilities": expected})
    assert published == expected


@pytest.mark.parametrize(
    "handle", [object(), MagicMock(**{"update_gateway_extras.side_effect": RuntimeError("x")})]
)
def test_publishing_never_raises(handle):
    from meshy_dcc_roblox._scene_import_capability import publish_scene_import

    assert "scene_import" in publish_scene_import(handle, None)


def test_server_start_declares_scene_import_right_away(monkeypatch):
    from meshy_dcc_core.server_base import DccServerBase

    from meshy_dcc_roblox import _safe_stop
    from meshy_dcc_roblox import server as server_module

    handle = MagicMock()
    monkeypatch.setattr(DccServerBase, "start", lambda self, **_kw: handle)
    monkeypatch.setattr(_safe_stop, "attach_safe_stop", lambda server: None)
    monkeypatch.setattr(server_module, "start_bridge", lambda *args, **kwargs: None)
    monkeypatch.setattr(server_module, "stop_bridge", lambda: None)
    server = server_module.RobloxDccServer(port=0)
    server._gateway_capabilities = {"timeline": {"version": 1}}
    try:
        assert server.start() is handle
    finally:
        server._host_driver.stop()

    (extras,), _ = handle.update_gateway_extras.call_args
    assert extras["capabilities"]["timeline"] == {"version": 1}
    assert extras["capabilities"]["scene_import"]["tool"] == "roblox_scene__import_model"
