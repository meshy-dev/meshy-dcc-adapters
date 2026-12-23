"""Safe stop for ZBrush instances launched by ``meshy-dcc start-instance``.

The ZBrush Python SDK cannot tell whether the open project or tools have
unsaved changes, so every stop counts as one that may lose work: it is refused
unless the caller passes ``discard_unsaved``, which the CLI sends only after
the user agreed to lose what is not saved. An agreed stop asks the ZBrush
process the sidecar watches to close like the user would. ZBrush then asks
whether to save the project, at once or some seconds later, and the stop answers
that prompt with "No". It reports success only when the process is gone. A
ZBrush that does not close (an unknown window, a hung session) stays open
and the stop reports it: the process is never killed, because that makes the
next launch open on an abnormal-exit notice that blocks the bridge. The sidecar
follows ZBrush out, so it waits for a running stop to send its answer first.
Only a start-instance launch advertises ``safe_stop_url``; a ZBrush the user
opened themselves is never stopped this way.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import threading
import time
from typing import Any, Callable, Optional

START_OPERATION_ENV = "MESHY_DCC_START_OPERATION_ID"
_CLOSE_TIMEOUT_S = 10.0
# A whole stop on Windows, the save prompt included. Core's stop-instance gives
# up on the request after 30 s, so the answer has to be out well before that.
_WINDOWS_CLOSE_TIMEOUT_S = 20.0
_POLL_S = 0.2
# A prompt still open this long after its answer is answered again.
_ANSWER_RETRY_S = 1.0
# Time for the HTTP server to write an answer the stop has just returned.
_REPLY_GRACE_S = 0.5

_stop_running = threading.Lock()
_stop_served = threading.Event()
# Processes an agreed stop already asked to close.
_asked_to_close: set[int] = set()

_RESPONSE_MS = 1000

_WM_NULL = 0x0000
_SMTO_ABORTIFHUNG = 0x0002
_WM_CLOSE = 0x0010
_WM_COMMAND = 0x0111
_GW_OWNER = 4
_IDYES, _IDNO, _IDCANCEL = 6, 7, 2
_DIALOG_CLASS = "#32770"


class _Win32:
    """The few Win32 calls the close needs, kept apart so tests can fake them."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._wintypes = wintypes
        user32 = ctypes.windll.user32
        self._user32 = user32
        self._enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [self._enum_proc, wintypes.LPARAM]
        user32.EnumChildWindows.argtypes = [wintypes.HWND, self._enum_proc, wintypes.LPARAM]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetWindow.restype = wintypes.HWND
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetDlgCtrlID.argtypes = [wintypes.HWND]
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.SendMessageTimeoutW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_size_t),
        ]

    def open_process(self, pid: int) -> int:
        import _winapi

        # Synchronize only: the handle waits for the exit and pins the PID, but
        # cannot end the process.
        return _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)

    def exited(self, handle: int, timeout_ms: int) -> bool:
        import _winapi

        return _winapi.WaitForSingleObject(handle, timeout_ms) != _winapi.WAIT_TIMEOUT

    def close_handle(self, handle: int) -> None:
        import _winapi

        _winapi.CloseHandle(handle)

    def windows(self, pid: int) -> list[tuple[int, int, str]]:
        """Visible top-level windows of ``pid`` as ``(hwnd, owner hwnd, class)``."""
        found: list[tuple[int, int, str]] = []
        user32 = self._user32

        @self._enum_proc
        def visit(hwnd: int, _data: int) -> bool:
            owner_pid = self._wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, self._ctypes.byref(owner_pid))
            if owner_pid.value == pid and user32.IsWindowVisible(hwnd):
                found.append((hwnd, user32.GetWindow(hwnd, _GW_OWNER) or 0, self._class_name(hwnd)))
            return True

        user32.EnumWindows(visit, 0)
        return found

    def button_ids(self, hwnd: int) -> set[int]:
        ids: set[int] = set()
        user32 = self._user32

        @self._enum_proc
        def visit(child: int, _data: int) -> bool:
            if self._class_name(child) == "Button":
                ids.add(user32.GetDlgCtrlID(child))
            return True

        user32.EnumChildWindows(hwnd, visit, 0)
        return ids

    def post(self, hwnd: int, message: int, wparam: int = 0) -> None:
        if not self._user32.PostMessageW(hwnd, message, wparam, 0):
            raise OSError(f"Could not post a message to window {hwnd}")

    def responsive(self, hwnd: int, timeout_ms: int) -> bool:
        """Whether the window's thread answers a message within ``timeout_ms``."""
        reply = self._ctypes.c_size_t()
        return bool(
            self._user32.SendMessageTimeoutW(
                hwnd, _WM_NULL, 0, 0, _SMTO_ABORTIFHUNG, timeout_ms, self._ctypes.byref(reply)
            )
        )

    def _class_name(self, hwnd: int) -> str:
        buffer = self._ctypes.create_unicode_buffer(256)
        self._user32.GetClassNameW(hwnd, buffer, len(buffer))
        return buffer.value


