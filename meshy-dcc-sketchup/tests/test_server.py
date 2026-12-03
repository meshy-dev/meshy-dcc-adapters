import re
from importlib.metadata import version
from pathlib import Path

import pytest

import meshy_dcc_sketchup
import meshy_dcc_sketchup.server as server_module
from meshy_dcc_sketchup.server import SketchupMcpServer, _process_is_alive


def test_package_version_is_public_string():
    assert meshy_dcc_sketchup.__version__ == version("meshy-dcc-sketchup")


def test_every_version_spot_matches_pyproject():
    root = Path(__file__).parents[1]
    project = re.search(
        r'^version = "([^"]+)"$', (root / "pyproject.toml").read_text(encoding="utf-8"), re.M
    ).group(1)
    package = root / "src" / "meshy_dcc_sketchup"
    plugin = package / "sketchup_plugin"
    found = {
        "__version__.py": meshy_dcc_sketchup.__version__,
        "registration.rb": re.search(
            r"extension\.version = '([^']+)'", (plugin / "registration.rb").read_text()
        ).group(1),
        "commands.rb": re.search(
            r"ADAPTER_VERSION = '([^']+)'", (plugin / "commands.rb").read_text()
        ).group(1),
    }
    for skill in sorted((package / "skills").glob("*/SKILL.md")):
        found[skill.parent.name] = re.search(
            r'^    version: "([^"]+)"$', skill.read_text(encoding="utf-8"), re.M
        ).group(1)
    assert set(found.values()) == {project}, found
    assert f"## {project} " in (root / "CHANGELOG.md").read_text(encoding="utf-8")


def test_server_requires_a_live_host_pid():
    with pytest.raises(ValueError, match="live SketchUp host PID"):
        SketchupMcpServer(host_pid=0)


def test_current_process_is_alive():
    import os

    assert _process_is_alive(os.getpid()) is True


def test_readiness_monitor_stops_after_first_success(monkeypatch):
    class ProbeStop:
        def __init__(self):
            self.waits = 0

        def wait(self, _timeout):
            self.waits += 1
            return False

    connected = iter((False, True))
    readiness = []
    instance = SketchupMcpServer.__new__(SketchupMcpServer)
    instance._readiness_stop = ProbeStop()
    instance._set_bridge_readiness = readiness.append
    monkeypatch.setattr(server_module.bridge, "is_connected", lambda: next(connected))

    instance._monitor_bridge_readiness()

    assert instance._readiness_stop.waits == 2
    assert readiness == [True]
