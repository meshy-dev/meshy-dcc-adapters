"""How the headless service starts c4dpy: environment, timeouts and the host version check."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from meshy_dcc_c4d import bridge as bridge_module
from meshy_dcc_c4d import compat
from meshy_dcc_c4d._process import ProcessCleanupError, isolated_environment
from meshy_dcc_c4d.bridge import (
    CLEANUP_GRACE_SECS,
    BridgeTimeoutError,
    Cinema4dBridge,
    HostVersionError,
)

# ---------------------------------------------------------------------------
# Environment c4dpy starts with
# ---------------------------------------------------------------------------


def test_c4dpy_keeps_maxon_and_windows_profile_variables():
    environment = isolated_environment(
        {
            "APPDATA": r"C:\Users\me\AppData\Roaming",
            "USERNAME": "me",
            "COMPUTERNAME": "BOX",
            "NUMBER_OF_PROCESSORS": "16",
            "g_prefsPath": r"D:\test\prefs",
            "g_tempPath": r"D:\test\temp",
            "g_additionalModulePath": r"D:\test\plugins",
            "PYTHONPATH": "shadow",
            "MESHY_DCC_TOKEN": "token-value",
            "UNRELATED": "dropped",
        }
    )

    assert environment["APPDATA"] == r"C:\Users\me\AppData\Roaming"
    assert environment["USERNAME"] == "me"
    assert environment["COMPUTERNAME"] == "BOX"
    assert environment["g_prefsPath"] == r"D:\test\prefs"
    assert environment["g_tempPath"] == r"D:\test\temp"
    assert environment["g_additionalModulePath"] == r"D:\test\plugins"
    assert "PYTHONPATH" not in environment
    assert "MESHY_DCC_TOKEN" not in environment
    assert "UNRELATED" not in environment


def test_adapter_variables_set_the_prefs_and_temp_paths():
    # os.environ on Windows hands back upper-case names.
    environment = isolated_environment(
        {
            "G_PREFSPATH": "/from-maxon",
            "MESHY_DCC_C4D_PREFS_PATH": "/from-adapter",
            "MESHY_DCC_C4D_TEMP_PATH": "/tmp-adapter",
        }
    )

    prefs = [key for key in environment if key.upper() == "G_PREFSPATH"]
    assert prefs == ["g_prefsPath"]
    assert environment["g_prefsPath"] == "/from-adapter"
    assert environment["g_tempPath"] == "/tmp-adapter"


def test_the_gui_plugin_stays_idle_inside_c4dpy():
    environment = isolated_environment({"MESHY_DCC_C4D_PLUGIN": "on"})

    assert environment["MESHY_DCC_C4D_PLUGIN"] == "off"


# ---------------------------------------------------------------------------
# Timeouts
# ---------------------------------------------------------------------------


class _NeverAnswers:
    def __init__(self, fail_cleanup: bool = False) -> None:
        self.fail_cleanup = fail_cleanup
        self.cleanup_budget: list[float] = []

    def close(self, deadline: float) -> None:
        self.cleanup_budget.append(deadline - time.monotonic())
        if self.fail_cleanup:
            raise ProcessCleanupError("still running")


def _bridge(tmp_path: Path, monkeypatch, owned: _NeverAnswers) -> Cinema4dBridge:
    executable = tmp_path / "c4dpy"
    executable.write_bytes(b"not a real c4dpy")
    monkeypatch.setattr(bridge_module, "start_owned_process", lambda *args, **kwargs: owned)
    return Cinema4dBridge(str(executable), allowed_roots=[tmp_path])


def test_a_timeout_says_it_timed_out_and_cleanup_gets_a_grace(tmp_path, monkeypatch):
    owned = _NeverAnswers()

    with pytest.raises(BridgeTimeoutError) as caught:
        _bridge(tmp_path, monkeypatch, owned)._invoke("system.status", {}, 0.2)

    message = str(caught.value)
    assert message.startswith("Timed out")
    assert "timeout_secs=0.2" in message
    assert "cleanup" not in message
    assert owned.cleanup_budget[0] > CLEANUP_GRACE_SECS - 1


def test_a_timeout_with_unverified_cleanup_is_still_reported_as_a_timeout(tmp_path, monkeypatch):
    with pytest.raises(BridgeTimeoutError) as caught:
        _bridge(tmp_path, monkeypatch, _NeverAnswers(fail_cleanup=True))._invoke(
            "document.inspect", {}, 0.2
        )

    message = str(caught.value)
    assert message.startswith("Timed out")
    assert "could not be confirmed stopped" in message


def test_default_timeouts_cover_a_slow_c4dpy_start():
    import inspect

    status = inspect.signature(Cinema4dBridge.status).parameters["timeout_secs"].default
    create = inspect.signature(Cinema4dBridge.create_document).parameters["timeout_secs"].default

    assert status >= 300
    assert create >= 600


# ---------------------------------------------------------------------------
# Host version check
# ---------------------------------------------------------------------------


@pytest.fixture
def host_bridge(tmp_path, monkeypatch):

    monkeypatch.setattr(bridge_module, "_REFUSED_HOSTS", {})
    executable = tmp_path / "c4dpy"
    executable.write_bytes(b"x")
    return Cinema4dBridge(str(executable), allowed_roots=[tmp_path])


def test_a_supported_build_runs_without_a_warning(host_bridge):
    result = {"cinema4d_version": 2027100}

    host_bridge._check_host("document.inspect", result)

    assert "host_warning" not in result


def test_a_build_newer_than_the_matrix_runs_with_a_warning(host_bridge):
    result = {"cinema4d_version": 2028000}

    host_bridge._check_host("document.inspect", result)

    assert "newer than the declared compatibility matrix" in result["host_warning"]


@pytest.mark.parametrize("build", [20000, 22500, None, "garbage"])
def test_older_unlisted_or_unknown_builds_are_refused(host_bridge, build):
    with pytest.raises(HostVersionError):
        host_bridge._check_host("model.add_primitive", {"cinema4d_version": build})


def test_a_refused_build_is_refused_at_once_on_later_calls(host_bridge):
    with pytest.raises(HostVersionError):
        host_bridge._check_host("model.add_primitive", {"cinema4d_version": 20000})
    again = Cinema4dBridge(host_bridge.executable, allowed_roots=list(host_bridge.allowed_roots))

    # Refused before c4dpy is started: the fake executable could not run anyway.
    with pytest.raises(HostVersionError):
        again._invoke("model.add_primitive", {}, 30)


def test_status_reports_a_refused_build_instead_of_raising(tmp_path, monkeypatch):
    executable = tmp_path / "c4dpy"
    executable.write_bytes(b"x")
    bridge = Cinema4dBridge(str(executable), allowed_roots=[tmp_path])
    monkeypatch.setattr(
        bridge,
        "_invoke",
        lambda method, params, timeout: {"cinema4d_version": 20000, "python_version": "3.9.1"},
    )

    status = bridge.status()

    assert status["ready"] is False
    assert status["host_matrix"]["status"] == compat.TOO_OLD
    assert "older than" in status["reason"]


def test_matrix_covers_cinema4d_2027():
    verdict = compat.classify_host(2027100, "3.11.4")

    assert verdict["status"] == compat.SUPPORTED
    assert verdict["range"]["id"] == "2027"
    assert verdict["range"]["c4dpy_python"] == "3.11"