def _close_windows(
    pid: int,
    api: Any = None,
    clock: Callable[[], float] = time.monotonic,
    timeout_s: float = _WINDOWS_CLOSE_TIMEOUT_S,
) -> bool:
    """Close the ZBrush window like the user, answering the save prompt with "No".

    Returns True once the process exited, and False when ZBrush is still open:
    it has no window to ask, its window does not answer, a dialog this stop does
    not own is open, or it did not exit within ``timeout_s``. Only the standard
    Yes/No/Cancel box that ZBrush's main window owns, opened after a stop asked
    ZBrush to close, is answered. The answer goes by control ID, so it does not
    depend on the UI language.
    """
    api = api or _Win32()
    deadline = clock() + timeout_s
    handle = api.open_process(pid)
    try:
        shown = api.windows(pid)
        main = next((hwnd for hwnd, owner, cls in shown if not owner and cls != _DIALOG_CLASS), None)
        dialog_open = any(cls == _DIALOG_CLASS for _hwnd, _owner, cls in shown)
        if dialog_open or main is None:
            # A dialog that is already open (a notice, a file chooser, a script's
            # question) is waiting for the user. Closing the main window under it
            # tears ZBrush's windows down and can leave the process hanging
            # without any window, so the user is asked to deal with it first.
            # After an earlier stop it can be the save prompt of that close, and
            # a missing main window can be its shutdown: the loop picks both up.
            if pid not in _asked_to_close:
                return not dialog_open and api.exited(handle, 0)
        # A window whose thread does not answer (a long script call, a hang)
        # would only queue the close, so nothing is posted to it.
        elif not api.responsive(main, _RESPONSE_MS):
            return False
        else:
            api.post(main, _WM_CLOSE)
            _asked_to_close.add(pid)
        answered_at: dict[int, float] = {}
        unknown: set[int] = set()
        while not api.exited(handle, int(_POLL_S * 1000)):
            if clock() >= deadline:
                return False
            dialogs = {hwnd: owner for hwnd, owner, cls in api.windows(pid) if cls == _DIALOG_CLASS}
            seen_before = unknown
            unknown = {
                hwnd
                for hwnd, owner in dialogs.items()
                if owner != main or api.button_ids(hwnd) != {_IDYES, _IDNO, _IDCANCEL}
            }
            # A prompt that is just closing can lose its buttons before it is
            # gone, so a dialog has to look unknown twice to block the stop.
            if unknown & seen_before:
                return False
            if unknown:
                continue
            for hwnd in dialogs:
                if hwnd in answered_at and clock() - answered_at[hwnd] < _ANSWER_RETRY_S:
                    continue
                answered_at[hwnd] = clock()
                # The prompt may have closed since it was listed.
                with contextlib.suppress(OSError):
                    api.post(hwnd, _WM_COMMAND, _IDNO)
        return True
    finally:
        api.close_handle(handle)


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _quit_application(pid: int) -> bool:
    """Ask the macOS application to quit (Cmd+Q) without needing any permission."""
    import ctypes
    import ctypes.util

    objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc") or "libobjc.dylib")
    ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    send = ctypes.cast(
        objc.objc_msgSend, ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)
    )
    send_plain = ctypes.cast(objc.objc_msgSend, ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p))
    app = send(
        objc.objc_getClass(b"NSRunningApplication"),
        objc.sel_registerName(b"runningApplicationWithProcessIdentifier:"),
        pid,
    )
    return bool(app) and bool(send_plain(app, objc.sel_registerName(b"terminate")))


