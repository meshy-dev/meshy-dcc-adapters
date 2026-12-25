"""meshy-touchdesigner import and readback against an in-memory TouchDesigner host."""

from __future__ import annotations

import json
import struct
import sys
import zipfile
from pathlib import Path
from typing import Optional

import pytest

# ── a small TouchDesigner double ──────────────────────────────────────────────


class _Par:
    def __init__(self, owner, name: str, value=None, *, is_op: bool = False, pulse=None):
        self.owner = owner
        self.name = name
        self.val = value
        self.isOP = is_op
        self.style = "TOP" if is_op else ("Pulse" if pulse else "Str")
        self._pulse = pulse
        self.pulses = 0

    def eval(self):
        if self.isOP and isinstance(self.val, str):
            return self.owner.op(self.val) if self.val else None
        return self.val

    def pulse(self, *_args, **_kwargs):
        self.pulses += 1
        if self._pulse is not None:
            self._pulse()


class _Pars:
    def __init__(self):
        self._items: dict[str, _Par] = {}

    def add(self, par: _Par) -> _Par:
        self._items[par.name] = par
        return par

    def __getitem__(self, name):
        return self._items.get(name)

    def __getattr__(self, name):
        try:
            return self.__dict__["_items"][name]
        except KeyError:
            raise AttributeError(name) from None

    def __setattr__(self, name, value):
        if name == "_items":
            object.__setattr__(self, name, value)
        elif name in self._items:
            self._items[name].val = value
        else:
            raise AttributeError(name)


class _Op:
    def __init__(self, td, parent, name: str, op_type: str, family: str):
        self.td = td
        self.parent_op = parent
        self.name = name
        self.OPType = op_type
        self.family = family
        if parent is None:
            self.path = "/"
        elif parent.path == "/":
            self.path = "/" + name
        else:
            self.path = f"{parent.path}/{name}"
        self.children: list[_Op] = []
        self.par = _Pars()
        self.destroyed = False
        self.width = 0
        self.height = 0
        td.register(self)

    def pars(self):
        return list(self.par._items.values())

    def op(self, relative: str):
        if relative.startswith("/"):
            return self.td.op(relative)
        node = self
        for part in relative.split("/"):
            if part == "..":
                node = node.parent_op
            elif part and part != ".":
                node = next((child for child in node.children if child.name == part), None)
            if node is None:
                return None
        return node

    def create(self, op_type: str, name: Optional[str] = None):
        if op_type not in self.td.creatable:
            raise RuntimeError(f"unknown operator type {op_type}")
        child = _Op(self.td, self, name or f"{op_type}1", op_type, op_type[-3:].upper())
        self.children.append(child)
        self.td.on_create(child)
        return child

    def destroy(self):
        self.destroyed = True
        if self.parent_op is not None and self in self.parent_op.children:
            self.parent_op.children.remove(self)
        self.td.unregister(self)


