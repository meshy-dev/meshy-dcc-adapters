"""Where ``zbrush.commands`` comes from, as reported by the bridge and the session skill.

ZBrush 2026.2+ builds ``zbrush.commands`` into the signed host executable, so
the module has no ``__file__``. Resolving an empty path would report the
working directory; both reporters must name the running host executable and
say so, and report nothing when no trusted origin exists.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

_ROOT = Path(__file__).resolve().parents[1]


def _load(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bridge_plugin() -> ModuleType:
    return _load(_ROOT / "bridge" / "plugin" / "mcp_socket_bridge.py", "commands_origin_bridge_plugin")


def _session_skill() -> ModuleType:
    path = _ROOT / "src" / "meshy_dcc_zbrush" / "skills" / "zbrush-scripting" / "scripts" / "get_session_info.py"
    return _load(path, "commands_origin_session_skill")


class _BuiltinCommands:
    """``zbrush.commands`` compiled into the host: no ``__file__``."""

    def zbrush_info(self, index: int) -> float:
        return {0: 2026.0, 1: 2.0}[index]

    def get_active_tool_path(self) -> str:
        return ""

    def get_subtool_count(self) -> int:
        return 0


class _NativeCommands(_BuiltinCommands):
    def __init__(self, module_file: Path) -> None:
        self.__file__ = str(module_file)


@pytest.fixture
def host_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    executable = tmp_path / "Maxon ZBrush 2026" / "ZBrush"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"host")
    monkeypatch.setattr(sys, "executable", str(executable))
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    return executable


def test_bridge_reports_the_host_executable_for_builtin_commands(
    host_executable: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge = _bridge_plugin()
    monkeypatch.setattr(bridge, "_import_zbc", lambda: _BuiltinCommands())

    info = bridge._get_session_info()

    assert info["zbrush_commands_origin"] == os.path.abspath(host_executable)
    assert info["zbrush_commands_origin_source"] == "host_executable"
    assert info["zbrush_commands_origin"] != os.getcwd()


def test_bridge_keeps_a_native_module_origin(tmp_path: Path, host_executable: Path) -> None:
    module_file = tmp_path / "Maxon ZBrush 2026" / "Python" / "zbrush" / "commands.so"
    module_file.parent.mkdir(parents=True)
    module_file.write_bytes(b"native")

    origin = _bridge_plugin()._zbrush_commands_origin(_NativeCommands(module_file))

    assert origin == (os.path.abspath(module_file), "module_file")


def test_bridge_reports_no_origin_when_the_host_executable_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "executable", str(tmp_path / "missing" / "ZBrush"))
    monkeypatch.chdir(tmp_path)

    assert _bridge_plugin()._zbrush_commands_origin(_BuiltinCommands()) == ("", "unresolved")


def test_session_skill_reports_the_host_executable_for_builtin_commands(
    host_executable: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MESHY_DCC_ZBRUSH_INSTALL_IDENTITY", raising=False)

    info = _session_skill()._collect(_BuiltinCommands())

    assert info["zbrush_commands_origin"] == str(host_executable.resolve())
    assert info["zbrush_commands_origin_source"] == "host_executable"
    assert info["process_executable"] == str(host_executable)


def test_session_skill_keeps_a_native_module_origin(tmp_path: Path, host_executable: Path) -> None:
    module_file = tmp_path / "Maxon ZBrush 2026" / "Python" / "zbrush" / "commands.so"
    module_file.parent.mkdir(parents=True)
    module_file.write_bytes(b"native")

    info = _session_skill()._collect(_NativeCommands(module_file))

    assert info["zbrush_commands_origin"] == str(module_file.resolve())
    assert info["zbrush_commands_origin_source"] == "module_file"


def test_session_skill_reports_no_origin_when_the_host_executable_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "executable", str(tmp_path / "missing" / "ZBrush"))
    monkeypatch.chdir(tmp_path)

    info = _session_skill()._collect(_BuiltinCommands())

    assert info["zbrush_commands_origin"] == ""
    assert info["zbrush_commands_origin_source"] == "unresolved"
