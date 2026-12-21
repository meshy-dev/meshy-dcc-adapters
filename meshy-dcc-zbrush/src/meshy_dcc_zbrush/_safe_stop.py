"""Safe stop for ZBrush instances launched by ``meshy-dcc start-instance``.

The ZBrush Python SDK cannot tell whether the open project or tools have
unsaved changes, so every stop counts as one that may lose work: it is refused
unless the caller passes ``discard_unsaved``, which the CLI sends only after
the user agreed to lose what is not saved. An agreed stop terminates the ZBrush
process the sidecar watches. Only a start-instance launch advertises
``safe_stop_url``; a ZBrush the user opened themselves is never stopped this way.
"""

from __future__ import annotations

import os
import signal
import sys
from typing import Any, Callable

START_OPERATION_ENV = "MESHY_DCC_START_OPERATION_ID"
_CLOSE_TIMEOUT_MS = 10_000


def _terminate(pid: int) -> None:
    if sys.platform != "win32":
        os.kill(pid, signal.SIGTERM)
        return

    import _winapi
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    gw_owner = 4
    wm_close = 0x0010

    # Post WM_CLOSE to the watched process's first visible, unowned window.
    @enum_proc
    def visit(hwnd: int, _data: int) -> bool:
        owner_pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
        if owner_pid.value != pid or not user32.IsWindowVisible(hwnd) or user32.GetWindow(hwnd, gw_owner):
            return True
        return not user32.PostMessageW(hwnd, wm_close, 0, 0)

    # On Windows SIGTERM skips ZBrush's shutdown and triggers recovery on
    # next launch. Keep one handle so the fallback cannot target a reused PID.
    process_terminate = 0x0001
    handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE | process_terminate, False, pid)
    try:
        user32.EnumWindows(visit, 0)
        if _winapi.WaitForSingleObject(handle, _CLOSE_TIMEOUT_MS) == _winapi.WAIT_TIMEOUT:
            _winapi.TerminateProcess(handle, signal.SIGTERM)
    finally:
        _winapi.CloseHandle(handle)


def handle_stop_request(
    body: dict, instance_id: Any, host_pid: int, terminate: Callable[[int], None] = _terminate
) -> tuple[int, dict]:
    """Decide one stop request and, when the user agreed to discard, end ZBrush."""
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
        terminate(host_pid)
    except OSError as exc:
        return 409, {"stopping": False, "reason": "host_refused", "detail": str(exc)}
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
