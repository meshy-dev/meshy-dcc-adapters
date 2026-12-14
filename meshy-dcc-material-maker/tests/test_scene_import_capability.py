from unittest.mock import Mock

import pytest
from meshy_dcc_core.server_base import DccServerBase

from meshy_dcc_material_maker.server import MaterialMakerMcpServer


def test_start_declines_scene_import_and_keeps_other_capabilities(monkeypatch):
    handle = Mock()
    start = Mock(return_value=handle)
    monkeypatch.setattr(DccServerBase, "start", start)
    server = MaterialMakerMcpServer(port=0)
    server._gateway_capabilities = {"timeline": {"version": 1}}

    assert server.start(install_atexit_hook=False) is handle

    start.assert_called_once_with(install_atexit_hook=False)
    expected = {"timeline": {"version": 1}, "scene_import": False}
    handle.update_gateway_extras.assert_called_once_with({"capabilities": expected})
    assert server._gateway_capabilities == expected
    assert server._gateway_capabilities["scene_import"] is False


@pytest.mark.parametrize(
    "handle", [object(), Mock(update_gateway_extras=Mock(side_effect=OSError))]
)
def test_declaration_failure_does_not_interrupt_startup(monkeypatch, handle):
    monkeypatch.setattr(DccServerBase, "start", lambda self, **kwargs: handle)
    server = MaterialMakerMcpServer(port=0)

    assert server.start() is handle
    assert server._gateway_capabilities["scene_import"] is False
