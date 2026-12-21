"""``meshy-dcc-c4d install --gui`` / ``uninstall --gui`` against fake preference folders."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from meshy_dcc_c4d import server
from meshy_dcc_c4d.gui import plugin_install


def _prefs(root: Path, name: str, *, fresh: bool = False) -> Path:
    folder = root / name
    (folder / "prefs").mkdir(parents=True)
    if not fresh:
        (folder / "plugins").mkdir()
        (folder / "library").mkdir()
    return folder


@pytest.fixture
def maxon(tmp_path: Path) -> dict[str, str]:
    root = tmp_path / "Maxon"
    _prefs(root, "Maxon Cinema 4D 2027_C7F976AA")
    _prefs(root, "Maxon Cinema 4D 2026_0A1B2C3D")
    # Releases before R23 run Python 2.7 and cannot load the plugin.
    _prefs(root, "Maxon Cinema 4D R21_1A2B3C4D")
    # c4dpy, Agent, Commandline and Team Render keep their own folders.
    for suffix in ("_p", "_m", "_x", "_c", "_s"):
        _prefs(root, "Maxon Cinema 4D 2027_C7F976AA" + suffix)
    (root / "Maxon Cinema 4D 2027_NOTHEX12").mkdir()
    (root / "cache").mkdir()
    return {
        "MESHY_DCC_C4D_PREFS_ROOT": str(root),
        "MESHY_DCC_C4D_STATE_DIR": str(tmp_path / "state"),
    }


def test_discovery_finds_only_gui_preference_folders(maxon):
    found = plugin_install.discover_plugin_dirs(environ=maxon)

    assert [path.parent.name for path in found] == [
        "Maxon Cinema 4D 2026_0A1B2C3D",
        "Maxon Cinema 4D 2027_C7F976AA",
    ]
    assert all(path.name == "plugins" for path in found)


@pytest.mark.parametrize(
    "executable",
    [
        "C:/Program Files/Maxon Cinema 4D 2027/Cinema 4D.exe",
        "/Applications/Maxon Cinema 4D 2027/Cinema 4D.app",
        # What Core's catalog passes on macOS: the binary inside the bundle.
        "/Applications/Maxon Cinema 4D 2027/Cinema 4D.app/Contents/MacOS/Cinema 4D",
    ],
)
def test_dcc_path_narrows_discovery_to_that_installation(maxon, executable):
    found = plugin_install.discover_plugin_dirs(dcc_path=Path(executable), environ=maxon)

    assert [path.parent.name for path in found] == ["Maxon Cinema 4D 2027_C7F976AA"]


def test_fresh_gui_preferences_need_only_prefs(tmp_path):
    root = tmp_path / "Maxon"
    folder = _prefs(root, "Maxon Cinema 4D 2027_C7F976AA", fresh=True)
    environ = {
        "MESHY_DCC_C4D_PREFS_ROOT": str(root),
        "MESHY_DCC_C4D_STATE_DIR": str(tmp_path / "state"),
    }
    executable = Path("C:/Program Files/Maxon Cinema 4D 2027/Cinema 4D.exe")

    assert plugin_install.discover_plugin_dirs(environ=environ) == [folder / "plugins"]
    planned = plugin_install.install_gui(execute=False, dcc_path=executable, environ=environ)
    assert not (folder / "plugins").exists()
    installed = plugin_install.install_gui(execute=True, dcc_path=executable, environ=environ)

    assert installed["plugin_folders"] == planned["plugin_folders"]
    assert (folder / "plugins/meshy_dcc_c4d/meshy_dcc_c4d.pyp").is_file()


def test_prefs_alone_does_not_identify_other_products_or_non_gui_folders(tmp_path):
    for name in (
        "Maxon ZBrush 2027_C7F976AA",
        "Maxon Cinema 4D 2027_C7F976AA_p",
        "Maxon Cinema 4D 2027_NOTHEX12",
        "Maxon Cinema 4D R21_C7F976AA",
        "cache",
    ):
        _prefs(tmp_path, name, fresh=True)
    (tmp_path / "Maxon Cinema 4D 2027_12345678").mkdir()

    environ = {"MESHY_DCC_C4D_PREFS_ROOT": str(tmp_path)}
    assert plugin_install.discover_plugin_dirs(environ=environ) == []


def test_fresh_custom_installation_requires_a_matching_path(tmp_path):
    folder = _prefs(tmp_path, "Custom_1234abcd", fresh=True)
    environ = {"MESHY_DCC_C4D_PREFS_ROOT": str(tmp_path)}
    executable = Path("C:/Custom/Cinema 4D.exe")

    assert plugin_install.discover_plugin_dirs(environ=environ) == []
    assert plugin_install.discover_plugin_dirs(dcc_path=executable, environ=environ) == [
        folder / "plugins"
    ]


def test_plugins_dir_override_wins(maxon, tmp_path):
    target = tmp_path / "isolated-plugins"
    environ = dict(maxon, MESHY_DCC_C4D_PLUGINS_DIR=str(target))

    assert plugin_install.discover_plugin_dirs(environ=environ) == [target.absolute()]


def test_install_writes_plugin_sidecar_and_receipts(maxon, tmp_path):
    planned = plugin_install.install_gui(execute=False, environ=maxon)
    assert planned["status"] == "planned"
    assert not any(Path(item).exists() for item in planned["plugin_folders"])

    result = plugin_install.install_gui(execute=True, environ=maxon)

    assert result["status"] == "ok"
    assert len(result["plugin_folders"]) == 2
    for folder in map(Path, result["plugin_folders"]):
        source = plugin_install.PLUGIN_SOURCE.read_bytes()
        assert (folder / "meshy_dcc_c4d.pyp").read_bytes() == source
        sidecar = json.loads((folder / "sidecar.json").read_text(encoding="utf-8"))
        python = str(Path(sys.executable).absolute())
        assert sidecar["argv"] == [python, "-I", "-m", "meshy_dcc_c4d"]
        receipt = json.loads((folder / "install-receipt.json").read_text(encoding="utf-8"))
        assert receipt["owner"] == "meshy-dcc-c4d"
        assert receipt["plugin_id"] == 1000001
        assert set(receipt["files"]) == {"meshy_dcc_c4d.pyp", "sidecar.json"}
    central = json.loads(Path(result["receipt"]).read_text(encoding="utf-8"))
    assert central["plugin_folders"] == result["plugin_folders"]
    # Not written into the c4dpy or Agent preferences.
    root = Path(maxon["MESHY_DCC_C4D_PREFS_ROOT"])
    assert not list(root.glob("*_p/plugins/meshy_dcc_c4d"))
    assert not list(root.glob("*_m/plugins/meshy_dcc_c4d"))


def test_reinstall_replaces_the_plugin_in_place(maxon):
    first = plugin_install.install_gui(execute=True, environ=maxon)
    folder = Path(first["plugin_folders"][0])
    (folder / "meshy_dcc_c4d.pyp").write_text("stale", encoding="utf-8")

    plugin_install.install_gui(execute=True, environ=maxon)

    assert (folder / "meshy_dcc_c4d.pyp").read_bytes() == plugin_install.PLUGIN_SOURCE.read_bytes()
    assert not [item for item in folder.parent.iterdir() if item.name.startswith(".meshy")]


def test_install_refuses_a_folder_it_did_not_write(maxon):
    root = Path(maxon["MESHY_DCC_C4D_PREFS_ROOT"])
    foreign = root / "Maxon Cinema 4D 2027_C7F976AA" / "plugins" / "meshy_dcc_c4d"
    foreign.mkdir()
    (foreign / "mine.pyp").write_text("# someone else's", encoding="utf-8")

    with pytest.raises(plugin_install.PluginInstallError) as caught:
        plugin_install.install_gui(execute=True, environ=maxon)

    assert caught.value.code == "foreign_plugin"
    assert (foreign / "mine.pyp").is_file()


def test_install_without_preferences_says_to_start_cinema4d_once(tmp_path):
    environ = {
        "MESHY_DCC_C4D_PREFS_ROOT": str(tmp_path / "none"),
        "MESHY_DCC_C4D_STATE_DIR": str(tmp_path / "state"),
    }

    with pytest.raises(plugin_install.PluginInstallError) as caught:
        plugin_install.install_gui(execute=True, environ=environ)

    assert caught.value.code == "prefs_not_found"
    assert "Start Cinema 4D once" in str(caught.value)


def test_uninstall_removes_only_owned_folders_and_the_receipt(maxon, tmp_path):
    isolated = tmp_path / "isolated-plugins"
    plugin_install.install_gui(execute=True, plugins_dir=isolated, environ=maxon)
    plugin_install.install_gui(execute=True, environ=maxon)
    other = isolated / "someone_else"
    other.mkdir()

    result = plugin_install.uninstall_gui(execute=True, environ=maxon)

    assert len(result["plugin_folders"]) == 3
    assert not (isolated / "meshy_dcc_c4d").exists()
    assert other.is_dir()
    root = Path(maxon["MESHY_DCC_C4D_PREFS_ROOT"])
    assert not list(root.glob("*/plugins/meshy_dcc_c4d"))
    assert not (Path(maxon["MESHY_DCC_C4D_STATE_DIR"]) / "gui-plugin.json").exists()
    assert plugin_install.uninstall_gui(execute=True, environ=maxon)["plugin_folders"] == []


def test_cli_install_and_uninstall_gui(maxon, tmp_path, monkeypatch, capsys):
    for key, value in maxon.items():
        monkeypatch.setenv(key, value)
    plugins = tmp_path / "cli-plugins"

    code = server.main(["install", "--gui", "--plugins-dir", str(plugins), "--yes", "--json"])
    installed = json.loads(capsys.readouterr().out)
    assert code == 0
    assert installed["status"] == "ok"
    assert (plugins / "meshy_dcc_c4d" / "meshy_dcc_c4d.pyp").is_file()

    code = server.main(["uninstall", "--gui", "--plugins-dir", str(plugins), "--yes", "--json"])
    removed = json.loads(capsys.readouterr().out)
    assert code == 0
    assert removed["plugin_folders"] == [str(plugins / "meshy_dcc_c4d")]
    assert not (plugins / "meshy_dcc_c4d").exists()


def test_cli_rejects_gui_with_project(capsys, tmp_path):
    code = server.main(["install", "--gui", "--project", str(tmp_path), "--json"])

    assert code != 0
    assert json.loads(capsys.readouterr().out)["status"] == "failed"


def test_cli_install_and_uninstall_gui_keep_the_receipt_in_state_root(maxon, tmp_path, capsys):
    plugins = tmp_path / "cli-plugins"
    state = tmp_path / "chosen-state"

    server.main(["install", "--gui", "--plugins-dir", str(plugins), "--state-root", str(state),
                 "--yes", "--json"])
    capsys.readouterr()
    assert json.loads((state / "gui-plugin.json").read_text())["plugin_folders"] == [
        str(plugins.absolute() / "meshy_dcc_c4d")
    ]

    server.main(["uninstall", "--gui", "--state-root", str(state), "--yes", "--json"])
    removed = json.loads(capsys.readouterr().out)

    assert removed["plugin_folders"] == [str(plugins.absolute() / "meshy_dcc_c4d")]
    assert not (plugins / "meshy_dcc_c4d").exists()


def test_uninstall_with_the_plugins_dir_variable_leaves_the_real_preferences_alone(maxon, tmp_path):
    plugin_install.install_gui(execute=True, environ=maxon)
    isolated = tmp_path / "isolated"
    environ = dict(maxon, MESHY_DCC_C4D_PLUGINS_DIR=str(isolated))
    plugin_install.install_gui(execute=True, environ=environ)

    planned = plugin_install.uninstall_gui(execute=False, environ=environ)
    removed = plugin_install.uninstall_gui(execute=True, environ=environ)

    assert planned["plugin_folders"] == [str(isolated / "meshy_dcc_c4d")]
    assert removed["plugin_folders"] == [str(isolated / "meshy_dcc_c4d")]
    root = Path(maxon["MESHY_DCC_C4D_PREFS_ROOT"])
    assert len(list(root.glob("*/plugins/meshy_dcc_c4d"))) == 2
    central = json.loads((Path(maxon["MESHY_DCC_C4D_STATE_DIR"]) / "gui-plugin.json").read_text())
    assert len(central["plugin_folders"]) == 2


def test_macos_preferences_follow_the_given_home(monkeypatch, tmp_path):
    # Not os.name: pathlib reads it too, and Windows cannot make a PosixPath.
    monkeypatch.setattr(plugin_install, "_WINDOWS", False)
    monkeypatch.setattr(plugin_install.sys, "platform", "darwin")

    root = plugin_install.default_prefs_root({"HOME": str(tmp_path)})

    assert root == tmp_path / "Library" / "Preferences" / "Maxon"


@pytest.mark.parametrize("option", ["--plugins-dir", "--dcc-path"])
def test_cli_rejects_gui_options_without_gui(capsys, tmp_path, option):
    code = server.main(["install", option, str(tmp_path), "--json"])

    result = json.loads(capsys.readouterr().out)
    assert code != 0
    assert (result["status"], result["operation"]) == ("failed", "arguments")
