"""The meshy-sketchup skill: local GLB/USDZ checks before SketchUp sees a file.

The Ruby side imports and reads back; these tests cover what the sidecar
decides on its own (which files may reach the importer at all) and that the
skill passes the checked arguments and the read-back through unchanged.
"""

from __future__ import annotations

import importlib.util
import io
import json
import stat
import struct
import zipfile
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator
from meshy_dcc_core import validate_skill

from meshy_dcc_sketchup import meshy_import, skill_tools

SKILL = Path(__file__).parents[1] / "src" / "meshy_dcc_sketchup" / "skills" / "meshy-sketchup"


class FakeBridge:
    def __init__(self, result=None):
        self.calls = []
        self.result = result

    def call(self, method, **params):
        self.calls.append((method, params))
        if self.result is not None:
            return self.result
        return {
            "path": params.get("path"),
            "verification": {"verified": True, "tool": method, "checks": [{"check": "x"}]},
        }

    def status(self):
        return {"sketchup_version": "2026.0"}


def load_tool(name):
    spec = importlib.util.spec_from_file_location(
        f"meshy_tool_{name}", SKILL / "scripts" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main


def glb(path: Path, document: dict, *, magic=b"glTF", version=2) -> Path:
    payload = json.dumps(document).encode("utf-8")
    payload += b" " * (-len(payload) % 4)
    body = struct.pack("<II", len(payload), 0x4E4F534A) + payload
    path.write_bytes(magic + struct.pack("<II", version, 12 + len(body)) + body)
    return path


def usdz(path: Path, names) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(name, b"#usda 1.0\n")
    return path


@pytest.fixture
def bridge(monkeypatch):
    fake = FakeBridge()
    monkeypatch.setattr(skill_tools, "get_bridge", lambda: fake)
    return fake


# --- the skill package ----------------------------------------------------


def test_skill_passes_core_validation_and_declares_two_main_thread_tools():
    report = validate_skill(str(SKILL))
    assert report.is_clean, report.issues
    manifest = yaml.safe_load((SKILL / "tools.yaml").read_text(encoding="utf-8"))
    assert [tool["name"] for tool in manifest["tools"]] == ["import_model", "inspect_model"]
    for tool in manifest["tools"]:
        assert tool["affinity"] == "main"
        assert tool["input_schema"]["additionalProperties"] is False
    import_schema = manifest["tools"][0]["input_schema"]
    assert import_schema["required"] == ["path"]
    assert set(import_schema["properties"]) == {"path", "pbr_textures", "material", "place"}
    assert set(import_schema["properties"]["pbr_textures"]["properties"]) == set(
        meshy_import.PBR_TEXTURE_CHANNELS
    )


# --- import_model ---------------------------------------------------------


def test_import_passes_the_resolved_glb_and_pbr_textures_to_sketchup(tmp_path, bridge):
    model = glb(
        tmp_path / "chair.glb", {"asset": {"version": "2.0"}, "buffers": [{"byteLength": 4}]}
    )
    metal = tmp_path / "metal.png"
    metal.write_bytes(b"png")
    alias = tmp_path / "alias.glb"
    alias.symlink_to(model)

    result = load_tool("import_model")(
        path=str(alias), pbr_textures={"metallic": str(metal)}, material="Seat", place=False
    )

    assert result["success"] is True, result
    method, params = bridge.calls[0]
    assert method == "meshy.import_model"
    assert params == {
        "path": str(model.resolve()),
        "pbr_textures": {"metallic": str(metal.resolve())},
        "material": "Seat",
        "place": False,
    }
    assert result["context"]["verification"]["verified"] is True


@pytest.mark.parametrize("layer_name", ["lamp.usda", "lamp.usdc"])
def test_import_accepts_text_usdz_with_contained_entries(tmp_path, bridge, layer_name):
    model = usdz_layers(
        tmp_path / "lamp.usdz", {layer_name: "#usda 1.0\n", "textures/base.png": b"png"}
    )

    result = load_tool("import_model")(path=str(model))

    assert result["success"] is True, result
    assert bridge.calls[0][1]["path"] == str(model.resolve())


@pytest.mark.parametrize("suffix", [".obj", ".fbx", ".gltf"])
def test_obj_fbx_and_gltf_are_refused_with_the_glb_usdz_route(tmp_path, bridge, suffix):
    model = tmp_path / f"chair{suffix}"
    model.write_text("v 0 0 0\n")

    result = load_tool("import_model")(path=str(model))

    assert result["success"] is False
    assert result["error"] == "unsupported_format"
    assert "GLB (recommended) or text USDZ" in result["message"]
    assert bridge.calls == []


@pytest.mark.parametrize(
    "value, error",
    [
        ("relative/chair.glb", "invalid_path"),
        ("https://assets.example.com/chair.glb", "invalid_path"),
        ("file:///tmp/chair.glb", "invalid_path"),
    ],
)
def test_paths_must_be_absolute_local_files(bridge, value, error):
    result = load_tool("import_model")(path=value)

    assert (result["success"], result["error"]) == (False, error)
    assert bridge.calls == []


def test_missing_files_directories_and_unsupported_types_are_refused(tmp_path, bridge):
    folder = tmp_path / "chair.glb"
    folder.mkdir()
    tool = load_tool("import_model")
    for value, error in [
        (str(tmp_path / "missing.glb"), "file_not_found"),
        (str(folder), "file_not_found"),
        (str(tmp_path / "scene.dae"), "unsupported_format"),
    ]:
        if value.endswith(".dae"):
            Path(value).write_text("<COLLADA/>")
        result = tool(path=value)
        assert (result["success"], result["error"]) == (False, error), value
    assert bridge.calls == []


def test_a_glb_name_linked_to_another_file_type_is_refused(tmp_path, bridge):
    target = tmp_path / "script.rb"
    target.write_text("puts 1\n")
    alias = tmp_path / "model.glb"
    alias.symlink_to(target)

    result = load_tool("import_model")(path=str(alias))

    assert (result["success"], result["error"]) == (False, "unsupported_format")
    assert bridge.calls == []


@pytest.mark.parametrize(
    "uri",
    [
        "/etc/hosts",
        "../outside.bin",
        "textures/../../outside.png",
        "file:///etc/hosts",
        "https://assets.example.com/a.bin",
        "C:/Windows/win.ini",
        "\\\\server\\share\\a.bin",
        "%2e%2e%2foutside.bin",
        "textures%2F..%2F..%2Foutside.png",
        "\\outside.bin",
        "ABSOLUTE_INSIDE",
    ],
)
def test_glb_references_outside_the_model_folder_are_refused(tmp_path, bridge, uri):
    if uri == "ABSOLUTE_INSIDE":
        # An absolute path is refused even when it points into the model folder.
        (tmp_path / "base.png").write_bytes(b"png")
        uri = str(tmp_path / "base.png")
    model = glb(tmp_path / "chair.glb", {"images": [{"uri": uri}]})

    result = load_tool("import_model")(path=str(model))

    assert (result["success"], result["error"]) == (False, "external_reference"), uri
    assert bridge.calls == []


def test_glb_data_uris_and_contained_files_are_accepted(tmp_path, bridge):
    (tmp_path / "textures").mkdir()
    (tmp_path / "textures" / "base color.png").write_bytes(b"png")
    model = glb(
        tmp_path / "chair.glb",
        {
            "buffers": [{"uri": "data:application/octet-stream;base64,AAAA", "byteLength": 3}],
            "images": [{"uri": "textures/base%20color.png"}, {"bufferView": 0}],
        },
    )

    assert load_tool("import_model")(path=str(model))["success"] is True


def test_a_contained_link_that_leaves_the_folder_is_refused(tmp_path, bridge):
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"png")
    folder = tmp_path / "model"
    folder.mkdir()
    (folder / "base.png").symlink_to(outside)
    model = glb(folder / "chair.glb", {"images": [{"uri": "base.png"}]})

    result = load_tool("import_model")(path=str(model))

    assert (result["success"], result["error"]) == (False, "external_reference")


