#!/usr/bin/env python3
"""Use one connector's Linux package the way a user does, through Meshy DCC Core.

    linux_e2e.py <host> --package <zip> --core <meshy-dcc> [--app <program>]

Installs the package from a local copy of its catalog entry
(linux_catalog.json), starts the connector, imports a model and reads it back,
checks what a bad file and a stopped connector report, stops it, removes it and
compares the project with what was there before. Everything, HOME included,
lives in a temporary directory. For Linux CI: Core's gateway takes its default
port, so do not run this where Meshy DCC Core is in use. --app is the
real application, which the connector must find by itself; an AppImage is put
into ~/Applications first. Blender and Godot need a display (Xvfb will do).
Unity is the exception: its editor needs a licence to start, so --app only has
to be found, and its compiler builds the connector's editor package.
"""

from __future__ import annotations

import argparse
import difflib
import functools
import hashlib
import http.server
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import zlib

CATALOG = Path(__file__).with_name("linux_catalog.json")
# The test model: a 1 x 2 x 3 box, 12 triangles, one 2 x 2 texture.
SIZE = (1.0, 2.0, 3.0)
LOGS = ".local/share/meshy-dcc/log/"
# Connectors that come with an uninstaller, and what it takes before the project.
UNINSTALLERS = {"godot": [], "unity": ["--project"]}


def expect(what: str, actual, expected) -> None:
    if actual != expected:
        raise SystemExit(f"FAILED {what}: got {actual!r}, expected {expected!r}")
    print(f"ok   {what}: {actual!r}")


def png() -> bytes:
    """A 2 x 2 RGB image."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"\0\xff\0\0\0\xff\0" + b"\0\0\0\xff\xff\xff\xff"
    header = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def box() -> tuple[list[tuple[float, ...]], list[tuple[float, float]]]:
    """The box as 36 corners, three per triangle and outward facing, with their UVs."""
    points, uvs = [], []
    for axis in range(3):
        for side in (0, 1):
            quad = []
            for u, v in ((0, 0), (1, 0), (1, 1), (0, 1)):
                corner = [0, 0, 0]
                corner[axis], corner[(axis + 1) % 3], corner[(axis + 2) % 3] = side, u, v
                quad.append((tuple(c * s for c, s in zip(corner, SIZE)), (float(u), float(v))))
            for index in (0, 1, 2, 0, 2, 3) if side else (0, 2, 1, 0, 3, 2):
                points.append(quad[index][0])
                uvs.append(quad[index][1])
    return points, uvs


def write_usda(folder: Path) -> Path:
    """The model as a USD layer beside its texture."""
    points, uvs = box()
    (folder / "model.png").write_bytes(png())
    layer = folder / "model.usda"
    layer.write_text(
        f"""#usda 1.0
