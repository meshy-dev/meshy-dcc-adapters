"""packaging/build_package.py without the network: layout, pins and reproducibility."""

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


@pytest.fixture
def builder():
    spec = importlib.util.spec_from_file_location("openusd_build_package", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _python_archive(path: Path) -> str:
    """A stand-in for the pinned CPython archive; returns its sha256."""
    files = {
        "python/bin/python3.11": b"#!python\n",
        "python/lib/python3.11/os.py": b"# stdlib\n",
        "python/lib/python3.11/test/test_os.py": b"# excluded\n",
        "python/lib/python3.11/site-packages/README.txt": b"site\n",
    }
    with tarfile.open(path, "w:gz") as bundle:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name.endswith("python3.11") else 0o644
            bundle.addfile(info, io.BytesIO(data))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fake_uv(calls: list, *, symlink: bool = False):
    def run(argv, check):
        calls.append(argv)
        site = Path(argv[argv.index("--target") + 1])
        (site / "meshy_dcc_openusd").mkdir(parents=True)
        (site / "meshy_dcc_openusd" / "__init__.py").write_text("", encoding="utf-8")
        (site / "pxr" / "__pycache__").mkdir(parents=True)
        (site / "pxr" / "__init__.py").write_text("", encoding="utf-8")
        dist = site / "usd_core-26.8.dist-info"
        dist.mkdir()
        (dist / "LICENSE.txt").write_text("Modified Apache 2.0 License\n", encoding="utf-8")
        (dist / "direct_url.json").write_text('{"url": "file:///build/machine"}', encoding="utf-8")
        (dist / "RECORD").write_text(
            "pxr/__init__.py,,\nusd_core-26.8.dist-info/direct_url.json,,\n../../bin/x,,\nbin/tool,,\n",
            encoding="utf-8",
        )
        (site / "bin").mkdir()
        (site / "bin" / "meshy-dcc-openusd").write_text("#!/build/machine/python\n", encoding="utf-8")
        (site / ".lock").write_text("", encoding="utf-8")
        if symlink:
            os.symlink(site / "pxr" / "__init__.py", site / "pxr" / "alias.py")

    return run


def _build(builder, tmp_path, monkeypatch, platform="macos-arm64", **fake):
    archive = tmp_path / "python.tar.gz"
    monkeypatch.setitem(builder.PLATFORMS[platform], "sha256", _python_archive(archive))
    calls: list = []
    monkeypatch.setattr(builder.subprocess, "run", _fake_uv(calls, **fake))
    wheel = tmp_path / "meshy_dcc_core-0.2.4-cp38-abi3-macosx_11_0_arm64.whl"
    wheel.write_bytes(b"wheel")
    zip_path = builder.build(wheel, platform, tmp_path / "out", archive)
    return zip_path, calls


def test_usd_core_is_pinned_to_the_release_the_build_date_allows(builder):
    assert builder.USD_CORE == "usd-core==26.8"


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_the_package_carries_the_runtime_and_a_launcher(builder, tmp_path, monkeypatch):
    zip_path, calls = _build(builder, tmp_path, monkeypatch)

    assert zip_path.name == "meshy-dcc-openusd-macos-arm64.zip"
    (argv,) = calls
    assert argv[:3] == ["uv", "pip", "install"]
    assert argv[argv.index("--python-platform") + 1] == "aarch64-apple-darwin"
    assert "--no-deps" in argv
    assert argv[-3:] == [
        str(tmp_path / "meshy_dcc_core-0.2.4-cp38-abi3-macosx_11_0_arm64.whl"),
        str(builder.ROOT),
        "usd-core==26.8",
    ]

    with zipfile.ZipFile(zip_path) as bundle:
        names = bundle.namelist()
        assert names == sorted(names)
        site = "python/lib/python3.11/site-packages/"
        assert site + "pxr/__init__.py" in names
        assert site + "usd_core-26.8.dist-info/LICENSE.txt" in names
        assert site + "usd_core-26.8.dist-info/direct_url.json" not in names
        assert not [name for name in names if "__pycache__" in name or "/test/" in name]
        assert not [name for name in names if name.startswith(site + "bin/") or name == site + ".lock"]
        record = bundle.read(site + "usd_core-26.8.dist-info/RECORD").decode()
        assert record == "pxr/__init__.py,,\n"
        launcher = bundle.getinfo("bin/meshy-dcc-openusd")
        assert stat.S_IMODE(launcher.external_attr >> 16) == 0o755
        assert launcher.date_time == (1980, 1, 1, 0, 0, 0)
        script = bundle.read("bin/meshy-dcc-openusd").decode()
        assert script.startswith("#!/bin/sh\n")
        assert '"$here/../python/bin/python3.11" -I -m meshy_dcc_openusd "$@"' in script


def test_the_windows_launcher_runs_the_bundled_python(builder):
    spec = builder.PLATFORMS["windows-x64"]
    assert spec["launcher"] == "bin/meshy-dcc-openusd.cmd"
    assert spec["triple"] == "x86_64-pc-windows-msvc"
    assert '"%~dp0..\\python\\python.exe" -I -m meshy_dcc_openusd %*' in spec["script"]


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_a_symlink_fails_the_build(builder, tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="symlinks"):
        _build(builder, tmp_path, monkeypatch, symlink=True)
    assert not (tmp_path / "out" / "meshy-dcc-openusd-macos-arm64.zip").exists()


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