class _Td:
    def __init__(self, *, imported_maps=("basecolormap", "normalmap", "roughnessmap", "metallicmap"), pulse="imp"):
        self._ops: dict[str, _Op] = {}
        self.creatable = {"gltfinCOMP", "fbxCOMP", "usdCOMP", "baseCOMP"}
        self.imported_maps = imported_maps
        self.pulse_name = pulse
        self.fail_import = False
        self.animations = []
        root = _Op(self, None, "", "root", "COMP")
        self.project1 = _Op(self, root, "project1", "containerCOMP", "COMP")
        root.children.append(self.project1)
        self.project1.children.append(_Op(self, self.project1, "existing", "baseCOMP", "COMP"))

    def register(self, operator):
        self._ops[operator.path] = operator

    def unregister(self, operator):
        for path in [path for path in self._ops if path == operator.path or path.startswith(operator.path + "/")]:
            del self._ops[path]

    def op(self, path):
        return self._ops.get(path)

    def on_create(self, comp):
        if comp.OPType not in {"gltfinCOMP", "fbxCOMP", "usdCOMP"}:
            return
        comp.par.add(_Par(comp, "file", ""))
        if self.animations is not None:
            menu = comp.par.add(_Par(comp, "animation", ""))
            menu.menuNames = menu.menuLabels = []
        if self.pulse_name:
            comp.par.add(_Par(comp, self.pulse_name, None, pulse=lambda: self._import(comp)))

    def _import(self, comp):
        if self.fail_import:
            raise RuntimeError("importer crashed")
        if self.animations:
            comp.par.animation.menuNames = [f"anim{index}" for index, _ in enumerate(self.animations)]
            comp.par.animation.menuLabels = self.animations
        textures = comp.create("baseCOMP", "touchTextures")
        tops = {}
        for index, map_name in enumerate(self.imported_maps):
            top = _Op(self, textures, f"tex{index}", "movieFileInTOP", "TOP")
            top.width, top.height = 1024, 512
            textures.children.append(top)
            tops[map_name] = top
        material = _Op(self, comp, "Material_0", "pbrMAT", "MAT")
        comp.children.append(material)
        for map_name in ("basecolormap", "normalmap", "roughnessmap", "metallicmap", "emitmap"):
            target = tops.get(map_name)
            material.par.add(_Par(material, map_name, f"../touchTextures/{target.name}" if target else "", is_op=True))
        material.par.add(_Par(material, "basecolormapextendu", "repeat"))
        geo = _Op(self, comp, "Mesh_0", "geometryCOMP", "COMP")
        comp.children.append(geo)
        geo.par.add(_Par(geo, "material", "../Material_0", is_op=True))
        mesh = _Op(self, geo, "mesh", "importselectPOP", "POP")
        mesh.numPoints = lambda: 507
        mesh.numPrims = lambda: 968
        geo.children.append(mesh)


@pytest.fixture
def fake_td(monkeypatch):
    td = _Td()
    monkeypatch.setitem(sys.modules, "td", td)
    return td


def _glb(path: Path, document: dict) -> Path:
    payload = json.dumps(document).encode("utf-8")
    payload += b" " * (-len(payload) % 4)
    body = struct.pack("<II", len(payload), 0x4E4F534A) + payload
    path.write_bytes(struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body)
    return path


@pytest.fixture
def model(tmp_path):
    return _glb(tmp_path / "Meshy Robot.glb", {"asset": {"version": "2.0"}, "buffers": [{"byteLength": 4}]})


# ── import_model ──────────────────────────────────────────────────────────────


def test_a_glb_is_imported_into_a_gltf_in_comp_and_read_back(fake_td, model):
    from meshy_dcc_touchdesigner.meshy_ops import import_meshy_model

    result = import_meshy_model(str(model), parent_path="/project1", name="meshy_e2e")

    comp = fake_td.op("/project1/meshy_e2e")
    assert comp is not None and comp.OPType == "gltfinCOMP"
    assert comp.par.file.val == str(model.resolve())
    assert comp.par.imp.pulses == 1
    assert result["operator"]["path"] == "/project1/meshy_e2e"
    assert result["format"] == "glb"
    assert result["importer"] == {"type": "gltfinCOMP", "pulse": "imp"}
    readback = result["readback"]
    assert readback["complete"] is True
    assert readback["counts"] == {"geometry": 1, "meshes": 1, "materials": 1, "textures": 4}


def test_inspect_reads_meshes_pbr_maps_and_texture_sizes(fake_td, model):
    from meshy_dcc_touchdesigner.meshy_ops import import_meshy_model, inspect_meshy_model

    import_meshy_model(str(model), name="hero")
    report = inspect_meshy_model("/project1/hero")

    (geo,) = report["geometry"]
    assert geo["path"] == "/project1/hero/Mesh_0"
    assert geo["material"] == "/project1/hero/Material_0"
    assert geo["meshes"] == [
        {
            "path": "/project1/hero/Mesh_0/mesh",
            "type": "importselectPOP",
            "family": "POP",
            "points": 507,
            "primitives": 968,
        }
    ]
    (material,) = report["materials"]
    assert material["type"] == "pbrMAT"
    assert set(material["maps"]) == {"basecolormap", "normalmap", "roughnessmap", "metallicmap"}
    assert material["maps"]["basecolormap"] == {
        "top": "/project1/hero/touchTextures/tex0",
        "width": 1024,
        "height": 512,
        "resolved": True,
    }
    assert material["empty_maps"] == ["emitmap"]
    assert material["used_by"] == ["/project1/hero/Mesh_0"]
    assert len(report["textures"]) == 4
    assert all(texture["width"] == 1024 and texture["height"] == 512 for texture in report["textures"])
    assert report["file"] == str(Path(fake_td.op("/project1/hero").par.file.val))
    assert report["unresolved"] == []
    assert report["complete"] is True


