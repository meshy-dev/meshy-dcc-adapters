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


def write_wheel(path, *metadata):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("meshy_dcc_core/__init__.py", "")
        for number, text in enumerate(metadata):
            archive.writestr(f"meshy_dcc_core-{number}.dist-info/METADATA", text)


class Platforms(unittest.TestCase):
    def test_only_tested_hosts_get_a_linux_build(self):
        hosts = [path.name.removeprefix("meshy-dcc-") for path in build_release.ROOT.glob("meshy-dcc-*")]
        linux = {host for host in hosts if "linux-x64" in build_release.host_platforms(host)}
        self.assertEqual(linux, build_release.LINUX)
        self.assertFalse(linux & {"3dsmax", "zbrush", "roblox", "sketchup", "touchdesigner", "c4d"})
        self.assertEqual(build_release.host_platforms("3dsmax"), ("windows-x64",))
        self.assertEqual(build_release.host_platforms("maya"), ("macos-arm64", "windows-x64"))

    def build(self, wheels: list[str], *args: str, versions: dict[str, str] | None = None) -> tuple[list[str], str]:
        """Run main() for OpenUSD with the packaging replaced; return the sums' names and the output."""

        def packaging(command, **_):
            out = Path(command[command.index("--output-dir") + 1])
            with zipfile.ZipFile(out / "built.zip", "w") as archive:
                archive.writestr("library.so", ELF)

        with tempfile.TemporaryDirectory() as folder:
            core, out = Path(folder, "core"), Path(folder, "out")
            core.mkdir()
            for wheel in wheels:
                version = wheel.split("-")[1]
                write_wheel(core / wheel, f"Version: {(versions or {}).get(wheel, version)}\n\nText\n")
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

    def test_a_core_older_than_the_connector_needs_is_refused(self):
        with (
            mock.patch("build_release.minimum_core", return_value="0.4.3"),
            self.assertRaisesRegex(SystemExit, r"openusd needs Meshy DCC Core 0\.4\.3 or newer, .* is 0\.4\.2"),
        ):
            self.build(["meshy_dcc_core-0.4.2-cp38-abi3-macosx_11_0_arm64.whl"], "--platform", "macos-arm64")

    def test_the_oldest_core_the_connector_takes_is_enough(self):
        for version in ("0.4.3", "0.4.10"):
            with self.subTest(version), mock.patch("build_release.minimum_core", return_value="0.4.3"):
                wheel = f"meshy_dcc_core-{version}-cp38-abi3-macosx_11_0_arm64.whl"
                built, _ = self.build([wheel], "--platform", "macos-arm64")
                self.assertEqual(built, ["meshy-dcc-openusd-macos-arm64.zip"])

    def test_the_version_inside_the_wheel_counts_not_the_one_in_its_name(self):
        named_new = "meshy_dcc_core-9.9.9-cp38-abi3-macosx_11_0_arm64.whl"
        named_old = "meshy_dcc_core-0.0.1-cp38-abi3-macosx_11_0_arm64.whl"
        with mock.patch("build_release.minimum_core", return_value="0.4.3"):
            with self.assertRaisesRegex(SystemExit, r"9\.9\.9-.* is 0\.4\.2$"):
                self.build([named_new], "--platform", "macos-arm64", versions={named_new: "0.4.2"})
            built, _ = self.build([named_old], "--platform", "macos-arm64", versions={named_old: "0.4.3"})
        self.assertEqual(built, ["meshy-dcc-openusd-macos-arm64.zip"])

    def test_nothing_is_built_when_a_later_platform_has_an_unusable_wheel(self):
        good = "meshy_dcc_core-0.4.3-cp38-abi3-macosx_11_0_arm64.whl"
        bad = "meshy_dcc_core-0.4.2-cp38-abi3-win_amd64.whl"
        for wheels, reason in (([good, bad], "is 0.4.2"), ([good], "found 0")):
            packaging = mock.Mock()
            with (
                self.subTest(reason),
                mock.patch("build_release.minimum_core", return_value="0.4.3"),
                mock.patch("build_release.build_args", packaging),
                self.assertRaisesRegex(SystemExit, reason),
            ):
                self.build(wheels)
            packaging.assert_not_called()


