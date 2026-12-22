"""Exercise the stop path with fake windows and processes: it closes ZBrush, never kills it."""

import signal
import sys
from unittest.mock import Mock

import pytest

from meshy_dcc_zbrush import _safe_stop

_REQUEST = {"instance_id": "abc", "discard_unsaved": True}
_HOST = 42
_MAIN = 0x10
_PROMPT = 0x20
_YES_NO_CANCEL = {6, 7, 2}


class FakeWin32:
    """A scripted Win32 surface; it has no way to terminate a process."""

    def __init__(self, windows=None, exits_on=None, prompt=None):
        self.top = windows if windows is not None else [(_MAIN, 0, "ZBrush")]
        self.prompt = prompt
        self.exits_on = exits_on or (lambda api: False)
        self.posted = []
        self.buttons = {}
        self.now = 0.0
        self.closed_handles = []
        self.responds = True

    def open_process(self, pid):
        assert pid == _HOST
        return 0x777

    def exited(self, handle, timeout_ms):
        assert handle == 0x777
        self.now += timeout_ms / 1000
        return self.exits_on(self)

    def close_handle(self, handle):
        self.closed_handles.append(handle)

    def windows(self, pid):
        assert pid == _HOST
        shown = list(self.top)
        if self.prompt and any(message == _safe_stop._WM_CLOSE for _hwnd, message, _w in self.posted):
            shown.append(self.prompt)
        return shown

    def button_ids(self, hwnd):
        return self.buttons.get(hwnd, set())

    def post(self, hwnd, message, wparam=0):
        self.posted.append((hwnd, message, wparam))

    def responsive(self, hwnd, timeout_ms):
        assert hwnd == _MAIN
        return self.responds

    def clock(self):
        return self.now


def _run(api, settle_s=0.8):
    return _safe_stop._close_windows(_HOST, api=api, clock=api.clock, settle_s=settle_s)


def _answered_no(api):
    return (_PROMPT, _safe_stop._WM_COMMAND, 7) in api.posted


def test_closes_a_window_that_needs_no_answer():
    api = FakeWin32(exits_on=lambda a: (_MAIN, _safe_stop._WM_CLOSE, 0) in a.posted)

    assert _run(api) is True

    assert api.posted == [(_MAIN, _safe_stop._WM_CLOSE, 0)]
    assert api.closed_handles == [0x777]


def test_a_close_nobody_objects_to_counts_as_under_way_after_the_settle_time():
    api = FakeWin32()

    assert _run(api, settle_s=0.8) is True

    # The sidecar that reports the stop is gone shortly after the close starts,
    # so the report must not wait for the process to exit.
    assert 0.8 <= api.now < 1.2
    assert api.posted == [(_MAIN, _safe_stop._WM_CLOSE, 0)]
    assert api.closed_handles == [0x777]


def test_answers_the_save_prompt_with_no():
    api = FakeWin32(prompt=(_PROMPT, _MAIN, "#32770"))
    api.buttons[_PROMPT] = _YES_NO_CANCEL

    assert _run(api) is True

    assert api.posted == [(_MAIN, _safe_stop._WM_CLOSE, 0), (_PROMPT, _safe_stop._WM_COMMAND, 7)]
    assert api.closed_handles == [0x777]


def test_answers_the_prompt_once_and_reports_after_the_settle_time():
    api = FakeWin32(prompt=(_PROMPT, _MAIN, "#32770"))
    api.buttons[_PROMPT] = _YES_NO_CANCEL

    assert _run(api, settle_s=0.8) is True

    assert api.posted.count((_PROMPT, _safe_stop._WM_COMMAND, 7)) == 1
    assert api.now < 1.5


def test_a_second_window_after_the_answer_is_left_to_the_user():
    api = FakeWin32(prompt=(_PROMPT, _MAIN, "#32770"))
    api.buttons[_PROMPT] = _YES_NO_CANCEL
    api.buttons[0x21] = {1}
    windows = api.windows
    api.windows = lambda pid: windows(pid) + ([(0x21, _MAIN, "#32770")] if _answered_no(api) else [])

    assert _run(api) is False

    assert api.posted.count((0x21, _safe_stop._WM_COMMAND, 7)) == 0
    assert api.closed_handles == [0x777]


@pytest.mark.parametrize(
    ("prompt", "buttons"),
    [
        pytest.param((_PROMPT, 0, "#32770"), _YES_NO_CANCEL, id="not-owned-by-the-main-window"),
        pytest.param((_PROMPT, 0x99, "#32770"), _YES_NO_CANCEL, id="owned-by-another-window"),
        pytest.param((_PROMPT, _MAIN, "#32770"), {1}, id="only-an-ok-button"),
        pytest.param((_PROMPT, _MAIN, "#32770"), {6, 7}, id="yes-no-only"),
        pytest.param((_PROMPT, _MAIN, "#32770"), {6, 7, 2, 1}, id="extra-button"),
    ],
)
def test_an_unknown_dialog_is_left_alone_and_reported_as_blocking(prompt, buttons):
    api = FakeWin32(prompt=prompt)
    api.buttons[_PROMPT] = buttons

    assert _run(api) is False

    assert api.posted == [(_MAIN, _safe_stop._WM_CLOSE, 0)]
    assert api.closed_handles == [0x777]
    assert not hasattr(api, "terminate_process")


def test_a_window_that_is_not_a_dialog_does_not_block_the_close():
    api = FakeWin32(prompt=(_PROMPT, _MAIN, "Tooltip"))

    assert _run(api) is True


