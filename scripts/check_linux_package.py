#!/usr/bin/env python3
"""Check that a Linux connector package runs on x86_64 with glibc 2.28.

    check_linux_package.py <zip> ...

Reads every ELF file in the zip, and in the wheels it carries: each must be
x86_64 and ask for no glibc or libstdc++ symbol version newer than RHEL 8 has.
Launchers and the bundled Python must be stored executable, since Meshy DCC
Core runs them straight after extracting. build_release.py runs this on every
Linux package it builds.
"""

from __future__ import annotations

import io
from pathlib import Path
import re
import stat
import sys
import zipfile

# RHEL 8, Rocky 8 and Debian 10: glibc 2.28; RHEL 8's GCC 8 libstdc++ ends at 3.4.25.
NEWEST = {"GLIBC": (2, 28), "GLIBCXX": (3, 4, 25)}
VERSION = re.compile(rb"(GLIBC|GLIBCXX)_(\d+(?:\.\d+)+)(?=\0)")
EXECUTABLE = re.compile(r"bin/[^/]+|python/bin/python3[^/]*")
X86_64 = b"\x3e\x00"


def elf_problems(name: str, data: bytes) -> list[str]:
    if data[18:20] != X86_64:
        return [f"{name} is not an x86_64 binary"]
    needed = {(kind.decode(), version.decode()) for kind, version in VERSION.findall(data)}
    return [
        f"{name} needs {kind}_{version}"
        for kind, version in sorted(needed)
        if tuple(map(int, version.split("."))) > NEWEST[kind]
    ]


def package_problems(archive: zipfile.ZipFile, inside: str = "") -> tuple[int, list[str]]:
    """Return how many ELF files *archive* holds and everything wrong with it."""
    binaries, problems = 0, []
    for info in archive.infolist():
        name = inside + info.filename
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            problems.append(f"{name} is a symlink")
            continue
        if not inside and EXECUTABLE.fullmatch(info.filename) and not mode & stat.S_IXUSR:
            problems.append(f"{name} is not executable")
        data = archive.read(info)
        if data.startswith(b"\x7fELF"):
            binaries += 1
            problems += elf_problems(name, data)
        elif info.filename.endswith(".whl"):
            with zipfile.ZipFile(io.BytesIO(data)) as wheel:
                count, found = package_problems(wheel, f"{name}!")
            binaries += count
            problems += found
    return binaries, problems


def check(package: Path) -> None:
    """Exit with every problem of *package*, or say what was checked."""
    with zipfile.ZipFile(package) as archive:
        binaries, problems = package_problems(archive)
    if not binaries:
        problems.append("no Linux binary found")
    if problems:
        sys.exit("\n".join(f"{package.name}: {problem}" for problem in problems))
    print(f"{package.name}: {binaries} binaries run on x86_64 with glibc 2.28")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    for argument in sys.argv[1:]:
        check(Path(argument))