(
    defaultPrim = "Model"
    metersPerUnit = 1
    upAxis = "Y"
)
def Xform "Model"
{{
    def Mesh "Mesh" (prepend apiSchemas = ["MaterialBindingAPI"])
    {{
        int[] faceVertexCounts = {[3] * 12}
        int[] faceVertexIndices = {list(range(36))}
        point3f[] points = {points}
        texCoord2f[] primvars:st = {uvs} (interpolation = "vertex")
        uniform token subdivisionScheme = "none"
        rel material:binding = </Model/Material>
    }}
    def Material "Material"
    {{
        token outputs:surface.connect = </Model/Material/Surface.outputs:surface>
        def Shader "Surface"
        {{
            uniform token info:id = "UsdPreviewSurface"
            color3f inputs:diffuseColor.connect = </Model/Material/Texture.outputs:rgb>
            token outputs:surface
        }}
        def Shader "Texture"
        {{
            uniform token info:id = "UsdUVTexture"
            asset inputs:file = @./model.png@
            float2 inputs:st.connect = </Model/Material/UV.outputs:result>
            float3 outputs:rgb
        }}
        def Shader "UV"
        {{
            uniform token info:id = "UsdPrimvarReader_float2"
            string inputs:varname = "st"
            float2 outputs:result
        }}
    }}
}}
"""
    )
    return layer


def write_glb(folder: Path) -> Path:
    """The model as a GLB with its texture inside."""
    points, uvs = box()
    parts = [
        b"".join(struct.pack("<3f", *point) for point in points),
        b"".join(struct.pack("<2f", *uv) for uv in uvs),
        struct.pack("<36H", *range(36)),
        png(),
    ]
    binary, views = b"", []
    for part in parts:
        views.append({"buffer": 0, "byteOffset": len(binary), "byteLength": len(part)})
        binary += part.ljust(-(-len(part) // 4) * 4, b"\0")
    scene = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0, "name": "Model"}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "TEXCOORD_0": 1}, "indices": 2, "material": 0}]}],
        "materials": [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}],
        "textures": [{"source": 0}],
        "images": [{"bufferView": 3, "mimeType": "image/png"}],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 36, "type": "VEC3", "min": [0, 0, 0], "max": SIZE},
            {"bufferView": 1, "componentType": 5126, "count": 36, "type": "VEC2"},
            {"bufferView": 2, "componentType": 5123, "count": 36, "type": "SCALAR"},
        ],
        "bufferViews": views,
        "buffers": [{"byteLength": len(binary)}],
    }
    text = json.dumps(scene).encode()
    text = text.ljust(-(-len(text) // 4) * 4)
    chunks = struct.pack("<I4s", len(text), b"JSON") + text + struct.pack("<I4s", len(binary), b"BIN\0") + binary
    model = folder / "model.glb"
    model.write_bytes(struct.pack("<4sII", b"glTF", 2, 12 + len(chunks)) + chunks)
    return model


def write_stl(folder: Path) -> Path:
    """The model as a binary STL."""
    points, _ = box()
    facets = [struct.pack("<12fH", 0, 0, 0, *sum(points[i : i + 3], ()), 0) for i in range(0, 36, 3)]
    model = folder / "model.stl"
    model.write_bytes(bytes(80) + struct.pack("<I", len(facets)) + b"".join(facets))
    return model


def read_stl(model: Path) -> tuple[int, list[float]]:
    """Triangle count and size of a binary STL."""
    data = model.read_bytes()
    count = struct.unpack_from("<I", data, 80)[0]
    points = [struct.unpack_from("<3f", data, 84 + 50 * i + 12 * (j + 1)) for i in range(count) for j in range(3)]
    return count, [round(max(axis) - min(axis), 3) for axis in zip(*points)]


def files(folder: Path) -> dict[str, str]:
    """Every file under *folder* with its digest."""
    return {
        str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


class Session:
    """One connector installed in a throwaway home."""

    def __init__(self, host: str, package: Path, core: Path, work: Path, app: Path | None) -> None:
        self.host, self.core, self.work = host, core.resolve(), work
        self.home, self.project = work / "home", work / "project"
        self.data = self.home / ".local/share/meshy-dcc"
        for folder in (self.home, self.project):
            folder.mkdir()
        (self.project / "notes.txt").write_text("the user's own file\n")
        hidden = ("XDG_", "MESHY_DCC_", "BLENDER_")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(hidden)} | {"HOME": str(self.home)}
        self.catalog = work / "catalog.json"
        self.package = self.serve(package)
        self.instance = self.short = ""
        if app and app.suffix == ".AppImage":
            (self.home / "Applications").mkdir()
            app = Path(shutil.copy(app, self.home / "Applications"))
            app.chmod(0o755)
        self.app = app

    def serve(self, package: Path) -> Path:
        """Serve the package on loopback and point its catalog entry there."""
        folder = self.work / "served"
        folder.mkdir()
        shutil.copy(package, folder)
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(folder))
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        catalog = json.loads(CATALOG.read_text())
        [entry] = [e for e in catalog["entries"] if self.host in e["dcc"]]
        entry["version"] = "0.0.1"
        entry["install"]["platforms"]["linux-x86_64"] |= {
            "url": f"http://127.0.0.1:{server.server_port}/{package.name}",
            "sha256": hashlib.sha256(package.read_bytes()).hexdigest(),
        }
        self.catalog.write_text(json.dumps(catalog | {"entries": [entry]}))
        return self.data / "adapters" / entry["name"] / entry["version"] / package.stem

    def cli(self, *args: str, fails: bool | None = False) -> dict:
        """Run meshy-dcc and return its JSON; ``fails`` is whether it must fail, None for either."""
        run = subprocess.run(
            [str(self.core), *args], env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600
        )
        if fails is not None and (run.returncode != 0) != fails:
            raise SystemExit(f"meshy-dcc {' '.join(args)} exited with {run.returncode}\n{run.stdout}\n{run.stderr}")
        try:
            return json.loads(run.stdout or run.stderr)  # an error report goes to stderr
        except ValueError:
            raise SystemExit(f"meshy-dcc {' '.join(args)} printed no JSON\n{run.stdout}\n{run.stderr}") from None

    def install(self, *args: str) -> None:
        report = self.cli(
            "install", "--dcc-type", self.host, "--catalog", str(self.catalog), "--execute", "--json", *args
        )
        expect("install", report["status"] in ("ok", "partial"), True)

    def check_extracted(self) -> None:
        programs = [*self.package.glob("bin/*"), *self.package.glob("python/bin/python3*")]
        modes = {str(p.relative_to(self.package)): oct(p.stat().st_mode & 0o777) for p in programs}
        print(modes)
        expect("Core extracts programs as executable", len(modes) >= 2 and set(modes.values()) == {"0o755"}, True)

    def start(self) -> None:
        report = self.cli(
            "start-instance", "--dcc-type", self.host, "--project", str(self.project),
            "--wait-ready", "--yes", "--output", "json", "--timeout-secs", "180",
        )  # fmt: skip
        self.instance = report["instance_id"]
        self.short = self.instance.replace("-", "")[:8]
        print(f"ok   started {self.host} instance {self.instance}")

    def wait_for_import(self) -> None:
        """Wait for the connector's next heartbeat, which declares that it can import."""
        started = time.monotonic()
        while '"scene_import"' not in json.dumps(self.cli("list", "--output", "json")):
            if time.monotonic() - started > 60:
                raise SystemExit("FAILED the connector never declared scene import")
            time.sleep(1)
        print(f"ok   import is offered {time.monotonic() - started:.0f} s after the start")

    def load(self, skill: str) -> None:
        self.cli("load-skill", skill, "--instance-id", self.instance, "--output", "json")

    def call(self, tool: str, fails: bool | None = False, **arguments) -> dict:
        """Call a tool and return the result it reports."""
        slug = f"{self.host}.{self.short}.{tool}"
        report = self.cli("call", slug, "--wait", "--json", json.dumps(arguments), "--output", "json", fails=fails)
        if "content" in report:  # a finished job
            report = {"output": json.loads(report["content"][0]["text"])["result"]}
        print(json.dumps(report)[:1000])
        return report.get("output") or report

    def refused(self, what: str, code: str, tool: str, **arguments) -> None:
        """The call fails with this stable error code and leaves the project as it was."""
        before = files(self.project)
        result = self.call(tool, fails=None, **arguments)
        expect(what, (result["success"], result["error"]), (False, code))
        expect(f"{what} changes nothing", files(self.project) == before, True)

    def app_json(self, *args: str) -> list:
        """Run the real application on its own; it writes JSON to the file named by $RESULT."""
        result = self.work / "result.json"
        command = [str(self.app), *args]
        run = subprocess.run(command, env=self.env | {"RESULT": str(result)}, capture_output=True, text=True)
        if not result.is_file():
            raise SystemExit(f"{command} wrote no result\n{run.stdout}\n{run.stderr}")
        return json.loads(result.read_text())

    def python(self, code: str) -> list:
        """Run *code* in the package's own Python, outside the connector, and return the JSON it prints."""
        command = [str(self.package / "python/bin/python3.11"), "-I", "-c", code, str(self.project)]
        return json.loads(subprocess.run(command, env=self.env, check=True, capture_output=True, text=True).stdout)

    def stop(self, tool: str, asks: str = "") -> None:
        """Stop the connector, then see what a call to it reports.

        ``asks`` is why it wants --discard-unsaved, for one that cannot tell whether work is unsaved.
        """
        stop = ("stop-instance", "--dcc-type", self.host, "--instance-id", self.instance, "--output", "json")
        if asks:
            expect("a plain stop", self.cli(*stop, fails=True)["error"]["details"]["reason"], asks)
        self.cli(*stop, *(["--discard-unsaved"] if asks else []))
        deadline = time.monotonic() + 30
        while running := self.processes():
            if time.monotonic() > deadline:
                raise SystemExit("FAILED still running after the stop: " + "\n".join(running))
            time.sleep(0.5)
        print("ok   neither the connector nor the application is left after the stop")
        report = self.cli("call", f"{self.host}.{self.short}.{tool}", "--output", "json", fails=True)
        expect("calling the stopped connector", report["error"]["details"]["reason"], "instance_offline")

    def processes(self) -> list[str]:
        """Command lines of the application and of what runs from this session's directory, Core itself aside."""
        listed = subprocess.run(["ps", "-eo", "args"], check=True, capture_output=True, text=True).stdout
        return [
            line for line in listed.splitlines()
            if (str(self.work) in line and str(self.core) not in line) or (self.app and line.startswith(str(self.app)))
        ]  # fmt: skip

    def remove(self) -> None:
        """What the removal guide says for a per-project connector."""
        if self.host in UNINSTALLERS:
            command = [str(self.package / f"bin/meshy-dcc-{self.host}-sidecar"), "uninstall", *UNINSTALLERS[self.host]]
            subprocess.run([*command, str(self.project), "--yes", "--json"], env=self.env, check=True)
            # Unity's keeps the folder and its .gitignore, which the guide says to delete.
            left = sorted(files(self.project / ".meshy-dcc"))
            expect("the uninstaller leaves in .meshy-dcc", left, [".gitignore"] if self.host == "unity" else [])
        shutil.rmtree(self.project / ".meshy-dcc", ignore_errors=self.host == "godot")
        shutil.rmtree(self.package.parents[1])
        for record in (self.data / "installs").glob(f"{self.host}*.json"):
            record.unlink()
        # Core keeps its own log folder, and makes an empty folder for the user's skills.
        # Godot and Unity keep settings of their own there, under their own names.
        left = [name for name in files(self.home) if self.host in name and "meshy" in name and not name.startswith(LOGS)]
        expect("connector files left at home", left, [])


