"""Behaviour tests for the Houdini ``import_to_scene`` material contract.

Regression cover for the silent material drop: ``material_mode`` used to be
accepted, schema-validated and then ignored, so ``as_authored`` reported
``success: true`` with zero materials and no warning.
"""

from __future__ import annotations

import importlib.util
import json
import struct
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from skill_loader import skill_script_import_context

_SKILLS_ROOT = Path(__file__).parent.parent / "src" / "meshy_dcc_houdini" / "skills"
_SCRIPT_DIR = _SKILLS_ROOT / "houdini-import-to-scene" / "scripts"
_SCRIPT = _SCRIPT_DIR / "import_to_scene.py"


# ---------------------------------------------------------------------------
# HOM doubles
# ---------------------------------------------------------------------------


class FakeParmTuple:
    def __init__(self, name: str, size: int = 3) -> None:
        self._name = name
        self.values = [0.0] * size

    def name(self) -> str:
        return self._name

    def set(self, values: Any) -> None:
        self.values = list(values)

    def eval(self) -> List[float]:
        return list(self.values)


class FakeParm:
    def __init__(self, name: str, value: Any = 0.0) -> None:
        self._name = name
        self.value = value

    def name(self) -> str:
        return self._name

    def set(self, value: Any) -> None:
        self.value = value

    def eval(self) -> Any:
        return self.value


class FakeScalarParmTuple:
    """Real Houdini also returns a one-component parm tuple for a scalar parm."""

    def __init__(self, parm: FakeParm) -> None:
        self._parm = parm

    def name(self) -> str:
        return self._parm.name()

    def set(self, values: Any) -> None:
        values = list(values)
        if len(values) != 1:
            raise ValueError("a scalar parm tuple takes one value")
        self._parm.set(values[0])

    def eval(self) -> List[Any]:
        return [self._parm.eval()]


# parm tuples / scalar parms exposed per node type, mirroring real Houdini.
# emitcolor starts black here so a test catches an import that leans on Houdini's
# default for it (white on a fresh Houdini 22 node, but a user can change it).
_NODE_PARM_TUPLES = {"principledshader::2.0": {"basecolor": 3, "emitcolor": 3}, "principledshader": {"basecolor": 3}}
_NODE_PARMS = {
    "geo": {"scale": 1.0, "shop_materialpath": ""},
    "file": {"file": ""},
    # Houdini 22 creates gltf::2.0 for "gltf"; its file parm is gltffile.
    "gltf": {"gltffile": ""},
    "principledshader::2.0": {
        "metallic": 0.0,
        "rough": 1.0,
        "opacity": 1.0,
        "basecolor_texture": "",
        "basecolor_useTexture": 0,
        # Texture parms of the other channels, as SideFX documents them.
        "metallic_texture": "",
        "metallic_useTexture": 0,
        # Which component a scalar map reads: 0 luminance, 1 red, 2 green, 3 blue.
        "metallic_monoChannel": 0,
        "rough_texture": "",
        "rough_useTexture": 0,
        "rough_monoChannel": 0,
        "baseBumpAndNormal_enable": 0,
        "baseBumpAndNormal_type": "bump",
        "baseNormal_texture": "",
        "baseBump_bumpTexture": "",
        "occlusion_texture": "",
        "occlusion_useTexture": 0,
        "occlusion_textureColorSpace": "auto",
        "emitcolor_texture": "",
        "emitcolor_useTexture": 0,
        "emitint": 0.0,
        "dispTex_enable": 0,
        "dispTex_texture": "",
    },
    "principledshader": {
        "metallic": 0.0,
        "rough": 1.0,
        "opacity": 1.0,
        "emitcolor": 0.0,
        "basecolor_texture": "",
        "basecolor_useTexture": 0,
    },
    "matnet": {},
}


