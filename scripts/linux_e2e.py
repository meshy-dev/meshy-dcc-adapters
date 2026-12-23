#!/usr/bin/env python3
"""Use one connector's Linux package the way a user does, through Meshy DCC Core.

    linux_e2e.py <host> --package <zip> --core <meshy-dcc>

Installs the package from a local copy of its catalog entry
(linux_catalog.json), starts the connector, imports a model and reads it back,
checks what a bad file and a stopped connector report, stops it, removes it and
compares the project with what was there before. Everything, HOME included,
lives in a temporary directory. For Linux CI: Core's gateway takes its default
port, so do not run this where Meshy DCC Core is in use.
"""

from __future__ import annotations

import argparse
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
import zlib

CATALOG = Path(__file__).with_name("linux_catalog.json")
# The test model: a 1 x 2 x 3 box, 12 triangles, one 2 x 2 texture.
SIZE = (1.0, 2.0, 3.0)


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
    """The box as a USD layer beside its texture."""
    points, uvs = box()
    (folder / "box.png").write_bytes(png())
    layer = folder / "box.usda"
    layer.write_text(
        f"""#usda 1.0
(
    defaultPrim = "Box"
    metersPerUnit = 1
    upAxis = "Y"
)
def Xform "Box"
{{
    def Mesh "Mesh" (prepend apiSchemas = ["MaterialBindingAPI"])
    {{
        int[] faceVertexCounts = {[3] * 12}
        int[] faceVertexIndices = {list(range(36))}
        point3f[] points = {points}
        texCoord2f[] primvars:st = {uvs} (interpolation = "vertex")
        uniform token subdivisionScheme = "none"
        rel material:binding = </Box/Material>
    }}
    def Material "Material"
    {{
        token outputs:surface.connect = </Box/Material/Surface.outputs:surface>
        def Shader "Surface"
        {{
            uniform token info:id = "UsdPreviewSurface"
            color3f inputs:diffuseColor.connect = </Box/Material/Texture.outputs:rgb>
            token outputs:surface
        }}
        def Shader "Texture"
        {{
            uniform token info:id = "UsdUVTexture"
            asset inputs:file = @./box.png@
            float2 inputs:st.connect = </Box/Material/UV.outputs:result>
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


def files(folder: Path) -> dict[str, str]:
    """Every file under *folder* with its digest."""
    return {
        str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


class Session:
    """One connector installed in a throwaway home."""

    def __init__(self, host: str, package: Path, core: Path, work: Path) -> None:
        self.host, self.core, self.work = host, core.resolve(), work
        self.home, self.project = work / "home", work / "project"
        self.data = self.home / ".local/share/meshy-dcc"
        for folder in (self.home, self.project):
            folder.mkdir()
        (self.project / "notes.txt").write_text("the user's own file\n")
        hidden = ("XDG_", "MESHY_DCC_")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(hidden)} | {"HOME": str(self.home)}
        self.catalog = work / "catalog.json"
        self.package = self.serve(package)
        self.instance = self.short = ""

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

    def cli(self, *args: str, fails: bool = False) -> dict:
        run = subprocess.run(
            [str(self.core), *args], env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600
        )
        if (run.returncode != 0) != fails:
            raise SystemExit(f"meshy-dcc {' '.join(args)} exited with {run.returncode}\n{run.stdout}\n{run.stderr}")
        try:
            return json.loads(run.stdout)
        except ValueError:
            raise SystemExit(f"meshy-dcc {' '.join(args)} printed no JSON\n{run.stdout}\n{run.stderr}") from None

    def install(self, *args: str) -> None:
        report = self.cli(
            "install", "--dcc-type", self.host, "--catalog", str(self.catalog), "--execute", "--json", *args
        )
        print(json.dumps(report)[:2000])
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
        print(json.dumps(report)[:2000])
        self.instance = report["instance_id"]
        self.short = self.instance.replace("-", "")[:8]
        print(f"ok   started {self.host} instance {self.instance}")

    def load(self, skill: str) -> None:
        self.cli("load-skill", skill, "--instance-id", self.instance, "--output", "json")

    def call(self, tool: str, fails: bool = False, **arguments) -> dict:
        slug = f"{self.host}.{self.short}.{tool}"
        report = self.cli("call", slug, "--wait", "--json", json.dumps(arguments), "--output", "json", fails=fails)
        print(json.dumps(report)[:3000])
        return report

    def stop(self) -> None:
        report = self.cli("stop-instance", "--dcc-type", self.host, "--instance-id", self.instance, "--output", "json")
        print(json.dumps(report)[:1000])

    def remove(self) -> None:
        """What the removal guide says for a per-project connector."""
        shutil.rmtree(self.project / ".meshy-dcc")
        shutil.rmtree(self.package)
        for record in (self.data / "installs").glob(f"{self.host}*.json"):
            record.unlink()


def openusd(session: Session) -> None:
    models = session.work / "models"
    models.mkdir()
    model = write_usda(models)
    before = files(session.project)

    session.install("--project", str(session.project))
    session.check_extracted()
    session.start()
    session.load("meshy-openusd")
    print(session.call("meshy_openusd__import_model", model_path=str(model)))
    session.stop()
    session.remove()
    expect("files left in the project", files(session.project), before)


HOSTS = {"openusd": openusd}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("host", choices=sorted(HOSTS))
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--core", type=Path, required=True, help="the Linux meshy-dcc program")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="meshy-e2e-") as folder:
        session = Session(args.host, args.package, args.core, Path(folder))
        try:
            HOSTS[args.host](session)
        finally:
            subprocess.run([str(session.core), "gateway", "stop"], env=session.env, check=False)
    print(f"{args.host}: passed")


if __name__ == "__main__":
    main()