def test_a_map_that_points_nowhere_makes_the_readback_incomplete(fake_td, model):
    from meshy_dcc_touchdesigner.meshy_ops import import_meshy_model, inspect_meshy_model

    import_meshy_model(str(model), name="hero")
    fake_td.op("/project1/hero/Material_0").par.normalmap.val = "../touchTextures/missing"
    fake_td.op("/project1/hero/touchTextures/tex0").width = 0

    report = inspect_meshy_model("/project1/hero")

    assert report["complete"] is False
    assert {(item["material"], item["map"]) for item in report["unresolved"]} == {
        ("/project1/hero/Material_0", "normalmap"),
        ("/project1/hero/Material_0", "basecolormap"),
    }


def test_gltf_texture_expressions_are_read_even_when_their_constant_value_is_empty(fake_td, model):
    from meshy_dcc_touchdesigner.meshy_ops import import_meshy_model, inspect_meshy_model

    import_meshy_model(str(model), name="hero")
    material = fake_td.op("/project1/hero/Material_0")
    base_color = material.par.basecolormap
    base_color.val = ""
    base_color.mode = "ParMode.EXPRESSION"
    base_color.expr = "op('../touchTextures/tex0')"
    base_color.eval = lambda: fake_td.op("/project1/hero/touchTextures/tex0")
    normal = material.par.normalmap
    normal.val = ""
    normal.mode = "ParMode.EXPRESSION"
    normal.expr = "op('../touchTextures/missing')"
    report = inspect_meshy_model("/project1/hero")

    maps = report["materials"][0]["maps"]
    assert maps["basecolormap"]["resolved"] is True
    assert maps["normalmap"] == {"top": normal.expr, "resolved": False}
    assert report["complete"] is False


def test_inspect_before_the_import_has_built_anything_is_not_complete(fake_td, model):
    from meshy_dcc_touchdesigner.meshy_ops import inspect_meshy_model

    comp = fake_td.project1.create("gltfinCOMP", "empty")
    comp.par.file = str(model)
    report = inspect_meshy_model("/project1/empty")

    assert report["counts"] == {"geometry": 0, "meshes": 0, "materials": 0, "textures": 0}
    assert report["complete"] is False


@pytest.mark.parametrize(
    ("suffix", "op_type"),
    [(".fbx", "fbxCOMP"), (".usdz", "usdCOMP"), (".usd", "usdCOMP"), (".usda", "usdCOMP"), (".usdc", "usdCOMP")],
)
def test_fbx_and_usd_use_their_own_importers(fake_td, tmp_path, suffix, op_type):
    from meshy_dcc_touchdesigner.meshy_ops import import_meshy_model

    model = tmp_path / f"model{suffix}"
    if suffix == ".usdz":
        with zipfile.ZipFile(model, "w") as bundle:
            bundle.writestr("model.usdc", b"PXR-USDC")
            bundle.writestr("textures/base.png", b"png")
    else:
        model.write_bytes(b"model")

    result = import_meshy_model(str(model))

    assert result["importer"]["type"] == op_type
    assert result["operator"]["path"] == "/project1/model"
    assert fake_td.op("/project1/model").par.imp.pulses == 1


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


def _binary_fbx(path: Path, *names: bytes) -> Path:
    """A stand-in binary FBX whose textures carry these RelativeFilename values."""
    path.write_bytes(_BINARY_FBX + b"".join(_fbx_node(b"RelativeFilename", name) for name in names))
    return path