@pytest.mark.parametrize("owner", [0, _MAIN], ids=["unowned", "owned-by-the-main-window"])
def test_a_dialog_that_is_already_open_is_left_to_the_user_before_any_close(owner):
    notice = 0x40
    api = FakeWin32(windows=[(notice, owner, "#32770"), (_MAIN, 0, "ZBrush")])
    api.buttons[notice] = {2}

    assert _run(api) is False

    # Closing the main window under an open dialog would tear ZBrush's windows
    # down around it, so nothing is posted.
    assert api.posted == []
    assert api.closed_handles == [0x777]


def test_a_window_that_does_not_answer_is_not_sent_a_close():
    api = FakeWin32()
    api.responds = False

    assert _run(api) is False

    # A close queued behind a stalled call would be answered long after the
    # report, with nobody left to deal with the save prompt.
    assert api.posted == []
    assert api.closed_handles == [0x777]


def test_a_host_without_a_window_is_not_closed():
    api = FakeWin32(windows=[(0x30, _MAIN, "Tooltip")])

    assert _run(api) is False

    assert api.posted == []
    assert api.closed_handles == [0x777]


def test_releases_the_process_handle_when_posting_fails():
    api = FakeWin32()
    api.post = Mock(side_effect=OSError("no access"))

    with pytest.raises(OSError, match="no access"):
        _run(api)

    assert api.closed_handles == [0x777]


def test_stop_without_discard_does_not_close():
    close = Mock()

    status, result = _safe_stop.handle_stop_request({"instance_id": "abc"}, "abc", _HOST, close)

    assert (status, result["reason"]) == (409, "unsaved_changes")
    close.assert_not_called()


def test_stop_for_another_instance_does_not_close():
    close = Mock()

    status, result = _safe_stop.handle_stop_request(_REQUEST, "other", _HOST, close)

    assert (status, result["reason"]) == (409, "instance_mismatch")
    close.assert_not_called()


def test_closed_host_is_a_stop():
    close = Mock(return_value=True)

    assert _safe_stop.handle_stop_request(_REQUEST, "abc", _HOST, close) == (202, {"stopping": True})
    close.assert_called_once_with(_HOST)


def test_host_that_stays_open_is_reported_for_the_user_to_handle():
    status, result = _safe_stop.handle_stop_request(_REQUEST, "abc", _HOST, Mock(return_value=False))

    assert (status, result["stopping"], result["reason"]) == (409, False, "close_blocked")
    assert "ZBrush window" in result["detail"]


def test_host_refusing_the_close_is_reported():
    status, result = _safe_stop.handle_stop_request(_REQUEST, "abc", _HOST, Mock(side_effect=OSError("denied")))

    assert (status, result["reason"], result["detail"]) == (409, "host_refused", "denied")


def test_close_picks_the_platform_path(monkeypatch):
    windows, posix = Mock(return_value=True), Mock(return_value=False)
    monkeypatch.setattr(_safe_stop, "_close_windows", windows)
    monkeypatch.setattr(_safe_stop, "_close_posix", posix)

    monkeypatch.setattr(sys, "platform", "win32")
    assert _safe_stop._close(_HOST) is True
    monkeypatch.setattr(sys, "platform", "darwin")
    assert _safe_stop._close(_HOST) is False
    windows.assert_called_once_with(_HOST)
    posix.assert_called_once_with(_HOST)


class FakeProcess:
    """A process that disappears ``lifetime`` seconds after the quit request."""

    def __init__(self, monkeypatch, lifetime):
        self.now = 0.0
        self.lifetime = lifetime
        self.requested_at = None
        monkeypatch.setattr(_safe_stop.os, "kill", Mock(side_effect=pytest.fail))
        monkeypatch.setattr(_safe_stop, "_pid_exists", self.exists)

    def exists(self, pid):
        assert pid == _HOST
        return self.requested_at is None or self.now < self.requested_at + self.lifetime

    def sleep(self, seconds):
        self.now += seconds

    def quit(self, pid):
        assert pid == _HOST
        self.requested_at = self.now
        return True


def test_macos_quits_the_application_and_waits(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    process = FakeProcess(monkeypatch, lifetime=2.0)

    assert _safe_stop._close_posix(_HOST, process.quit, lambda: process.now, process.sleep) is True

    assert process.requested_at == 0.0


def test_macos_project_with_a_save_sheet_stays_open_and_is_not_killed(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    process = FakeProcess(monkeypatch, lifetime=10_000)

    assert _safe_stop._close_posix(_HOST, process.quit, lambda: process.now, process.sleep) is False

    assert 10.0 <= process.now < 10.5
    _safe_stop.os.kill.assert_not_called()


def test_macos_refused_quit_is_an_error_while_the_process_runs(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    FakeProcess(monkeypatch, lifetime=10_000)

    with pytest.raises(OSError, match="did not accept"):
        _safe_stop._close_posix(_HOST, lambda pid: False, lambda: 0.0, lambda _s: None)


def test_other_posix_asks_with_sigterm_and_never_sigkill(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    kill = Mock()
    monkeypatch.setattr(_safe_stop.os, "kill", kill)
    monkeypatch.setattr(_safe_stop, "_pid_exists", Mock(side_effect=[True, False]))

    assert _safe_stop._close_posix(_HOST, clock=lambda: 0.0, sleep=lambda _s: None) is True

    kill.assert_called_once_with(_HOST, signal.SIGTERM)
