"""Exercise the stop path with fake windows and processes: it closes ZBrush, never kills it."""

import signal
import sys
import threading
from unittest.mock import Mock

import pytest

from meshy_dcc_zbrush import _safe_stop

_REQUEST = {"instance_id": "abc", "discard_unsaved": True}
_HOST = 42
_MAIN = 0x10
_PROMPT = 0x20
_YES_NO_CANCEL = {6, 7, 2}


_CLOSE = (_MAIN, _safe_stop._WM_CLOSE, 0)
_NO = (_PROMPT, _safe_stop._WM_COMMAND, 7)
_SAVE_PROMPT = (_PROMPT, _MAIN, "#32770")


@pytest.fixture(autouse=True)
def _fresh_sidecar(monkeypatch):
    monkeypatch.setattr(_safe_stop, "_asked_to_close", set())
    monkeypatch.setattr(_safe_stop, "_stop_served", threading.Event())


class FakeWin32:
    """A ZBrush on a fake clock; it has no way to terminate a process.

    ``prompts`` are ``(seconds after the close request, window)``. A prompt stays
    open until it was answered ``answers_needed`` times. ZBrush exits
    ``exit_delay`` seconds after the close request, or after the last answer.
    """

    def __init__(self, windows=None, prompts=(), exit_delay=2.0, answers_needed=1):
        self.top = windows if windows is not None else [(_MAIN, 0, "ZBrush")]
        self.prompts = list(prompts)
        self.exit_delay = exit_delay
        self.answers_needed = answers_needed
        self.buttons = {_PROMPT: _YES_NO_CANCEL}
        self.posted = []
        self.now = 0.0
        self.close_asked_at = None
        self.answered_at = {}
        self.closed_handles = []
        self.responds = True

    def open_process(self, pid):
        assert pid == _HOST
        return 0x777

    def exited(self, handle, timeout_ms):
        assert handle == 0x777
        self.now += timeout_ms / 1000
        if self.exit_delay is None or self.close_asked_at is None or len(self.answered_at) < len(self.prompts):
            return False
        return self.now >= max([self.close_asked_at, *self.answered_at.values()]) + self.exit_delay

    def close_handle(self, handle):
        self.closed_handles.append(handle)

    def windows(self, pid):
        assert pid == _HOST
        if self.close_asked_at is None:
            return list(self.top)
        since = self.now - self.close_asked_at
        return self.top + [w for delay, w in self.prompts if since >= delay and w[0] not in self.answered_at]

    def button_ids(self, hwnd):
        return self.buttons.get(hwnd, set())

    def post(self, hwnd, message, wparam=0):
        self.posted.append((hwnd, message, wparam))
        if message == _safe_stop._WM_CLOSE:
            self.close_asked_at = self.now
        elif self.posted.count((hwnd, message, wparam)) >= self.answers_needed:
            self.answered_at[hwnd] = self.now

    def responsive(self, hwnd, timeout_ms):
        assert hwnd == _MAIN
        return self.responds

    def clock(self):
        return self.now


def _run(api):
    closed = _safe_stop._close_windows(_HOST, api=api, clock=api.clock)
    assert api.closed_handles.pop() == 0x777
    return closed


def test_reports_the_stop_only_once_zbrush_is_gone():
    api = FakeWin32(exit_delay=6.0)

    assert _run(api) is True

    assert api.now >= 6.0
    assert api.posted == [_CLOSE]


def test_a_zbrush_that_never_exits_is_blocked_within_the_callers_limit():
    api = FakeWin32(exit_delay=None)

    assert _run(api) is False

    # The CLI gives the stop request 30 s; a later answer would be lost.
    assert 20.0 <= api.now < 25.0
    assert api.posted == [_CLOSE]


@pytest.mark.parametrize("delay", [0.0, 3.0, 12.0], ids=["at-once", "after-seconds", "late"])
def test_answers_the_save_prompt_with_no_whenever_it_appears(delay):
    api = FakeWin32(prompts=[(delay, _SAVE_PROMPT)])

    assert _run(api) is True

    assert api.posted == [_CLOSE, _NO]
    assert api.now >= delay + api.exit_delay


def test_answers_a_second_save_prompt():
    api = FakeWin32(prompts=[(0.0, _SAVE_PROMPT), (2.0, (0x21, _MAIN, "#32770"))])
    api.buttons[0x21] = _YES_NO_CANCEL

    assert _run(api) is True

    assert api.posted == [_CLOSE, _NO, (0x21, _safe_stop._WM_COMMAND, 7)]


def test_answers_again_when_the_prompt_stays_open():
    api = FakeWin32(prompts=[(0.0, _SAVE_PROMPT)], answers_needed=3)

    assert _run(api) is True

    assert api.posted == [_CLOSE, _NO, _NO, _NO]


def test_a_prompt_that_closes_while_it_is_answered_is_not_an_error():
    api = FakeWin32(prompts=[(0.0, _SAVE_PROMPT)])
    post = api.post

    def post_to_a_closing_prompt(hwnd, message, wparam=0):
        post(hwnd, message, wparam)
        if hwnd == _PROMPT:
            raise OSError("invalid window handle")

    api.post = post_to_a_closing_prompt

    assert _run(api) is True