def openusd(session: Session) -> None:
    models = session.work / "models"
    models.mkdir()
    model = write_usda(models)
    (models / "broken.usdz").write_bytes(b"not a model")
    before = files(session.project)

    session.install("--project", str(session.project))
    session.check_extracted()
    session.start()
    session.load("meshy-openusd")
    session.refused(
        "a broken file", "model_unreadable", "meshy_openusd__import_model", model_path=str(models / "broken.usdz")
    )
    session.call("meshy_openusd__import_model", model_path=str(model))
    found = session.call("meshy_openusd__inspect_model")["context"]
    counts = [found[key] for key in ("mesh_count", "face_count", "point_count", "texture_count", "complete")]
    expect("the connector reads back", counts, [1, 12, 36, 1, True])
    session.stop("meshy_openusd__inspect_model")

    reopened = session.python("""
import json, sys
from pxr import Usd, UsdGeom, UsdShade
stage = Usd.Stage.Open(sys.argv[1] + "/scene.usda")
meshes = [prim for prim in stage.Traverse() if prim.IsA(UsdGeom.Mesh)]
box = UsdGeom.BBoxCache(0, ["default"]).ComputeWorldBound(stage.GetPseudoRoot()).ComputeAlignedRange()
textures = [UsdShade.Shader(prim).GetInput("file").Get() for prim in stage.Traverse()
            if prim.IsA(UsdShade.Shader) and UsdShade.Shader(prim).GetInput("file")]
print(json.dumps([len(meshes), list(box.GetSize()), [bool(texture.resolvedPath) for texture in textures]]))
""")
    expect("OpenUSD reopens the scene: meshes, size, textures found", reopened, [1, list(SIZE), [True]])
    session.remove()
    expect("the project keeps the user's files", files(session.project).items() >= before.items(), True)
    expect("and the imported model", sorted(files(session.project)), ["assets/model.usdz", "notes.txt", "scene.usda"])


