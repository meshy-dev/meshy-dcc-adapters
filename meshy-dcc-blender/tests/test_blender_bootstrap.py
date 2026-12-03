"""Headless bootstrap must advertise its instance type before server creation."""

import os
from unittest.mock import MagicMock

from meshy_dcc_blender import blender_bootstrap


def test_headless_bootstrap_respects_instance_type_precedence(monkeypatch):
    generic = "MESHY_DCC_INSTANCE_TYPE"
    host = "MESHY_DCC_BLENDER_INSTANCE_TYPE"
    monkeypatch.delenv(generic, raising=False)
    monkeypatch.delenv(host, raising=False)
    seen = []
    server = MagicMock()

    def make_server(**kwargs):
        seen.append((os.environ.get(generic), os.environ.get(host)))
        return server

    monkeypatch.setattr(blender_bootstrap, "BlenderMcpServer", make_server)
    monkeypatch.setattr(blender_bootstrap, "BlenderHost", MagicMock())
    try:
        blender_bootstrap.main()
        monkeypatch.delenv(host, raising=False)
        monkeypatch.setenv(generic, "gui")
        blender_bootstrap.main()
        monkeypatch.setenv(host, "managed")
        blender_bootstrap.main()
    finally:
        os.environ.pop(host, None)

    assert seen == [(None, "standalone"), ("gui", None), ("gui", "managed")]
    assert server.stop.call_count == 3
