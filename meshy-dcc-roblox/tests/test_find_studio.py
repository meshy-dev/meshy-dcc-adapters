"""Finding Roblox Studio on Windows, simulated on any OS with a controlled environment."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from meshy_dcc_roblox import cli, install

FOLDERS = {"LOCALAPPDATA": "local", "ProgramFiles": "programs", "ProgramFiles(x86)": "programs-x86"}


@pytest.fixture
def windows_env(tmp_path, monkeypatch):
    """Take find_studio's Windows branch; the returned dict is a 64-bit process's environment."""
    env = {name: str(tmp_path / folder) for name, folder in FOLDERS.items()}
    env["ProgramW6432"] = env["ProgramFiles"]
    monkeypatch.setattr(cli, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(cli, "os", SimpleNamespace(name="nt", environ=env))
    return env


def add_studio(root, version, mtime):
    exe = Path(root) / "Roblox" / "Versions" / version / "RobloxStudioBeta.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    os.utime(exe, (mtime, mtime))
    return exe


@pytest.mark.parametrize("variable", sorted(FOLDERS))
def test_finds_studio_in_each_install_location(windows_env, variable):
    exe = add_studio(windows_env[variable], "version-a", 1_000)
    assert cli.find_studio() == exe


def test_newest_install_wins_across_locations(windows_env):
    add_studio(windows_env["LOCALAPPDATA"], "version-a", 1_000)
    add_studio(windows_env["LOCALAPPDATA"], "version-b", 2_000)
    newest = add_studio(windows_env["ProgramFiles"], "version-c", 4_000)
    add_studio(windows_env["ProgramFiles(x86)"], "version-d", 3_000)
    assert cli.find_studio() == newest


def test_nothing_installed_is_an_install_error(windows_env):
    with pytest.raises(install.InstallError, match="not found"):
        cli.find_studio()


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_unset_or_empty_variables_use_the_standard_folders(windows_env, isolated_home, value):
    for name in list(windows_env):
        if value is None:
            del windows_env[name]
        else:
            windows_env[name] = value
    assert cli._windows_studio_roots() == [
        isolated_home / "AppData" / "Local" / "Roblox" / "Versions",
        Path(r"C:\Program Files") / "Roblox" / "Versions",
        Path(r"C:\Program Files (x86)") / "Roblox" / "Versions",
    ]


def _no_home(cls):
    raise RuntimeError("Could not determine home directory.")


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_without_a_home_folder_the_system_folders_are_still_scanned(
    windows_env, monkeypatch, value
):
    if value is None:
        del windows_env["LOCALAPPDATA"]
    else:
        windows_env["LOCALAPPDATA"] = value
    monkeypatch.setattr(Path, "home", classmethod(_no_home))
    assert cli._windows_studio_roots() == [
        Path(windows_env["ProgramFiles"]) / "Roblox" / "Versions",
        Path(windows_env["ProgramFiles(x86)"]) / "Roblox" / "Versions",
    ]
    exe = add_studio(windows_env["ProgramFiles"], "version-a", 1_000)
    assert cli.find_studio() == exe


def test_empty_variables_never_scan_the_working_directory(windows_env, tmp_path, monkeypatch):
    for name in list(windows_env):
        windows_env[name] = ""
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    planted = add_studio(cwd, "version-a", 4_000_000_000)  # newest, so it wins if scanned
    monkeypatch.chdir(cwd)
    try:
        found = cli.find_studio().resolve()
    except install.InstallError:
        found = None  # the standard folders hold no Studio either
    assert found != planted.resolve()


def test_each_folder_is_scanned_once(windows_env):
    assert cli._windows_studio_roots() == [
        Path(windows_env[name]) / "Roblox" / "Versions" for name in FOLDERS
    ]


def test_a_32_bit_python_still_scans_the_64_bit_program_files(windows_env):
    # Under WOW64, ProgramFiles names the (x86) folder; ProgramW6432 the 64-bit one.
    programs_64 = windows_env["ProgramFiles"]
    windows_env["ProgramFiles"] = windows_env["ProgramFiles(x86)"]
    assert cli._windows_studio_roots() == [
        Path(windows_env["LOCALAPPDATA"]) / "Roblox" / "Versions",
        Path(windows_env["ProgramFiles(x86)"]) / "Roblox" / "Versions",
        Path(programs_64) / "Roblox" / "Versions",
    ]
    exe = add_studio(programs_64, "version-a", 1_000)
    assert cli.find_studio() == exe