class CoreVersion(unittest.TestCase):
    def test_versions_are_put_in_order(self):
        ordered = [
            "0.4.2",
            "0.4.3.dev1",
            "0.4.3a1",
            "0.4.3b1",
            "0.4.3rc1.dev1",
            "0.4.3rc1",
            "0.4.3rc2",
            "0.4.3rc10",
            "0.4.3",
            "0.4.3.post1",
            "0.4.10",
            "0.10",
            "1.0.0",
        ]
        self.assertEqual(sorted(ordered[6:] + ordered[:6], key=build_release.version_key), ordered)
        self.assertEqual(build_release.version_key("0.5"), build_release.version_key("0.5.0+local.1"))

    def test_a_version_that_cannot_be_read_is_refused(self):
        with self.assertRaisesRegex(SystemExit, "newest"):
            build_release.version_key("newest")

    def test_every_connector_says_which_core_it_needs(self):
        for adapter in build_release.ROOT.glob("meshy-dcc-*"):
            with self.subTest(adapter.name):
                build_release.version_key(build_release.minimum_core(adapter))

    def test_the_minimum_is_the_one_in_pyproject(self):
        with tempfile.TemporaryDirectory() as folder:
            pyproject = Path(folder, "pyproject.toml")
            pyproject.write_text('[project]\ndependencies = ["websockets>=12", "meshy-dcc-core >= 0.4.3, <0.5"]\n')
            self.assertEqual(build_release.minimum_core(Path(folder)), "0.4.3")
            for dependency in ("meshy-dcc-core<0.5", "meshy-dcc-core<0.5; python_version>='3.11'"):
                pyproject.write_text(f'[project]\ndependencies = ["{dependency}"]\n')
                with self.subTest(dependency), self.assertRaisesRegex(SystemExit, "meshy-dcc-core>="):
                    build_release.minimum_core(Path(folder))

    def test_only_the_core_requirement_itself_is_read(self):
        with tempfile.TemporaryDirectory() as folder:
            for dependencies in (
                """["meshy-dcc-core>=0.4.3; python_version>='3.11'"]""",
                """["meshy-dcc-core>=0.4.3 ; python_version>=3.11"]""",
                """["meshy-dcc-core-stubs>=9", "meshy-dcc-core>=0.4.3"]""",
                """["meshy-dcc-core.extra>=9", "meshy-dcc-core[cli]>=0.4.3"]""",
            ):
                Path(folder, "pyproject.toml").write_text(f"[project]\ndependencies = {dependencies}\n")
                with self.subTest(dependencies):
                    self.assertEqual(build_release.minimum_core(Path(folder)), "0.4.3")

    def test_a_wheel_without_a_readable_version_is_named(self):
        with tempfile.TemporaryDirectory() as folder:
            wheel = Path(folder, "meshy_dcc_core-1-cp38-abi3-win_amd64.whl")

            def check(problem, reason):
                message = f"^cannot read the version of {wheel.name}: .*{reason}"
                with self.subTest(problem), self.assertRaisesRegex(SystemExit, message):
                    build_release.wheel_version(wheel)

            check("missing", "No such file")
            wheel.write_bytes(b"not a zip")
            check("not a zip", "not a zip file")
            write_wheel(wheel, "Version: 1\n")
            wheel.write_bytes(wheel.read_bytes().replace(b"Version: 1", b"Version: 2"))
            check("damaged", "CRC")
            write_wheel(wheel)
            check("no METADATA", "found 0")
            write_wheel(wheel, "Version: 1\n", "Version: 1\n")
            check("two METADATA", "found 2")
            for metadata in ("Name: x\n", "Name: x\nVersion:  \n", "Name: x\n\nVersion: 9.9.9\n"):
                write_wheel(wheel, metadata)
                check(metadata, "no Version")
            write_wheel(wheel, b"Version: 1\nSummary: \xff\n")
            check("not UTF-8", "utf-8")
            wheel.unlink()
            wheel.mkdir()
            check("a folder", "")

    def test_the_version_is_read_from_the_header(self):
        with tempfile.TemporaryDirectory() as folder:
            wheel = Path(folder, "core.whl")
            for metadata in ("Version: 0.4.3\n\nVersion: 9.9.9\n", "Name: x\r\nversion:0.4.3\r\n\r\nText\r\n"):
                write_wheel(wheel, metadata)
                with self.subTest(metadata):
                    self.assertEqual(build_release.wheel_version(wheel), "0.4.3")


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