def blender(session: Session) -> None:
    models = session.work / "models"
    models.mkdir()
    model = write_glb(models)
    (models / "broken.glb").write_bytes(b"not a model")
    config = session.home / ".config/blender"
    [version] = [path.name for path in session.app.parent.iterdir() if path.name[0].isdigit()]
    mine = config / version / "scripts/startup/mine.py"
    mine.parent.mkdir(parents=True)
    mine.write_text("# the user's own script\n")

    session.install()
    session.start()
    session.wait_for_import()
    failed = session.cli(
        "import", "--instance-id", session.instance, "--path", str(models / "broken.glb"), "--output", "json", fails=True
    )  # fmt: skip
    expect("a broken file", failed["error"]["details"]["reason"], "import_failed")
    done = session.cli("import", "--instance-id", session.instance, "--path", str(model), "--output", "json")
    expect("the import", (done["status"], done["readback"]["imported_nodes"]), ("ok", ["Model"]))
    session.load("blender-scene")
    scene = session.project / "scene.blend"
    session.call("blender_scene__save_scene", filepath=str(scene))
    session.stop("blender_scene__get_scene_info", asks="unsaved_state_unknown")

    reopened = session.app_json("--background", "--factory-startup", str(scene), "--python-expr", """
import bpy, json, os
model = next(o for o in bpy.data.objects if o.name.startswith("Model"))
model.data.calc_loop_triangles()
images = [n.image for n in model.active_material.node_tree.nodes if n.type == "TEX_IMAGE"]
json.dump([len(model.data.loop_triangles), [round(v, 3) for v in model.dimensions],
           [[*i.size, i.packed_file is not None] for i in images]], open(os.environ["RESULT"], "w"))
""")  # fmt: skip
    # glTF is Y-up and Blender Z-up.
    expect("Blender reopens the scene: triangles, size, textures", reopened, [12, [1, 3, 2], [[2, 2, True]]])

    subprocess.run(
        [str(session.app), "--command", "extension", "remove", "user_default.meshy_dcc_blender"],
        env=session.env, check=True,
    )  # fmt: skip
    (session.data / "installs/blender.json").unlink()
    (session.home / ".meshy-dcc/registry/launch-plans/blender.json").unlink()
    left = [name for name in files(session.home) if "meshy" in name and "blender" in name and not name.startswith(LOGS)]
    expect("connector files left at home", left, [])
    expect("the user's script stays", mine.read_text(), "# the user's own script\n")
    expect("the project", sorted(files(session.project)), ["notes.txt", "scene.blend"])


