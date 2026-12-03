"""packaging/build_package.py without the network: layout, launchers and clean-up."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import os
import stat
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "packaging" / "build_package.py"
WHEELS = {
    "macos-arm64": "meshy_dcc_core-0.2.4-cp38-abi3-macosx_11_0_arm64.whl",
    "windows-x64": "meshy_dcc_core-0.2.4-cp38-abi3-win_amd64.whl",
}


@pytest.fixture
def builder():
    spec = importlib.util.spec_from_file_location("sketchup_build_package", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def python_archive(path: Path, *, windows: bool) -> str:
    """A stand-in for the pinned CPython archive; returns its sha256."""
    if windows:
        files = {
            "python/python.exe": b"MZ",
            "python/pythonw.exe": b"MZ",
            "python/Lib/os.py": b"# stdlib\n",
            "python/Lib/site-packages/README.txt": b"site\n",
            "python/Lib/test/test_os.py": b"# excluded\n",
            "python/Lib/tkinter/__init__.py": b"# excluded\n",
            "python/Scripts/pip.exe": b"MZ",
        }
    else:
        files = {
            "python/bin/python3.11": b"\xcf\xfa\xed\xfe",
            "python/bin/pip3": b"#!/build/python\n",
            "python/lib/python3.11/os.py": b"# stdlib\n",
            "python/lib/python3.11/test/test_os.py": b"# excluded\n",
            "python/lib/python3.11/site-packages/README.txt": b"site\n",
            "python/include/python3.11/Python.h": b"/* excluded */\n",
        }
    with tarfile.open(path, "w:gz") as bundle:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name.endswith(("python3.11", ".exe", "pip3")) else 0o644
            bundle.addfile(info, io.BytesIO(data))
        if not windows:
            alias = tarfile.TarInfo("python/bin/python3")
            alias.type = tarfile.SYMTYPE
            alias.linkname = "python3.11"
            bundle.addfile(alias)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fake_uv(
    calls: list, *, native: str = "_core.abi3.so", symlink: bool = False, plugin: bool = True
):
    def run(argv, check):
        calls.append(argv)
        target = Path(argv[argv.index("--target") + 1])
        (target / "meshy_dcc_core").mkdir(parents=True)
        (target / "meshy_dcc_core" / native).write_bytes(b"native")
        package = target / "meshy_dcc_sketchup"
        (package / "__pycache__").mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        if plugin:
            (package / "sketchup_plugin").mkdir()
            (package / "sketchup_plugin" / "registration.rb").write_text(
                "# ext\n", encoding="utf-8"
            )
        dist = target / "meshy_dcc_sketchup-0.1.0.dist-info"
        (dist / "licenses").mkdir(parents=True)
        (dist / "licenses" / "NOTICE").write_text("notice\n", encoding="utf-8")
        (dist / "direct_url.json").write_text('{"url": "file:///build/machine"}', encoding="utf-8")
        (dist / "uv_cache.json").write_text("{}", encoding="utf-8")
        (dist / "RECORD").write_text(
            "meshy_dcc_sketchup/__init__.py,,\n"
            "meshy_dcc_sketchup-0.1.0.dist-info/direct_url.json,,\n"
            "../../bin/meshy-dcc-sketchup,,\nbin/meshy-dcc-sketchup,,\n",
            encoding="utf-8",
        )
        (target / "bin").mkdir()
        (target / "bin" / "meshy-dcc-sketchup").write_text(
            "#!/build/machine/python\n", encoding="utf-8"
        )
        (target / ".lock").write_text("", encoding="utf-8")
        if symlink:
            os.symlink(package / "__init__.py", package / "alias.py")

    return run


def build(builder, tmp_path, monkeypatch, platform="macos-arm64", **fake):
    archive = tmp_path / "python.tar.gz"
    monkeypatch.setitem(
        builder.PLATFORMS[platform],
        "sha256",
        python_archive(archive, windows=platform == "windows-x64"),
    )
    calls: list = []
    monkeypatch.setattr(builder.subprocess, "run", fake_uv(calls, **fake))
    wheel = tmp_path / WHEELS[platform]
    wheel.write_bytes(b"wheel")
    return builder.build(wheel, platform, tmp_path / "out", archive), calls


def test_the_python_pins_match_the_other_packages(builder):
    assert "/20260504/" in builder.PBS
    assert builder.PLATFORMS["macos-arm64"]["sha256"] == (
        "505975e41e03ecc92ec5c666420481a20e7d4ade2d004b0f0a15fa08343910e3"
    )
    assert builder.PLATFORMS["windows-x64"]["sha256"] == (
        "3faa1bec91efb6c3d98dd9a1dfae6ec4a40a855a8bb793ac2a2f2b1689816cfe"
    )
    assert all("cpython-3.11.15" in spec["archive"] for spec in builder.PLATFORMS.values())


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_the_macos_package_layout(builder, tmp_path, monkeypatch):
    zip_path, calls = build(builder, tmp_path, monkeypatch)

    assert zip_path.name == "meshy-dcc-sketchup-macos-arm64.zip"
    (argv,) = calls
    assert argv[:3] == ["uv", "pip", "install"]
    assert argv[argv.index("--python-platform") + 1] == "aarch64-apple-darwin"
    assert argv[argv.index("--python-version") + 1] == "3.11"
    assert argv[argv.index("--target") + 1].endswith(
        os.path.join("python", "lib", "python3.11", "site-packages")
    )
    assert "--no-deps" in argv
    assert argv[-2:] == [str(tmp_path / WHEELS["macos-arm64"]), str(builder.ROOT)]

    site = "python/lib/python3.11/site-packages/"
    with zipfile.ZipFile(zip_path) as bundle:
        names = bundle.namelist()
        infos = bundle.infolist()
        assert names == sorted(names, key=lambda name: name.split("/"))
        assert {name.split("/")[0] for name in names} == {"bin", "python"}
        assert site + "meshy_dcc_core/_core.abi3.so" in names
        assert site + "meshy_dcc_sketchup/sketchup_plugin/registration.rb" in names
        assert site + "meshy_dcc_sketchup-0.1.0.dist-info/licenses/NOTICE" in names
        assert "python/bin/python3.11" in names
        assert "python/bin/python3" not in names and "python/bin/pip3" not in names
        assert not [n for n in names if "__pycache__" in n or "/test/" in n or "/include/" in n]
        assert not [n for n in names if n.startswith(site + "bin/") or n.endswith("/.lock")]
        dist = site + "meshy_dcc_sketchup-0.1.0.dist-info/"
        assert dist + "direct_url.json" not in names and dist + "uv_cache.json" not in names
        assert bundle.read(dist + "RECORD").decode() == "meshy_dcc_sketchup/__init__.py,,\n"
        assert all(info.date_time == (1980, 1, 1, 0, 0, 0) for info in infos)
        assert all(stat.S_ISREG(info.external_attr >> 16) for info in infos)
        launcher = bundle.getinfo("bin/meshy-dcc-sketchup-sidecar")
        assert stat.S_IMODE(launcher.external_attr >> 16) == 0o755
        script = bundle.read("bin/meshy-dcc-sketchup-sidecar").decode()
    assert script.startswith("#!/bin/sh\n")
    assert 'exec "$here/../python/bin/python3.11" -I -m meshy_dcc_sketchup "$@"' in script


def test_the_windows_package_keeps_the_console_less_interpreter(builder, tmp_path, monkeypatch):
    zip_path, calls = build(builder, tmp_path, monkeypatch, "windows-x64", native="_core.pyd")

    (argv,) = calls
    assert argv[argv.index("--python-platform") + 1] == "x86_64-pc-windows-msvc"
    with zipfile.ZipFile(zip_path) as bundle:
        names = bundle.namelist()
        script = bundle.read("bin/meshy-dcc-sketchup-sidecar.cmd").decode()
    assert "python/python.exe" in names and "python/pythonw.exe" in names
    assert "python/Lib/site-packages/meshy_dcc_core/_core.pyd" in names
    assert not [n for n in names if n.startswith("python/Scripts/") or "/tkinter/" in n]
    assert '"%~dp0..\\python\\python.exe" -I -m meshy_dcc_sketchup %*' in script
    assert "\r\n" in script


def test_two_builds_are_byte_identical(builder, tmp_path, monkeypatch):
    zips = []
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        zips.append(build(builder, tmp_path / name, monkeypatch)[0])

    assert zips[0].read_bytes() == zips[1].read_bytes()


def test_a_wrong_platform_core_wheel_is_refused(builder, tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="meshy_dcc_core"):
        build(builder, tmp_path, monkeypatch, "windows-x64", native="_core.abi3.so")


def test_a_package_without_the_ruby_extension_is_refused(builder, tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="Ruby extension"):
        build(builder, tmp_path, monkeypatch, plugin=False)


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_symlinks_never_reach_the_package(builder, tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="symlink"):
        build(builder, tmp_path, monkeypatch, symlink=True)


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_a_symlink_in_the_source_tree_stops_the_build_before_uv(builder, tmp_path, monkeypatch):
    source = tmp_path / "adapter"
    (source / "src" / "meshy_dcc_sketchup").mkdir(parents=True)
    (source / "src" / "meshy_dcc_sketchup" / "leak.py").symlink_to("/etc/hosts")
    monkeypatch.setattr(builder, "ROOT", source)

    with pytest.raises(SystemExit, match="symlink"):
        build(builder, tmp_path, monkeypatch)


def test_a_python_archive_with_the_wrong_digest_is_refused(builder, tmp_path):
    archive = tmp_path / "python.tar.gz"
    python_archive(archive, windows=False)
    wheel = tmp_path / WHEELS["macos-arm64"]
    wheel.write_bytes(b"wheel")

    with pytest.raises(SystemExit, match="sha256"):
        builder.build(wheel, "macos-arm64", tmp_path / "out", archive)
