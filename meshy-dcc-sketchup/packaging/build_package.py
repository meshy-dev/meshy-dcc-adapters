"""Build the Meshy DCC SketchUp package for one platform.

The sidecar runs outside SketchUp, which starts it from the Ruby extension, so
the package carries a relocatable CPython (python-build-standalone, pinned
below) with ``meshy_dcc_core`` and this adapter (Ruby extension and skills
included) in its site-packages::

    python/                              CPython 3.11 and its site-packages
    bin/meshy-dcc-sketchup-sidecar       runs ``python -I -m meshy_dcc_sketchup``
                                         (``.cmd`` on Windows)

``meshy-dcc install --dcc-type sketchup`` extracts the zip and runs::

    bin/meshy-dcc-sketchup-sidecar install --dcc-path <SketchUp> \\
        --sidecar <package>/bin/meshy-dcc-sketchup-sidecar --files-only --yes --json

The installer copies the extension into the versioned SketchUp ``Plugins``
folder and records ``server_argv.json``, so SketchUp starts the package's
interpreter directly (``pythonw.exe`` on Windows), never the launcher.

Usage::

    python packaging/build_package.py --core-wheel <meshy_dcc_core wheel for the platform> \\
        --platform {macos-arm64,windows-x64} --output-dir <dir> [--python-archive <tar.gz>]

Both platforms build on any machine: the CPython is a pinned archive (its
SHA-256 checked) and the wheels are installed for the target platform with
``uv pip install --target``.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import stat
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME = "meshy-dcc-sketchup"
PYTHON_VERSION = "3.11"
PBS = "https://github.com/astral-sh/python-build-standalone/releases/download/20260504/"
POSIX_LAUNCHER = (
    "#!/bin/sh\n"
    'here=$(cd "$(dirname "$0")" && pwd)\n'
    'exec "$here/../python/bin/python3.11" -I -m meshy_dcc_sketchup "$@"\n'
)
WINDOWS_LAUNCHER = (
    "@echo off\r\n"
    '"%~dp0..\\python\\python.exe" -I -m meshy_dcc_sketchup %*\r\n'
    "exit /b %ERRORLEVEL%\r\n"
)
# CPython 3.11.15, python-build-standalone 20260504; digests from that release's SHA256SUMS.
PLATFORMS = {
    "macos-arm64": {
        "archive": "cpython-3.11.15%2B20260504-aarch64-apple-darwin-install_only_stripped.tar.gz",
        "sha256": "505975e41e03ecc92ec5c666420481a20e7d4ade2d004b0f0a15fa08343910e3",
        "triple": "aarch64-apple-darwin",
        "native": ".so",
        "site": "lib/python3.11/site-packages",
        "launcher": f"bin/{NAME}-sidecar",
        "script": POSIX_LAUNCHER,
    },
    "windows-x64": {
        "archive": "cpython-3.11.15%2B20260504-x86_64-pc-windows-msvc-install_only_stripped.tar.gz",
        "sha256": "3faa1bec91efb6c3d98dd9a1dfae6ec4a40a855a8bb793ac2a2f2b1689816cfe",
        "triple": "x86_64-pc-windows-msvc",
        "native": ".pyd",
        "site": "Lib/site-packages",
        "launcher": f"bin/{NAME}-sidecar.cmd",
        "script": WINDOWS_LAUNCHER,
    },
}
# Left out of the runtime: tests, GUI toolkits, headers, pip, the embedding
# library (the macOS interpreter is linked statically) and the scripts that name
# the build prefix. pythonw.exe stays: SketchUp starts it on Windows.
EXCLUDED = shutil.ignore_patterns(
    "__pycache__",
    "test",
    "tests",
    "idlelib",
    "tkinter",
    "turtledemo",
    "ensurepip",
    "lib2to3",
    "pip",
    "pip-*.dist-info",
    "tcl*",
    "tk8*",
    "tk9*",
    "itcl*",
    "thread2*",
    "thread3*",
    "libtcl*",
    "libtk*",
    "_tkinter*",
    "libpython3*.dylib",
    "include",
    "pkgconfig",
    "libs",
    "share",
    "Scripts",
    "EXTERNALLY-MANAGED",
)


def python_archive(platform: str, given: "Path | None", work: Path) -> Path:
    spec = PLATFORMS[platform]
    archive = given or work / "python.tar.gz"
    if given is None:
        # A stalled download fails instead of hanging the build.
        with urllib.request.urlopen(PBS + spec["archive"], timeout=60) as response:
            archive.write_bytes(response.read())
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest != spec["sha256"]:
        raise SystemExit(f"{archive}: sha256 {digest}, expected {spec['sha256']}")
    return archive


def build(core_wheel: Path, platform: str, output_dir: Path, archive: "Path | None") -> Path:
    spec = PLATFORMS[platform]
    # The wheel is built from src/; a link there would carry its target in.
    source_links = [path for path in (ROOT / "src").rglob("*") if path.is_symlink()]
    if source_links:
        raise SystemExit(
            f"the source tree has symlinks; refusing to package them: {source_links[:5]}"
        )
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        with tarfile.open(python_archive(platform, archive, work)) as bundle:
            bundle.extractall(work / "cpython", filter="data")
        stage = work / "package"
        shutil.copytree(
            work / "cpython" / "python", stage / "python", ignore=EXCLUDED, symlinks=True
        )
        bin_dir = stage / "python" / "bin"
        if (
            bin_dir.is_dir()
        ):  # keep only the interpreter; the others are links or name the build prefix
            for item in bin_dir.iterdir():
                if item.name != f"python{PYTHON_VERSION}":
                    item.unlink()
        site = stage / "python" / spec["site"]
        shutil.rmtree(site, ignore_errors=True)
        subprocess.run(
            [
                "uv",
                "pip",
                "install",
                "--target",
                str(site),
                "--python-platform",
                spec["triple"],
                "--python-version",
                PYTHON_VERSION,
                "--no-deps",
                str(core_wheel),
                str(ROOT),
            ],
            check=True,
        )
        # --target writes console-script launchers (pointing at this machine) and a lock file.
        for leftover in ("bin", "Scripts"):
            shutil.rmtree(site / leftover, ignore_errors=True)
        (site / ".lock").unlink(missing_ok=True)
        strip_build_paths(site)
        for cache in list(stage.rglob("__pycache__")):
            shutil.rmtree(cache)
        if not list((site / "meshy_dcc_core").glob("_core*" + spec["native"])):
            raise SystemExit(f"{core_wheel.name} is not a {platform} meshy_dcc_core wheel")
        if not (site / "meshy_dcc_sketchup" / "sketchup_plugin" / "registration.rb").is_file():
            raise SystemExit("the adapter was installed without its Ruby extension")
        launcher = stage / spec["launcher"]
        launcher.parent.mkdir()
        launcher.write_bytes(spec["script"].encode("ascii"))
        launcher.chmod(0o755)
        links = [path for path in stage.rglob("*") if path.is_symlink()]
        if links:
            raise SystemExit(f"the package cannot carry symlinks: {links[:5]}")
        output_dir.mkdir(parents=True, exist_ok=True)
        zip_path = output_dir / f"{NAME}-{platform}.zip"
        write_zip(stage, zip_path)
    return zip_path


def strip_build_paths(site: Path) -> None:
    """Drop what records the build machine: ``direct_url.json`` (local wheel paths),
    uv's ``uv_cache.json`` (a timestamp) and the RECORD lines of the removed console
    scripts (their shebangs name the build interpreter)."""
    for record in site.glob("*.dist-info/RECORD"):
        dropped = []
        for name in ("direct_url.json", "uv_cache.json"):
            path = record.with_name(name)
            if path.exists():
                path.unlink()
                dropped.append(f"{record.parent.name}/{name},")
        lines = record.read_text(encoding="utf-8").splitlines(keepends=True)
        drop = (*dropped, "bin/", "Scripts/", "../")
        record.write_text("".join(x for x in lines if not x.startswith(drop)), encoding="utf-8")


def write_zip(root: Path, archive: Path) -> None:
    """Zip ``root`` with sorted entries, fixed timestamps and Unix modes."""
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for path in sorted(p for p in root.rglob("*") if p.is_file()):
            info = zipfile.ZipInfo(path.relative_to(root).as_posix(), (1980, 1, 1, 0, 0, 0))
            mode = 0o755 if path.stat().st_mode & stat.S_IXUSR else 0o644
            info.external_attr = (stat.S_IFREG | mode) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            bundle.writestr(info, path.read_bytes())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--core-wheel", type=Path, required=True)
    parser.add_argument("--platform", choices=sorted(PLATFORMS), required=True)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    parser.add_argument(
        "--python-archive", type=Path, help="a downloaded copy of the pinned CPython"
    )
    args = parser.parse_args()
    archive = build(args.core_wheel.resolve(), args.platform, args.output_dir, args.python_archive)
    print(f"{archive}\nsha256 {hashlib.sha256(archive.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
