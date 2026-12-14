"""Sidecar executable selection with isolated search paths."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from meshy_dcc_maya.sidecar import _resolver as resolver


@pytest.mark.parametrize(
    ("installed", "expected"),
    [
        (["desktop"], "desktop"),
        (["legacy"], "legacy"),
        (["legacy", "desktop"], "desktop"),
        (["client"], None),
        (["client", "desktop"], "desktop"),
        (["client", "legacy"], "legacy"),
        (["client", "wheel"], "wheel"),
        (["legacy", "wheel"], "legacy"),
        (["override", "desktop", "legacy"], "override"),
        (["local"], "local"),
        (["client", "local", "legacy"], "local"),
        (["desktop", "local"], "desktop"),
        (["override", "local"], "override"),
    ],
)
def test_sidecar_resolution(tmp_path, monkeypatch, installed, expected):
    monkeypatch.delenv("MESHY_DCC_SERVER_BIN", raising=False)
    monkeypatch.setitem(sys.modules, "meshy_dcc_server", None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    if "local" in installed:
        monkeypatch.setattr(sys, "platform", "win32")
    binaries = {}
    for kind in installed:
        name = "meshy-dcc-server" if kind == "legacy" else "meshy-dcc"
        directory = tmp_path / "Local" / "meshy-dcc" / "bin" if kind == "local" else tmp_path / kind
        binary = directory / (name + (".exe" if sys.platform == "win32" else ""))
        binary.parent.mkdir(parents=True)
        binary.touch(mode=0o755)
        binaries[kind] = binary
    if "override" in installed:
        monkeypatch.setenv("MESHY_DCC_SERVER_BIN", str(binaries["override"]))
    if "wheel" in installed:
        monkeypatch.setitem(sys.modules, "meshy_dcc_server", SimpleNamespace(binary_path=lambda: binaries["wheel"]))
    search = [str(binary.parent) for key, binary in binaries.items() if key not in {"override", "wheel", "local"}]
    monkeypatch.setenv("PATH", os.pathsep.join(search))

    def probe(args, **kwargs):
        assert args[1:] == ["sidecar", "--help"]
        assert kwargs["timeout"] > 0
        assert expected != "override"
        if Path(args[0]) in (binaries.get("desktop"), binaries.get("local")):
            return subprocess.CompletedProcess(args, 0, b"sidecar --host-rpc <URI>")
        return subprocess.CompletedProcess(args, 2, b"client-only")

    monkeypatch.setattr(subprocess, "run", probe)
    if expected is None:
        with pytest.raises(resolver.SidecarBinaryError, match="meshy-dcc"):
            resolver.resolve_sidecar_binary()
    else:
        assert resolver.resolve_sidecar_binary() == binaries[expected]