def freecad(session: Session) -> None:
    model = write_glb(session.project)
    broken = session.project / "broken.glb"
    broken.write_bytes(b"not a model")
    before = files(session.project)

    session.install("--project", str(session.project))
    session.check_extracted()
    session.start()
    document = str(session.project / "scene.FCStd")
    session.load("freecad-session")
    session.load("freecad-modeling")
    session.call("freecad_session__create_document", path=document)
    session.refused(
        "a broken file", "BridgeError", "freecad_modeling__import_geometry",
        document_path=document, input_path=str(broken), object_name="Broken",
    )  # fmt: skip
    session.call("freecad_modeling__import_geometry", document_path=document, input_path=str(model), object_name="Model")
    session.stop("freecad_session__get_status")

    script = session.work / "read.py"
    script.write_text(f"""
import FreeCAD, Mesh, json, os
objects = FreeCAD.openDocument({document!r}).Objects
json.dump([[o.Name, o.Mesh.CountFacets, [round(v, 2) for v in (o.Mesh.BoundBox.XLength, o.Mesh.BoundBox.YLength,
           o.Mesh.BoundBox.ZLength)]] for o in objects], open(os.environ["RESULT"], "w"))
""")
    reopened = session.app_json(*(["freecadcmd"] if session.app.suffix == ".AppImage" else []), str(script))
    # FreeCAD is Z-up and works in millimetres; it keeps no materials of a mesh.
    expect("FreeCAD reopens the document: triangles, size", reopened, [["Model", 12, [1000, 3000, 2000]]])
    session.remove()
    expect("the project keeps the user's files", files(session.project).items() >= before.items(), True)
    expect("and the document", sorted(files(session.project).keys() - before.keys()), ["scene.FCStd"])