@pytest.mark.parametrize(
    "entry", ["/abs/model.usdc", "../model.usdc", "a/../../model.usdc", "C:/m.usdc"]
)
def test_usdz_entries_outside_the_archive_are_refused(tmp_path, bridge, entry):
    model = usdz(tmp_path / "lamp.usdz", ["lamp.usdc", entry])

    result = load_tool("import_model")(path=str(model))

    assert (result["success"], result["error"]) == (False, "external_reference"), entry


def usdz_layers(path: Path, layers: dict) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in layers.items():
            archive.writestr(name, text)
    return path


@pytest.mark.parametrize(
    "reference",
    [
        "@/etc/hosts@",
        "@../outside.png@",
        "@textures/../../outside.png@",
        "@@@C:/Windows/win.ini@@@",
        "@https://assets.example.com/a.png@",
        "@file:///etc/hosts@",
    ],
)
def test_usdz_text_layer_asset_paths_outside_the_archive_are_refused(tmp_path, bridge, reference):
    layer = f'#usda 1.0\ndef Shader "tex" {{ asset inputs:file = {reference} }}\n'
    model = usdz_layers(tmp_path / "lamp.usdz", {"lamp.usda": layer, "textures/a.png": b"png"})

    result = load_tool("import_model")(path=str(model))

    assert (result["success"], result["error"]) == (False, "external_reference"), reference
    assert bridge.calls == []


