"""Scene import contract: sketchup_session__import_model and the declaration."""

from __future__ import annotations

import importlib.util
import json
import struct
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from jsonschema import Draft202012Validator

from meshy_dcc_sketchup import bridge as bridge_module
from meshy_dcc_sketchup import scene_import, skill_tools
from meshy_dcc_sketchup.write_contract import WriteVerificationError

SESSION = Path(__file__).parents[1] / "src" / "meshy_dcc_sketchup" / "skills" / "sketchup-session"
VERIFIED = {
    "verified": True,
    "tool": "meshy.import_model",
    "checks": [{"check": "imported_content_present"}],
}
# What meshy.import_model returns to name the model the import went into.
MODEL_REF = 7


def _glb(path: Path) -> Path:
    payload = json.dumps({"asset": {"version": "2.0"}}).encode("utf-8")
    payload += b" " * (-len(payload) % 4)
    body = struct.pack("<II", len(payload), 0x4E4F534A) + payload
    path.write_bytes(b"glTF" + struct.pack("<II", 2, 12 + len(body)) + body)
    return path


def _entity(name="", definition="Chair", persistent_id=41):
    return {
        "persistent_id": persistent_id,
        "type": "ComponentInstance",
        "name": name,
        "definition_name": definition,
    }


class FakeBridge:
    """Answers meshy.import_model like the Ruby command does after placing the definition."""

    def __init__(self, entities=None, error=None, **extra):
        self.calls = []
        self.entities = [_entity()] if entities is None else entities
        self.error = error
        self.extra = extra
        self.existing = []  # names of components already at the top of the model
        self.truncated = False
        self.rename_error = None
        self.counts = {"face_count": 12, "edge_count": 30}
        self.erase_error = None

    def call(self, method, **params):
        self.calls.append((method, params))
        if self.error is not None:
            raise self.error
        if method == "model.list_entities":
            listed = [{"type": "ComponentInstance", "name": name} for name in self.existing]
            listed += [dict(entity) for entity in self.entities]
            return {"entities": listed, "truncated": self.truncated, "scope": "root"}
        if method == "entity.rename":
            if self.rename_error is not None:
                raise self.rename_error
            return {
                "entity": {"persistent_id": params["entity_id"], "name": params["name"]},
                "verification": {
                    "verified": True,
                    "tool": method,
                    "checks": [{"check": "entity_name"}],
                },
            }
        if method == "entity.erase":
            if self.erase_error is not None:
                raise self.erase_error
            ids = list(params["entity_ids"])
            return {
                "erased_entity_ids": ids,
                "erased_count": len(ids),
                "verification": {"verified": True, "tool": method, "checks": [{"check": "absent"}]},
            }
        if method == "model.import":
            return {
                "path": params["path"],
                "imported": True,
                "verification": {**VERIFIED, "tool": method},
            }
        return {
            "path": params["path"],
            "import_route": "definition",
            "imported_entities": self.entities,
            "placed_definitions": [entity["definition_name"] for entity in self.entities],
            "unplaced_definitions": [],
            "readback": {"entities": self.entities, **self.counts, "complete": True},
            "model_ref": MODEL_REF,
            "verification": VERIFIED,
            **self.extra,
        }

    def status(self):
        return {"sketchup_version": "2027.0"}


@pytest.fixture
def bridge(monkeypatch):
    fake = FakeBridge()
    monkeypatch.setattr(skill_tools, "get_bridge", lambda: fake)
    monkeypatch.setattr(scene_import, "get_bridge", lambda: fake)
    return fake