@pytest.mark.parametrize(
    "body",
    [
        _BINARY_FBX + _fbx_node(b"RelativeFilename", b"\\\\server\\share\\base.png"),
        _BINARY_FBX + _fbx_node(b"FileName", b"//server/share/base.png"),
        _BINARY_FBX + _fbx_node(b"Filename", b"file://server/share/base.png"),
        # A name that is not UTF-8 still reaches the host.
        _BINARY_FBX + _fbx_node(b"RelativeFilename", b"\\\\server\\share\\\xe9t\xe9.png"),
        # Whatever the extension, or none.
        _BINARY_FBX + _fbx_node(b"FileName", b"\\\\server\\share\\base"),
        # A video's Path property.
        _BINARY_FBX + _fbx_property(b"Path", b"XRefUrl", b"\\\\server\\share\\base.png"),
        b'; FBX 7.4.0 project file\nTexture: {\n\t\tFileName: "//server/share/base.png"\n}\n',
        b'Video: {\n\t\tP: "Path", "KString", "XRefUrl", "", "\\\\server\\share\\base.png"\n}\n',
        # Several nodes on one line, and a semicolon inside a string before the path.
        b'Texture: "Texture::a;b", "" { FileName : "\\\\server\\share\\base.png" }\n',
        # FBX 6 keeps a video's Path as a charptr property.
        b'Video: {\n\t\tProperty: "Path", "charptr", "", "//server/share/base.png"\n}\n',
        _BINARY_FBX + _fbx_property(b"Path", b"", b"\\\\server\\share\\base.png", kind=b"charptr"),
        # However many local names come first.
        _BINARY_FBX
        + b"".join(_fbx_node(b"RelativeFilename", f"texture_{number}.png".encode()) for number in range(1500))
        + _fbx_node(b"RelativeFilename", b"//server/share/base.png"),
    ],
    ids=[
        "unc",
        "forward-slash-unc",
        "file-url",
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
def test_an_fbx_naming_a_texture_on_a_network_share_is_refused(fake_td, tmp_path, body):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    model = tmp_path / "model.fbx"
    model.write_bytes(body)

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model))

    assert raised.value.code == "external_reference"
    assert fake_td.op("/project1/model") is None


@pytest.mark.parametrize("chunk", [7, 16, 64])
def test_a_remote_fbx_path_cut_by_a_read_boundary_is_still_found(fake_td, tmp_path, monkeypatch, chunk):
    from meshy_dcc_touchdesigner import meshy_ops
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, _check_fbx

    monkeypatch.setattr(meshy_ops, "_FBX_CHUNK", chunk)
    for index, path in enumerate(
        (
            _fbx_node(b"RelativeFilename", b"//server/share/base.png"),
            _fbx_property(b"Path", b"XRefUrl", b"//server/share/base.png"),
            b'\n\t\tFileName: "//server/share/base.png"\n',
        )
    ):
        model = tmp_path / f"model_{index}.fbx"
        model.write_bytes(_BINARY_FBX + b"x" * 5 + path + b"y" * 5)

        with pytest.raises(MeshyModelError) as raised:
            _check_fbx(model)

        assert raised.value.code == "external_reference"


@pytest.mark.parametrize(
    "line",
    [
        b"\t\tFileName:" + b" " * 9000 + b'"//server/share/base.png"',
        b'\t\tP: "Path",' + b" " * 9000 + b'"KString", "XRefUrl", "", "//server/share/base.png"',
    ],
    ids=["after-the-key", "before-the-key"],
)
def test_an_ascii_fbx_line_too_long_to_check_is_refused(fake_td, tmp_path, line):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, _check_fbx

    model = tmp_path / "model.fbx"
    model.write_bytes(b"; FBX 7.4.0 project file\nTexture: {\n" + line + b"\n}\n")

    with pytest.raises(MeshyModelError) as raised:
        _check_fbx(model)

    assert raised.value.code == "model_unreadable"


