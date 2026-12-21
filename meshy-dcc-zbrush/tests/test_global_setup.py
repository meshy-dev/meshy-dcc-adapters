"""Per-user launch plans with a stub host and an isolated registry."""

import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from meshy_dcc_zbrush import install_lifecycle, project_setup
from meshy_dcc_zbrush.cli import main


@pytest.fixture
def package(tmp_path, monkeypatch):
    bridge = tmp_path / "package" / "mcp_socket_bridge.py"
    bridge.parent.mkdir()
    bridge.touch()
    host = tmp_path / "ZBrush.exe"
    host.touch()
    probe = Mock(return_value={"dcc_path": str(host), "zbrush_version": "2027.1"})
    monkeypatch.setattr(project_setup, "bridge_script", lambda: bridge)
    monkeypatch.setattr(install_lifecycle, "_probe_zbrush_host", probe)
    return host, bridge, probe


@pytest.mark.parametrize("root", ["override", "data", "home"])
def test_global_setup_and_removal_preserve_project(package, root, monkeypatch, tmp_path, capsys):
    host, bridge, probe = package
    registry = Path(os.environ["MESHY_DCC_REGISTRY_DIR"])
    if root != "override":
        monkeypatch.setenv("MESHY_DCC_REGISTRY_DIR", "")
        registry = Path(os.environ["MESHY_DCC_DATA_DIR"]) / "registry"
    if root == "home":
        monkeypatch.delenv("MESHY_DCC_DATA_DIR")
        registry = Path.home() / ".meshy-dcc/registry"
    plan = registry / "launch-plans/zbrush.json"
    args = ["--dcc-path", str(host), "--json"]
    assert main(["setup-project", str(tmp_path), *args]) == 0
    capsys.readouterr()
    old = tmp_path / project_setup.LAUNCH_PLAN_RELATIVE
    original = old.read_bytes()
    assert not plan.exists()
    probe.reset_mock()
    assert main(["setup-global", *args]) == 0
    probe.assert_called_once_with(host)
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "installed" and "project" not in result
    assert Path(result["launch_plan"]) == plan
    assert json.loads(plan.read_text()) == {
        "schema_version": 1,
        "dcc_type": "zbrush",
        "executable": str(host),
        "argv": ["{executable}", "-script", str(bridge)],
        "version": "2027.1",
    }
    assert main(["setup-global", *args]) == 0
    capsys.readouterr()
    assert main(["uninstall-global", *args]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "planned"
    assert plan.is_file()
    assert main(["uninstall-global", "--yes", *args]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "uninstalled"
    assert not plan.exists() and old.read_bytes() == original
    assert main(["uninstall-global", "--yes", "--json"]) == 0


@pytest.mark.parametrize("change", ["type", "bridge", "host", "extra", "invalid", "link", "directory"])
def test_foreign_plan_survives_setup_and_uninstall(package, change, tmp_path, capsys):
    host, _, _ = package
    args = ["--dcc-path", str(host), "--json"]
    assert main(["setup-global", *args]) == 0
    plan = Path(json.loads(capsys.readouterr().out)["launch_plan"])
    data = json.loads(plan.read_text())
    if change == "type":
        data["dcc_type"] = "another"
    elif change == "bridge":
        data["argv"][2] = str(tmp_path / "other.py")
    elif change == "host":
        data["executable"] = str(tmp_path / "other.exe")
    elif change == "extra":
        data["custom"] = True
    plan.write_text("{" if change == "invalid" else json.dumps(data))
    if change in {"link", "directory"}:
        target = plan.parent if change == "directory" else plan
        moved = target.rename(tmp_path / "moved")
        target.symlink_to(moved, target_is_directory=change == "directory")
    original = plan.read_bytes()
    for operation in (["setup-global"], ["uninstall-global", "--yes"]):
        assert main([*operation, *args]) == 10
        assert json.loads(capsys.readouterr().out)["status"] == "failed"
        assert plan.read_bytes() == original


def test_failed_probe_leaves_no_plan(package, capsys):
    host, _, probe = package
    probe.side_effect = ValueError("Invalid signature")
    assert main(["setup-global", "--dcc-path", str(host), "--json"]) == 10
    assert "signature" in json.loads(capsys.readouterr().out)["reason"]
    assert not (Path(os.environ["MESHY_DCC_REGISTRY_DIR"]) / "launch-plans/zbrush.json").exists()


def test_upgrade_only_replaces_the_previous_receipted_package(package, monkeypatch):
    host, _, _ = package
    data = Path(os.environ["MESHY_DCC_DATA_DIR"])
    old = data / "adapters/zbrush/0.1.6/package"
    current = data / "adapters/zbrush/0.1.7/package"
    script = Path("python/Lib/site-packages/meshy_dcc_zbrush/plugin/mcp_socket_bridge.py")
    for root in (old, current):
        (root / script).parent.mkdir(parents=True)
        (root / script).touch()
    monkeypatch.setattr(project_setup, "bridge_script", lambda: old / script)
    plan = Path(project_setup.setup_global(host)["launch_plan"])
    monkeypatch.setattr(project_setup, "bridge_script", lambda: current / script)
    with pytest.raises(ValueError):
        project_setup.setup_global(host)
    receipt = data / "installs/zbrush.json"
    receipt.parent.mkdir()
    receipt.write_text(json.dumps({"dcc_type": "zbrush", "package_dir": str(old)}))
    project_setup.setup_global(host)
    assert json.loads(plan.read_text())["argv"][2] == str(current / script)
    monkeypatch.setattr(project_setup, "bridge_script", lambda: old / script)
    with pytest.raises(ValueError):
        project_setup.uninstall_global(host)
    assert plan.is_file()
