"""Global installation and on-demand launch without a Studio process."""

import json
import socket
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from websockets.sync.client import connect

from meshy_dcc_roblox import cli, install, server
from meshy_dcc_roblox.bridge import RobloxBridge


@pytest.fixture
def registry(monkeypatch, tmp_path):
    monkeypatch.setenv("MESHY_DCC_ROBLOX_PLUGINS_DIR", str(tmp_path / "Plugins"))
    root = tmp_path / "registry"
    monkeypatch.setenv("MESHY_DCC_REGISTRY_DIR", str(root))
    return root


def test_global_upgrade_preserves_existing_project(registry, tmp_path):
    project = tmp_path / "places"
    project.mkdir()
    (project / "Castle.rbxl").touch()
    assert cli.main(["install", "--project", str(project)]) == 0
    plan = registry / "launch-plans/roblox.json"
    assert not plan.exists()
    original = [(project / f).read_bytes() for f in (install.CONFIG, install.LAUNCH_PLAN)]
    plugin = install.plugins_dir() / install.PLUGIN_FILE
    plugin.write_text(install.PLUGIN_MARKER + " 0.1.6")
    assert cli.main(["install"]) == 0
    assert install.status()["plugin_current"]
    assert json.loads(plan.read_text()) == {
        "schema_version": 1,
        "dcc_type": "roblox",
        "executable": str(Path(sys.executable).absolute()),
        "argv": ["{executable}", "-I", "-m", "meshy_dcc_roblox", "launch"],
    }
    assert cli.main(["uninstall", "--global"]) == 0
    assert not plugin.exists() and not plan.exists()
    assert [(project / f).read_bytes() for f in (install.CONFIG, install.LAUNCH_PLAN)] == original


def test_default_registry_and_foreign_files(registry, tmp_path, monkeypatch):
    monkeypatch.setenv("MESHY_DCC_REGISTRY_DIR", "")
    monkeypatch.setenv("MESHY_DCC_DATA_DIR", str(tmp_path / "data"))
    assert cli.main(["install"]) == 0
    plan = tmp_path / "data/registry/launch-plans/roblox.json"
    assert plan.is_file()
    plan.write_text('{"dcc_type": "roblox", "argv": ["custom"]}')
    plugin = install.plugins_dir() / install.PLUGIN_FILE
    plugin.write_text("mine")
    assert cli.main(["uninstall", "--global"]) == 0
    assert plan.exists() and plugin.read_text() == "mine"


def _plan(executable, argv):
    return json.dumps(
        {"schema_version": 1, "dcc_type": "roblox", "executable": executable, "argv": argv}
    )


@pytest.mark.parametrize(
    "text",
    [
        _plan("/mine/launcher", ["{executable}", "--flag"]),
        _plan("/mine/python", ["{executable}", "-I", "-m", "meshy_dcc_roblox", "launch", "--x"]),
        '{"dcc_type": "blender", "argv": ["{executable}", "-m", "meshy_dcc_roblox", "launch"]}',
        "not json",
    ],
)
def test_install_keeps_launch_plan_it_did_not_write(registry, text, capsys):
    plan = registry / "launch-plans/roblox.json"
    plan.parent.mkdir(parents=True)
    plan.write_text(text)
    assert cli.main(["install"]) == 1
    assert "left alone" in capsys.readouterr().out
    assert plan.read_text() == text
    assert not (install.plugins_dir() / install.PLUGIN_FILE).exists()


@pytest.mark.parametrize(
    "argv",
    [
        ["{executable}", "-I", "-m", "meshy_dcc_roblox", "launch"],
        ["{executable}", "-m", "meshy_dcc_roblox", "launch"],
    ],
)
def test_install_and_uninstall_recognize_plans_from_other_interpreters(registry, argv):
    plan = registry / "launch-plans/roblox.json"
    plan.parent.mkdir(parents=True)
    plan.write_text(_plan("/somewhere/else/python", argv))
    assert cli.main(["install"]) == 0
    assert json.loads(plan.read_text())["executable"] == str(Path(sys.executable).absolute())
    plan.write_text(_plan("/somewhere/else/python", argv))
    assert cli.main(["uninstall", "--global"]) == 0
    assert not plan.exists()


