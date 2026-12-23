"""Tests of build_release.py's platform choice and check_linux_package.py."""

from __future__ import annotations

import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

import build_release
from check_linux_package import package_problems

ELF = b"\x7fELF".ljust(18, b"\0") + b"\x3e\0"


def package(entries: dict[str, tuple[int, bytes]]) -> zipfile.ZipFile:
    archive = zipfile.ZipFile(io.BytesIO(), "w")
    for name, (mode, data) in entries.items():
        info = zipfile.ZipInfo(name)
        info.external_attr = mode << 16
        archive.writestr(info, data)
    return archive


class Platforms(unittest.TestCase):
    def test_only_tested_hosts_get_a_linux_build(self):
        hosts = [path.name.removeprefix("meshy-dcc-") for path in build_release.ROOT.glob("meshy-dcc-*")]
        linux = {host for host in hosts if "linux-x64" in build_release.host_platforms(host)}
        self.assertEqual(linux, build_release.LINUX)
        self.assertFalse(linux & {"3dsmax", "zbrush", "roblox", "sketchup", "touchdesigner", "c4d"})
        self.assertEqual(build_release.host_platforms("3dsmax"), ("windows-x64",))
        self.assertEqual(build_release.host_platforms("maya"), ("macos-arm64", "windows-x64"))

    def build(self, wheels: list[str], *args: str) -> tuple[list[str], str]:
        """Run main() for OpenUSD with the packaging replaced; return the sums' names and the output."""

        def packaging(command, **_):
            out = Path(command[command.index("--output-dir") + 1])
            with zipfile.ZipFile(out / "built.zip", "w") as archive:
                archive.writestr("library.so", ELF)

        with tempfile.TemporaryDirectory() as folder:
            core, out = Path(folder, "core"), Path(folder, "out")
            core.mkdir()
            for wheel in wheels:
                (core / wheel).touch()
            argv = ["build_release.py", "openusd", "--core-wheel-dir", str(core), "--out", str(out), *args]
            printed = io.StringIO()
            with (
                mock.patch("sys.argv", argv),
                mock.patch("subprocess.run", packaging),
                contextlib.redirect_stdout(printed),
            ):
                build_release.main()
            sums = (out / "SHA256SUMS").read_text().splitlines()
        return [line.split()[1] for line in sums], printed.getvalue()

    DESKTOP = ["meshy_dcc_core-1-cp38-abi3-macosx_11_0_arm64.whl", "meshy_dcc_core-1-cp38-abi3-win_amd64.whl"]
    LINUX = "meshy_dcc_core-1-cp38-abi3-manylinux_2_28_x86_64.whl"

    def test_every_platform_is_built_when_core_has_every_wheel(self):
        built, printed = self.build([*self.DESKTOP, self.LINUX])
        self.assertEqual(built, [f"meshy-dcc-openusd-{p}.zip" for p in build_release.PLATFORMS])
        self.assertNotIn("::warning::", printed)

    def test_core_without_a_linux_wheel_still_releases_the_other_platforms(self):
        built, printed = self.build(self.DESKTOP)
        self.assertEqual(built, ["meshy-dcc-openusd-macos-arm64.zip", "meshy-dcc-openusd-windows-x64.zip"])
        self.assertIn("::warning::No Linux package for openusd", printed)

    def test_asking_for_linux_without_its_wheel_fails(self):
        with self.assertRaisesRegex(SystemExit, "manylinux_2_28"):
            self.build(self.DESKTOP, "--platform", "linux-x64")


class LinuxPackage(unittest.TestCase):
    def test_a_good_package_passes(self):
        good = package(
            {
                "bin/meshy-dcc-x": (0o100755, b"#!/bin/sh\n"),
                "python/bin/python3.11": (0o100755, ELF + b"\0GLIBC_2.28\0GLIBC_2.2.5\0GLIBCXX_3.4.25\0"),
            }
        )
        self.assertEqual(package_problems(good), (1, []))

    def test_problems_are_named_also_inside_wheels(self):
        wheel = package({"core.so": (0o100644, ELF + b"\0GLIBC_2.29\0GLIBCXX_3.4.26\0")})
        buffer = wheel.fp
        wheel.close()
        bad = package(
            {
                "bin/meshy-dcc-x": (0o100644, b"#!/bin/sh\n"),
                "python/lib/link.so": (0o120777, b"target"),
                "python/lib/arm.so": (0o100644, b"\x7fELF".ljust(18, b"\0") + b"\xb7\0"),
                "wheels/core.whl": (0o100644, buffer.getvalue()),
            }
        )
        self.assertEqual(
            package_problems(bad),
            (
                2,
                [
                    "bin/meshy-dcc-x is not executable",
                    "python/lib/link.so is a symlink",
                    "python/lib/arm.so is not an x86_64 binary",
                    "wheels/core.whl!core.so needs GLIBC_2.29",
                    "wheels/core.whl!core.so needs GLIBCXX_3.4.26",
                ],
            ),
        )


if __name__ == "__main__":
    unittest.main()