def openscad(session: Session) -> None:
    model = write_stl(session.project)
    broken = session.project / "broken.stl"
    broken.write_bytes(b"not a model")
    before = files(session.project)

    session.install("--project", str(session.project))
    session.check_extracted()
    session.start()
    session.load("meshy-openscad")
    session.load("openscad-pipeline")
    source, stl, preview = (session.project / f"on_base.{kind}" for kind in ("scad", "stl", "png"))
    session.refused(
        "a broken file", "ValueError", "meshy_openscad__write_print_base",
        output_path=str(source), mesh_path=str(broken), base_shape="none",
    )  # fmt: skip
    session.call(
        "meshy_openscad__write_print_base", output_path=str(source), mesh_path=str(model), base_shape="none"
    )  # fmt: skip
    session.call("openscad_pipeline__export_model", source_path=str(source), output_path=str(stl))
    session.call(
        "openscad_pipeline__render_preview", source_path=str(source), output_path=str(preview), width=200, height=100
    )
    session.stop("openscad_pipeline__get_status")

    # STL carries triangles only: no texture to look for.
    expect("the exported STL: triangles, size", read_stl(stl), (12, list(SIZE)))
    expect("the preview's size", struct.unpack_from(">II", preview.read_bytes(), 16), (200, 100))
    session.remove()
    expect("the project keeps the user's files", files(session.project).items() >= before.items(), True)
    made = sorted(files(session.project).keys() - before.keys())
    expect("and what was made", made, ["on_base.png", "on_base.scad", "on_base.stl"])


# As Godot's project manager writes it.
GODOT_PROJECT = """; Engine configuration file.
; It's best edited using the editor UI and not directly,
; since the parameters that go here are not all obvious.
;
; Format:
;   [section] ; section goes between []
;   param=value ; assign values to parameters

config_version=5

[application]

config/name="The user's game"
run/main_scene="res://main.tscn"
config/features=PackedStringArray("VERSION")

[rendering]

renderer/rendering_method="gl_compatibility"
"""
GODOT_READ = """extends SceneTree

func _initialize() -> void:
	var root: Node = load("res://main.tscn").instantiate()
	var found := []
	for item in root.find_children("*", "MeshInstance3D", true, false):
		var triangles := 0
		for surface in item.mesh.get_surface_count():
			triangles += item.mesh.surface_get_arrays(surface)[Mesh.ARRAY_INDEX].size() / 3
		var size: Vector3 = item.mesh.get_aabb().size
		var texture: Texture2D = item.mesh.surface_get_material(0).albedo_texture
		found.append([triangles, [size.x, size.y, size.z], [texture.get_width(), texture.get_height()]])
	root.free()
	FileAccess.open(OS.get_environment("RESULT"), FileAccess.WRITE).store_string(JSON.stringify(found))
	quit()
"""


def godot_settings(text: str) -> dict[str, list[str]]:
    """The settings of a project.godot by section, without comments and empty sections."""
    sections: dict[str, list[str]] = {}
    name = ""
    for line in text.splitlines():
        if line.startswith("["):
            name = line
        elif line and not line.startswith(";"):
            sections.setdefault(name, []).append(line)
    return sections