class FakeNode:
    def __init__(self, path: str, type_name: str, parent: Optional["FakeNode"], registry: Dict[str, Any]) -> None:
        self._path = path
        self._type = type_name
        self._parent = parent
        self.registry = registry
        self._children: Dict[str, "FakeNode"] = {}
        self.parms = {name: FakeParm(name, value) for name, value in _NODE_PARMS.get(type_name, {}).items()}
        self.parm_tuples = {
            name: FakeParmTuple(name, size) for name, size in _NODE_PARM_TUPLES.get(type_name, {}).items()
        }
        self.comment = ""
        self.user_data: Dict[str, Any] = {}
        self.cooked = 0
        self.hard_locked = False
        self.cook_errors: List[str] = []
        registry[path] = self

    # -- identity ---------------------------------------------------------
    def path(self) -> str:
        return self._path

    def name(self) -> str:
        return self._path.rsplit("/", 1)[-1]

    def type(self) -> Any:
        return type("Type", (), {"name": lambda _self=None, t=self._type: t})()

    def parent(self) -> Optional["FakeNode"]:
        return self._parent

    def children(self) -> List["FakeNode"]:
        return list(self._children.values())

    def node(self, name: str) -> Any:
        return self._children.get(name)

    # -- graph ------------------------------------------------------------
    def createNode(self, node_type: str, node_name: Optional[str] = None) -> "FakeNode":
        name = node_name or node_type.replace(":", "_") + "1"
        if name in self._children:
            suffix = 2
            while "{0}{1}".format(name, suffix) in self._children:
                suffix += 1
            name = "{0}{1}".format(name, suffix)
        prefix = "" if self._path == "/" else self._path
        child = FakeNode("{0}/{1}".format(prefix, name), node_type, self, self.registry)
        self._children[name] = child
        return child

    # -- parameters -------------------------------------------------------
    def parm(self, name: str) -> Optional[FakeParm]:
        return self.parms.get(name)

    def parmTuple(self, name: str) -> Any:
        if name in self.parm_tuples:
            return self.parm_tuples[name]
        return FakeScalarParmTuple(self.parms[name]) if name in self.parms else None

    def setParms(self, values: Dict[str, Any]) -> None:
        for key, value in values.items():
            parm = self.parms.setdefault(key, FakeParm(key))
            parm.set(value)

    def setComment(self, comment: str) -> None:
        self.comment = comment

    def setUserData(self, key: str, value: Any) -> None:
        self.user_data[key] = value

    def cook(self, force: bool = False) -> None:
        self.cooked += 1

    def errors(self) -> List[str]:
        return list(self.cook_errors)

    def geometry(self) -> Any:
        # A reader that cooked a triangle; tests replace this for empty reads.
        return SimpleNamespace(intrinsicValue={"pointcount": 3, "primitivecount": 1}.get)

    def setHardLocked(self, on: bool) -> None:
        self.hard_locked = on

    def destroy(self) -> None:
        self.registry.pop(self._path, None)


