#!/usr/bin/env python3
"""Build one adapter's release zips under their CDN names.

  build_release.py <host> --core-wheel-dir <dir> --out <dir>

<dir> holds the meshy-dcc-core release wheels (macOS arm64, win_amd64 and
manylinux_2_28 x86_64; only the one --platform needs when it is given).
Writes meshy-dcc-<host>-<macos-arm64|windows-x64|linux-x64>.zip (only the
platforms the host runs on) and SHA256SUMS to --out. The same names go to the
GitHub Release and the CDN.

A Core wheel older than the adapter's pyproject.toml asks for is refused: the
builds install it without checking, and the connector would fail in the DCC.

A Core release without a Linux wheel still builds the other platforms: the
Linux package is skipped with a warning, unless --platform linux-x64 asks for it.

An adapter's packaging/build_package.py takes --core-wheel, --platform
{macos-arm64,windows-x64,linux-x64} and --output-dir and writes one zip; the
four adapters that predate that interface are mapped below.
"""

from __future__ import annotations

import argparse
from email.parser import HeaderParser
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
import zipfile
import zlib

import check_linux_package

ROOT = Path(__file__).resolve().parent.parent
PLATFORMS = ("macos-arm64", "windows-x64", "linux-x64")
ONLY = {"3dsmax": ("windows-x64",)}
# Hosts with a Linux build. Add one after its package is tested on Linux.
LINUX = {"blender", "freecad", "godot", "openscad", "openusd", "unity"}
WHEEL_GLOB = {
    "macos-arm64": "meshy_dcc_core-*-macosx_*_arm64.whl",
    "windows-x64": "meshy_dcc_core-*-win_amd64.whl",
    "linux-x64": "meshy_dcc_core-*-manylinux_2_28_x86_64.whl",
}

# Unity on every platform, and Godot and Unreal except on Windows, default to
# uv's CPython, which varies with the uv version; hand them the build the other
# packages pin.
PYTHON_URL = "https://github.com/astral-sh/python-build-standalone/releases/download/20260504/"
PYTHONS = {
    "macos-arm64": (
        "cpython-3.11.15%2B20260504-aarch64-apple-darwin-install_only_stripped.tar.gz",
        "505975e41e03ecc92ec5c666420481a20e7d4ade2d004b0f0a15fa08343910e3",
    ),
    "windows-x64": (
        "cpython-3.11.15%2B20260504-x86_64-pc-windows-msvc-install_only_stripped.tar.gz",
        "3faa1bec91efb6c3d98dd9a1dfae6ec4a40a855a8bb793ac2a2f2b1689816cfe",
    ),
    "linux-x64": (
        "cpython-3.11.15%2B20260504-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz",
        "bf4e35eb4e54f09c2cfc8519641559a53ad7fc7390490f46cb14a7a086a7f9be",
    ),
}
# Packages resolved from PyPI (build backends, websockets) as of this date, so
# a tag rebuilds byte for byte; move it forward to take newer releases.
EXCLUDE_NEWER = "2026-10-17T00:00:00Z"


def host_platforms(host: str) -> tuple[str, ...]:
    return tuple(p for p in ONLY.get(host, PLATFORMS) if p != "linux-x64" or host in LINUX)


def version_key(version: str) -> tuple:
    """Sorts Python package versions: 0.4.10 after 0.4.3, and 0.4.3rc1 before it."""
    match = re.fullmatch(r"(\d+(?:\.\d+)*)(?:(a|b|rc)(\d+))?(?:\.post(\d+))?(?:\.dev(\d+))?(?:\+.*)?", version)
    if not match:
        sys.exit(f"cannot read the version {version!r}")
    release, stage, number, post, dev = match.groups()
    # A plain .dev comes before a, b and rc; the release itself after them.
    stage = stage or ("" if dev and not post else "release")
    numbers = re.sub(r"(\.0)+$", "", release).split(".")
    return [int(n) for n in numbers], stage, int(number or 0), int(post or -1), float(dev or "inf")