def godot(session: Session) -> None:
    models = session.work / "models"
    models.mkdir()
    model = write_glb(models)
    (models / "broken.glb").write_bytes(b"not a model")
    # A GLB on the outside: only Godot's own importer can tell that its mesh data is missing.
    (models / "damaged.glb").write_bytes(model.read_bytes().replace(b'"bufferView": 0', b'"bufferView": 9'))
    project_file = session.project / "project.godot"
    version = subprocess.run([str(session.app), "--version"], check=True, capture_output=True, text=True).stdout
    project_file.write_text(GODOT_PROJECT.replace("VERSION", ".".join(version.split(".")[:2])))
    (session.project / "main.tscn").write_text('[gd_scene format=3]\n\n[node name="Main" type="Node3D"]\n')
    (session.project / "mine.gd").write_text("extends Node\n")
    # The user has worked in this project before: Godot has written its own files.
    opened = [str(session.app), "--headless", "--editor", "--quit", "--path", str(session.project)]
    subprocess.run(opened, env=session.env, check=True, timeout=180)

    def mine() -> dict[str, str]:
        return {name: digest for name, digest in files(session.project).items() if not name.startswith(".godot/")}

    before, project_text = mine(), project_file.read_text()
    session.install("--project", str(session.project))
    session.check_extracted()
    session.start()
    session.wait_for_import()
    session.load("godot-scene-management")
    session.load("godot-scene")
    session.load("meshy-godot")
    session.call("godot_scene_management__open_scene", path="res://main.tscn")

    def imported(path: Path, fails: bool = False) -> dict:
        """Import through Core, and see that the answer does not wait for a timeout."""
        began = time.monotonic()
        report = session.cli(
            "import", "--instance-id", session.instance, "--path", str(path), "--output", "json", fails=fails
        )  # fmt: skip
        print(json.dumps(report)[:1000])
        expect(f"{path.name} is answered within 60 s", time.monotonic() - began < 60, True)
        return report

    for name in ("broken.glb", "damaged.glb"):
        expect(f"{name} fails", imported(models / name, True)["error"]["details"]["reason"], "import_failed")
    expect("neither leaves a file", list(session.project.glob("assets/imports/*")), [])
    done = imported(model)
    expect("the import", (done["status"], done["readback"]["imported_nodes"]), ("ok", ["model"]))
    found = session.call("meshy_godot__inspect_model", node_path="model")["context"]
    print(json.dumps(found))
    stop = ("stop-instance", "--dcc-type", "godot", "--instance-id", session.instance, "--output", "json")
    refused = session.cli(*stop, fails=True)["error"]["details"]["reason"]
    expect("a stop with an unsaved scene", refused, "unsaved_changes")
    session.call("godot_scene__save_scene")
    dirty = session.call("meshy_godot__session")["context"]["dirty"]
    expect("saved, or Godot is too old to say", dirty in (False, None), True)
    session.stop("godot_scene__inspect_scene", asks="unsaved_changes" if dirty is None else "")

    session.remove()
    changed = sorted(name for name, digest in before.items() if mine().get(name) != digest)
    print("".join(difflib.unified_diff(project_text.splitlines(True), project_file.read_text().splitlines(True))))
    # The scene has the model in it now, and project.godot keeps an empty [autoload] section.
    expect("the user's files stay", set(changed) <= {"main.tscn", "project.godot"}, True)
    expect("so do the project's settings", godot_settings(project_file.read_text()), godot_settings(project_text))
    made = sorted(mine().keys() - before.keys())
    expect("and what was imported", all(name.startswith("assets/imports/model/") for name in made), True)
    print(made)
    left = [name for name in files(session.project) if "meshy" in name]
    expect("connector files left in the project", left, [])
    script = session.work / "read.gd"
    script.write_text(GODOT_READ)
    reopened = session.app_json("--headless", "--path", str(session.project), "--script", str(script))
    expect("Godot reopens the scene without the connector: triangles, size, texture", reopened,
           [[12, list(SIZE), [2, 2]]])  # fmt: skip


def compile_editor_package(package: Path, data: Path, version: str, work: Path) -> None:
    """Compile the editor package with the compiler and libraries in the data folder of a Unity 6 Editor."""
    [compiler] = data.rglob("DotNetSdk/sdk/*/Roslyn/bincore/csc.dll")
    libraries = [*data.rglob("Managed/UnityEngine/*.dll"), *data.rglob("UnityReferenceAssemblies/unity-4.8-api/*.dll"),
                 *data.rglob("UnityReferenceAssemblies/unity-4.8-api/Facades/*.dll")]  # fmt: skip
    major, minor = (int(part) for part in version.split(".")[:2])
    versions = [f"{y}_{m}" for y, last in ((2018, 4), (2019, 4), (2020, 3), (2021, 3), (2022, 3), (2023, 3))
                for m in range(1, last + 1)] + [f"6000_{m}" for m in range(minor + 1)]  # fmt: skip
    expect("the editor is a Unity 6", major, 6000)
    defines = ["UNITY_EDITOR", "UNITY_EDITOR_LINUX", "UNITY_6000", *(f"UNITY_{v}_OR_NEWER" for v in versions)]
    sources = sorted((package / "Editor").glob("*.cs"))
    library = work / "MeshyDcc.Unity.Editor.dll"
    answers = work / "compile.rsp"
    lines = ["-target:library", "-nostdlib+", "-langversion:9.0", f'-out:"{library}"', f"-define:{';'.join(defines)}"]
    answers.write_text("\n".join([*lines, *(f'-r:"{x}"' for x in libraries), *(f'"{x}"' for x in sources)]))
    command = [str(compiler.parents[4] / "dotnet"), str(compiler), "-noconfig", f"@{answers}"]
    run = subprocess.run(command, capture_output=True, text=True)
    errors = [line for line in run.stdout.splitlines() if ": error " in line or line.startswith("error ")]
    expect(f"{len(sources)} C# files compile", (run.returncode, errors[:20]), (0, []))


