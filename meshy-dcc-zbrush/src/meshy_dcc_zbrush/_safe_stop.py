"""Safe stop for ZBrush instances launched by ``meshy-dcc start-instance``.

The ZBrush Python SDK cannot tell whether the open project or tools have
unsaved changes, so every stop counts as one that may lose work: it is refused
unless the caller passes ``discard_unsaved``, which the CLI sends only after
the user agreed to lose what is not saved. An agreed stop asks the ZBrush
process the sidecar watches to close like the user would. ZBrush then asks
whether to save the project, and the stop answers that one prompt with "No".
A ZBrush that does not close (an unknown window, a hung session) stays open
and the stop reports it: the process is never killed, because that makes the
next launch open on an abnormal-exit notice that blocks the bridge. ZBrush
ends the sidecar that answers the stop about two seconds into its shutdown, so
the answer is sent once the close is under way, not when the process is gone.
Only a start-instance launch advertises ``safe_stop_url``; a ZBrush the user
opened themselves is never stopped this way.
"""

from __future__ import annotations

import os
import signal
import sys
import time
from typing import Any, Callable, Optional

START_OPERATION_ENV = "MESHY_DCC_START_OPERATION_ID"
_CLOSE_TIMEOUT_S = 10.0
_POLL_S = 0.2
# How long a close may go on without ZBrush objecting before the stop is
# reported. The sidecar is gone about 1.5 s after the close starts.
_SETTLE_S = 0.8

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
    settle_s: Optional[float] = None,
) -> bool:
    """Close the ZBrush window like the user, answering the save prompt with "No".

    Returns True once the process exited or its shutdown is under way (the save
    prompt answered, or no window of its own objecting for ``settle_s``), and
    False when ZBrush cannot be closed: it has no window to ask, its window
    does not answer, or a dialog this stop does not own is open, before or after
    the close request. Only the standard Yes/No/Cancel box that
    ZBrush's main window owns is answered, by control ID, so the answer does
    not depend on the UI language.
    """
    api = api or _Win32()
    settle = _SETTLE_S if settle_s is None else settle_s
    handle = api.open_process(pid)
    try:
        shown = api.windows(pid)
        # A dialog that is already open (a notice, a file chooser, a script's
        # question) is waiting for the user. Closing the main window under it
        # tears ZBrush's windows down and can leave the process hanging
        # without any window, so the user is asked to deal with it first.
        if any(cls == _DIALOG_CLASS for _hwnd, _owner, cls in shown):
            return False
        main = next((hwnd for hwnd, owner, _cls in shown if not owner), None)
        if main is None:
            return api.exited(handle, 0)
        # A window whose thread does not answer (a long script call, a hang)
        # would only queue the close, so nothing is posted to it.
        if not api.responsive(main, _RESPONSE_MS):
            return False
        api.post(main, _WM_CLOSE)
        answered = 0
        settled_at = clock() + settle
        while not api.exited(handle, int(_POLL_S * 1000)):
            for hwnd, owner, cls in api.windows(pid):
                if cls != _DIALOG_CLASS or hwnd == answered:
                    continue
                if answered or owner != main or api.button_ids(hwnd) != {_IDYES, _IDNO, _IDCANCEL}:
                    return False
                api.post(hwnd, _WM_COMMAND, _IDNO)
                answered = hwnd
                settled_at = clock() + settle
            if clock() >= settled_at:
                break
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
    try:
        closed = close(host_pid)
    except OSError as exc:
        return 409, {"stopping": False, "reason": "host_refused", "detail": str(exc)}
    if not closed:
        return 409, {
            "stopping": False,
            "reason": "close_blocked",
            "detail": "ZBrush is still open and was not forced to quit. Look at the ZBrush "
            "window, finish or dismiss what it is asking, then close ZBrush there.",
        }
    return 202, {"stopping": True}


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