def test_the_fbx_is_read_in_pieces_not_memory_mapped(fake_td, tmp_path, monkeypatch):
    # An exporter that cuts the source file short while a mapping of it is read crashes the process
    # (SIGBUS) instead of raising; a plain read just comes back short.
    import mmap

    from meshy_dcc_touchdesigner.meshy_ops import _check_fbx

    def mapped(*_args, **_kwargs):
        raise AssertionError("the FBX was memory mapped")

    monkeypatch.setattr(mmap, "mmap", mapped)

    _check_fbx(_binary_fbx(tmp_path / "model.fbx", b"albedo.png"))


def _png_with_source(url: bytes) -> bytes:
    """A PNG whose own text metadata names a URL."""
    text = b"Source\x00" + url
    return b"\x89PNG\r\n\x1a\n" + len(text).to_bytes(4, "big") + b"tEXt" + text + b"\x00\x00\x00\x00"


@pytest.mark.parametrize(
    "body",
    [
        b'; FBX 7.4.0 project file\n; Reference art: "https://example.invalid/albedo.png"\n'
        b'Texture: {\n\t\tFileName: "albedo.png"\n\t\tRelativeFilename: "albedo.png"\n}\n',
        _BINARY_FBX
        + b"\x07ContentR"
        + len(_png_with_source(b"https://example.invalid/albedo.png")).to_bytes(4, "little")
        + _png_with_source(b"https://example.invalid/albedo.png")
        + _fbx_node(b"RelativeFilename", b"albedo.png"),
        # Where the scene file itself was saved, which TouchDesigner does not open.
        _BINARY_FBX + _fbx_property(b"DocumentUrl", b"Url", b"\\\\server\\share\\chair.fbx"),
        _BINARY_FBX
        + b"\x01P"
        + b"".join(_fbx_string(part) for part in (b"Original|FileName", b"KString", b"", b"", b"//server/chair.fbx")),
        b'SceneInfo: {\n\t\tP: "Original|FileName", "KString", "", "", "//server/share/chair.fbx"\n}\n',
    ],
    ids=["ascii-comment", "embedded-image-metadata", "document-url", "original-file-name", "ascii-original-file-name"],
)
def test_an_fbx_with_a_url_outside_its_texture_paths_is_accepted(fake_td, tmp_path, body):
    from meshy_dcc_touchdesigner.meshy_ops import import_meshy_model

    model = tmp_path / "model.fbx"
    model.write_bytes(body)

    assert import_meshy_model(str(model))["format"] == "fbx"


def test_an_fbx_naming_local_textures_is_accepted(fake_td, tmp_path):
    from meshy_dcc_touchdesigner.meshy_ops import import_meshy_model

    model = _binary_fbx(
        tmp_path / "model.fbx", b"texture_0.png", b"C:\\render\\texture_1.png", b"/var/tmp/texture_2.png", b"maps/a.png"
    )

    assert import_meshy_model(str(model))["format"] == "fbx"


def test_a_gltf_with_textures_beside_it_is_accepted(fake_td, tmp_path):
    from meshy_dcc_touchdesigner.meshy_ops import import_meshy_model

    (tmp_path / "textures").mkdir()
    (tmp_path / "textures" / "base.png").write_bytes(b"png")
    (tmp_path / "model.bin").write_bytes(b"\0" * 4)
    document = {
        "asset": {"version": "2.0"},
        "buffers": [{"uri": "model.bin", "byteLength": 4}, {"uri": "data:application/octet-stream;base64,AAAA"}],
        "images": [{"uri": "textures/base.png"}, {"uri": "textures/My%20Base.png"}],
    }
    model = tmp_path / "model.gltf"
    model.write_text(json.dumps(document), encoding="utf-8")

    assert import_meshy_model(str(model))["format"] == "gltf"


@pytest.mark.parametrize(
    "uri",
    [
        "../secret.png",
        "/etc/passwd",
        "file:///etc/passwd",
        "https://example.com/a.png",
        "textures/../../x.png",
        "C:/x.png",
    ],
)
def test_a_gltf_that_reaches_outside_its_folder_is_refused(fake_td, tmp_path, uri):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    folder = tmp_path / "model"
    folder.mkdir()
    model = folder / "model.gltf"
    model.write_text(json.dumps({"asset": {"version": "2.0"}, "images": [{"uri": uri}]}), encoding="utf-8")

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model))

    assert raised.value.code == "external_reference"
    assert fake_td.op("/project1/model") is None