def unity(session: Session) -> None:
    editor = session.app.resolve()
    version = editor.parents[1].name
    models = session.work / "models"
    models.mkdir()
    (models / "broken.fbx").write_bytes(b"not a model")
    for name, text in {
        "Assets/Mine.cs": "public class Mine {}\n",
        "Packages/manifest.json": '{"dependencies": {}}\n',
        "ProjectSettings/ProjectVersion.txt": f"m_EditorVersion: {version}\n",
    }.items():
        (session.project / name).parent.mkdir(exist_ok=True)
        (session.project / name).write_text(text)
    before = files(session.project)

    def recorded() -> str:
        return json.loads((session.project / ".meshy-dcc/launch-plan.json").read_text())["executable"]

    # Where Unity Hub puts editors, then the folder set in the Hub instead.
    default = session.home / "Unity/Hub/Editor"
    default.mkdir(parents=True)
    (default / version).symlink_to(editor.parents[1])
    session.install("--project", str(session.project))
    session.check_extracted()
    expect("the editor in the Hub's default folder", recorded(), str(editor))
    (session.project / ".meshy-dcc/launch-plan.json").unlink()
    (default / version).unlink()
    hub = session.home / ".config/unityhub"
    hub.mkdir(parents=True)
    (hub / "secondaryInstallPath.json").write_text(json.dumps(str(editor.parents[2])))
    session.install("--project", str(session.project))
    expect("the editor in the folder set in the Hub", recorded(), str(editor))
    package = session.project / "Packages/ai.meshy.dcc"
    compile_editor_package(package, editor.parent / "Data", version, session.work)

    # What the editor package runs when Unity opens the project; a sleeping process stands for Unity.
    host = subprocess.Popen(["sleep", "600"])
    pid_file = session.work / "sidecar.pid"
    options = ["--bridge-port", "13852", "--watch-pid", str(host.pid), "--pid-file", str(pid_file)]
    launcher = str(session.package / "bin/meshy-dcc-unity-sidecar")
    sidecar = subprocess.Popen([launcher, *options], env=session.env | {"MESHY_DCC_UNITY_VERSION": version})
    try:
        # Core lists the sidecar until its first check finds no Unity behind it, a few
        # seconds later; read the registry, where it stays, and wait for that check.
        session.cli("list", "--output", "json")  # starts Core's gateway, which checks
        registry = session.home / ".meshy-dcc/registry/services.json"
        deadline = time.monotonic() + 60
        while True:
            rows = json.loads(registry.read_text()) if registry.is_file() else []
            row = next((row for row in rows if row["dcc_type"] == "unity"), {})
            if row.get("status") == "booting" and "scene_import" in json.dumps(row):
                break
            if time.monotonic() > deadline:
                raise SystemExit(f"FAILED the sidecar's registry entry: {row}")
            time.sleep(0.5)
        print("ok   the sidecar declares that it can import, and Core sees that Unity is not there")
        session.instance = row["instance_id"]
        session.short = session.instance.replace("-", "")[:8]
        began = time.monotonic()
        failed = session.cli("import", "--instance-id", session.instance, "--path", str(models / "broken.fbx"),
                             "--output", "json", fails=True)  # fmt: skip
        expect("an import without Unity", failed["error"]["details"]["reason"], "instance_not_found")
        expect("an import without Unity is answered at once", time.monotonic() - began < 30, True)
    finally:
        host.kill()
        host.wait()
    expect("the sidecar ends with Unity", sidecar.wait(timeout=30), 0)
    expect("and removes its pid file", pid_file.exists(), False)
    report = session.cli("call", f"unity.{session.short}.unity_diagnostics__ping", "--output", "json", fails=True)
    expect("calling the stopped connector", report["error"]["details"]["reason"], "instance_offline")

    session.remove()
    expect("the project is as it was", files(session.project), before)


HOSTS = {
    "blender": blender,
    "freecad": freecad,
    "godot": godot,
    "openscad": openscad,
    "openusd": openusd,
    "unity": unity,
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("host", choices=sorted(HOSTS))
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--core", type=Path, required=True, help="the Linux meshy-dcc program")
    parser.add_argument("--app", type=Path, help="the application's program")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="meshy-e2e-") as folder:
        session = Session(args.host, args.package, args.core, Path(folder), args.app)
        try:
            HOSTS[args.host](session)
        finally:
            subprocess.run([str(session.core), "gateway", "stop"], env=session.env, check=False)
    print(f"{args.host}: passed")


if __name__ == "__main__":
    main()
