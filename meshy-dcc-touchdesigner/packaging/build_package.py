"""Build the Meshy DCC TouchDesigner package for one platform.

TouchDesigner runs the adapter on its own embedded Python 3.11; the installer
runs before TouchDesigner is involved, so the package brings a relocatable
CPython (python-build-standalone) for it::

    plugin/python/                   this adapter and meshy_dcc_core; the bootstrap
                                     TouchDesigner runs puts this folder on sys.path
    python/                          CPython 3.11 for the installer only
    bin/meshy-dcc-touchdesigner      the installer (bin/meshy-dcc-touchdesigner.cmd on Windows)

``meshy-dcc install --dcc-type touchdesigner`` extracts the zip and runs
``bin/meshy-dcc-touchdesigner install --dcc-path <TouchDesigner> --yes --json``.

Usage::

    python packaging/build_package.py --core-wheel <meshy_dcc_core wheel for the platform> \\
        --platform {macos-arm64,windows-x64} --output-dir dist [--python-archive <tar.gz>]

Both platforms build on any machine: the CPython is a pinned archive (its
SHA-256 checked) and the packages are installed for the target platform
without running its interpreter.
"""

from __future__ import annotations

import argparse
import hashlib
import posixpath
import shutil
import stat
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAME = "meshy-dcc-touchdesigner"
PBS = "https://github.com/astral-sh/python-build-standalone/releases/download/20260504/"
# The installer's -P keeps the working directory off sys.path; -s skips user site-packages.
POSIX_LAUNCHER = (
    "#!/bin/sh\n"
    'here=$(cd "$(dirname "$0")" && pwd)\n'
    "unset PYTHONHOME\n"
    'PYTHONPATH="$here/../plugin/python" exec "$here/../python/bin/python3.11" -P -s -m meshy_dcc_touchdesigner.cli "$@"\n'
)
WINDOWS_LAUNCHER = (
    "@echo off\r\n"
    "setlocal\r\n"
    'set "PYTHONHOME="\r\n'
    'set "PYTHONPATH=%~dp0..\\plugin\\python"\r\n'
    '"%~dp0..\\python\\python.exe" -P -s -m meshy_dcc_touchdesigner.cli %*\r\n'
    "exit /b %ERRORLEVEL%\r\n"
)
# CPython 3.11.15, python-build-standalone 20260504; digests from that release's SHA256SUMS.
PLATFORMS = {
    "macos-arm64": {
        "archive": "cpython-3.11.15%2B20260504-aarch64-apple-darwin-install_only_stripped.tar.gz",
        "sha256": "505975e41e03ecc92ec5c666420481a20e7d4ade2d004b0f0a15fa08343910e3",
        "triple": "aarch64-apple-darwin",
        "native": ".so",
        "launcher": f"bin/{NAME}",
        "script": POSIX_LAUNCHER,
    },
    "windows-x64": {
        "archive": "cpython-3.11.15%2B20260504-x86_64-pc-windows-msvc-install_only_stripped.tar.gz",
        "sha256": "3faa1bec91efb6c3d98dd9a1dfae6ec4a40a855a8bb793ac2a2f2b1689816cfe",
        "triple": "x86_64-pc-windows-msvc",
        "native": ".pyd",
        "launcher": f"bin/{NAME}.cmd",
        "script": WINDOWS_LAUNCHER,
    },
}
# Not needed by the installer: its site-packages, tests, GUI toolkits, headers,
# pip, and the bin/ aliases (symlinks to python3.11, which a package zip cannot carry).
EXCLUDED = shutil.ignore_patterns(
    "__pycache__",
    "site-packages",
    "test",
    "tests",
    "idlelib",
    "tkinter",
    "turtledemo",
    "ensurepip",
    "lib2to3",
    "tcl*",
    "tk8*",
    "itcl*",
    "thread2*",
    "include",
    "pkgconfig",
    "libtcl*",
    "libtk*",
    "_tkinter*",
    "share",
    "Scripts",
    "libs",
    "EXTERNALLY-MANAGED",
    "python3",
    "python",
    "python3-config",
    "python3.11-config",
    "idle3*",
    "pydoc3*",
    "2to3*",
    "pip",
    "pip-*",
    "pip3*",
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
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        with tarfile.open(python_archive(platform, archive, work)) as bundle:
            # Modes come from the archive, not the build machine's file system (which on
            # Windows cannot hold the Unix execute bits a macOS package needs).
            members = {member.name.removeprefix("./"): member for member in bundle.getmembers()}
            executables = {name for name, member in members.items() if _archive_executable(members, name)}
            bundle.extractall(work / "cpython", filter="data")
        with zipfile.ZipFile(core_wheel) as wheel:
            executables.update(
                f"plugin/python/{info.filename}"
                for info in wheel.infolist()
                if (info.external_attr >> 16) & stat.S_IXUSR
            )
        stage = work / "package"
        shutil.copytree(work / "cpython" / "python", stage / "python", ignore=EXCLUDED)
        payload = stage / "plugin" / "python"
        subprocess.run(
            [
                "uv",
                "pip",
                "install",
                "--target",
                str(payload),
                "--python-platform",
                spec["triple"],
                "--python-version",
                "3.11",
                "--no-deps",
                str(core_wheel),
                str(ROOT),
            ],
            check=True,
        )
        # --target writes console-script launchers (pointing at this machine) and a lock file.
        for leftover in ("bin", "Scripts"):
            shutil.rmtree(payload / leftover, ignore_errors=True)
        (payload / ".lock").unlink(missing_ok=True)
        strip_build_paths(payload)
        for cache in list(stage.rglob("__pycache__")):
            shutil.rmtree(cache)
        if not list((payload / "meshy_dcc_core").glob("_core*" + spec["native"])):
            raise SystemExit(f"{core_wheel.name} is not a {platform} meshy_dcc_core wheel")
        launcher = stage / spec["launcher"]
        launcher.parent.mkdir()
        launcher.write_bytes(spec["script"].encode("ascii"))
        executables.add(spec["launcher"])
        symlinks = [p for p in stage.rglob("*") if p.is_symlink()]
        if symlinks:
            raise SystemExit(f"the package cannot carry symlinks: {symlinks[:5]}")
        output_dir.mkdir(parents=True, exist_ok=True)
        zip_path = output_dir / f"{NAME}-{platform}.zip"
        write_zip(stage, zip_path, executables)
    return zip_path


def _archive_executable(members: "dict[str, tarfile.TarInfo]", name: str) -> bool:
    """Whether ``name`` is staged as an executable file; a link (copied as its target) takes its target's mode."""
    for _hop in range(40):
        member = members.get(name)
        if member is None:
            return False
        if member.isfile():
            return bool(member.mode & stat.S_IXUSR)
        if member.issym():
            name = posixpath.normpath(posixpath.join(posixpath.dirname(name), member.linkname))
        elif member.islnk():
            name = member.linkname.removeprefix("./")
        else:
            return False
    return False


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


def write_zip(root: Path, archive: Path, executables: "set[str]") -> None:
    """Zip ``root`` with sorted entries, fixed timestamps and Unix modes.

    A file is 0755 when its package path is in ``executables`` (CPython archive and core wheel
    members with an execute bit, and the launcher) and 0644 otherwise, whatever the build
    machine reports.
    """
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for path in sorted(p for p in root.rglob("*") if p.is_file()):
            name = path.relative_to(root).as_posix()
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            mode = 0o755 if name in executables else 0o644
            info.create_system = 3  # Unix, so extractors honour the mode bits
            info.external_attr = (stat.S_IFREG | mode) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            bundle.writestr(info, path.read_bytes())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--core-wheel", type=Path, required=True)
    parser.add_argument("--platform", choices=sorted(PLATFORMS), required=True)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    parser.add_argument("--python-archive", type=Path, help="a downloaded copy of the pinned CPython")
    args = parser.parse_args()
    archive = build(args.core_wheel.resolve(), args.platform, args.output_dir, args.python_archive)
    print(f"{archive}\nsha256 {hashlib.sha256(archive.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