@pytest.mark.parametrize(
    "uri",
    ["..\\outside.bin", "..%5Coutside.bin", "sub\\model.bin", "..%2Foutside.bin", "%2E%2E%2Foutside.bin"],
)
def test_backslashes_and_encoded_separators_are_refused(fake_td, tmp_path, uri):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    folder = tmp_path / "model"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "model.bin").write_bytes(b"\0" * 4)
    model = folder / "model.gltf"
    model.write_text(json.dumps({"asset": {"version": "2.0"}, "buffers": [{"uri": uri}]}), encoding="utf-8")

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model))
    assert raised.value.code == "external_reference"
    assert fake_td.op("/project1/model") is None


def test_buffers_are_checked_as_well_as_images(fake_td, tmp_path):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    folder = tmp_path / "model"
    folder.mkdir()
    (tmp_path / "outside.bin").write_bytes(b"\0" * 4)
    model = folder / "model.gltf"
    document = {"asset": {"version": "2.0"}, "buffers": [{"uri": "../outside.bin", "byteLength": 4}], "images": []}
    model.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model))
    assert raised.value.code == "external_reference"
    assert "outside.bin" in str(raised.value)


def test_a_glb_whose_json_points_outside_its_folder_is_refused(fake_td, tmp_path):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    model = _glb(tmp_path / "model.glb", {"asset": {"version": "2.0"}, "images": [{"uri": "../../home.png"}]})

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model))
    assert raised.value.code == "external_reference"


def test_a_symlinked_texture_that_leaves_the_folder_is_refused(fake_td, tmp_path):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    outside = tmp_path / "outside.png"
    outside.write_bytes(b"secret")
    folder = tmp_path / "model"
    folder.mkdir()
    (folder / "base.png").symlink_to(outside)
    model = folder / "model.gltf"
    model.write_text(json.dumps({"asset": {"version": "2.0"}, "images": [{"uri": "base.png"}]}), encoding="utf-8")

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model))
    assert raised.value.code == "external_reference"


def test_a_usdz_with_entries_outside_the_package_is_refused(fake_td, tmp_path):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    model = tmp_path / "model.usdz"
    with zipfile.ZipFile(model, "w") as bundle:
        bundle.writestr("model.usdc", b"PXR-USDC")
        bundle.writestr("../escape.png", b"png")

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model))
    assert raised.value.code == "external_reference"


@pytest.mark.parametrize("payload", [b"", b"not a glb", b"glTF\x01\x00\x00\x00\x0c\x00\x00\x00"])
def test_an_unreadable_glb_is_refused_before_touchdesigner_sees_it(fake_td, tmp_path, payload):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    model = tmp_path / "broken.glb"
    model.write_bytes(payload)

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model))
    assert raised.value.code == "model_unreadable"
    assert fake_td.op("/project1/broken") is None


@pytest.mark.parametrize("name", ["model.obj", "model.tox", "model.toe", "model.py", "model"])
def test_other_file_types_are_refused(fake_td, tmp_path, name):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    model = tmp_path / name
    model.write_bytes(b"x")

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model))
    assert raised.value.code == "unsupported_format"
    assert "GLB" in raised.value.solutions[0]


def test_a_link_named_glb_that_points_at_another_file_type_is_refused(fake_td, tmp_path):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    target = tmp_path / "project.toe"
    target.write_bytes(b"toe")
    link = tmp_path / "model.glb"
    link.symlink_to(target)

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(link))
    assert raised.value.code == "unsupported_format"


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ("relative/model.glb", "invalid_path"),
        ("https://example.com/model.glb", "invalid_path"),
        ("", "invalid_path"),
        (None, "invalid_path"),
    ],
)
def test_only_an_absolute_local_file_path_is_accepted(fake_td, value, code):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(value)
    assert raised.value.code == code