def minimum_core(adapter: Path) -> str:
    project = tomllib.loads((adapter / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    for dependency in project["dependencies"]:
        # What follows ";" is a condition, not a Core version.
        if match := re.match(r"meshy-dcc-core(?![\w.-]).*>=\s*([^\s,]+)", dependency.partition(";")[0]):
            return match[1]
    sys.exit(f"{adapter.name}/pyproject.toml has no meshy-dcc-core>= dependency")


def wheel_version(wheel: Path) -> str:
    try:
        with zipfile.ZipFile(wheel) as archive:
            found = [name for name in archive.namelist() if re.fullmatch(r"[^/]+\.dist-info/METADATA", name)]
            if len(found) != 1:
                raise ValueError(f"expected one METADATA file, found {len(found)}")
            metadata = archive.read(found[0]).decode()
        version = (HeaderParser().parsestr(metadata)["Version"] or "").strip()
        if not version:
            raise ValueError("no Version in its METADATA")
    except (OSError, EOFError, RuntimeError, ValueError, zipfile.BadZipFile, zlib.error) as error:
        sys.exit(f"cannot read the version of {wheel.name}: {error}")
    return version


def pinned_python(platform: str, tmp: Path) -> Path:
    name, sha256 = PYTHONS[platform]
    # Kept between builds; a partial or stale file fails the digest and is fetched again.
    archive = Path(tempfile.gettempdir()) / "meshy-dcc-build-release" / name
    if not archive.is_file() or hashlib.sha256(archive.read_bytes()).hexdigest() != sha256:
        archive.parent.mkdir(exist_ok=True)
        # A stalled download fails instead of hanging the build.
        with urllib.request.urlopen(PYTHON_URL + name, timeout=60) as response:
            archive.write_bytes(response.read())
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest != sha256:
        sys.exit(f"{archive}: sha256 {digest}, expected {sha256}")
    with tarfile.open(archive) as bundle:
        # Not the Linux build's terminfo: its names clash on a case-insensitive disk.
        members = (member for member in bundle if "/share/terminfo/" not in member.name)
        bundle.extractall(tmp, members, filter="data")
    return tmp / "python"


def build_args(host: str, platform: str, wheel: Path, out: Path, tmp: Path) -> list[str]:
    windows = platform == "windows-x64"
    common = ["--core-wheel", str(wheel), "--output-dir", str(out)]
    if host == "blender":
        name = {"macos-arm64": "macos", "windows-x64": "win64", "linux-x64": "linux"}[platform]
        return ["packaging/assemble_zip.py", "--platform", name, *common]
    if host in ("unity", "godot", "unreal") and platform == "linux-x64":
        python = ["--python-home", str(pinned_python(platform, tmp))]
        return ["packaging/build_package.py", *common, "--platform", platform, *python]
    if host == "unity":
        return ["packaging/build_package.py", *common, "--python-home", str(pinned_python(platform, tmp))]
    if host == "godot":
        target = ["--target", "windows-x86_64"] if windows else ["--python-home", str(pinned_python(platform, tmp))]
        return ["packaging/build_package.py", *common, *target]
    if host == "unreal":
        target = ["--platform", "windows-x86_64"] if windows else ["--python-home", str(pinned_python(platform, tmp))]
        return ["packaging/build_package.py", *common, *target]
    return ["packaging/build_package.py", *common, "--platform", platform]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("host")
    parser.add_argument("--core-wheel-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--platform", choices=PLATFORMS, help="Build only this platform (default: all the host runs on)")
    args = parser.parse_args()

    adapter = ROOT / f"meshy-dcc-{args.host}"
    if not adapter.is_dir():
        sys.exit(f"no adapter directory {adapter.name}")
    args.out.mkdir(parents=True, exist_ok=True)

    sums = []
    platforms = host_platforms(args.host)
    if args.platform:
        if args.platform not in platforms:
            sys.exit(f"{args.host} has no {args.platform} build")
        platforms = (args.platform,)
    minimum = minimum_core(adapter)
    # Every wheel is checked before the first package is built.
    core_wheels = {}
    for platform in platforms:
        wheels = sorted(args.core_wheel_dir.glob(WHEEL_GLOB[platform]))
        if not wheels and platform == "linux-x64" and not args.platform:
            print(f"::warning::No Linux package for {args.host}: this Core release has no {WHEEL_GLOB[platform]}")
            continue
        if len(wheels) != 1:
            sys.exit(f"expected one {WHEEL_GLOB[platform]} in {args.core_wheel_dir}, found {len(wheels)}")
        version = wheel_version(wheels[0])
        if version_key(version) < version_key(minimum):
            sys.exit(f"{args.host} needs Meshy DCC Core {minimum} or newer, {wheels[0].name} is {version}")
        core_wheels[platform] = wheels[0]
    for platform, wheel in core_wheels.items():
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            staged = tmp / "out"
            staged.mkdir()
            command = build_args(args.host, platform, wheel.resolve(), staged, tmp)
            subprocess.run(
                ["uv", "run", "--python", "3.11", "--no-project", "python", *command],
                cwd=adapter,
                env={**os.environ, "UV_EXCLUDE_NEWER": EXCLUDE_NEWER},
                check=True,
            )
            built = list(staged.glob("*.zip"))
            if len(built) != 1:
                sys.exit(f"{args.host} {platform}: expected one zip, got {[p.name for p in built]}")
            target = args.out / f"meshy-dcc-{args.host}-{platform}.zip"
            shutil.move(built[0], target)
        if platform == "linux-x64":
            check_linux_package.check(target)
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        sums.append(f"{digest}  {target.name}\n")
        print(f"{target}\nsha256 {digest}")
    (args.out / "SHA256SUMS").write_text("".join(sums))


if __name__ == "__main__":
    main()