@pytest.mark.parametrize("name", ["scene.usd", "scene.USD", "geom/scene.Usda", "scene.usdc"])
def test_usdz_text_layers_are_checked_by_their_header(tmp_path, bridge, name):
    layer = "#usda 1.0\n(\n    subLayers = [@/etc/hosts@]\n)\n"
    model = usdz_layers(tmp_path / "lamp.usdz", {name: layer})

    result = load_tool("import_model")(path=str(model))

    assert (result["success"], result["error"]) == (False, "external_reference"), name


@pytest.mark.parametrize("name", ["scene.usdc", "scene.usd", "scene.usda", "scene.bin"])
@pytest.mark.parametrize("location", ["root", "secondary", "nested"])
def test_usdz_binary_crate_is_refused_before_import(tmp_path, bridge, name, location):
    crate = b"PXR-USDC" + b"\0" * 80
    layers = {"lamp.usda": "#usda 1.0\n"}
    if location == "root":
        layers = {name: crate}
    elif location == "secondary":
        layers[name] = crate
    else:
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, "w") as archive:
            archive.writestr(name, crate)
        layers["parts/inner.usdz"] = inner.getvalue()
    model = usdz_layers(tmp_path / "lamp.usdz", layers)

    result = load_tool("import_model")(path=str(model))

    assert (result["success"], result["error"]) == (False, "unsupported_format")
    assert "Download GLB (recommended)" in result["message"]
    assert bridge.calls == []


def test_usdz_entries_stored_as_symbolic_links_are_refused(tmp_path, bridge):
    model = tmp_path / "lamp.usdz"
    with zipfile.ZipFile(model, "w") as archive:
        archive.writestr("scene.usdc", b"PXR-USDC" + b"\0" * 80)
        info = zipfile.ZipInfo("tex.png")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "/etc/hosts")

    result = load_tool("import_model")(path=str(model))

    assert (result["success"], result["error"]) == (False, "external_reference")


def test_nested_usdz_packages_are_checked_too(tmp_path, bridge):
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as archive:
        archive.writestr("inner.usda", "#usda 1.0\nasset a = @../../escape.png@\n")
    model = usdz_layers(
        tmp_path / "lamp.usdz", {"lamp.usda": "#usda 1.0\n", "parts/inner.usdz": inner.getvalue()}
    )

    result = load_tool("import_model")(path=str(model))

    assert (result["success"], result["error"]) == (False, "external_reference")


def nested_usdz(path: Path, depth: int) -> Path:
    """A USDZ whose packages nest `depth` levels below the outer archive."""
    payload = b""
    for level in range(depth, 0, -1):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(f"level{level}.usda", "#usda 1.0\n")
            if payload:
                archive.writestr(f"level{level + 1}.usdz", payload)
        payload = buffer.getvalue()
    return usdz_layers(path, {"lamp.usda": "#usda 1.0\n", "level1.usdz": payload})


def test_packages_nested_four_deep_are_checked_and_deeper_ones_refused(tmp_path, bridge):
    accepted = load_tool("import_model")(path=str(nested_usdz(tmp_path / "four.usdz", 4)))
    refused = load_tool("import_model")(path=str(nested_usdz(tmp_path / "five.usdz", 5)))

    assert accepted["success"] is True
    assert (refused["success"], refused["error"]) == (False, "model_unreadable")
    assert "too deeply" in refused["message"]


def test_usdz_text_layer_asset_paths_inside_the_archive_are_accepted(tmp_path, bridge):
    root = '#usda 1.0\ndef "Lamp" ( references = @geom/lamp.usda@ ) {}\n'
    nested = "#usda 1.0\nasset inputs:file = @../textures/a.png@\nasset b = @./c.png@\n"
    model = usdz_layers(
        tmp_path / "lamp.usdz",
        {
            "lamp.usda": root,
            "geom/lamp.usda": nested,
            "textures/a.png": b"png",
            "geom/c.png": b"png",
        },
    )

    assert load_tool("import_model")(path=str(model))["success"] is True


@pytest.mark.parametrize(
    "payload",
    [b"", b"glTF", b"NOPE" + b"\0" * 20, b"not a zip"],
)
def test_unreadable_models_are_refused(tmp_path, bridge, payload):
    suffix = ".usdz" if payload == b"not a zip" else ".glb"
    model = tmp_path / f"broken{suffix}"
    model.write_bytes(payload)

    result = load_tool("import_model")(path=str(model))

    assert (result["success"], result["error"]) == (False, "model_unreadable")