def _close_posix(
    pid: int,
    quit_application: Optional[Callable[[int], bool]] = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    timeout_s: Optional[float] = None,
) -> bool:
    """Ask for a normal quit and wait for the exit; never send SIGKILL.

    ZBrush shows its save prompt as a sheet, which only the user can answer on
    macOS without extra permissions, so a project with unsaved work stays open.
    """
    if sys.platform == "darwin":
        if not (quit_application or _quit_application)(pid) and _pid_exists(pid):
            raise OSError(f"ZBrush (pid {pid}) did not accept the quit request")
    else:
        os.kill(pid, signal.SIGTERM)
    deadline = clock() + (_CLOSE_TIMEOUT_S if timeout_s is None else timeout_s)
    while _pid_exists(pid):
        if clock() >= deadline:
            return False
        sleep(_POLL_S)
    return True


def _close(pid: int) -> bool:
    """Close the ZBrush process; True when it exited, False when it is still open."""
    return _close_windows(pid) if sys.platform == "win32" else _close_posix(pid)


def handle_stop_request(
    body: dict, instance_id: Any, host_pid: int, close: Callable[[int], bool] = _close
) -> tuple[int, dict]:
    """Decide one stop request and, when the user agreed to discard, close ZBrush."""
    if not instance_id or body.get("instance_id") != str(instance_id):
        return 409, {"stopping": False, "reason": "instance_mismatch"}
    if body.get("discard_unsaved") is not True:
        return 409, {
            "stopping": False,
            "reason": "unsaved_changes",
            "detail": "ZBrush cannot report unsaved changes. Save what should be kept "
            "(zbrush-file save_project or save_tool), then stop with --discard-unsaved "
            "once the user agrees to lose the rest.",
        }
    if not _stop_running.acquire(blocking=False):
        return 409, {
            "stopping": False,
            "reason": "close_blocked",
            "detail": "Another stop of this ZBrush is still running. Wait for its answer.",
        }
    _stop_served.set()
    try:
        closed = close(host_pid)
    except OSError as exc:
        return 409, {"stopping": False, "reason": "host_refused", "detail": str(exc)}
    finally:
        _stop_running.release()
    if not closed:
        return 409, {
            "stopping": False,
            "reason": "close_blocked",
            "detail": "ZBrush is still open and was not forced to quit. Look at the ZBrush "
            "window, finish or dismiss what it is asking, then close ZBrush there.",
        }
    return 202, {"stopping": True}


def wait_for_stop_answer() -> None:
    """Let a running stop send its answer before the sidecar exits.

    The sidecar's watch on the ZBrush PID can report it gone seconds before
    Windows has finished ending the process, which is what the stop waits for.
    """
    if _stop_served.is_set():
        with _stop_running:
            pass
        time.sleep(_REPLY_GRACE_S)


def attach_safe_stop(server: Any) -> None:
    """Advertise ``safe_stop_url`` in the registry row of a start-instance launch."""
    host_pid = int(getattr(server, "dcc_pid", 0) or 0)
    if not os.environ.get(START_OPERATION_ENV) or host_pid in (0, os.getpid()):
        return
    handle = getattr(server, "_handle", None)
    if handle is None:
        return
    from meshy_dcc_core.host.safe_stop import serve_safe_stop

    url = serve_safe_stop(lambda body: handle_stop_request(body, server.instance_id, host_pid))
    # Reaches the registry row on the next heartbeat (within about 5 s).
    handle.update_gateway_metadata({"safe_stop_url": url})