class FakeHipFile:
    """``hou.hipFile`` for an unsaved scene unless *path* is given."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path

    def isNewFile(self) -> bool:
        return self._path is None

    def path(self) -> str:
        return str(self._path) if self._path else "untitled.hip"


class FakeHou:
    """Minimal HOM stand-in with a path registry rooted at ``/``."""

    def __init__(self, home: Optional[Path] = None) -> None:
        self.registry: Dict[str, Any] = {}
        self.root = FakeNode("/", "root", None, self.registry)
        self.obj = self.root.createNode("obj", "obj")
        self.hipFile = FakeHipFile()
        self._home = home

    def node(self, path: str) -> Any:
        return self.registry.get(path)

    def homeHoudiniDirectory(self) -> str:
        if self._home is None:
            raise RuntimeError("this FakeHou has no Houdini home directory")
        return str(self._home)


@pytest.fixture()
def hou(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeHou:
    fake = FakeHou(tmp_path / "houdini_home")
    monkeypatch.setitem(sys.modules, "hou", fake)
    return fake


def _load_helper() -> ModuleType:
    helper = _SCRIPT_DIR / "_asset_material_import.py"
    spec = importlib.util.spec_from_file_location("test_asset_material_import", helper)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    with skill_script_import_context(spec):
        spec.loader.exec_module(module)
    return module


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("test_import_to_scene_script", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    with skill_script_import_context(spec):
        spec.loader.exec_module(module)
    return module


@pytest.fixture()
def script() -> ModuleType:
    return _load_script()


# ---------------------------------------------------------------------------
# Carrier fixtures
# ---------------------------------------------------------------------------


def _pad(data: bytes, fill: bytes = b" ") -> bytes:
    remainder = len(data) % 4
    return data + fill * (4 - remainder if remainder else 0)


def write_glb(path: Path, materials: List[Dict[str, Any]], referenced: Optional[List[int]] = None) -> Path:
    """Write a minimal GLB carrying *materials* (default: all referenced)."""
    document = {
        "asset": {"version": "2.0"},
        "meshes": [
            {
                "primitives": [
                    {"attributes": {"POSITION": 0}, "material": index}
                    for index in (referenced if referenced is not None else range(len(materials)))
                ]
            }
        ],
        "materials": materials,
    }
    payload = _pad(json.dumps(document).encode("utf-8"), b" ")
    total = 12 + 8 + len(payload)
    header = struct.pack("<III", 0x46546C67, 2, total)
    chunk = struct.pack("<II", len(payload), 0x4E4F534A)
    path.write_bytes(header + chunk + payload)
    return path


def write_obj_with_mtl(path: Path) -> Path:
    mtl = "\n".join(
        [
            "newmtl brushed_metal",
            "Kd 0.72 0.45 0.20",
            "Ks 0.90 0.90 0.90",
            "Ns 120.0",
            "d 1.0",
            "",
        ]
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    (path.parent / "asset.mtl").write_text(mtl, encoding="utf-8")
    path.write_text(
        "\n".join(["mtllib asset.mtl", "v 0 0 0", "v 1 0 0", "v 0 1 0", "usemtl brushed_metal", "f 1 2 3", ""]),
        encoding="utf-8",
    )
    return path


USDA_PREVIEW_SURFACE = """#usda 1.0
def Material "brushed_metal" {
    token outputs:surface.connect = </brushed_metal/PreviewSurface.outputs:surface>
    def Shader "PreviewSurface" {
        uniform token info:id = "UsdPreviewSurface"
        color3f inputs:diffuseColor = (0.72, 0.45, 0.2)
        float inputs:metallic = 1.0
        float inputs:roughness = 0.28
        token outputs:surface
    }
}
"""


def write_usda(path: Path) -> Path:
    path.write_text(USDA_PREVIEW_SURFACE, encoding="utf-8")
    return path


class _FakeUsdInput:
    """Stands in for ``UsdShade.Input``; unauthored inputs return ``None``."""

    def __init__(self, value: Any) -> None:
        self._value = value

    def Get(self) -> Any:
        return self._value


class _FakeVec3f(tuple):
    """Stands in for ``Gf.Vec3f``: iterable, but not a plain list/tuple."""

    def __new__(cls, r: float, g: float, b: float) -> "_FakeVec3f":
        return super().__new__(cls, (r, g, b))


class _FakeUsdShader:
    """Stands in for ``UsdShade.Shader``."""

    def __init__(self, inputs: Dict[str, Any]) -> None:
        self._inputs = inputs

    def GetInput(self, name: str) -> Optional[_FakeUsdInput]:
        if name not in self._inputs:
            # Real pxr returns an Input object whose Get() is None.
            return _FakeUsdInput(None)
        return _FakeUsdInput(self._inputs[name])


def _descriptor(path: Path, fmt: str, asset_id: str = "showcase_gltf") -> Dict[str, Any]:
    return {
        "asset_id": asset_id,
        "variants": [{"local_path": str(path), "format": fmt, "preferred": True}],
        "unit_hint": "meter",
        "meters_per_unit": 1.0,
        "up_axis": "y",
    }


def _warnings(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    return list(result.get("context", {}).get("warnings") or [])


def _extra(result: Dict[str, Any]) -> Dict[str, Any]:
    return dict(result.get("context", {}).get("extra") or {})


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestMaterialModeAsAuthored:
    def test_gltf_materials_are_imported_and_bound(self, script: ModuleType, hou: FakeHou, tmp_path: Path) -> None:
        carrier = write_glb(
            tmp_path / "showcase.glb",
            [
                {
                    "name": "brushed_metal",
                    "pbrMetallicRoughness": {
                        "baseColorFactor": [0.72, 0.45, 0.20, 1.0],
                        "metallicFactor": 1.0,
                        "roughnessFactor": 0.28,
                    },
                }
            ],
        )

        result = script.import_to_scene(_descriptor(carrier, "glb"), material_mode="as_authored")

        assert result["success"] is True
        material_path = "/mat/showcase_gltf_brushed_metal"
        assert _extra(result)["materials_imported"] == 1
        assert _extra(result)["material_paths"] == [material_path]
        assert _extra(result)["material_assignments"] == [
            {"object": "/obj/showcase_gltf", "material": material_path, "parm": "shop_materialpath"}
        ]
        assert _warnings(result) == []

        shader = hou.registry[material_path]
        assert shader.parm_tuples["basecolor"].values == [0.72, 0.45, 0.20]
        assert shader.parms["metallic"].value == 1.0
        assert shader.parms["rough"].value == 0.28
        assert hou.registry["/obj/showcase_gltf"].parms["shop_materialpath"].value == material_path
        # Material nodes are reported alongside the geometry nodes.
        assert material_path in result["context"]["imported_nodes"]

    def test_obj_mtl_materials_are_imported(self, script: ModuleType, hou: FakeHou, tmp_path: Path) -> None:
        carrier = write_obj_with_mtl(tmp_path / "asset.obj")

        result = script.import_to_scene(_descriptor(carrier, "obj"), material_mode="as_authored")

        assert result["success"] is True
        assert _extra(result)["materials_imported"] == 1
        shader = hou.registry["/mat/showcase_gltf_brushed_metal"]
        assert shader.parm_tuples["basecolor"].values == [0.72, 0.45, 0.20]
        assert 0.0 < shader.parms["rough"].value < 0.3  # Ns 120 -> glossy
        assert shader.parms["metallic"].value > 0.5  # bright Ks -> metallic
        assert _warnings(result) == []


def _write_textured_obj(root: Path, map_line: str) -> Path:
    """An OBJ in *root* whose MTL carries *map_line* after the base material."""
    carrier = write_obj_with_mtl(root / "asset.obj")
    with (root / "asset.mtl").open("a", encoding="utf-8") as handle:
        handle.write(map_line + "\n")
    return carrier


class TestObjDiffuseTextures:
    @pytest.mark.parametrize("quoted_texture", [False, True])
    def test_nested_mtl_resolves_texture_relative_to_sidecar(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path, quoted_texture: bool
    ) -> None:
        material_dir = tmp_path / "materials with spaces"
        texture = material_dir / "textures" / "hull paint.png"
        texture.parent.mkdir(parents=True)
        texture.write_bytes(b"texture")
        reference = "textures/hull paint.png"
        if quoted_texture:
            reference = '"' + reference + '"'
        (material_dir / "boat material.mtl").write_text(
            'newmtl "hull paint"\nKd 0.8 0.7 0.6\nNs 10\nmap_Kd ' + reference + "\n", encoding="utf-8"
        )
        carrier = tmp_path / "boat.obj"
        carrier.write_text(
            'mtllib "materials with spaces/boat material.mtl"\nusemtl "hull paint"\nv 0 0 0\n', encoding="utf-8"
        )

        result = script.import_to_scene(_descriptor(carrier, "obj"))

        assert _extra(result)["status"] == "as_authored"
        assert _warnings(result) == []
        shader = hou.registry["/mat/showcase_gltf_hull_paint"]
        # The shader reads a copy kept outside the import folder, which the caller may delete.
        bound = Path(shader.parm("basecolor_texture").eval())
        assert bound == tmp_path / "houdini_home" / "meshy_dcc" / "tex" / "showcase_gltf" / "hull paint.png"
        assert bound.read_bytes() == b"texture"
        assert shader.parm("basecolor_useTexture").eval() == 1

    @pytest.mark.parametrize(
        "reference, reason",
        [
            ("textures/missing.png", "local file"),
            ("-s 2 2 2 textures/hull.png", "options"),
            ("../outside.png", "local file"),
            ("link.png", "local file"),
        ],
    )
    def test_unavailable_texture_reports_partial_material(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path, reference: str, reason: str
    ) -> None:
        root = tmp_path / "asset"
        root.mkdir()
        (tmp_path / "outside.png").write_bytes(b"texture")
        try:
            (root / "link.png").symlink_to(tmp_path / "outside.png")
        except OSError:
            pytest.skip("symlinks are not available")
        carrier = _write_textured_obj(root, "map_Kd " + reference)

        result = script.import_to_scene(_descriptor(carrier, "obj"))

        extra = _extra(result)
        assert result["success"] is True
        assert extra["status"] == "partial"
        assert extra["materials_imported"] == 1
        assert len(extra["unapplied_required"]) == 1
        assert "base_color_texture" in extra["unapplied_required"][0]
        assert reason in extra["unapplied_required"][0]
        assert [warning["code"] for warning in _warnings(result)] == ["material_fallback"]
        assert hou.registry["/mat/showcase_gltf_brushed_metal"].parm("basecolor_useTexture").eval() == 0

    def test_mtl_symlink_outside_the_asset_folder_is_not_read(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path
    ) -> None:
        root = tmp_path / "asset"
        root.mkdir()
        outside = write_obj_with_mtl(tmp_path / "outside" / "asset.obj")
        carrier = root / "asset.obj"
        carrier.write_text(outside.read_text(encoding="utf-8"), encoding="utf-8")
        try:
            (root / "asset.mtl").symlink_to(tmp_path / "outside" / "asset.mtl")
        except OSError:
            pytest.skip("symlinks are not available")

        result = script.import_to_scene(_descriptor(carrier, "obj"))

        assert _extra(result)["status"] == "carrier_unreadable"
        assert _extra(result)["materials_imported"] == 0

    @pytest.mark.parametrize(
        "reference",
        ["https://example.invalid/texture.png", "file:///texture.png", "//host/share/x.png", r"\\host\share\x.png"],
    )
    def test_remote_texture_reference_is_rejected_before_file_access(
        self, reference: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        helper = _load_helper()

        def _unexpected_stat(path: str) -> bool:
            pytest.fail("Remote path reached file access: " + path)

        monkeypatch.setattr(helper.os.path, "isfile", _unexpected_stat)
        assert helper._local_file_path(str(tmp_path), reference, str(tmp_path)) is None

    @pytest.mark.parametrize("missing_parm", ["basecolor_texture", "basecolor_useTexture"])
    def test_missing_texture_shader_parm_reports_partial_material(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_parm: str
    ) -> None:
        original = FakeNode.__init__

        def _init_without_texture_parm(
            self: FakeNode, path: str, type_name: str, parent: Any, registry: Dict[str, Any]
        ) -> None:
            original(self, path, type_name, parent, registry)
            self.parms.pop(missing_parm, None)

        monkeypatch.setattr(FakeNode, "__init__", _init_without_texture_parm)
        (tmp_path / "diffuse.png").write_bytes(b"texture")
        carrier = _write_textured_obj(tmp_path, "map_Kd diffuse.png")

        result = script.import_to_scene(_descriptor(carrier, "obj"))

        assert _extra(result)["status"] == "partial"
        assert _extra(result)["unapplied_required"] == ["/mat/showcase_gltf_brushed_metal:base_color_texture"]
        assert [warning["code"] for warning in _warnings(result)] == ["material_fallback"]


class TestUsdMaterials:
    """USD coverage.  The pxr-dependent case is skipped when pxr is absent."""

    def test_shader_spec_reads_vec3f_colours(self) -> None:
        module = _load_helper()
        shader = _FakeUsdShader(
            {
                "diffuseColor": _FakeVec3f(0.72, 0.45, 0.20),
                "metallic": 1.0,
                "roughness": 0.28,
            }
        )

        spec = module._shader_spec(shader, "brushed_metal")

        assert spec["base_color"] == [0.72, 0.45, 0.2]
        assert spec["metallic"] == 1.0
        assert round(spec["roughness"], 3) == 0.28
        assert spec["emissive"] is None

    def test_surface_shader_accepts_tuple_return(self) -> None:
        """Modern pxr returns (shader, sourceName, attributeType)."""
        module = _load_helper()
        shader = _FakeUsdShader({"diffuseColor": (0.1, 0.2, 0.3)})

        class _FakeUsdShade:
            @staticmethod
            def Shader(prim: Any) -> Any:
                return prim

        class _FakeMaterial:
            @staticmethod
            def ComputeSurfaceSource() -> Any:
                return (shader, "surface", "output")

        assert module._surface_shader(_FakeMaterial(), _FakeUsdShade) is shader

    def test_usd_materials_are_imported_with_real_pxr(self, script: ModuleType, hou: FakeHou, tmp_path: Path) -> None:
        pytest.importorskip("pxr")
        carrier = write_usda(tmp_path / "asset.usda")

        result = script.import_to_scene(_descriptor(carrier, "usd"), material_mode="as_authored")

        assert result["success"] is True
        assert _extra(result)["status"] == "as_authored"
        assert _extra(result)["materials_imported"] == 1
        assert _warnings(result) == []
        shader = hou.registry["/mat/showcase_gltf_brushed_metal"]
        assert shader.parm_tuples["basecolor"].values == [0.72, 0.45, 0.2]
        assert shader.parms["metallic"].value == 1.0
        assert round(shader.parms["rough"].value, 3) == 0.28


class TestMaterialModeIsNotSilent:
    def test_unsupported_carrier_warns_instead_of_lying(self, script: ModuleType, hou: FakeHou, tmp_path: Path) -> None:
        carrier = tmp_path / "showcase.fbx"
        carrier.write_bytes(b"not a real fbx")

        result = script.import_to_scene(_descriptor(carrier, "fbx"), material_mode="as_authored")

        assert result["success"] is True  # geometry import still succeeded
        warnings = _warnings(result)
        assert [w["code"] for w in warnings] == ["material_fallback"]
        assert "as_authored" in warnings[0]["message"]
        assert _extra(result)["materials_imported"] == 0
        assert _extra(result)["status"] == "unsupported_format"
        assert "material_fallback" in result["prompt"]
        assert "not honoured" in result["message"]

    def test_broken_carrier_warns(self, script: ModuleType, hou: FakeHou, tmp_path: Path) -> None:
        carrier = tmp_path / "broken.glb"
        carrier.write_bytes(b"\x00\x01\x02not-a-glb")

        result = script.import_to_scene(_descriptor(carrier, "glb"), material_mode="as_authored")

        assert result["success"] is True
        assert [w["code"] for w in _warnings(result)] == ["material_fallback"]
        assert _extra(result)["materials_imported"] == 0

    def test_carrier_without_materials_does_not_warn(self, script: ModuleType, hou: FakeHou, tmp_path: Path) -> None:
        carrier = write_glb(tmp_path / "untextured.glb", [], referenced=[])

        result = script.import_to_scene(_descriptor(carrier, "glb"), material_mode="as_authored")

        assert result["success"] is True
        assert _warnings(result) == []
        assert _extra(result)["materials_imported"] == 0
        assert _extra(result)["status"] == "no_materials"

    def test_obj_without_mtl_sidecar_warns(self, script: ModuleType, hou: FakeHou, tmp_path: Path) -> None:
        carrier = tmp_path / "asset.obj"
        carrier.write_text("mtllib asset.mtl\nusemtl brushed_metal\nv 0 0 0\n", encoding="utf-8")

        result = script.import_to_scene(_descriptor(carrier, "obj"), material_mode="as_authored")

        assert result["success"] is True
        assert _extra(result)["status"] == "carrier_unreadable"
        assert [w["code"] for w in _warnings(result)] == ["material_fallback"]
        assert "mtllib" in _warnings(result)[0]["message"]

    def test_obj_with_unknown_usemtl_name_warns(self, script: ModuleType, hou: FakeHou, tmp_path: Path) -> None:
        (tmp_path / "asset.mtl").write_text("newmtl other\nKd 0.1 0.1 0.1\n", encoding="utf-8")
        carrier = tmp_path / "asset.obj"
        carrier.write_text("mtllib asset.mtl\nusemtl missing_name\nv 0 0 0\n", encoding="utf-8")

        result = script.import_to_scene(_descriptor(carrier, "obj"), material_mode="as_authored")

        assert _extra(result)["status"] == "carrier_unreadable"
        assert [w["code"] for w in _warnings(result)] == ["material_fallback"]

    def test_gltf_with_out_of_range_material_index_warns(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path
    ) -> None:
        carrier = write_glb(
            tmp_path / "dangling.glb",
            [{"name": "only_one", "pbrMetallicRoughness": {"baseColorFactor": [1, 1, 1, 1]}}],
            referenced=[5],
        )

        result = script.import_to_scene(_descriptor(carrier, "glb"), material_mode="as_authored")

        assert _extra(result)["status"] == "carrier_unreadable"
        assert [w["code"] for w in _warnings(result)] == ["material_fallback"]

    def test_unexpanded_path_still_decodes_materials(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`~/env` paths must reach the material decoder, not only the File SOP."""
        carrier = write_glb(
            tmp_path / "showcase.glb",
            [
                {
                    "name": "brushed_metal",
                    "pbrMetallicRoughness": {"baseColorFactor": [0.72, 0.45, 0.20, 1.0], "metallicFactor": 1.0},
                }
            ],
        )
        monkeypatch.setenv("MESHY_DCC_TEST_ASSETS", str(tmp_path))
        descriptor = _descriptor(Path("$MESHY_DCC_TEST_ASSETS/showcase.glb"), "glb")

        result = script.import_to_scene(descriptor, material_mode="as_authored")

        assert result["success"] is True
        assert _extra(result)["materials_imported"] == 1
        assert _warnings(result) == []
        # The File SOP cannot parse glTF (Houdini 21: "Expected array object"); the GLTF SOP reads it.
        assert hou.registry["/obj/showcase_gltf/gltf1"].parms["gltffile"].value == str(carrier)

    def test_missing_base_color_parm_warns_instead_of_reporting_success(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A shader that cannot carry the base look must not report as_authored."""
        original = FakeNode.__init__

        def _init_without_color(
            self: FakeNode, path: str, type_name: str, parent: Any, registry: Dict[str, Any]
        ) -> None:
            original(self, path, type_name, parent, registry)
            self.parm_tuples.pop("basecolor", None)

        monkeypatch.setattr(FakeNode, "__init__", _init_without_color)
        carrier = write_glb(
            tmp_path / "showcase.glb",
            [{"name": "brushed_metal", "pbrMetallicRoughness": {"baseColorFactor": [0.72, 0.45, 0.20, 1.0]}}],
        )

        result = script.import_to_scene(_descriptor(carrier, "glb"), material_mode="as_authored")

        assert _extra(result)["materials_imported"] == 1
        assert _extra(result)["unapplied_required"] == ["/mat/showcase_gltf_brushed_metal:base_color"]
        assert [w["code"] for w in _warnings(result)] == ["material_fallback"]

    def test_default_result_is_never_silent_about_materials(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path
    ) -> None:
        """Regression: the default call used to ignore material_mode entirely."""
        carrier = tmp_path / "showcase.fbx"
        carrier.write_bytes(b"x")

        result = script.import_to_scene(_descriptor(carrier, "fbx"))

        assert _extra(result)["material_mode"] == "as_authored"
        assert _warnings(result), "default material_mode must not drop materials silently"


def _glb_bytes(*chunks: bytes) -> bytes:
    """A GLB header followed by raw chunk bytes; the header's total length is honest."""
    body = b"".join(chunks)
    return struct.pack("<III", 0x46546C67, 2, 12 + len(body)) + body


def _fake_pxr(monkeypatch: pytest.MonkeyPatch, prims: List[Any], open_error: Optional[Exception] = None) -> None:
    """Install a ``pxr`` whose stage holds *prims*: a (name, shader) pair per Material prim."""

    class _Prim:
        def __init__(self, name: str, shader: Any) -> None:
            self.name, self.shader = name, shader

        def IsA(self, _kind: Any) -> bool:
            return True

        def GetName(self) -> str:
            return self.name

    class _Material:
        def __init__(self, prim: _Prim) -> None:
            self.prim = prim

        def ComputeSurfaceSource(self) -> Any:
            return None if self.prim.shader is None else (self.prim.shader, "surface", "output")

    class _Stage:
        @staticmethod
        def Open(_path: str) -> Any:
            if open_error is not None:
                raise open_error
            return SimpleNamespace(Traverse=lambda: [_Prim(name, shader) for name, shader in prims])

    pxr = ModuleType("pxr")
    pxr.Usd = SimpleNamespace(Stage=_Stage)
    pxr.UsdShade = SimpleNamespace(Material=_Material, Shader=lambda prim: prim)
    monkeypatch.setitem(sys.modules, "pxr", pxr)


_PREVIEW = {"diffuseColor": (0.72, 0.45, 0.2), "metallic": 1.0, "roughness": 0.28}


class TestLostMaterialsAreCounted:
    """``materials_lost`` is what the carrier declares minus what reached the scene."""

    def test_clean_import_loses_nothing(self, script: ModuleType, hou: FakeHou, tmp_path: Path) -> None:
        carrier = write_glb(tmp_path / "ok.glb", [{"name": "a", "pbrMetallicRoughness": {}}])

        result = script.import_to_scene(_descriptor(carrier, "glb"), material_mode="as_authored")

        extra = _extra(result)
        assert (extra["status"], extra["materials_detected"], extra["materials_imported"]) == ("as_authored", 1, 1)
        assert extra["materials_lost"] == 0
        assert _warnings(result) == []

    @pytest.mark.parametrize(
        "carrier_bytes, why",
        [
            (struct.pack("<I", 0x46546C67), "truncated"),
            (_glb_bytes(struct.pack("<II", 4096, 0x4E4F534A) + b"{}"), "claims 4096 byte(s)"),
            (_glb_bytes(struct.pack("<II", 4, 0x004E4942) + b"\x00" * 4, struct.pack("<II", 0, 0)), "no JSON chunk"),
        ],
        ids=["short-header", "json-chunk-past-end", "no-json-chunk"],
    )
    def test_truncated_glb_is_unreadable_not_materialless(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path, carrier_bytes: bytes, why: str
    ) -> None:
        carrier = tmp_path / "cut.glb"
        carrier.write_bytes(carrier_bytes)

        result = script.import_to_scene(_descriptor(carrier, "glb"), material_mode="as_authored")

        assert _extra(result)["status"] == "carrier_unreadable"
        assert _extra(result)["materials_imported"] == 0
        assert [w["code"] for w in _warnings(result)] == ["material_fallback"]
        assert why in _warnings(result)[0]["message"]

    def test_obj_that_names_materials_it_cannot_supply_counts_them_as_lost(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path
    ) -> None:
        carrier = tmp_path / "asset.obj"
        carrier.write_text("mtllib gone.mtl\nusemtl a\nusemtl b\nv 0 0 0\n", encoding="utf-8")

        extra = _extra(script.import_to_scene(_descriptor(carrier, "obj"), material_mode="as_authored"))

        assert (extra["materials_detected"], extra["materials_imported"], extra["materials_lost"]) == (2, 0, 2)

    def test_usd_that_is_partly_readable_keeps_the_readable_material_and_reports_the_rest(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _fake_pxr(monkeypatch, [("preview", _FakeUsdShader(_PREVIEW)), ("arnold_look", _FakeUsdShader({}))])
        carrier = write_usda(tmp_path / "asset.usda")

        result = script.import_to_scene(_descriptor(carrier, "usd"), material_mode="as_authored")

        extra = _extra(result)
        assert extra["status"] == "carrier_unreadable"  # never as_authored with a material lost
        assert (extra["materials_detected"], extra["materials_imported"], extra["materials_lost"]) == (2, 1, 1)
        assert extra["material_paths"] == ["/mat/showcase_gltf_preview"]
        assert [w["code"] for w in _warnings(result)] == ["material_fallback"]
        assert "arnold_look" in _warnings(result)[0]["message"]
        assert "1 lost" in result["message"]

    def test_usd_with_only_unreadable_shaders_loses_them_all(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Arnold / MaterialX surfaces resolve through UsdShade but author no UsdPreviewSurface input.
        _fake_pxr(monkeypatch, [("standard_surface", _FakeUsdShader({"base_color": (1, 0, 0)}))])
        carrier = write_usda(tmp_path / "asset.usda")

        extra = _extra(script.import_to_scene(_descriptor(carrier, "usd"), material_mode="as_authored"))

        assert extra["status"] == "carrier_unreadable"
        assert (extra["materials_detected"], extra["materials_imported"], extra["materials_lost"]) == (1, 0, 1)

    def test_unopenable_usd_stage_is_unreadable_not_materialless(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _fake_pxr(monkeypatch, [], open_error=RuntimeError("corrupt layer"))
        carrier = write_usda(tmp_path / "asset.usda")

        result = script.import_to_scene(_descriptor(carrier, "usd"), material_mode="as_authored")

        assert _extra(result)["status"] == "carrier_unreadable"
        assert "corrupt layer" in _warnings(result)[0]["message"]

    def test_shader_without_a_readable_base_colour_has_no_spec(self) -> None:
        module = _load_helper()

        assert module._shader_spec(_FakeUsdShader({}), "arnold") is None
        # metallic/roughness alone would keep half a look on a neutral grey.
        assert module._shader_spec(_FakeUsdShader({"metallic": 1.0, "roughness": 0.2}), "half") is None
        assert module._shader_spec(_FakeUsdShader({"diffuseColor": (0.1, 0.2, 0.3)}), "ok")["metallic"] == 0.0

    def test_material_no_node_can_be_created_for_is_lost(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        original = FakeNode.createNode

        def _create(self: FakeNode, node_type: str, node_name: Optional[str] = None) -> FakeNode:
            if node_name and node_name.endswith("second"):
                raise RuntimeError("cannot create")
            return original(self, node_type, node_name)

        monkeypatch.setattr(FakeNode, "createNode", _create)
        carrier = write_glb(
            tmp_path / "two.glb",
            [{"name": "first", "pbrMetallicRoughness": {}}, {"name": "second", "pbrMetallicRoughness": {}}],
        )

        result = script.import_to_scene(_descriptor(carrier, "glb"), material_mode="as_authored")

        extra = _extra(result)
        assert (extra["materials_detected"], extra["materials_imported"], extra["materials_lost"]) == (2, 1, 1)
        assert extra["status"] == "import_incomplete"
        assert [w["code"] for w in _warnings(result)] == ["material_fallback"]
        assert "second" in _warnings(result)[0]["message"]

    def test_default_gray_that_could_not_be_created_is_lost(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        original = FakeNode.createNode

        def _create(self: FakeNode, node_type: str, node_name: Optional[str] = None) -> FakeNode:
            if node_type == "matnet":
                raise RuntimeError("no material network")
            return original(self, node_type, node_name)

        monkeypatch.setattr(FakeNode, "createNode", _create)
        carrier = write_glb(tmp_path / "ok.glb", [])

        extra = _extra(script.import_to_scene(_descriptor(carrier, "glb"), material_mode="default_gray"))

        assert (extra["status"], extra["materials_imported"], extra["materials_lost"]) == ("failed", 0, 1)


class TestMaterialModeVariants:
    def test_skip_creates_nothing_and_stays_quiet(self, script: ModuleType, hou: FakeHou, tmp_path: Path) -> None:
        carrier = write_glb(
            tmp_path / "showcase.glb",
            [{"name": "brushed_metal", "pbrMetallicRoughness": {"baseColorFactor": [1, 1, 1, 1]}}],
        )

        result = script.import_to_scene(_descriptor(carrier, "glb"), material_mode="skip")

        assert result["success"] is True
        assert _extra(result)["materials_imported"] == 0
        assert _warnings(result) == []
        assert hou.node("/mat") is None

    def test_default_gray_creates_a_neutral_material(self, script: ModuleType, hou: FakeHou, tmp_path: Path) -> None:
        carrier = tmp_path / "showcase.fbx"
        carrier.write_bytes(b"x")

        result = script.import_to_scene(_descriptor(carrier, "fbx"), material_mode="default_gray")

        assert result["success"] is True
        material_path = "/mat/showcase_gltf_default_gray"
        assert _extra(result)["material_paths"] == [material_path]
        assert hou.registry[material_path].parm_tuples["basecolor"].values == [0.5, 0.5, 0.5]
        assert hou.registry["/obj/showcase_gltf"].parms["shop_materialpath"].value == material_path
        assert _warnings(result) == []

    def test_unknown_mode_is_rejected(self, script: ModuleType, hou: FakeHou, tmp_path: Path) -> None:
        carrier = tmp_path / "showcase.fbx"
        carrier.write_bytes(b"x")

        result = script.import_to_scene(_descriptor(carrier, "fbx"), material_mode="as_dauthored")

        assert result["success"] is False
        assert "material_mode" in result["message"]
        assert result["context"]["supported_modes"] == ["as_authored", "default_gray", "skip"]


class TestGeometryImportUnchanged:
    def test_geometry_nodes_and_asset_id_are_still_reported(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path
    ) -> None:
        carrier = tmp_path / "showcase.fbx"
        carrier.write_bytes(b"x")

        result = script.import_to_scene(_descriptor(carrier, "fbx"), material_mode="skip")

        assert result["context"]["imported_nodes"] == ["/obj/showcase_gltf", "/obj/showcase_gltf/file1"]
        assert hou.registry["/obj/showcase_gltf"].user_data["meshy_dcc_asset_id"] == "showcase_gltf"

    def test_missing_file_still_fails(self, script: ModuleType, hou: FakeHou, tmp_path: Path) -> None:
        carrier = tmp_path / "missing.bgeo"

        result = script.import_to_scene(_descriptor(carrier, "bgeo"))

        assert result["success"] is False

    def test_unreadable_file_fails_and_leaves_no_container(
        self, script: ModuleType, hou: FakeHou, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A cook error used to be a warning on a success with an empty geo node."""
        carrier = tmp_path / "showcase.fbx"
        carrier.write_bytes(b"x")

        def _fail(self: FakeNode, force: bool = False) -> None:
            raise RuntimeError("Error while cooking.")

        monkeypatch.setattr(FakeNode, "cook", _fail)

        result = script.import_to_scene(_descriptor(carrier, "fbx"), material_mode="skip")

        assert result["success"] is False
        assert "Error while cooking" in json.dumps(result)
        assert hou.node("/obj/showcase_gltf") is None