def test_a_missing_file_or_a_folder_is_refused(fake_td, tmp_path):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(tmp_path / "missing.glb"))
    assert raised.value.code == "file_not_found"
    folder = tmp_path / "folder.glb"
    folder.mkdir()
    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(folder))
    assert raised.value.code == "file_not_found"


@pytest.mark.parametrize("name", ["bad/name", "../up", "has space", "1starts_with_digit", "x" * 65])
def test_operator_names_must_be_plain_identifiers(fake_td, model, name):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model), name=name)
    assert raised.value.code == "invalid_name"


def test_the_default_name_comes_from_the_file_name(fake_td, tmp_path):
    from meshy_dcc_touchdesigner.meshy_ops import import_meshy_model

    plain = _glb(tmp_path / "Meshy Robot-v2.glb", {"asset": {"version": "2.0"}})
    digits = _glb(tmp_path / "123.glb", {"asset": {"version": "2.0"}})
    chinese = _glb(tmp_path / "机器人.glb", {"asset": {"version": "2.0"}})
    other = tmp_path / "other"
    other.mkdir()
    chinese_too = _glb(other / "小汽车.glb", {"asset": {"version": "2.0"}})

    assert import_meshy_model(str(plain))["operator"]["name"] == "Meshy_Robot_v2"
    assert import_meshy_model(str(digits))["operator"]["name"] == "meshy_123"
    first = import_meshy_model(str(chinese))["operator"]["name"]
    second = import_meshy_model(str(chinese_too))["operator"]["name"]
    assert first.startswith("meshy_model_") and second.startswith("meshy_model_") and first != second


def test_an_existing_operator_is_never_replaced(fake_td, model):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model), name="existing")
    assert raised.value.code == "operator_exists"
    assert fake_td.op("/project1/existing").OPType == "baseCOMP"


def test_the_parent_must_be_an_existing_component(fake_td, model):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model), parent_path="/nowhere")
    assert raised.value.code == "parent_not_found"


def test_a_failed_import_removes_the_new_component(fake_td, model):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    fake_td.fail_import = True
    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model), name="hero")
    assert raised.value.code == "import_failed"
    assert fake_td.op("/project1/hero") is None
    assert [child.name for child in fake_td.project1.children] == ["existing"]


def test_an_importer_without_a_known_pulse_is_reported_and_removed(monkeypatch, model):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    td = _Td(pulse=None)
    monkeypatch.setitem(sys.modules, "td", td)
    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model), name="hero")
    assert raised.value.code == "importer_unavailable"
    assert td.op("/project1/hero") is None


def test_an_older_pulse_name_is_still_found(monkeypatch, model):
    from meshy_dcc_touchdesigner.meshy_ops import import_meshy_model

    td = _Td(pulse="reimport")
    monkeypatch.setitem(sys.modules, "td", td)
    assert import_meshy_model(str(model))["importer"]["pulse"] == "reimport"


def test_inspect_rejects_paths_that_are_not_operators(fake_td):
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, inspect_meshy_model

    for path in ("relative", "/project1/../x", "/nowhere"):
        with pytest.raises(MeshyModelError) as raised:
            inspect_meshy_model(path)
        assert raised.value.code in {"invalid_path", "operator_not_found"}


# ── skill scripts ─────────────────────────────────────────────────────────────


def _script(name: str):
    import importlib.util

    path = Path(__file__).parents[1] / "src/meshy_dcc_touchdesigner/skills/meshy-touchdesigner/scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"meshy_touchdesigner_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_skill_scripts_wrap_results_and_errors(fake_td, model, tmp_path):
    imported = _script("import_model").main(path=str(model), name="hero")
    assert imported["success"] is True
    assert imported["context"]["operator"]["path"] == "/project1/hero"

    inspected = _script("inspect_model").main(path="/project1/hero")
    assert inspected["success"] is True
    assert inspected["context"]["complete"] is True

    refused = _script("import_model").main(path=str(tmp_path / "model.obj"))
    assert refused["success"] is False
    assert refused["context"]["code"] in {"unsupported_format", "file_not_found"}