def _launch_with(monkeypatch, studio, connected_at):
    now = [0.0]
    bridge = SimpleNamespace(
        session_started=SimpleNamespace(is_set=lambda: now[0] >= connected_at),
        is_connected=lambda: connected_at <= now[0] < 11,
    )

    def wait(seconds):
        now[0] += seconds
        assert now[0] < 100
        return False

    instance = SimpleNamespace(studio=None, stop_requested=Mock(is_set=lambda: False))
    closed = []
    monkeypatch.setattr(cli, "find_studio", studio)
    monkeypatch.setattr(server, "start_server", Mock(return_value=instance))
    monkeypatch.setattr(server, "stop_server", lambda: closed.append(now[0]))
    monkeypatch.setattr(server, "get_bridge", lambda: bridge)
    monkeypatch.setattr(server, "signal", Mock())
    monkeypatch.setattr(server, "threading", SimpleNamespace(Event=lambda: Mock(wait=wait)))
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(server, "subprocess", SimpleNamespace(Popen=Mock(), DEVNULL=-3))
    return closed


def _missing_studio():
    raise install.InstallError("Roblox Studio was not found; set MESHY_DCC_ROBLOX_STUDIO")


def test_open_place_connects_without_a_findable_studio(monkeypatch):
    closed = _launch_with(monkeypatch, _missing_studio, connected_at=5)
    assert cli.main(["launch"]) == 0
    assert len(closed) == 1


def test_missing_studio_is_reported_after_the_attach_window(monkeypatch, capsys):
    closed = _launch_with(monkeypatch, _missing_studio, connected_at=200)
    assert cli.main(["launch"]) == 1
    assert "Roblox Studio was not found" in capsys.readouterr().out
    assert len(closed) == 1 and 6 <= closed[0] <= 7


def test_registry_without_environment_overrides(registry, isolated_home, monkeypatch):
    monkeypatch.delenv("MESHY_DCC_REGISTRY_DIR")
    monkeypatch.delenv("MESHY_DCC_DATA_DIR", raising=False)
    assert cli.main(["install"]) == 0
    assert (isolated_home / ".meshy-dcc/registry/launch-plans/roblox.json").is_file()


def test_place_options_require_project(registry):
    assert cli.main(["install", "--place", "Castle.rbxl"]) == 1
    assert not install.plugins_dir().exists()


@pytest.mark.parametrize("existing", [True, False, None])
def test_launch_waits_one_scan_before_starting_studio(monkeypatch, existing):
    now = [0.0]
    launches = []
    closed = []
    studio = SimpleNamespace(pid=123, poll=lambda: None)
    connected_at = 5 if existing else (9 if existing is False else 200)
    bridge = SimpleNamespace(
        session_started=SimpleNamespace(is_set=lambda: now[0] >= connected_at),
        is_connected=lambda: connected_at <= now[0] < 11,
    )

    def wait(seconds):
        now[0] += seconds
        assert now[0] < (100 if existing is None else 14), (
            "sidecar stayed alive after the plugin disconnected"
        )
        return False

    def spawn(argv, **kwargs):
        launches.append((argv, now[0]))
        return studio

    instance = SimpleNamespace(studio=None, stop_requested=Mock(is_set=lambda: False))
    start = Mock(return_value=instance)
    monkeypatch.setattr(cli, "find_studio", lambda: Path("Studio"))
    monkeypatch.setattr(server, "start_server", start)
    monkeypatch.setattr(server, "stop_server", lambda: closed.append(now[0]))
    monkeypatch.setattr(server, "get_bridge", lambda: bridge)
    monkeypatch.setattr(server, "signal", Mock())
    monkeypatch.setattr(server, "threading", SimpleNamespace(Event=lambda: Mock(wait=wait)))
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(server, "subprocess", SimpleNamespace(Popen=spawn, DEVNULL=-3))
    assert cli.main(["launch"]) == 0
    start.assert_called_once_with(None, single_session=True)
    if existing:
        assert not launches and instance.studio is None
    else:
        assert len(launches) == 1 and launches[0][0] == ["Studio"]
        assert 6 <= launches[0][1] <= 7
    assert len(closed) == 1 and closed[0] >= (80 if existing is None else 11)


def test_global_session_never_switches_places():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    bridge = RobloxBridge(port=port, single_session=True)
    url = f"ws://127.0.0.1:{port}/"

    def hello(ws, name):
        ws.send(json.dumps({"type": "hello", "place": {"name": name}}))
        return json.loads(ws.recv(timeout=3))

    bridge.connect(wait_for_dcc=False)
    try:
        with connect(url) as first, connect(url) as second:
            assert hello(first, "Castle")["type"] == "hello_ack"
            assert hello(second, "Forest")["reason"] == "busy"
            assert bridge.place["name"] == "Castle"
        deadline = time.monotonic() + 3
        while bridge.is_connected() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not bridge.is_connected()
        with connect(url) as third:
            assert hello(third, "Forest")["reason"] == "busy"
    finally:
        bridge.disconnect()
