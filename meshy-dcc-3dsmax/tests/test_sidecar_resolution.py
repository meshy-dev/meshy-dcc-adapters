"""Sidecar executable selection with isolated search paths."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from meshy_dcc_3dsmax import max_bootstrap as resolver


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
    monkeypatch.delenv("MESHY_DCC_SERVER_ROOT", raising=False)
    monkeypatch.setattr(resolver, "_bundled_server_binary_candidates", lambda name: [])
    monkeypatch.setattr(resolver.sysconfig, "get_path", lambda name: str(tmp_path))
    monkeypatch.setattr(resolver.site, "USER_BASE", str(tmp_path))
    monkeypatch.setattr(resolver.site, "getusersitepackages", lambda: str(tmp_path / "site"))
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
        with pytest.raises(FileNotFoundError, match="meshy-dcc"):
            resolver._server_binary_path()
    else:
        assert resolver._server_binary_path() == binaries[expected]
