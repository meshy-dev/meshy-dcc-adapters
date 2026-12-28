"""A Core older than the connector needs is refused before anything is registered."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import meshy_dcc_core
import pytest

import meshy_dcc_unreal
from meshy_dcc_unreal import _core_compat, server

ROOT = Path(__file__).resolve().parents[1]


def test_the_minimum_is_the_one_in_pyproject():
    declared = re.search(r'"meshy-dcc-core>=([^,"]+)', (ROOT / "pyproject.toml").read_text(encoding="utf-8"))[1]

    assert _core_compat.MIN_CORE_VERSION == declared


@pytest.mark.parametrize("version", ["0.4.3", "0.4.10", "0.5.0"])
def test_a_core_that_is_new_enough_is_accepted(version):
    _core_compat.require_compatible_core(version)


def test_the_server_does_not_start_with_an_older_core(monkeypatch):
    monkeypatch.setattr(meshy_dcc_core, "__version__", "0.4.2")

    with pytest.raises(RuntimeError, match=r"meshy-dcc-core>=0\.4\.3.* 0\.4\.2 "):
        meshy_dcc_unreal.start_server(gateway_port=0)

    assert server._server_instance is None


def test_the_check_after_an_install_fails_with_an_older_core(monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("unreal_post_install", ROOT / "packaging" / "post_install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    plugin = ROOT / "unreal" / "plugin"

    assert module.verify(plugin) is True
    monkeypatch.setattr(meshy_dcc_core, "__version__", "0.4.2")
    assert module.verify(plugin) is False
    assert "meshy-dcc-core>=0.4.3" in capsys.readouterr().out