def test_glb_version_1_is_refused(tmp_path, bridge):
    model = glb(tmp_path / "old.glb", {}, version=1)

    assert load_tool("import_model")(path=str(model))["error"] == "model_unreadable"


@pytest.mark.parametrize(
    "textures, error",
    [
        ({"emissive": "PNG"}, "invalid_texture"),
        ({"metallic": "relative.png"}, "invalid_texture"),
        ({"metallic": "MISSING"}, "invalid_texture"),
        ({"metallic": "EXR"}, "invalid_texture"),
        ("not-an-object", "invalid_texture"),
    ],
)
def test_pbr_texture_files_are_checked_before_sketchup(tmp_path, bridge, textures, error):
    model = glb(tmp_path / "chair.glb", {})
    png = tmp_path / "a.png"
    png.write_bytes(b"png")
    exr = tmp_path / "a.exr"
    exr.write_bytes(b"exr")
    substitutions = {"PNG": str(png), "MISSING": str(tmp_path / "missing.png"), "EXR": str(exr)}
    if isinstance(textures, dict):
        textures = {key: substitutions.get(value, value) for key, value in textures.items()}

    result = load_tool("import_model")(path=str(model), pbr_textures=textures)

    assert (result["success"], result["error"]) == (False, error)
    assert bridge.calls == []


def test_import_without_read_back_evidence_is_not_success(tmp_path, monkeypatch):
    fake = FakeBridge(result={"path": "x", "imported_entities": []})
    monkeypatch.setattr(skill_tools, "get_bridge", lambda: fake)
    model = glb(tmp_path / "chair.glb", {})

    result = load_tool("import_model")(path=str(model))

    assert result["success"] is False


# --- inspect_model --------------------------------------------------------


def test_inspect_passes_entity_ids_and_returns_the_read_back(monkeypatch):
    readback = {
        "entities": [{"persistent_id": 7, "face_count": 12}],
        "materials": [{"name": "Seat", "pbr": {"supported": True, "metallic_texture": "/t/m.png"}}],
        "complete": True,
    }
    fake = FakeBridge(result=readback)
    monkeypatch.setattr(skill_tools, "get_bridge", lambda: fake)

    result = load_tool("inspect_model")(entity_ids=[7])

    assert fake.calls == [("meshy.inspect_model", {"entity_ids": [7]})]
    assert result["success"] is True
    assert result["context"]["materials"][0]["pbr"]["metallic_texture"] == "/t/m.png"


# --- the sketchup-session import gets the same checks -----------------------


def test_session_import_checks_glb_references_too(tmp_path, bridge):
    model = glb(tmp_path / "chair.glb", {"buffers": [{"uri": "../private.bin"}]})
    script = Path(__file__).parents[1] / "src/meshy_dcc_sketchup/skills/sketchup-session/scripts"
    spec = importlib.util.spec_from_file_location("session_import", script / "import_model.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    refused = module.main(path=str(model))
    dae = tmp_path / "scene.dae"
    dae.write_text("<COLLADA/>")
    passed = module.main(path=str(dae), options={"merge_coplanar_faces": True})

    assert (refused["success"], refused["error"]) == (False, "external_reference")
    assert bridge.calls == [
        ("model.import", {"path": str(dae), "options": {"merge_coplanar_faces": True}})
    ]
    assert passed["success"] is True


def test_session_import_keeps_the_summary_dialog_off(tmp_path, bridge):
    script = Path(__file__).parents[1] / "src/meshy_dcc_sketchup/skills/sketchup-session"
    spec = importlib.util.spec_from_file_location(
        "session_import", script / "scripts/import_model.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    dae = tmp_path / "scene.dae"
    dae.write_text("<COLLADA/>")

    refused = module.main(path=str(dae), options={"show_summary": True})

    assert (refused["success"], refused["error"]) == (False, "invalid_options")
    assert bridge.calls == []
    manifest = yaml.safe_load((script / "tools.yaml").read_text(encoding="utf-8"))
    schema = next(tool for tool in manifest["tools"] if tool["name"] == "import_model")[
        "input_schema"
    ]
    validator = Draft202012Validator(schema)
    assert not validator.is_valid({"path": str(dae), "options": {"show_summary": True}})
    assert validator.is_valid({"path": str(dae), "options": {"show_summary": False}})


def test_check_model_file_returns_the_resolved_path(tmp_path):
    model = glb(tmp_path / "chair.glb", {})

    assert meshy_import.check_model_file(str(model)) == model.resolve()
