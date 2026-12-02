"""Tests for the agent-facing Maya setup script."""

from __future__ import annotations

import builtins
import importlib.util
import sys
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.7-3.10
    import tomli as tomllib

SETUP_SCRIPT = Path(__file__).parent.parent / "skills" / "meshy-dcc-maya-setup" / "scripts" / "setup_meshy_dcc_maya.py"
_SPEC = importlib.util.spec_from_file_location("setup_meshy_dcc_maya", str(SETUP_SCRIPT))
setup_meshy_dcc_maya = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(setup_meshy_dcc_maya)


def test_setup_skill_core_requirement_matches_package_metadata():
    project = tomllib.loads((SETUP_SCRIPT.parents[3] / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    canonical = next(item for item in project["dependencies"] if item.startswith("meshy-dcc-core"))

    assert setup_meshy_dcc_maya.CORE_REQUIREMENT == canonical


def test_install_package_selects_one_pip_requirement_for_python_310(monkeypatch, tmp_path):
    commands = []

    monkeypatch.setattr(
        setup_meshy_dcc_maya.subprocess,
        "check_output",
        lambda *args, **kwargs: "3.10\n",
    )
    monkeypatch.setattr(
        setup_meshy_dcc_maya,
        "run",
        lambda command, cwd=None: commands.append(command),
    )

    setup_meshy_dcc_maya.install_package(Path("mayapy"), "pypi", tmp_path, skip_install=False)

    assert commands[1][5:] == ["pip"]


def test_install_package_keeps_python_37_compatible_pip(monkeypatch, tmp_path):
    commands = []

    monkeypatch.setattr(
        setup_meshy_dcc_maya.subprocess,
        "check_output",
        lambda *args, **kwargs: "3.7\n",
    )
    monkeypatch.setattr(
        setup_meshy_dcc_maya,
        "run",
        lambda command, cwd=None: commands.append(command),
    )

    setup_meshy_dcc_maya.install_package(Path("mayapy"), "pypi", tmp_path, skip_install=False)

    assert commands[1][5:] == ["pip<25"]


@pytest.mark.parametrize(
    ("core_version", "accepted"),
    (
        # ``{floor}`` expands to the declared Core floor, so the accepted cases keep tracking
        # ``CORE_REQUIREMENT`` instead of pinning a version the adapter already rejected.
        ("{floor}", True),
        ("{floor}.0", True),
        ("{floor}+local", True),
        # Inside the range but not a stable release.
        ("{floor}.1rc1", False),
        ("{floor}.1.dev1", False),
        # Below the declared floor.
        ("0.19.45", False),
        ("0.19.44", False),
        ("1.0.0", False),
        ("1.0.0rc1", False),
        ("1.0.0.dev1", False),
        ("garbage {floor}", False),
    ),
)
def test_verify_import_enforces_canonical_core_requirement(monkeypatch, core_version, accepted):
    # The code string runs inside mayapy, so import the adapter modules it uses
    # before the version stand-ins below replace the packages.
    from meshy_dcc_maya import install

    core_version = core_version.format(floor=install.MIN_CORE_VERSION)
    commands = []
    monkeypatch.setattr(setup_meshy_dcc_maya, "run", lambda command, cwd=None: commands.append(command))

    setup_meshy_dcc_maya.verify_import(Path("mayapy"))

    monkeypatch.setitem(sys.modules, "meshy_dcc_maya", SimpleNamespace(__version__="0.9.25"))
    monkeypatch.setitem(sys.modules, "meshy_dcc_core", SimpleNamespace(__version__=core_version))
    real_import = builtins.__import__

    def import_without_packaging(name, *args, **kwargs):
        assert name.split(".")[0] != "packaging", "mayapy does not reliably ship packaging"
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_packaging)
    if accepted:
        exec(commands[0][2], {})
    else:
        with pytest.raises((SystemExit, ValueError)):
            exec(commands[0][2], {})


def test_verify_import_explains_an_adapter_older_than_the_script(monkeypatch):
    commands = []
    monkeypatch.setattr(setup_meshy_dcc_maya, "run", lambda command, cwd=None: commands.append(command))
    setup_meshy_dcc_maya.verify_import(Path("mayapy"))

    monkeypatch.setitem(sys.modules, "meshy_dcc_maya", SimpleNamespace(__version__="0.1.2"))
    monkeypatch.setitem(sys.modules, "meshy_dcc_maya._version_contract", None)
    monkeypatch.setitem(sys.modules, "meshy_dcc_core", SimpleNamespace(__version__="0.2.4"))

    with pytest.raises(SystemExit, match="older than this setup script"):
        exec(commands[0][2], {})


def test_skip_install_core_failure_stops_before_writing_snippets(monkeypatch, tmp_path):
    mayapy = tmp_path / "mayapy"
    monkeypatch.setattr(
        setup_meshy_dcc_maya,
        "parse_args",
        lambda _argv: Namespace(
            mayapy=str(mayapy),
            source="local",
            mcp_url="http://127.0.0.1:19765/mcp",
            server_name="maya",
            out_dir="out",
            skip_install=True,
        ),
    )
    monkeypatch.setattr(setup_meshy_dcc_maya, "find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(setup_meshy_dcc_maya, "resolve_mayapy", lambda _explicit: mayapy)
    monkeypatch.setattr(setup_meshy_dcc_maya, "install_package", lambda *_args: None)
    monkeypatch.setattr(
        setup_meshy_dcc_maya,
        "verify_import",
        lambda _mayapy: (_ for _ in ()).throw(SystemExit("unsupported Core")),
    )
    writes = []
    monkeypatch.setattr(setup_meshy_dcc_maya, "write_mcp_snippets", lambda *_args: writes.append(True))

    with pytest.raises(SystemExit, match="unsupported Core"):
        setup_meshy_dcc_maya.main([])

    assert writes == []
