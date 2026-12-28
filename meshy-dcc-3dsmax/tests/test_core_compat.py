"""A meshy-dcc-core older than the adapter needs is refused before anything is registered."""

from __future__ import annotations

from unittest.mock import MagicMock

import meshy_dcc_core
import pytest

from meshy_dcc_3dsmax import host_install, install_cli, max_bootstrap, server

REFUSAL = r"needs meshy-dcc-core 0\.4\.3 or newer, but .* is 0\.4\.2"


def test_every_minimum_is_the_same():
    assert host_install.MIN_CORE_VERSION == install_cli.MIN_CORE_VERSION


@pytest.mark.parametrize("version", ["0.4.3", "0.4.10", "0.5.0"])
def test_a_core_that_is_new_enough_is_accepted(version):
    host_install.require_core(version, "here")


@pytest.mark.parametrize("version", ["0.4.2", "0.3.9"])
def test_an_older_core_is_refused(version):
    with pytest.raises(host_install.InstallError, match="needs meshy-dcc-core 0.4.3"):
        host_install.require_core(version, "here")


def test_the_server_is_not_created_with_an_older_core(monkeypatch):
    scoped = MagicMock()
    monkeypatch.setattr(server, "_configure_ui_control_scope", scoped)
    monkeypatch.setattr(meshy_dcc_core, "__version__", "0.4.2")

    with pytest.raises(RuntimeError, match=REFUSAL):
        server.MaxMcpServer(port=0, gateway_port=0)

    scoped.assert_not_called()


def test_the_listener_says_why_the_adapter_did_not_start(monkeypatch, capsys):
    monkeypatch.setattr(meshy_dcc_core, "__version__", "0.4.2")
    monkeypatch.setattr(max_bootstrap, "main", lambda: server.MaxMcpServer(port=0, gateway_port=0))

    assert max_bootstrap.startup() is None

    assert "needs meshy-dcc-core 0.4.3 or newer" in capsys.readouterr().out