def _main():
    spec = importlib.util.spec_from_file_location(
        "session_import_model", SESSION / "scripts" / "import_model.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main


def _request(path, **overrides):
    request = {
        "descriptor": {
            "asset_id": "Chair",
            "variants": [{"local_path": str(path), "format": "glb", "preferred": True}],
            "extra": {"display_name": "Chair"},
        },
        "material_mode": "as_authored",
        "extra": {},
    }
    request.update(overrides)
    return request


def _schema():
    manifest = yaml.safe_load((SESSION / "tools.yaml").read_text(encoding="utf-8"))
    return next(tool for tool in manifest["tools"] if tool["name"] == "import_model")


# ── the standard request ─────────────────────────────────────────────────────


def test_bridge_text_is_never_used_as_an_import_code(tmp_path, monkeypatch):
    error = bridge_module.BridgeError("refused", code="/Users/alice/private.glb")
    monkeypatch.setattr(scene_import, "get_bridge", lambda: FakeBridge(error=error))

    result = _main()(**_request(_glb(tmp_path / "chair.glb")))

    assert result["error"] == "import_failed"
    assert result["_meta"] == {"dcc.error": {"type": "BridgeError"}}


def test_tool_schema_accepts_the_standard_request_and_the_older_path(tmp_path):
    validator = Draft202012Validator(_schema()["input_schema"])

    assert validator.is_valid(_request(tmp_path / "chair.glb"))
    assert validator.is_valid(_request(tmp_path / "chair.glb", placement={"translate": [1, 2, 3]}))
    assert validator.is_valid({"path": str(tmp_path / "scene.dae"), "options": {}})


def test_the_import_runs_synchronously_so_the_caller_gets_the_result():
    tool = _schema()
    assert tool["execution"] == "sync"
    assert tool["annotations"]["deferred_hint"] is False


def test_standard_request_imports_places_and_reports_nodes(tmp_path, bridge):
    model = _glb(tmp_path / "chair.glb")

    result = _main()(**_request(model))

    assert result["success"] is True, result
    context = result["context"]
    assert context["success"] is True
    assert context["imported_nodes"] == ["Chair"]
    assert context["warnings"] == []
    assert context["verification"]["verified"] is True
    # Import and place, then name the placed component. Nothing model-wide
    # (units, scenes, animation settings) is touched.
    assert bridge.calls == [
        ("meshy.import_model", {"path": str(model.resolve()), "place": True}),
        ("model.list_entities", {"kind": "ComponentInstance", "limit": 500}),
        ("entity.rename", {"entity_id": 41, "name": "Chair", "model_ref": MODEL_REF}),
    ]


def test_placed_components_are_named_after_the_asset_with_a_number_when_taken(tmp_path, bridge):
    bridge.entities = [
        _entity(definition="chair.glb"),
        _entity(definition="chair.glb#1", persistent_id=42),
    ]
    bridge.existing = ["Chair", "Chair_3"]
    model = _glb(tmp_path / "chair.glb")
    request = _request(model)
    request["descriptor"]["extra"]["display_name"] = "Chair"

    nodes = _main()(**request)["context"]["imported_nodes"]

    assert nodes == ["Chair_2", "Chair_4"]


def test_a_model_too_large_to_list_gets_the_component_id_in_the_name(tmp_path, bridge):
    bridge.truncated = True
    model = _glb(tmp_path / "chair.glb")

    assert _main()(**_request(model))["context"]["imported_nodes"] == ["Chair_41"]


def test_imported_nodes_never_carry_a_file_path(tmp_path, bridge):
    bridge.entities = [_entity(name="", definition=""), _entity(name="Seat", persistent_id=42)]
    bridge.rename_error = bridge_module.BridgeError("entity is locked", code="locked")
    model = _glb(tmp_path / "chair.glb")

    context = _main()(**_request(model))["context"]

    # Naming failed, so the nodes keep what SketchUp gave them, and say so.
    assert context["success"] is True
    assert context["imported_nodes"] == ["ComponentInstance 41", "Seat"]
    assert not any(str(tmp_path) in node for node in context["imported_nodes"])
    assert [w["code"] for w in context["warnings"]] == ["unknown", "unknown"]


def test_an_import_that_places_nothing_is_a_failure(tmp_path, bridge):
    bridge.entities = []
    model = _glb(tmp_path / "chair.glb")

    result = _main()(**_request(model))

    assert result["error"] == "nothing_imported"
    assert result["success"] is False
    assert result["context"]["success"] is False
    assert result["context"]["imported_nodes"] == []
    assert "placed nothing" in result["context"]["error_message"]
    assert "stay in the model" in result["context"]["error_message"]


def test_an_import_that_places_empty_components_is_a_failure_and_removes_them(tmp_path, bridge):
    bridge.entities = [_entity(), _entity(persistent_id=42)]
    bridge.counts = {"face_count": 0, "edge_count": 0}
    model = _glb(tmp_path / "chair.glb")

    result = _main()(**_request(model))

    assert (result["success"], result["error"]) == (False, "nothing_imported")
    assert result["context"]["imported_nodes"] == []
    assert "no faces or edges" in result["context"]["error_message"]
    assert ("entity.erase", {"entity_ids": [41, 42], "model_ref": MODEL_REF}) in bridge.calls
    assert "entity.rename" not in [method for method, _ in bridge.calls]


def test_the_rename_and_the_cleanup_name_the_model_the_import_went_into(tmp_path, bridge):
    # SketchUp refuses them while another model window is focused, so an entity
    # there with the same persistent id is never renamed or erased.
    model = _glb(tmp_path / "chair.glb")
    named = _main()(**_request(model))
    bridge.counts = {"face_count": 0, "edge_count": 0}
    _main()(**_request(model))

    writes = [call for call in bridge.calls if call[0] in ("entity.rename", "entity.erase")]
    assert writes == [
        ("entity.rename", {"entity_id": 41, "name": "Chair", "model_ref": MODEL_REF}),
        ("entity.erase", {"entity_ids": [41], "model_ref": MODEL_REF}),
    ]
    assert "model_ref" not in named["context"]["extra"]


def test_a_rename_refused_because_another_model_is_focused_is_a_warning(tmp_path, bridge):
    bridge.rename_error = bridge_module.BridgeError(
        "model_changed: another SketchUp model window is focused now", code="model_changed"
    )
    model = _glb(tmp_path / "chair.glb")

    result = _main()(**_request(model))

    assert result["success"] is True, result
    assert result["context"]["imported_nodes"] == ["Chair"]
    (warning,) = result["context"]["warnings"]
    assert "could not be named Chair" in warning["message"]
    assert "model_changed" in warning["message"]


def test_an_empty_component_that_cannot_be_removed_is_named_in_the_failure(tmp_path, bridge):
    bridge.counts = {"face_count": 0, "edge_count": 0}
    bridge.erase_error = bridge_module.BridgeError("entity is locked", code="locked")
    model = _glb(tmp_path / "chair.glb")

    result = _main()(**_request(model))

    assert (result["success"], result["error"]) == (False, "nothing_imported")
    assert "could not be removed" in result["context"]["error_message"]


def test_an_unconfigured_bridge_is_a_result_not_a_crash(tmp_path, monkeypatch):
    def unconfigured():
        raise bridge_module.BridgeError("MESHY_DCC_SKETCHUP_BRIDGE_TOKEN is required")

    monkeypatch.setattr(scene_import, "get_bridge", unconfigured)
    model = _glb(tmp_path / "chair.glb")

    result = _main()(**_request(model))

    assert (result["success"], result["error"]) == (False, "bridge_unavailable")
    context = result["context"]
    assert (context["success"], context["imported_nodes"]) == (False, [])
    assert "TOKEN" in context["error_message"]


def test_a_request_that_never_reached_sketchup_is_not_an_unknown_outcome(tmp_path, monkeypatch):
    error = bridge_module.BridgeError("SketchUp bridge unavailable at 127.0.0.1:1", sent=False)
    monkeypatch.setattr(scene_import, "get_bridge", lambda: FakeBridge(error=error))
    model = _glb(tmp_path / "chair.glb")

    result = _main()(**_request(model))

    assert (result["success"], result["error"]) == (False, "bridge_unavailable")
    assert "nothing was imported" in result["context"]["error_message"]


def test_the_bridge_says_when_a_request_never_left(monkeypatch):
    import socket

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()  # nothing listens there now
    bridge = bridge_module.SketchupBridge(bridge_module.BridgeConfig("127.0.0.1", port, "token"))

    with pytest.raises(bridge_module.BridgeError) as raised:
        bridge.call("meshy.import_model", path="/tmp/chair.glb")

    assert raised.value.sent is False
    assert raised.value.code is None


def test_a_lost_answer_is_not_marked_as_never_sent(monkeypatch):
    import socket
    import threading

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def hang_up():
        connection, _ = listener.accept()
        connection.recv(65536)
        connection.close()

    thread = threading.Thread(target=hang_up)
    thread.start()
    config = bridge_module.BridgeConfig("127.0.0.1", port, "token", 5.0)
    bridge = bridge_module.SketchupBridge(config)
    try:
        with pytest.raises(bridge_module.BridgeError) as raised:
            bridge.call("meshy.import_model", path="/tmp/chair.glb")
    finally:
        thread.join()
        listener.close()

    assert raised.value.sent is not False


def test_a_blank_display_name_falls_back_to_the_asset_id(tmp_path, bridge):
    model = _glb(tmp_path / "chair.glb")
    request = _request(model)
    request["descriptor"]["extra"]["display_name"] = "   "

    assert _main()(**request)["context"]["imported_nodes"] == ["Chair"]
    assert (
        "entity.rename",
        {"entity_id": 41, "name": "Chair", "model_ref": MODEL_REF},
    ) in bridge.calls


def test_the_placed_component_does_not_count_its_own_name_as_taken(tmp_path, bridge):
    # An importer that already named the instance: the listing then includes it.
    bridge.entities = [_entity(name="Chair")]
    model = _glb(tmp_path / "chair.glb")

    assert _main()(**_request(model))["context"]["imported_nodes"] == ["Chair"]


@pytest.mark.parametrize("extra", [[], "", False, 0])
def test_an_extra_that_is_not_an_object_is_refused(tmp_path, bridge, extra):
    result = _main()(**_request(_glb(tmp_path / "chair.glb"), extra=extra))

    assert (result["success"], result["error"]) == (False, "invalid_arguments")
    assert bridge.calls == []


def test_the_older_arguments_carry_no_schema_default():
    # A client that fills in schema defaults must still be able to send a standard request.
    properties = _schema()["input_schema"]["properties"]
    assert not any("default" in properties[key] for key in scene_import.LEGACY_KEYS)


def test_the_skill_says_how_long_a_synchronous_import_may_take():
    text = (SESSION / "SKILL.md").read_text(encoding="utf-8")
    assert "120" in text and '"async": true' in text


def test_no_answer_from_sketchup_is_an_unknown_outcome(tmp_path, monkeypatch):
    fake = FakeBridge(error=bridge_module.BridgeError("SketchUp bridge closed without a response"))
    monkeypatch.setattr(scene_import, "get_bridge", lambda: fake)
    model = _glb(tmp_path / "chair.glb")

    result = _main()(**_request(model))

    assert (result["success"], result["error"]) == (False, "outcome_unknown")
    assert "read the model back before importing again" in result["context"]["error_message"]


def test_a_read_back_mismatch_says_the_import_ran(tmp_path, monkeypatch):
    error = WriteVerificationError(
        "meshy.import_model", "imported_content_present", expected=1, actual=0
    )
    monkeypatch.setattr(scene_import, "get_bridge", lambda: FakeBridge(error=error))
    model = _glb(tmp_path / "chair.glb")

    result = _main()(**_request(model))

    assert (result["success"], result["error"]) == (False, "import_failed")
    assert "read-back did not match" in result["context"]["error_message"]


def test_a_lower_case_exception_class_is_named_after_its_module():
    result = scene_import._failed("cut short", "import_failed", exc=struct.error("cut short"))

    assert result["_meta"] == {"dcc.error": {"type": "StructError"}}


def test_a_host_error_is_a_failure_with_an_error_message(tmp_path, monkeypatch):
    fake = FakeBridge(
        error=bridge_module.BridgeError(
            "no model is open /Users/alice/private.fbx", code="no_active_model"
        )
    )
    monkeypatch.setattr(scene_import, "get_bridge", lambda: fake)
    model = _glb(tmp_path / "chair.glb")

    result = _main()(**_request(model))

    assert result["_meta"] == {"dcc.error": {"type": "BridgeError"}}
    assert (result["success"], result["error"]) == (False, "no_active_model")
    assert "no model is open" in result["context"]["error_message"]


def test_a_format_sketchup_cannot_import_fails_with_an_error_message(tmp_path, bridge):
    fbx = tmp_path / "chair.fbx"
    fbx.write_bytes(b"fbx")
    request = _request(fbx)
    request["descriptor"]["variants"][0]["format"] = "fbx"

    result = _main()(**request)

    assert (result["success"], result["error"]) == (False, "unsupported_format")
    assert result["context"]["error_message"] == "SketchUp imports glb or text usdz, not fbx"
    assert bridge.calls == []


def test_the_preferred_importable_variant_is_used(tmp_path, bridge):
    other = _glb(tmp_path / "other.glb")
    preferred = _glb(tmp_path / "preferred.glb")
    request = _request(other)
    request["descriptor"]["variants"] = [
        {"local_path": str(tmp_path / "chair.fbx"), "format": "fbx", "preferred": True},
        {"local_path": str(other), "format": "glb"},
        {"local_path": str(preferred), "format": "glb", "preferred": True},
    ]

    assert _main()(**request)["success"] is True
    assert bridge.calls[0][1]["path"] == str(preferred.resolve())


def test_the_file_checks_still_apply_to_the_standard_request(tmp_path, bridge):
    model = tmp_path / "chair.glb"
    model.write_bytes(b"not a glb")

    result = _main()(**_request(model))

    assert (result["success"], result["error"]) == (False, "model_unreadable")
    assert result["context"]["error_message"]
    assert bridge.calls == []


def test_a_refused_file_keeps_the_route_to_a_file_that_works(tmp_path, bridge):
    model = tmp_path / "chair.obj"
    model.write_text("v 0 0 0\n")
    request = _request(tmp_path / "chair.glb")
    request["descriptor"]["variants"][0]["local_path"] = str(tmp_path / "chair.glb")
    (tmp_path / "chair.glb").symlink_to(model)

    result = _main()(**request)

    assert (result["success"], result["context"]["success"]) == (False, False)
    assert result["context"]["possible_solutions"]
    assert bridge.calls == []


def test_a_path_with_a_null_byte_is_refused(tmp_path, bridge):
    _glb(tmp_path / "chair.glb")

    result = _main()(**_request(f"{tmp_path}/chair\x00.glb"))

    assert (result["success"], result["error"]) == (False, "invalid_path")
    assert result["context"]["success"] is False
    assert bridge.calls == []


def test_options_sketchup_cannot_apply_are_reported(tmp_path, bridge):
    model = _glb(tmp_path / "chair.glb")
    request = _request(
        model,
        material_mode="default_gray",
        placement={"translate": [1, 0, 0]},
        target_collection="Props",
        skip_existing=True,
        extra={"animation": True},
    )
    request["descriptor"]["extra"]["textures"] = {"base_color": str(tmp_path / "base.png")}

    result = _main()(**request)

    assert result["success"] is True
    warnings = result["context"]["warnings"]
    assert {warning["code"] for warning in warnings} == {
        "unsupported_feature",
        "animation_stripped",
    }
    ignored = [
        warning["message"].split(" was ignored")[0]
        for warning in warnings
        if " was ignored" in warning["message"]
    ]
    assert ignored == [
        "material_mode",
        "descriptor.extra.textures",
        "placement",
        "target_collection",
        "skip_existing",
    ]
    assert all(set(warning) == {"code", "message"} for warning in warnings)
    # The options are reported, not applied: the import call carries none of them.
    assert bridge.calls[0] == ("meshy.import_model", {"path": str(model.resolve()), "place": True})
    assert [method for method, _ in bridge.calls[1:]] == ["model.list_entities", "entity.rename"]


def test_mixing_the_standard_request_with_path_is_refused(tmp_path, bridge):
    model = _glb(tmp_path / "chair.glb")

    result = _main()(path=str(model), **_request(model))

    assert (result["success"], result["error"]) == (False, "invalid_arguments")
    assert result["context"]["error_message"]
    assert bridge.calls == []


@pytest.mark.parametrize(
    "descriptor", [None, {"variants": []}, {"asset_id": "x", "variants": []}, "chair.glb"]
)
def test_an_invalid_descriptor_is_refused(descriptor, bridge):
    result = _main()(descriptor=descriptor, material_mode="as_authored", extra={})

    assert (result["success"], result["error"]) == (False, "invalid_descriptor")
    assert result["context"]["error_message"]
    assert bridge.calls == []


def test_the_older_path_call_still_imports_through_the_model_importer(tmp_path, bridge):
    dae = tmp_path / "scene.dae"
    dae.write_text("<COLLADA/>")

    result = _main()(path=str(dae), options={"merge_coplanar_faces": True})

    assert result["success"] is True
    assert bridge.calls == [
        ("model.import", {"path": str(dae), "options": {"merge_coplanar_faces": True}})
    ]


def test_a_call_without_path_or_descriptor_is_refused(bridge):
    result = _main()(options={"merge_coplanar_faces": True})

    assert (result["success"], result["error"]) == (False, "invalid_arguments")
    assert bridge.calls == []


# ── capability declaration ───────────────────────────────────────────────────


def test_scene_import_declaration():
    from meshy_dcc_sketchup._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCENE_IMPORT_CAPABILITY == {
        "version": 1,
        "skill": "sketchup-session",
        "tool": "sketchup_session__import_model",
        "formats": ["glb"],
        "accepts_animation": False,
        "max_file_size_mb": 1024,
        "supports_project_open_options": False,
    }


def test_declared_tool_is_the_skill_tool():
    from meshy_dcc_sketchup._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SESSION.name == SCENE_IMPORT_CAPABILITY["skill"]
    assert SCENE_IMPORT_CAPABILITY["tool"] == "{}__{}".format(
        SESSION.name.replace("-", "_"), _schema()["name"]
    )


def test_publishing_keeps_other_capabilities():
    from meshy_dcc_sketchup._scene_import_capability import (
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
    from meshy_dcc_sketchup._scene_import_capability import publish_scene_import

    assert "scene_import" in publish_scene_import(handle, None)


def test_server_start_declares_scene_import_right_away(monkeypatch):
    from meshy_dcc_sketchup import server as server_module

    handle = MagicMock()
    monkeypatch.setattr(server_module, "attach_safe_stop", lambda server: None)
    monkeypatch.setattr(server_module.DccServerBase, "start", lambda self, **kwargs: handle)
    instance = server_module.SketchupMcpServer(host_pid=4242)
    monkeypatch.setattr(instance, "_start_readiness_monitor", lambda: None)
    instance._gateway_capabilities = {"timeline": {"version": 1}}
    try:
        assert instance.start() is handle
    finally:
        instance._host_driver.stop()

    (extras,), _ = handle.update_gateway_extras.call_args
    assert extras["capabilities"]["timeline"] == {"version": 1}
    assert extras["capabilities"]["scene_import"]["tool"] == "sketchup_session__import_model"
