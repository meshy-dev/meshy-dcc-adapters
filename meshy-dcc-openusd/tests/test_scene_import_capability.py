"""OpenUSD declares that it does not support scene import."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest


def test_scene_import_is_declared_unsupported():
    from meshy_dcc_openusd._scene_import_capability import SCENE_IMPORT_CAPABILITY

    assert SCENE_IMPORT_CAPABILITY is False


def test_publishing_keeps_other_capabilities():
    from meshy_dcc_openusd._scene_import_capability import publish_scene_import

    handle = MagicMock()
    published = publish_scene_import(handle, {"timeline": {"version": 1}})

    expected = {"timeline": {"version": 1}, "scene_import": False}
    handle.update_gateway_extras.assert_called_once_with({"capabilities": expected})
    assert published == expected


@pytest.mark.parametrize("handle", [object(), MagicMock(**{"update_gateway_extras.side_effect": RuntimeError("x")})])
def test_publishing_never_raises(handle):
    from meshy_dcc_openusd._scene_import_capability import publish_scene_import

    assert publish_scene_import(handle, None) == {"scene_import": False}


def test_server_start_declares_scene_import_unsupported_right_away(monkeypatch, tmp_path):
    from meshy_dcc_core.server_base import DccServerBase

    from meshy_dcc_openusd import timeline
    from meshy_dcc_openusd.server import OpenUsdMcpServer

    handle = MagicMock()
    monkeypatch.setattr(DccServerBase, "start", lambda self, **_kw: handle)
    monkeypatch.setattr(timeline, "detect_otio", lambda: None)
    server = OpenUsdMcpServer(port=0, gateway_port=0, project_dir=str(tmp_path))
    server._gateway_capabilities = {"timeline": {"version": 1}}

    assert server.start() is server

    (extras,), _ = handle.update_gateway_extras.call_args
    assert extras == {"capabilities": {"timeline": {"version": 1}, "scene_import": False}}
