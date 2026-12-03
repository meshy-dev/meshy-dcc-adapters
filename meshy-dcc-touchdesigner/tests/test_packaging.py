"""packaging/build_package.py without the network: layout, launchers and reproducibility."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import os
import stat
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "packaging" / "build_package.py"


@pytest.fixture
def builder():
    spec = importlib.util.spec_from_file_location("touchdesigner_build_package", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _python_archive(path: Path, *, windows: bool = False) -> str:
    """A stand-in for the pinned CPython archive; returns its sha256."""
    if windows:
        files = {
            "python/python.exe": b"MZ",
            "python/Lib/os.py": b"# stdlib\n",
            "python/Lib/site-packages/README.txt": b"site\n",
            "python/Lib/test/test_os.py": b"# excluded\n",
        }
    else:
        files = {
            "python/bin/python3.11": b"#!python\n",
            "python/lib/python3.11/os.py": b"# stdlib\n",
            "python/lib/python3.11/test/test_os.py": b"# excluded\n",
            "python/lib/python3.11/site-packages/README.txt": b"site\n",
            "python/include/python3.11/Python.h": b"/* excluded */\n",
        }
    with tarfile.open(path, "w:gz") as bundle:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name.endswith(("python3.11", ".exe")) else 0o644
            bundle.addfile(info, io.BytesIO(data))
        if not windows:
            library = tarfile.TarInfo("python/lib/libpython3.11.dylib")
            library.size = 3
            library.mode = 0o755
            bundle.addfile(library, io.BytesIO(b"lib"))
            link = tarfile.TarInfo("python/lib/libpython3.dylib")
            link.type = tarfile.SYMTYPE
            link.linkname = "libpython3.11.dylib"
            bundle.addfile(link)
            alias = tarfile.TarInfo("python/bin/python3")
            alias.type = tarfile.SYMTYPE
            alias.linkname = "python3.11"
            bundle.addfile(alias)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fake_uv(calls: list, *, native: str = "_core.abi3.so", symlink: bool = False):
    def run(argv, check):
        calls.append(argv)
        target = Path(argv[argv.index("--target") + 1])
        (target / "meshy_dcc_core").mkdir(parents=True)
        (target / "meshy_dcc_core" / native).write_bytes(b"native")
        (target / "meshy_dcc_touchdesigner" / "__pycache__").mkdir(parents=True)
        (target / "meshy_dcc_touchdesigner" / "__init__.py").write_text("", encoding="utf-8")
        dist = target / "meshy_dcc_touchdesigner-0.1.0.dist-info"
        dist.mkdir()
        (dist / "direct_url.json").write_text('{"url": "file:///build/machine"}', encoding="utf-8")
        (dist / "uv_cache.json").write_text("{}", encoding="utf-8")
        (dist / "RECORD").write_text(
            "meshy_dcc_touchdesigner/__init__.py,,\n"
            "meshy_dcc_touchdesigner-0.1.0.dist-info/direct_url.json,,\n"
            "../../bin/meshy-dcc-touchdesigner,,\nbin/meshy-dcc-touchdesigner,,\n",
            encoding="utf-8",
        )
        (target / "bin").mkdir()
        (target / "bin" / "meshy-dcc-touchdesigner").write_text("#!/build/machine/python\n", encoding="utf-8")
        (target / ".lock").write_text("", encoding="utf-8")
        if symlink:
            os.symlink(target / "meshy_dcc_touchdesigner" / "__init__.py", target / "meshy_dcc_touchdesigner" / "a.py")

    return run


def _build(builder, tmp_path, monkeypatch, platform="macos-arm64", **fake):
    archive = tmp_path / "python.tar.gz"
    monkeypatch.setitem(
        builder.PLATFORMS[platform], "sha256", _python_archive(archive, windows=platform == "windows-x64")
    )
    calls: list = []
    monkeypatch.setattr(builder.subprocess, "run", _fake_uv(calls, **fake))
    wheel = tmp_path / "meshy_dcc_core-0.2.4-cp38-abi3-macosx_11_0_arm64.whl"
    with zipfile.ZipFile(wheel, "w") as bundle:
        native = zipfile.ZipInfo(f"meshy_dcc_core/{fake.get('native', '_core.abi3.so')}")
        native.external_attr = (stat.S_IFREG | 0o755) << 16
        bundle.writestr(native, b"native")
        bundle.writestr("meshy_dcc_core/__init__.py", b"")
    zip_path = builder.build(wheel, platform, tmp_path / "out", archive)
    return zip_path, calls


def test_the_python_pins_match_the_other_packages(builder):
    assert "/20260504/" in builder.PBS
    assert (
        builder.PLATFORMS["macos-arm64"]["sha256"] == "505975e41e03ecc92ec5c666420481a20e7d4ade2d004b0f0a15fa08343910e3"
    )
    assert (
        builder.PLATFORMS["windows-x64"]["sha256"] == "3faa1bec91efb6c3d98dd9a1dfae6ec4a40a855a8bb793ac2a2f2b1689816cfe"
    )
    assert all("cpython-3.11.15" in spec["archive"] for spec in builder.PLATFORMS.values())


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_the_macos_package_layout(builder, tmp_path, monkeypatch):
    zip_path, calls = _build(builder, tmp_path, monkeypatch)

    assert zip_path.name == "meshy-dcc-touchdesigner-macos-arm64.zip"
    (argv,) = calls
    assert argv[:3] == ["uv", "pip", "install"]
    assert argv[argv.index("--python-platform") + 1] == "aarch64-apple-darwin"
    assert argv[argv.index("--python-version") + 1] == "3.11"
    assert argv[argv.index("--target") + 1].endswith(os.path.join("plugin", "python"))
    assert "--no-deps" in argv
    assert argv[-2:] == [str(tmp_path / "meshy_dcc_core-0.2.4-cp38-abi3-macosx_11_0_arm64.whl"), str(builder.ROOT)]

    with zipfile.ZipFile(zip_path) as bundle:
        names = bundle.namelist()
        infos = bundle.infolist()
        assert names == sorted(names, key=lambda name: name.split("/"))
        assert "plugin/python/meshy_dcc_core/_core.abi3.so" in names
        assert "plugin/python/meshy_dcc_touchdesigner/__init__.py" in names
        assert "python/bin/python3.11" in names
        assert "python/lib/python3.11/os.py" in names
        assert not [name for name in names if "site-packages" in name]
        assert not [name for name in names if "__pycache__" in name or "/test/" in name or "/include/" in name]
        assert "python/bin/python3" not in names
        assert not [name for name in names if name.startswith("plugin/python/bin/") or name.endswith("/.lock")]
        dist = "plugin/python/meshy_dcc_touchdesigner-0.1.0.dist-info/"
        assert dist + "direct_url.json" not in names and dist + "uv_cache.json" not in names
        assert bundle.read(dist + "RECORD").decode() == "meshy_dcc_touchdesigner/__init__.py,,\n"
        assert all(info.date_time == (1980, 1, 1, 0, 0, 0) for info in infos)
        assert all(stat.S_ISREG(info.external_attr >> 16) for info in infos)
        launcher = bundle.getinfo("bin/meshy-dcc-touchdesigner")
        assert stat.S_IMODE(launcher.external_attr >> 16) == 0o755
        script = bundle.read("bin/meshy-dcc-touchdesigner").decode()
    assert script.startswith("#!/bin/sh\n")
    assert "unset PYTHONHOME" in script
    assert (
        'PYTHONPATH="$here/../plugin/python" exec "$here/../python/bin/python3.11" -P -s -m meshy_dcc_touchdesigner.cli "$@"'
        in script
    )


@pytest.mark.skipif(sys.platform == "win32", reason="runs the POSIX launcher")
def test_the_posix_launcher_runs_the_cli_from_the_payload(builder, tmp_path):
    pkg = tmp_path / "pkg"
    (pkg / "python" / "bin").mkdir(parents=True)
    (pkg / "python" / "bin" / "python3.11").symlink_to(sys.executable)
    cli = pkg / "plugin" / "python" / "meshy_dcc_touchdesigner"
    cli.mkdir(parents=True)
    (cli / "__init__.py").write_text("", encoding="utf-8")
    (cli / "cli.py").write_text("import sys\nprint(__file__, sys.argv[1:])\n", encoding="utf-8")
    hostile = tmp_path / "cwd" / "meshy_dcc_touchdesigner"
    hostile.mkdir(parents=True)
    (hostile / "__init__.py").write_text("raise SystemExit('loaded from the working directory')\n", encoding="utf-8")
    launcher = pkg / "bin" / "meshy-dcc-touchdesigner"
    launcher.parent.mkdir()
    launcher.write_text(builder.POSIX_LAUNCHER, encoding="utf-8")
    launcher.chmod(0o755)

    completed = subprocess.run(
        [str(launcher), "status", "--json"],
        cwd=tmp_path / "cwd",
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONHOME": "/nowhere", "PYTHONPATH": str(tmp_path / "cwd")},
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert str(cli / "cli.py") in completed.stdout
    assert "['status', '--json']" in completed.stdout


def test_the_windows_package_layout(builder, tmp_path, monkeypatch):
    zip_path, calls = _build(builder, tmp_path, monkeypatch, platform="windows-x64", native="_core.pyd")

    assert zip_path.name == "meshy-dcc-touchdesigner-windows-x64.zip"
    (argv,) = calls
    assert argv[argv.index("--python-platform") + 1] == "x86_64-pc-windows-msvc"
    with zipfile.ZipFile(zip_path) as bundle:
        names = bundle.namelist()
        assert "python/python.exe" in names and "python/Lib/os.py" in names
        assert not [name for name in names if "site-packages" in name or "/test/" in name]
        assert "plugin/python/meshy_dcc_core/_core.pyd" in names
        script = bundle.read("bin/meshy-dcc-touchdesigner.cmd").decode("ascii")
    assert script.endswith("\r\n") and "\n" not in script.replace("\r\n", "")
    assert 'set "PYTHONHOME="' in script
    assert 'set "PYTHONPATH=%~dp0..\\plugin\\python"' in script
    assert '"%~dp0..\\python\\python.exe" -P -s -m meshy_dcc_touchdesigner.cli %*' in script


def test_a_core_wheel_for_another_platform_fails_the_build(builder, tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="not a windows-x64 meshy_dcc_core wheel"):
        _build(builder, tmp_path, monkeypatch, platform="windows-x64", native="_core.abi3.so")


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_a_symlink_fails_the_build(builder, tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="symlinks"):
        _build(builder, tmp_path, monkeypatch, symlink=True)
    assert not (tmp_path / "out" / "meshy-dcc-touchdesigner-macos-arm64.zip").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_two_builds_are_byte_identical(builder, tmp_path, monkeypatch):
    builds = []
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        builds.append(_build(builder, tmp_path / name, monkeypatch)[0].read_bytes())
    assert builds[0] == builds[1]


def test_a_python_archive_with_the_wrong_digest_fails(builder, tmp_path):
    archive = tmp_path / "python.tar.gz"
    archive.write_bytes(b"not the pinned CPython")
    with pytest.raises(SystemExit, match="sha256"):
        builder.build(tmp_path / "core.whl", "macos-arm64", tmp_path / "out", archive)


def test_the_cli_takes_the_shared_release_arguments(builder, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["build_package.py", "--core-wheel", "x.whl", "--platform", "linux"])
    with pytest.raises(SystemExit):
        builder.main()


def test_the_python_download_has_a_timeout(builder, tmp_path, monkeypatch):
    seen = {}

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def urlopen(url, timeout=None):
        seen.update(url=url, timeout=timeout)
        return Response(b"payload")

    monkeypatch.setattr(builder.urllib.request, "urlopen", urlopen)
    monkeypatch.setitem(builder.PLATFORMS["macos-arm64"], "sha256", hashlib.sha256(b"payload").hexdigest())

    archive = builder.python_archive("macos-arm64", None, tmp_path)

    assert archive.read_bytes() == b"payload"
    assert seen["url"].endswith(builder.PLATFORMS["macos-arm64"]["archive"])
    assert seen["timeout"] and seen["timeout"] > 0


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_modes_come_from_the_archive_not_the_build_machine(builder, tmp_path, monkeypatch):
    """A Windows build machine cannot keep Unix execute bits on disk; the macOS zip must still carry them."""
    write_zip = builder.write_zip

    def on_a_filesystem_without_execute_bits(root, *args, **kwargs):
        for path in root.rglob("*"):
            if path.is_file():
                path.chmod(0o644)
        return write_zip(root, *args, **kwargs)

    monkeypatch.setattr(builder, "write_zip", on_a_filesystem_without_execute_bits)
    zip_path, _calls = _build(builder, tmp_path, monkeypatch)
    with zipfile.ZipFile(zip_path) as bundle:
        modes = {
            info.filename: (info.create_system, stat.S_IMODE(info.external_attr >> 16)) for info in bundle.infolist()
        }
    assert modes["bin/meshy-dcc-touchdesigner"] == (3, 0o755)
    assert modes["python/bin/python3.11"] == (3, 0o755)
    assert modes["python/lib/libpython3.dylib"] == (3, 0o755)  # a link, copied as its executable target
    assert modes["plugin/python/meshy_dcc_core/_core.abi3.so"] == (3, 0o755)
    assert modes["python/lib/python3.11/os.py"] == (3, 0o644)
    assert modes["plugin/python/meshy_dcc_touchdesigner/__init__.py"] == (3, 0o644)
