"""A Core older than the adapter needs is refused before anything is registered."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock

import meshy_dcc_core
import pytest

import meshy_dcc_maya
from meshy_dcc_maya import _core_compat, install, module_install, server

PLUGIN = Path(__file__).resolve().parents[1] / "maya" / "plugin" / "meshy_dcc_maya_plugin.py"
REFUSAL = r"needs meshy-dcc-core 0\.4\.3 or newer, but .* is 0\.4\.2"


def test_every_minimum_is_the_same():
    assert module_install.MIN_CORE_VERSION == install.MIN_CORE_VERSION


@pytest.mark.parametrize("version", ["0.4.3", "0.4.10", "0.5.0"])
def test_a_core_that_is_new_enough_is_accepted(monkeypatch, version):
    monkeypatch.setattr(meshy_dcc_core, "__version__", version)

    _core_compat.require_compatible_core()


@pytest.mark.parametrize(
    "start", [meshy_dcc_maya.start_server, lambda **kwargs: server.MayaMcpServer(**kwargs).start()]
)
def test_the_server_does_not_start_with_an_older_core(monkeypatch, start):
    declared = MagicMock()
    monkeypatch.setattr(server, "publish_scene_import", declared)
    monkeypatch.setattr(server, "_instance_holder", [None])
    monkeypatch.setattr(meshy_dcc_core, "__version__", "0.4.2")

    with pytest.raises(RuntimeError, match=REFUSAL):
        start(port=0, gateway_port=0)

    assert server._instance_holder == [None]
    declared.assert_not_called()


def test_the_plugin_tells_the_user_about_an_older_core(monkeypatch):
    maya = MagicMock()
    for name in ("cmds", "mel", "utils", "api"):
        monkeypatch.setitem(sys.modules, "maya." + name, getattr(maya, name))
    monkeypatch.setitem(sys.modules, "maya", maya)
    monkeypatch.setitem(sys.modules, "maya.api.OpenMaya", maya.api.OpenMaya)
    spec = importlib.util.spec_from_file_location("_plugin_with_an_older_core", PLUGIN)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    shown = MagicMock()
    started = MagicMock()
    monkeypatch.setattr(plugin, "_display", shown)
    monkeypatch.setattr(meshy_dcc_maya, "start_server", started)
    monkeypatch.setattr(meshy_dcc_core, "__version__", "0.4.2")

    with pytest.raises(RuntimeError, match=REFUSAL):
        plugin._start()

    started.assert_not_called()
    (message,) = shown.call_args.args
    assert "needs meshy-dcc-core 0.4.3 or newer" in message and "0.4.2" in message