def test_a_prompt_that_loses_its_buttons_while_it_closes_is_not_an_unknown_window():
    api = FakeWin32(prompts=[(0.0, _SAVE_PROMPT)], answers_needed=2)
    api.button_ids = Mock(side_effect=[_YES_NO_CANCEL, set(), *[_YES_NO_CANCEL] * 20])

    assert _run(api) is True


def test_a_prompt_that_ignores_every_answer_is_blocked():
    api = FakeWin32(prompts=[(0.0, _SAVE_PROMPT)], answers_needed=1000)

    assert _run(api) is False


def test_the_next_stop_answers_the_prompt_the_last_one_left_open():
    api = FakeWin32(prompts=[(25.0, _SAVE_PROMPT)])
    assert _run(api) is False
    assert api.posted == [_CLOSE]
    api.now = 60.0

    assert _run(api) is True

    # The close request is still pending behind the prompt, so it is not repeated.
    assert api.posted == [_CLOSE, _NO]


def test_the_next_stop_leaves_another_window_alone():
    api = FakeWin32(prompts=[(25.0, _SAVE_PROMPT)])
    assert _run(api) is False
    api.now = 60.0
    api.top.append((0x40, _MAIN, "#32770"))
    api.buttons[0x40] = {1}

    assert _run(api) is False

    assert api.posted == [_CLOSE]


def test_the_next_stop_asks_again_when_the_user_cancelled_the_prompt():
    api = FakeWin32(exit_delay=None)
    assert _run(api) is False
    api.exit_delay = 2.0

    assert _run(api) is True

    assert api.posted == [_CLOSE, _CLOSE]


def test_the_next_stop_waits_for_a_zbrush_that_already_lost_its_windows():
    api = FakeWin32(exit_delay=22.0)
    assert _run(api) is False
    api.top.clear()

    assert _run(api) is True

    assert api.posted == [_CLOSE]


def test_a_second_window_after_the_answer_is_left_to_the_user():
    api = FakeWin32(prompts=[(0.0, _SAVE_PROMPT), (1.0, (0x21, _MAIN, "#32770"))])
    api.buttons[0x21] = {1}

    assert _run(api) is False

    assert api.posted == [_CLOSE, _NO]
    assert api.now < 5.0


def test_nothing_is_answered_while_another_window_is_open():
    api = FakeWin32(prompts=[(0.0, _SAVE_PROMPT), (0.0, (0x21, _MAIN, "#32770"))])
    api.buttons[0x21] = {1}

    assert _run(api) is False

    assert api.posted == [_CLOSE]


@pytest.mark.parametrize(
    ("prompt", "buttons"),
    [
        pytest.param((_PROMPT, 0, "#32770"), _YES_NO_CANCEL, id="not-owned-by-the-main-window"),
        pytest.param((_PROMPT, 0x99, "#32770"), _YES_NO_CANCEL, id="owned-by-another-window"),
        pytest.param(_SAVE_PROMPT, {1}, id="only-an-ok-button"),
        pytest.param(_SAVE_PROMPT, {6, 7}, id="yes-no-only"),
        pytest.param(_SAVE_PROMPT, {6, 7, 2, 1}, id="extra-button"),
    ],
)
def test_an_unknown_dialog_is_left_alone_and_reported_as_blocking(prompt, buttons):
    api = FakeWin32(prompts=[(0.0, prompt)])
    api.buttons[_PROMPT] = buttons

    assert _run(api) is False

    assert api.posted == [_CLOSE]
    assert api.now < 5.0


def test_a_window_that_is_not_a_dialog_does_not_block_the_close():
    api = FakeWin32()
    api.top.append((0x50, _MAIN, "Tooltip"))

    assert _run(api) is True


@pytest.mark.parametrize("owner", [0, _MAIN], ids=["unowned", "owned-by-the-main-window"])
@pytest.mark.parametrize("buttons", [{2}, _YES_NO_CANCEL], ids=["notice", "yes-no-cancel"])
def test_a_dialog_that_is_already_open_is_left_to_the_user_before_any_close(owner, buttons):
    notice = 0x40
    api = FakeWin32(windows=[(notice, owner, "#32770"), (_MAIN, 0, "ZBrush")])
    api.buttons[notice] = buttons

    assert _run(api) is False

    # Closing the main window under an open dialog would tear ZBrush's windows
    # down around it, and a question no stop caused may not be about closing.
    assert api.posted == []


def test_a_window_that_does_not_answer_is_not_sent_a_close():
    api = FakeWin32()
    api.responds = False

    assert _run(api) is False

    # A close queued behind a stalled call would be answered long after the
    # report, with nobody left to deal with the save prompt.
    assert api.posted == []


def test_a_host_without_a_window_is_not_closed():
    api = FakeWin32(windows=[(0x30, _MAIN, "Tooltip")])

    assert _run(api) is False

    assert api.posted == []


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


def test_a_stop_during_another_stop_does_not_close_twice():
    replies = []

    def close(pid):
        replies.append(_safe_stop.handle_stop_request(_REQUEST, "abc", pid, Mock(side_effect=pytest.fail)))
        return True

    assert _safe_stop.handle_stop_request(_REQUEST, "abc", _HOST, close) == (202, {"stopping": True})

    assert [(status, reply["reason"]) for status, reply in replies] == [(409, "close_blocked")]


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
