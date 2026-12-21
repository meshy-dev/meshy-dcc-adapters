"""Exercise the Windows stop path with fake windows and process handles."""

import ctypes
import signal
import sys
from unittest.mock import Mock, call

import pytest

from meshy_dcc_zbrush import _safe_stop

_REQUEST = {"instance_id": "abc", "discard_unsaved": True}
_HOST = 42
_HANDLE = 0x100000001
_MAIN_WINDOW = 0x100000002


@pytest.fixture
def windows(monkeypatch):
    api = Mock(SYNCHRONIZE=0x100000, WAIT_OBJECT_0=0, WAIT_TIMEOUT=258)
    api.OpenProcess.return_value = _HANDLE
    user32 = api.user32

    def enumerate_windows(callback, argument):
        for hwnd in (1, 2, 3, _MAIN_WINDOW, 4):
            if not callback(hwnd, argument):
                break
        return True

    def get_pid(hwnd, pid):
        pid._obj.value = 99 if hwnd == 1 else _HOST
        return 123

    user32.EnumWindows.side_effect = enumerate_windows
    user32.GetWindowThreadProcessId.side_effect = get_pid
    user32.IsWindowVisible.side_effect = lambda hwnd: hwnd != 2
    user32.GetWindow.side_effect = lambda hwnd, cmd: _MAIN_WINDOW if hwnd == 3 else None
    monkeypatch.setitem(sys.modules, "_winapi", api)
    monkeypatch.setattr(ctypes, "windll", api, raising=False)
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", lambda *_: lambda callback: callback, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(_safe_stop.os, "kill", lambda *_: pytest.fail("unexpected PID kill"))
    return api


@pytest.mark.parametrize("timed_out", [False, True])
def test_windows_requests_close_before_waiting_and_only_forces_on_timeout(windows, timed_out):
    windows.WaitForSingleObject.return_value = windows.WAIT_TIMEOUT if timed_out else windows.WAIT_OBJECT_0

    assert _safe_stop.handle_stop_request(_REQUEST, "abc", _HOST) == (202, {"stopping": True})

    windows.OpenProcess.assert_called_once_with(0x100001, False, _HOST)
    windows.user32.PostMessageW.assert_called_once_with(_MAIN_WINDOW, 0x0010, 0, 0)
    windows.WaitForSingleObject.assert_called_once_with(_HANDLE, 10_000)
    events = [
        c[0]
        for c in windows.mock_calls
        if c[0] in {"user32.PostMessageW", "WaitForSingleObject", "TerminateProcess", "CloseHandle"}
    ]
    assert events == ["user32.PostMessageW", "WaitForSingleObject"] + (["TerminateProcess"] if timed_out else []) + [
        "CloseHandle"
    ]
    if timed_out:
        assert windows.TerminateProcess.call_args == call(_HANDLE, signal.SIGTERM)
    windows.CloseHandle.assert_called_once_with(_HANDLE)


def test_windows_without_a_visible_window_still_waits(windows):
    windows.user32.IsWindowVisible.side_effect = None
    windows.user32.IsWindowVisible.return_value = False
    windows.WaitForSingleObject.return_value = windows.WAIT_OBJECT_0

    assert _safe_stop.handle_stop_request(_REQUEST, "abc", _HOST)[0] == 202

    windows.user32.PostMessageW.assert_not_called()
    windows.WaitForSingleObject.assert_called_once_with(_HANDLE, 10_000)
    windows.TerminateProcess.assert_not_called()
    windows.CloseHandle.assert_called_once_with(_HANDLE)


def test_windows_failed_wait_does_not_force_stop(windows):
    windows.WaitForSingleObject.side_effect = OSError("cannot wait")

    status, result = _safe_stop.handle_stop_request(_REQUEST, "abc", _HOST)

    assert status == 409 and result["reason"] == "host_refused"
    windows.TerminateProcess.assert_not_called()
    windows.CloseHandle.assert_called_once_with(_HANDLE)


def test_non_windows_stop_still_sends_sigterm(monkeypatch):
    kill = Mock()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(_safe_stop.os, "kill", kill)
    assert _safe_stop.handle_stop_request(_REQUEST, "abc", _HOST)[0] == 202
    kill.assert_called_once_with(_HOST, signal.SIGTERM)