@pytest.mark.parametrize(
    "value",
    [
        r"\\server\share\model.glb",
        "//server/share/model.glb",
        r"\\?\UNC\server\share\model.glb",
        r"\\.\pipe\model.glb",
        r"/\server\share\model.glb",
    ],
)
def test_a_network_path_is_refused_before_the_file_system_is_touched(fake_td, monkeypatch, value):
    from meshy_dcc_touchdesigner import meshy_ops
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    def touched(*_args, **_kwargs):
        raise AssertionError("the file system was accessed")

    monkeypatch.setattr(meshy_ops.Path, "is_file", touched)
    monkeypatch.setattr(meshy_ops.os.path, "realpath", touched)
    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(value)
    assert raised.value.code == "network_path"


def test_a_drive_mapped_to_a_network_share_is_refused_on_windows(fake_td, monkeypatch):
    import os
    import types

    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    asked = []

    def drive_type(root):
        asked.append(root)
        return 4 if root == "Z:\\" else 3  # DRIVE_REMOTE, DRIVE_FIXED

    kernel32 = types.SimpleNamespace(GetDriveTypeW=drive_type)
    monkeypatch.setitem(sys.modules, "ctypes", types.SimpleNamespace(windll=types.SimpleNamespace(kernel32=kernel32)))
    outcome = None
    with pytest.MonkeyPatch.context() as windows:
        windows.setattr(os, "name", "nt")
        try:
            import_meshy_model("Z:\\models\\model.glb")
        except Exception as exc:  # judged after os.name is restored
            outcome = exc
    assert isinstance(outcome, MeshyModelError), repr(outcome)
    assert outcome.code == "network_path"
    assert asked == ["Z:\\"]


def test_an_operator_pattern_is_refused_rather_than_matched(fake_td, monkeypatch, model):
    import fnmatch

    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model, inspect_meshy_model

    def pattern_op(path):
        return next((fake_td._ops[name] for name in sorted(fake_td._ops) if fnmatch.fnmatchcase(name, path)), None)

    monkeypatch.setattr(fake_td, "op", pattern_op)
    for call in (lambda: inspect_meshy_model("/project1/exist*"), lambda: import_meshy_model(str(model), "/proj*")):
        with pytest.raises(MeshyModelError) as raised:
            call()
        assert raised.value.code == "invalid_path"


def test_a_local_link_to_a_network_share_is_refused_without_opening_it(fake_td, tmp_path, monkeypatch):
    from meshy_dcc_touchdesigner import meshy_ops
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "remote").symlink_to("//server/share")
    (tmp_path / "link.glb").symlink_to(tmp_path / "models" / "remote" / "model.glb")

    def opened(*_args, **_kwargs):
        raise AssertionError("the link target was opened")

    monkeypatch.setattr(meshy_ops.Path, "is_file", opened)
    monkeypatch.setattr(meshy_ops.os.path, "realpath", opened)
    for value in (tmp_path / "link.glb", tmp_path / "models" / "remote" / "model.glb"):
        with pytest.raises(MeshyModelError) as raised:
            import_meshy_model(str(value))
        assert raised.value.code == "network_path"


def test_a_gltf_image_behind_a_link_to_a_network_share_is_refused_without_opening_it(fake_td, tmp_path, monkeypatch):
    from meshy_dcc_touchdesigner import meshy_ops
    from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model

    (tmp_path / "remote").symlink_to("//server/share")
    model = _glb(tmp_path / "model.glb", {"asset": {"version": "2.0"}, "images": [{"uri": "remote/base.png"}]})
    real_realpath = meshy_ops.os.path.realpath

    def realpath(path):
        if "remote" in str(path):
            raise AssertionError("the link to the network share was followed")
        return real_realpath(path)

    monkeypatch.setattr(meshy_ops.os.path, "realpath", realpath)
    with pytest.raises(MeshyModelError) as raised:
        import_meshy_model(str(model))
    assert raised.value.code == "external_reference"
