"""Sidecar-side detection and answering of blocking ZBrush dialogs.

A ZBrush note or system message runs a nested input loop on the host main
thread while that thread still holds the Python GIL. The in-ZBrush socket
bridge therefore cannot answer anything, not even ``ping``, until the note is
dismissed. These helpers run in the sidecar process and never queue work on
the ZBrush main thread:

1. probe the bridge listener with a short timeout;
2. capture the dialog and read its text with on-device OCR. ZBrush shows two
   kinds: its own notes, drawn inside the main window canvas
   (``DrawUserNoteImpl``, for example the OBJ n-gon import question), and
   message boxes in a small separate window (script ``message_ok_cancel`` and
   friends). A message box is read from screen pixels, so it is refused when
   any other window covers part of it;
3. refuse risky answers on destructive-looking dialogs unless the caller opts in;
4. post one mouse click on the requested button (only when that dialog is the
   top window at the click point), then check separately whether the dialog
   closed and whether ZBrush answers again.

A dialog that ZBrush shows while it starts, before its bridge listens, is out
of reach under ``meshy-dcc start-instance``: the bridge starts the sidecar only
once it listens, so there is no sidecar to run these tools. It has to be
closed by hand.

macOS uses CoreGraphics, ``screencapture`` and the Vision framework through
``osascript`` (no extra Python dependencies). Other platforms report
``UNSUPPORTED_PLATFORM``.
"""

from __future__ import annotations

import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext, suppress
from typing import Any, Dict, Iterator, List, Optional

from meshy_dcc_zbrush.bridge import STATUS_BLOCKED, STATUS_BUSY, STATUS_READY, STATUS_UNREACHABLE

PROBE_TIMEOUT_SECONDS = 3.0
_OSASCRIPT = "/usr/bin/osascript"
_SCREENCAPTURE = "/usr/sbin/screencapture"
_SENTENCE_END = (".", "?", "!", ":")
_MIN_WINDOW_SIDE = 200
# Script message boxes can be as small as 260x143 pt; ZBrush's other helper windows
# are 64x64 or 33 pt high strips.
_MIN_ALERT_SIDE = 100
# ZBrush draws its own title strip (version and copyright text) and menu bar
# in the top band of the main window. Notes never sit there.
_WINDOW_CHROME_POINTS = 90.0
_LATEST_SCREENSHOT = "zbrush-dialog-latest.png"
_MAIN_WINDOW = "main_window"
_DIALOG_WINDOW = "dialog_window"


class DialogError(RuntimeError):
    """A dialog operation failed with a stable error code."""

    def __init__(self, code: str, message: str, *, prompt: Optional[str] = None, **context: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.prompt = prompt
        self.context = context


def sidecar_bridge() -> Any:
    """Return the configured sidecar bridge without connecting through it."""
    from meshy_dcc_zbrush import api  # noqa: PLC0415
    from meshy_dcc_zbrush._version_probe import is_zbrush_available  # noqa: PLC0415

    if is_zbrush_available():
        raise DialogError(
            "SIDECAR_REQUIRED",
            "Dialog tools must run in the sidecar process, outside ZBrush",
            prompt="Run meshy-dcc-zbrush in sidecar mode; an open note blocks code inside ZBrush.",
        )
    bridge = api.peek_bridge()
    if bridge is None:
        raise DialogError("BRIDGE_NOT_CONFIGURED", "The ZBrush sidecar bridge is not configured")
    return bridge


def host_process_id() -> Optional[int]:
    """Return the pid of the ZBrush this sidecar serves (``--watch-pid``), when it is known."""
    from meshy_dcc_zbrush.server import get_server  # noqa: PLC0415

    server = get_server()
    pid = int(getattr(server, "dcc_pid", 0) or 0) if server is not None else 0
    # Without --watch-pid, Core reports the sidecar's own pid, which owns no ZBrush window.
    return pid if pid > 0 and pid != os.getpid() else None


def target_process_id(process_id: Optional[int]) -> Optional[int]:
    """Return the ZBrush process to read: the watched host, or ``process_id`` when the host is unknown.

    The bridge probe always reaches this sidecar's own ZBrush, so reading or
    clicking another instance's window would judge it by the wrong bridge.
    """
    host = host_process_id()
    if process_id and host and int(process_id) != host:
        raise DialogError(
            "PROCESS_ID_MISMATCH",
            f"This sidecar serves ZBrush process {host}, not {int(process_id)}",
            prompt="Call the dialog tools through the sidecar of that ZBrush instance; this one probes only its own.",
            process_id=int(process_id),
            host_process_id=host,
        )
    return int(process_id) if process_id else host


def probe_bridge(bridge: Any, timeout: float = PROBE_TIMEOUT_SECONDS) -> Dict[str, Any]:
    """Return ``SocketBridge.probe()``'s verdict; ``blocked`` means the main thread cannot answer."""
    return dict(bridge.probe(timeout=timeout))


def default_backend() -> "MacOSDialogBackend":
    if sys.platform == "darwin":
        return MacOSDialogBackend()
    raise DialogError(
        "UNSUPPORTED_PLATFORM",
        f"ZBrush dialog capture is not implemented on {sys.platform}",
        prompt="Use the shared ui-control skill to snapshot the ZBrush window and click the note button.",
        platform=sys.platform,
    )


def text_lines_from_ocr(ocr: Dict[str, Any], window: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Map Vision's normalized, bottom-left-origin boxes to global screen points."""
    left, top = float(window["x"]), float(window["y"])
    width, height = float(window["width"]), float(window["height"])
    lines = []
    for item in ocr.get("lines") or []:
        text = " ".join(str(item.get("text", "")).split())
        if not text:
            continue
        box_w = float(item["w"]) * width
        box_h = float(item["h"]) * height
        box_x = left + float(item["x"]) * width
        box_y = top + (1.0 - float(item["y"]) - float(item["h"])) * height
        lines.append(
            {
                "text": text,
                "confidence": round(float(item.get("confidence", 0.0)), 3),
                "bounds": {
                    "x": round(box_x, 1),
                    "y": round(box_y, 1),
                    "width": round(box_w, 1),
                    "height": round(box_h, 1),
                },
                "center": {"x": round(box_x + box_w / 2, 1), "y": round(box_y + box_h / 2, 1)},
                "in_window_chrome": window.get("kind", _MAIN_WINDOW) == _MAIN_WINDOW
                and box_y - top < _WINDOW_CHROME_POINTS,
            }
        )
    lines.sort(key=lambda line: (line["bounds"]["y"], line["bounds"]["x"]))
    return lines


def _looks_like_button(text: str) -> bool:
    return len(text.split()) <= 6 and not text.endswith(_SENTENCE_END)


def _normalize(label: str) -> str:
    return " ".join(label.split()).casefold()


_DESTRUCTIVE_RE = re.compile(
    r"\b(undo\w*|delet\w*|remov\w*|overwrit\w*|replac\w*|discard\w*|eras\w*|lose|losing|lost|clear\w*|"
    r"unsaved|sav(?:e|ed|es|ing)|reset\w*|permanent\w*|irreversib\w*|revert\w*|quit|quits|quitting|"
    r"exit|exits|exiting)\b",
    re.IGNORECASE,
)
_SAFE_BUTTONS = frozenset({"cancel"})
_MIN_BUTTON_CONFIDENCE = 0.6
# Note buttons share one font; palette labels behind a translucent note are smaller.
_BUTTON_FONT_RATIO = 0.75
# A note heading ("Replace current mesh?") can sit a paragraph gap above the message.
_HEADING_LINES = 4.0


def is_destructive_text(text: str) -> bool:
    """Return True for wording that warns about lost, replaced, or irreversible work."""
    return bool(_DESTRUCTIVE_RE.search(text))


def _is_sentence(text: str) -> bool:
    words = text.split()
    return len(words) >= 7 or (len(words) >= 2 and text.endswith(_SENTENCE_END))


def _is_message_line(text: str) -> bool:
    """A line that a note message must contain; palette labels are never this long."""
    return len(text.split()) >= 6 or (len(text) >= 30 and text.endswith(_SENTENCE_END))


def _bottom(line: Dict[str, Any]) -> float:
    return line["bounds"]["y"] + line["bounds"]["height"]


def _right(line: Dict[str, Any]) -> float:
    return line["bounds"]["x"] + line["bounds"]["width"]


def _message_block(lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Group stacked, overlapping sentence lines and return the largest group."""
    blocks: List[List[Dict[str, Any]]] = []
    for line in sorted((item for item in lines if _is_sentence(item["text"])), key=lambda item: item["bounds"]["y"]):
        for block in blocks:
            last = block[-1]
            gap = line["bounds"]["y"] - _bottom(last)
            overlap = min(_right(line), _right(last)) - max(line["bounds"]["x"], last["bounds"]["x"])
            if gap <= 1.5 * max(line["bounds"]["height"], last["bounds"]["height"]) and overlap > 0:
                block.append(line)
                break
        else:
            blocks.append([line])
    # A one-line palette label such as "MatCap Red W:" also ends in punctuation.
    blocks = [block for block in blocks if any(_is_message_line(item["text"]) for item in block)]
    best = max(blocks, key=lambda block: sum(len(item["text"]) for item in block), default=[])
    return _with_wrapped_lines(best, lines)


def _with_wrapped_lines(block: List[Dict[str, Any]], lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Add short wrapped lines that sit tight against the message block."""
    if not block:
        return block
    block = list(block)
    changed = True
    while changed:
        changed = False
        for line in lines:
            if any(line is item for item in block):
                continue
            for item in block:
                height = max(line["bounds"]["height"], item["bounds"]["height"])
                similar = 0.75 <= line["bounds"]["height"] / max(item["bounds"]["height"], 0.1) <= 1.33
                gap = max(line["bounds"]["y"] - _bottom(item), item["bounds"]["y"] - _bottom(line))
                overlap = min(_right(line), _right(item)) - max(line["bounds"]["x"], item["bounds"]["x"])
                if similar and overlap > 0 and gap <= 0.6 * height:
                    block.append(line)
                    changed = True
                    break
    return sorted(block, key=lambda item: (item["bounds"]["y"], item["bounds"]["x"]))


def _in_rows(lines: List[Dict[str, Any]], row_height: float) -> List[Dict[str, Any]]:
    rows: List[List[Dict[str, Any]]] = []
    for line in sorted(lines, key=lambda item: item["bounds"]["y"]):
        if rows and abs(line["bounds"]["y"] - rows[-1][0]["bounds"]["y"]) <= 0.5 * row_height:
            rows[-1].append(line)
        else:
            rows.append([line])
    return [line for row in rows for line in sorted(row, key=lambda item: item["bounds"]["x"])]


def locate_dialog(lines: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Find a note's message block and the short labels under it in full-window OCR.

    The message is the largest block of stacked sentence lines; ordinary
    palette labels are short and never form one. Buttons are confidently read
    short labels below the message, in the largest font found there. Every
    other line from the heading down to the button row in the note's font is
    part of the message too. Smaller text in that area is palette text that
    shows through the translucent note: it is reported in ``other_labels`` and
    still counts when deciding whether the note is destructive. Other text on
    the lowest button row or under it is listed as well but does not count.
    None is clickable.
    """
    lines = [item for item in lines if not item.get("in_window_chrome")]
    block = _message_block(lines)
    if not block:
        return None
    line_height = sorted(item["bounds"]["height"] for item in block)[len(block) // 2]
    left = min(item["bounds"]["x"] for item in block)
    right = max(_right(item) for item in block)
    bottom = max(_bottom(item) for item in block)
    in_block = {id(item) for item in block}
    candidates = [
        item
        for item in lines
        if id(item) not in in_block
        and _looks_like_button(item["text"])
        and item["confidence"] >= _MIN_BUTTON_CONFIDENCE
        and left - 2 * line_height <= item["center"]["x"] <= right + 4 * line_height
        and bottom - 0.25 * line_height <= item["bounds"]["y"] <= bottom + 8 * line_height
    ]
    tallest = max((item["bounds"]["height"] for item in candidates), default=0.0)
    buttons = _in_rows(
        [item for item in candidates if item["bounds"]["height"] >= _BUTTON_FONT_RATIO * tallest],
        line_height,
    )
    kept = {id(item) for item in buttons}
    # A short heading is not a sentence block of its own, but it is part of the
    # note: leaving it out could hide destructive wording such as "Overwrite?".
    top = min(item["bounds"]["y"] for item in block)
    headings = [
        item
        for item in lines
        if top - _HEADING_LINES * line_height <= item["bounds"]["y"] < top
        and item["bounds"]["height"] >= _BUTTON_FONT_RATIO * line_height
        and min(_right(item), right) > max(item["bounds"]["x"], left)
    ]
    # So is every other line under the message down to the button row, such as
    # a warning in its own paragraph ("This cannot be undone."). The button row
    # is the lowest one: a short unpunctuated line such as "Note" above a
    # warning also reads as a button and must not cut the warning off. Without
    # a button row, look as far below the message as headings may sit above it.
    if buttons:
        lowest = max(item["bounds"]["y"] for item in buttons)
        button_top = min(item["bounds"]["y"] for item in buttons if lowest - item["bounds"]["y"] <= 0.5 * line_height)
    else:
        button_top = bottom + _HEADING_LINES * line_height
    taken = in_block | kept | {id(item) for item in headings}
    between = [
        item
        for item in lines
        if id(item) not in taken
        and top <= item["bounds"]["y"] < button_top - 0.25 * line_height
        and min(_right(item), right) > max(item["bounds"]["x"], left)
    ]
    paragraphs = [item for item in between if item["bounds"]["height"] >= _BUTTON_FONT_RATIO * line_height]
    in_message = {id(item) for item in paragraphs}
    # Smaller text there shows through the note; it is listed and, being inside
    # the note, still counts for the destructive check. Labels at or below the
    # button row are palette text outside the note's wording and do not count.
    inside = [item for item in between if id(item) not in in_message]
    other = [item for item in candidates if id(item) not in kept and id(item) not in in_message]
    listed = {id(item) for item in other}
    other += [item for item in inside if id(item) not in listed]
    # Anything else on the button row or under it, such as a sentence, is
    # listed too so the caller can see it, but does not count.
    listed = {id(item) for item in other} | in_message | taken
    other += [
        item
        for item in lines
        if id(item) not in listed
        and button_top - 0.25 * line_height <= item["bounds"]["y"] <= bottom + 8 * line_height
        and left - 2 * line_height <= item["center"]["x"] <= right + 4 * line_height
    ]
    # A short line above a paragraph of the message ("Note" over a warning)
    # reads like a button but is text: clicking it would land on the text.
    # The lowest button row stays as it is: no paragraph sits under it.
    demoted = [item for item in buttons if any(line["bounds"]["y"] > item["bounds"]["y"] for line in paragraphs)]
    if demoted:
        buttons = [item for item in buttons if all(item is not line for line in demoted)]
    message = sorted(
        headings + block + paragraphs + demoted, key=lambda item: (item["bounds"]["y"], item["bounds"]["x"])
    )
    return _dialog_result(
        message,
        buttons,
        [item["text"] for item in _in_rows(other, line_height)],
        extra_text=[item["text"] for item in inside],
    )


def _dialog_result(
    message_lines: List[Dict[str, Any]],
    buttons: List[Dict[str, Any]],
    other_labels: List[str],
    extra_text: Optional[List[str]] = None,
) -> Dict[str, Any]:
    message = "\n".join(item["text"] for item in message_lines)
    # OCR may miss another button. One recognized label does not make a
    # destructive message safe to acknowledge without explicit approval.
    texts = [message] + [item["text"] for item in buttons] + list(extra_text or [])
    destructive = any(is_destructive_text(text) for text in texts)
    if destructive:
        kind = "destructive_confirmation"
    else:
        kind = "question" if "?" in message else "informational"
    edges = message_lines + buttons
    x0 = min(item["bounds"]["x"] for item in edges)
    y0 = min(item["bounds"]["y"] for item in edges)
    return {
        "kind": kind,
        "destructive": destructive,
        "message": message,
        "buttons": buttons,
        "other_labels": other_labels,
        "bounds": {
            "x": x0,
            "y": y0,
            "width": round(max(_right(item) for item in edges) - x0, 1),
            "height": round(max(_bottom(item) for item in edges) - y0, 1),
        },
    }


def locate_window_dialog(lines: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Split OCR of a dedicated dialog window into message and bottom button rows.

    Walking up from the bottom, a row of short, confident labels is a button
    row while a clear gap separates it from the row above. Wrapped message
    lines sit tight together, so they stay in the message.
    """
    if not lines:
        return None
    heights = sorted(item["bounds"]["height"] for item in lines)
    line_height = heights[len(heights) // 2]
    rows: List[List[Dict[str, Any]]] = []
    for line in sorted(lines, key=lambda item: item["center"]["y"]):
        if rows and abs(line["center"]["y"] - rows[-1][-1]["center"]["y"]) <= 0.5 * line_height:
            rows[-1].append(line)
        else:
            rows.append([line])
    first_button_row = len(rows)
    for index in range(len(rows) - 1, 0, -1):
        row, above = rows[index], rows[index - 1]
        clickable = all(
            _looks_like_button(item["text"]) and item["confidence"] >= _MIN_BUTTON_CONFIDENCE for item in row
        )
        gap = min(item["bounds"]["y"] for item in row) - max(_bottom(item) for item in above)
        if not clickable or gap < 0.6 * line_height:
            break
        first_button_row = index
    message_lines = [item for row in rows[:first_button_row] for item in sorted(row, key=lambda x: x["bounds"]["x"])]
    buttons = [item for row in rows[first_button_row:] for item in sorted(row, key=lambda x: x["bounds"]["x"])]
    if not message_lines:
        message_lines, buttons = buttons, []
    return _dialog_result(message_lines, buttons, [])


def find_button(lines: List[Dict[str, Any]], button_name: str, match: str = "exact") -> Dict[str, Any]:
    """Return the single text line that matches ``button_name``."""
    wanted = _normalize(button_name)
    if not wanted:
        raise DialogError("BUTTON_NAME_MISSING", "button_name must not be empty")
    if match not in {"exact", "contains"}:
        raise DialogError("INVALID_MATCH_MODE", "match must be exact or contains", match=match)
    if match == "exact":
        found = [line for line in lines if _normalize(line["text"]) == wanted]
    else:
        found = [line for line in lines if wanted in _normalize(line["text"])]
    if not found:
        raise DialogError(
            "BUTTON_NOT_FOUND",
            f"No visible text matches {button_name!r}",
            prompt="Call zbrush_dialog__get_active_dialog and pass one label exactly as it was read.",
            button_candidates=[line["text"] for line in lines],
        )
    if len(found) > 1:
        raise DialogError(
            "AMBIGUOUS_BUTTON",
            f"{len(found)} visible text lines match {button_name!r}",
            prompt="Pass the complete button label with match=exact.",
            matches=[{"text": line["text"], "center": line["center"]} for line in found],
        )
    return found[0]


def _existing_output_dir(output_dir: str) -> str:
    """Return ``output_dir`` as an absolute path; like the other tools, it must already exist."""
    directory = os.path.abspath(output_dir)
    if not os.path.isdir(directory):
        raise DialogError(
            "OUTPUT_DIR_MISSING",
            f"Output directory does not exist: {directory}",
            prompt="Pass an existing directory, or omit output_dir to use the system temp directory.",
            output_dir=directory,
        )
    return directory


def _observe(
    backend: Any, process_id: Optional[int], output_dir: Optional[str], window: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    window = window or backend.find_window(process_id)
    if output_dir:
        directory = _existing_output_dir(output_dir)
    else:
        directory = os.path.join(tempfile.gettempdir(), "meshy-dcc-zbrush")
        os.makedirs(directory, exist_ok=True)
    screenshot = os.path.join(directory, f"zbrush-dialog-{os.getpid()}-{time.time_ns()}.png")
    try:
        backend.capture(window, screenshot)
        lines = text_lines_from_ocr(backend.recognize_text(screenshot), window)
    except BaseException:
        if not output_dir:
            # A failed capture must not leave a file behind next to the rolling one.
            with suppress(OSError):
                os.remove(screenshot)
        raise
    if not output_dir:
        # Keep one rolling capture in the temp directory instead of piling them up.
        latest = os.path.join(directory, _LATEST_SCREENSHOT)
        os.replace(screenshot, latest)
        screenshot = latest
    if window.get("kind") == _DIALOG_WINDOW:
        dialog = locate_window_dialog(lines)
    else:
        dialog = locate_dialog(lines)
    return {"window": window, "screenshot_path": screenshot, "text_lines": lines, "dialog": dialog}


def _startup_dialog_visible(backend: Any, process_id: Optional[int]) -> bool:
    """Return True when ZBrush shows a native alert while its bridge does not listen.

    This only matters for a sidecar that is already running on its own (for
    example ``meshy-dcc-zbrush serve`` started by hand) when ZBrush shows an
    alert before its bridge listens. Under ``meshy-dcc start-instance`` the
    bridge starts the sidecar once it listens, so such an alert leaves no
    sidecar to call, and it has to be closed by hand.
    """
    try:
        return (backend or default_backend()).find_window(process_id).get("kind") == _DIALOG_WINDOW
    except DialogError:
        return False


def get_active_dialog(
    bridge: Any,
    *,
    backend: Any = None,
    process_id: Optional[int] = None,
    force_capture: bool = False,
    output_dir: Optional[str] = None,
    probe_timeout: float = PROBE_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Detect a blocking dialog and, when one is suspected, read the window text."""
    probe = probe_bridge(bridge, probe_timeout)
    state = probe.get("status")
    if state == STATUS_UNREACHABLE and not _startup_dialog_visible(backend, process_id):
        raise DialogError(
            "ZBRUSH_UNREACHABLE",
            "The ZBrush socket bridge is not listening",
            prompt="Start ZBrush with `meshy-dcc start-instance --dcc-type zbrush --project <folder>`, then retry.",
            bridge_state=state,
        )
    blocked = state in {STATUS_BLOCKED, STATUS_UNREACHABLE}
    result: Dict[str, Any] = {
        "zbrush_blocked": blocked,
        "dialog_open": False,
        "bridge_state": state,
        "active_method": probe.get("active_method"),
    }
    if not blocked and not force_capture:
        return result
    observed = _observe(backend or default_backend(), process_id, output_dir)
    dialog = observed["dialog"]
    result.update(
        window=observed["window"],
        screenshot_path=observed["screenshot_path"],
        window_kind=observed["window"].get("kind", _MAIN_WINDOW),
        ocr_line_count=len(observed["text_lines"]),
        dialog_open=dialog is not None,
    )
    if dialog is not None:
        result.update(
            dialog_kind=dialog["kind"],
            destructive=dialog["destructive"],
            dialog_text=dialog["message"],
            button_candidates=[item["text"] for item in dialog["buttons"]],
            other_labels=dialog["other_labels"],
            dialog_bounds=dialog["bounds"],
        )
    return result


def click_dialog_button(
    bridge: Any,
    button_name: str,
    *,
    backend: Any = None,
    process_id: Optional[int] = None,
    match: str = "exact",
    force: bool = False,
    allow_destructive: bool = False,
    output_dir: Optional[str] = None,
    probe_timeout: float = PROBE_TIMEOUT_SECONDS,
    settle_seconds: float = 1.5,
    verify_attempts: int = 3,
) -> Dict[str, Any]:
    """Click one visible dialog button and verify that the bridge answers again."""
    try:
        if output_dir:
            _existing_output_dir(output_dir)
        before = probe_bridge(bridge, probe_timeout).get("status")
        if before == STATUS_UNREACHABLE and not _startup_dialog_visible(backend, process_id):
            raise DialogError(
                "ZBRUSH_UNREACHABLE",
                "The ZBrush socket bridge is not listening",
                prompt="Start ZBrush with `meshy-dcc start-instance --dcc-type zbrush --project <folder>`, then retry.",
                bridge_state=before,
            )
        if before in {STATUS_READY, STATUS_BUSY} and not force:
            raise DialogError(
                "DIALOG_NOT_DETECTED",
                "ZBrush answers the bridge, so no modal dialog is blocking it",
                prompt="Nothing to click. Pass force=true only for a non-blocking note you have seen.",
                bridge_state=before,
            )
        backend = backend or default_backend()
        window = backend.find_window(process_id)
    except DialogError as exc:
        exc.context.setdefault("click_sent", False)
        raise
    hold = backend.foreground(window) if hasattr(backend, "foreground") else nullcontext()
    click: Optional[Dict[str, Any]] = None
    clicking = False
    try:
        with hold:
            observed = _observe(backend, process_id, output_dir, window=window)
            target, dialog = _choose_button(observed, button_name, match, allow_destructive, before)
            clicking = True
            click = dict(backend.click(window, target["center"]["x"], target["center"]["y"]) or {})
    except DialogError as exc:
        if click is not None:
            # The click went out; only giving the focus back failed.
            _note_click_sent(exc, True, target)
        elif clicking and exc.code == "OSASCRIPT_FAILED":
            # osascript died after it may have posted the click.
            _note_click_sent(exc, "unknown", target)
        else:
            # Refused or failed before any mouse event was posted.
            exc.context.setdefault("click_sent", False)
        raise
    try:
        return _verify_click(
            bridge,
            backend,
            window,
            observed,
            dialog,
            target,
            click,
            before,
            probe_timeout,
            settle_seconds,
            verify_attempts,
        )
    except DialogError as exc:
        # Checking the outcome failed (for example the window lookup), but the click went out.
        if "click_sent" not in exc.context:
            _note_click_sent(exc, True, target)
        raise


def _note_click_sent(exc: DialogError, sent: Any, target: Dict[str, Any]) -> None:
    """Record that the click went out (or may have), or a retry would click a second time."""
    exc.context.update(click_sent=sent, button=target["text"], clicked_at=target["center"])
    sent_text = "The click was sent" if sent is True else "The click may have been sent"
    exc.prompt = f"{sent_text}; do not click again. Call zbrush_dialog__get_active_dialog to see whether ZBrush is still blocked."


def _choose_button(
    observed: Dict[str, Any], button_name: str, match: str, allow_destructive: bool, before: Any
) -> tuple:
    dialog = observed["dialog"]
    if dialog is None:
        raise DialogError(
            "DIALOG_TEXT_NOT_FOUND",
            "No dialog text was found in the ZBrush window",
            prompt="ZBrush may be busy with a long operation; wait, then call zbrush_dialog__get_active_dialog.",
            bridge_state=before,
            screenshot_path=observed["screenshot_path"],
        )
    target = find_button(dialog["buttons"], button_name, match)
    risky = is_destructive_text(target["text"]) or (
        dialog["destructive"] and _normalize(target["text"]) not in _SAFE_BUTTONS
    )
    if risky and not allow_destructive:
        raise DialogError(
            "DESTRUCTIVE_CONFIRMATION",
            f"{target['text']!r} may delete, replace, or discard work",
            prompt="Ask the user first. Pass allow_destructive=true only with their approval, or click Cancel.",
            dialog_text=dialog["message"],
            button=target["text"],
            button_candidates=[item["text"] for item in dialog["buttons"]],
        )
    return target, dialog


def _verify_click(
    bridge: Any,
    backend: Any,
    window: Dict[str, Any],
    observed: Dict[str, Any],
    dialog: Dict[str, Any],
    target: Dict[str, Any],
    click: Dict[str, Any],
    before: Any,
    probe_timeout: float,
    settle_seconds: float,
    verify_attempts: int,
) -> Dict[str, Any]:
    # Two separate facts: did the clicked dialog close, and does ZBrush answer?
    # A second message box can open as the first one closes, and a forced click
    # starts with a bridge that already answers, so neither proves the other.
    dialog_window = window.get("kind") == _DIALOG_WINDOW
    was_blocked = before in {STATUS_BLOCKED, STATUS_UNREACHABLE}
    state = before
    closed: Optional[bool] = None
    for _attempt in range(max(1, verify_attempts)):
        time.sleep(settle_seconds)
        state = probe_bridge(bridge, probe_timeout).get("status")
        answers = state in {STATUS_READY, STATUS_BUSY}
        if dialog_window:
            closed = not backend.window_exists(window)
            # A bridge that was not listening may never listen (an alert shown
            # before the bridge started); do not wait for it once the box closed.
            if closed and (answers or before == STATUS_UNREACHABLE or not was_blocked):
                break
        elif was_blocked:
            # A note drawn in the main window holds the bridge: an answer means it
            # closed, but a bridge that stays blocked may be held by the next note.
            closed = True if answers else None
            if closed:
                break
        else:
            # A forced click on a note in the main window: its closing cannot be seen.
            break
    answers = state in {STATUS_READY, STATUS_BUSY}
    result = {
        "button": target["text"],
        "clicked_at": target["center"],
        "dialog_kind": dialog["kind"],
        "destructive": dialog["destructive"],
        "dialog_text": dialog["message"],
        "window": window,
        "screenshot_path": observed["screenshot_path"],
        "bridge_state_before": before,
        "bridge_state_after": state,
        "dialog_closed": closed,
        "zbrush_answers": answers,
        "dismissed": closed is True and answers,
        "click_sent": True,
        "click": click,
    }
    if was_blocked and not answers and closed is not True:
        raise DialogError(
            "DIALOG_STILL_BLOCKING",
            "ZBrush is still blocked after the click",
            prompt="Another note may have opened; call zbrush_dialog__get_active_dialog again.",
            **result,
        )
    if closed is False:
        raise DialogError(
            "DIALOG_STILL_OPEN",
            "The message box is still open after the click",
            prompt="The click did not close it; call zbrush_dialog__get_active_dialog with force_capture=true.",
            **result,
        )
    return result


# --------------------------------------------------------------------------
# macOS backend
# --------------------------------------------------------------------------

_JXA_WINDOWS = """
ObjC.import('CoreGraphics');
function run(argv) {
  var wanted = parseInt(argv[0] || '0', 10);
  var out = {screen_locked: false, windows: []};
  try {
    var session = ObjC.castRefToObject($.CGSessionCopyCurrentDictionary());
    var locked = session.objectForKey('CGSSessionScreenIsLocked');
    out.screen_locked = locked ? !!ObjC.unwrap(locked) : false;
  } catch (error) {}
  var list = ObjC.castRefToObject($.CGWindowListCopyWindowInfo($.kCGWindowListOptionAll, $.kCGNullWindowID));
  for (var i = 0; i < list.count; i++) {
    var item = list.objectAtIndex(i);
    var pid = ObjC.unwrap(item.objectForKey('kCGWindowOwnerPID'));
    var owner = ObjC.unwrap(item.objectForKey('kCGWindowOwnerName')) || '';
    if (owner !== 'ZBrush' || (wanted && pid !== wanted)) continue;
    if (ObjC.unwrap(item.objectForKey('kCGWindowLayer')) !== 0) continue;
    var bounds = item.objectForKey('kCGWindowBounds');
    out.windows.push({
      window_id: ObjC.unwrap(item.objectForKey('kCGWindowNumber')),
      process_id: pid,
      owner: owner,
      title: ObjC.unwrap(item.objectForKey('kCGWindowName')) || '',
      order: i,
      onscreen: !!ObjC.unwrap(item.objectForKey('kCGWindowIsOnscreen')),
      x: ObjC.unwrap(bounds.objectForKey('X')),
      y: ObjC.unwrap(bounds.objectForKey('Y')),
      width: ObjC.unwrap(bounds.objectForKey('Width')),
      height: ObjC.unwrap(bounds.objectForKey('Height'))
    });
  }
  return JSON.stringify(out);
}
"""

_JXA_ACTIVATE = """
ObjC.import('AppKit');
ObjC.import('CoreGraphics');
function spin(seconds) {
  // delay() does not run the event loop, so AppKit state would stay stale.
  $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(seconds));
}
function frontPid() {
  var front = $.NSWorkspace.sharedWorkspace.frontmostApplication;
  return front && !front.isNil() ? front.processIdentifier : 0;
}
function onScreen(windowId) {
  var list = ObjC.castRefToObject($.CGWindowListCopyWindowInfo($.kCGWindowListOptionOnScreenOnly, $.kCGNullWindowID));
  for (var i = 0; i < list.count; i++) {
    if (ObjC.unwrap(list.objectAtIndex(i).objectForKey('kCGWindowNumber')) === windowId) return true;
  }
  return false;
}
function run(argv) {
  var pid = parseInt(argv[0], 10);
  var windowId = parseInt(argv[1] || '0', 10);
  var app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(pid);
  if (!app || app.isNil()) return JSON.stringify({ok: false, error: 'PROCESS_NOT_FOUND'});
  var previous = frontPid();
  var restore = previous === pid ? 0 : previous;
  for (var i = 0; i < 60; i++) {
    if (frontPid() === pid && (!windowId || onScreen(windowId))) {
      return JSON.stringify({ok: true, previous_pid: restore});
    }
    if (i % 20 === 0) {
      app.unhide;
      app.activateWithOptions($.NSApplicationActivateIgnoringOtherApps);
    }
    spin(0.1);
  }
  return JSON.stringify({ok: false, error: 'ACTIVATION_FAILED', previous_pid: restore});
}
"""

_JXA_RESTORE_FOCUS = """
ObjC.import('AppKit');
function run(argv) {
  var app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(parseInt(argv[0], 10));
  if (app && !app.isNil()) app.activateWithOptions($.NSApplicationActivateIgnoringOtherApps);
  $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.3));
  return JSON.stringify({ok: true});
}
"""

# Who covers a dialog: the owning app, the window layer and the overlapped part
# of the rectangle r, so the user can find the window. Never the window title.
_JXA_COVER_INFO = """
function coverInfo(item, r) {
  var b = item.objectForKey('kCGWindowBounds');
  var x = ObjC.unwrap(b.objectForKey('X')), y = ObjC.unwrap(b.objectForKey('Y'));
  var right = Math.min(x + ObjC.unwrap(b.objectForKey('Width')), r.x + r.w);
  var bottom = Math.min(y + ObjC.unwrap(b.objectForKey('Height')), r.y + r.h);
  var left = Math.max(x, r.x), top = Math.max(y, r.y);
  return {
    window_id: ObjC.unwrap(item.objectForKey('kCGWindowNumber')),
    owner: ObjC.unwrap(item.objectForKey('kCGWindowOwnerName')) || '',
    layer: ObjC.unwrap(item.objectForKey('kCGWindowLayer')),
    overlap: {x: left, y: top, width: Math.max(0, right - left), height: Math.max(0, bottom - top)}
  };
}
"""

_JXA_COVERED = (
    _JXA_COVER_INFO
    + """
ObjC.import('CoreGraphics');
function run(argv) {
  var target = parseInt(argv[0], 10);
  var r = {x: parseFloat(argv[1]), y: parseFloat(argv[2]), w: parseFloat(argv[3]), h: parseFloat(argv[4])};
  var list = ObjC.castRefToObject($.CGWindowListCopyWindowInfo($.kCGWindowListOptionOnScreenOnly, $.kCGNullWindowID));
  var covering = [];
  // The list runs front to back: every visible window before the target is in front of it.
  for (var i = 0; i < list.count; i++) {
    var item = list.objectAtIndex(i);
    var id = ObjC.unwrap(item.objectForKey('kCGWindowNumber'));
    if (id === target) return JSON.stringify({found: true, covering: covering});
    if (ObjC.unwrap(item.objectForKey('kCGWindowAlpha')) === 0) continue;
    var b = item.objectForKey('kCGWindowBounds');
    var x = ObjC.unwrap(b.objectForKey('X')), y = ObjC.unwrap(b.objectForKey('Y'));
    var w = ObjC.unwrap(b.objectForKey('Width')), h = ObjC.unwrap(b.objectForKey('Height'));
    if (x < r.x + r.w && r.x < x + w && y < r.y + r.h && r.y < y + h) covering.push(coverInfo(item, r));
  }
  return JSON.stringify({found: false, covering: covering});
}
"""
)

_JXA_OCR = """
ObjC.import('Foundation');
ObjC.import('AppKit');
ObjC.import('Vision');
function run(argv) {
  var path = argv[0];
  var image = $.NSBitmapImageRep.imageRepWithContentsOfFile(path);
  if (!image || image.isNil()) return JSON.stringify({error: 'IMAGE_UNREADABLE'});
  var handler = $.VNImageRequestHandler.alloc.initWithURLOptions($.NSURL.fileURLWithPath(path), $({}));
  var request = $.VNRecognizeTextRequest.alloc.init;
  request.recognitionLevel = 0;
  request.usesLanguageCorrection = false;
  var error = $();
  if (!handler.performRequestsError($([request]), error)) return JSON.stringify({error: 'OCR_FAILED'});
  var lines = [];
  for (var i = 0; i < request.results.count; i++) {
    var observation = request.results.objectAtIndex(i);
    var candidate = observation.topCandidates(1).objectAtIndex(0);
    var box = observation.boundingBox;
    lines.push({text: ObjC.unwrap(candidate.string), confidence: candidate.confidence,
                x: box.origin.x, y: box.origin.y, w: box.size.width, h: box.size.height});
  }
  return JSON.stringify({width: image.pixelsWide, height: image.pixelsHigh, lines: lines});
}
"""

_JXA_CLICK = (
    _JXA_COVER_INFO
    + """
ObjC.import('ApplicationServices');
ObjC.import('CoreGraphics');
function topmostAt(list, point) {
  for (var w = 0; w < list.count; w++) {
    var item = list.objectAtIndex(w);
    if (ObjC.unwrap(item.objectForKey('kCGWindowAlpha')) === 0) continue;
    var b = item.objectForKey('kCGWindowBounds');
    var x = ObjC.unwrap(b.objectForKey('X')), y = ObjC.unwrap(b.objectForKey('Y'));
    if (point.x >= x && point.x <= x + ObjC.unwrap(b.objectForKey('Width')) &&
        point.y >= y && point.y <= y + ObjC.unwrap(b.objectForKey('Height'))) {
      return item;
    }
  }
  return null;
}
function rectOf(list, windowId) {
  for (var w = 0; w < list.count; w++) {
    var item = list.objectAtIndex(w);
    if (ObjC.unwrap(item.objectForKey('kCGWindowNumber')) !== windowId) continue;
    var b = item.objectForKey('kCGWindowBounds');
    return {x: ObjC.unwrap(b.objectForKey('X')), y: ObjC.unwrap(b.objectForKey('Y')),
            w: ObjC.unwrap(b.objectForKey('Width')), h: ObjC.unwrap(b.objectForKey('Height'))};
  }
  return null;
}
function run(argv) {
  if (!$.AXIsProcessTrusted()) return JSON.stringify({ok: false, error: 'ACCESSIBILITY_PERMISSION_REQUIRED'});
  var point = {x: parseFloat(argv[0]), y: parseFloat(argv[1])};
  var expected = parseInt(argv[2], 10);
  var list = ObjC.castRefToObject($.CGWindowListCopyWindowInfo($.kCGWindowListOptionOnScreenOnly, $.kCGNullWindowID));
  var top = topmostAt(list, point);
  var hit = top ? ObjC.unwrap(top.objectForKey('kCGWindowNumber')) : 0;
  if (hit !== expected) {
    // Report the covered part of the target window, or the click point when it is not on screen.
    var r = rectOf(list, expected) || {x: point.x, y: point.y, w: 0, h: 0};
    return JSON.stringify({ok: false, error: 'DIALOG_NOT_FRONTMOST', topmost_window_id: hit,
                           covering: top ? [coverInfo(top, r)] : []});
  }
  var cursor = $.CGEventGetLocation($.CGEventCreate(null));
  [$.kCGEventMouseMoved, $.kCGEventLeftMouseDown, $.kCGEventLeftMouseUp].forEach(function (type) {
    $.CGEventPost($.kCGHIDEventTap, $.CGEventCreateMouseEvent(null, type, point, $.kCGMouseButtonLeft));
    delay(0.08);
  });
  delay(0.1);
  $.CGEventPost($.kCGHIDEventTap, $.CGEventCreateMouseEvent(null, $.kCGEventMouseMoved, cursor, $.kCGMouseButtonLeft));
  return JSON.stringify({ok: true});
}
"""
)


def _covered_error(
    covering: List[Dict[str, Any]], what: str, absent: str = "is not the top window", **context: Any
) -> DialogError:
    """Refuse a covered dialog, naming each covering window's app, layer and overlap (never its title)."""
    if not covering:
        return DialogError(
            "DIALOG_NOT_FRONTMOST",
            f"{what} {absent}",
            prompt="Nothing was clicked. Bring ZBrush to the current Space with nothing over the dialog, then retry.",
            covering_windows=[],
            **context,
        )
    parts = []
    for item in covering:
        box = item.get("overlap") or {}
        try:
            where = " over x={:g}, y={:g}, {:g}x{:g} pt".format(
                *(float(box[key]) for key in ("x", "y", "width", "height"))
            )
        except (KeyError, TypeError, ValueError):
            where = ""
        parts.append(f"a window of {item.get('owner') or 'an unnamed app'} (layer {item.get('layer')}){where}")
    owners = list(dict.fromkeys(str(item.get("owner") or "the unnamed app") for item in covering))
    windows = "its window" if len(covering) == 1 else "those windows"
    return DialogError(
        "DIALOG_NOT_FRONTMOST",
        f"{what} is covered by " + "; ".join(parts),
        prompt=(
            f"Nothing was clicked. Close {' and '.join(owners)}, or move {windows} off the dialog, then retry. "
            "Screenshot and screen-recording tools can keep an invisible window in front of every app."
        ),
        covering_windows=covering,
        **context,
    )


def _png_size(path: str) -> Optional[tuple]:
    with open(path, "rb") as handle:
        head = handle.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return struct.unpack(">II", head[16:24])


def _check_capture_matches(path: str, window: Dict[str, Any]) -> None:
    """Refuse a capture whose shape is not the window's: OCR boxes would map to the wrong place."""
    size = _png_size(path)
    if not size or not window.get("width") or not window.get("height"):
        return
    expected = float(window["width"]) / float(window["height"])
    actual = size[0] / float(size[1] or 1)
    if abs(actual - expected) > 0.05 * expected:
        raise DialogError(
            "CAPTURE_MISMATCH",
            f"The capture is {size[0]}x{size[1]} px but the window is {window['width']}x{window['height']} pt",
            prompt="Retry; if it persists, report the ZBrush version and the window list.",
        )


class MacOSDialogBackend:
    """Capture, read and click the ZBrush window through macOS system frameworks."""

    def __init__(self, timeout: float = 120.0) -> None:
        self._timeout = timeout
        self._front_depth = 0

    def _jxa(self, source: str, *args: Any) -> Dict[str, Any]:
        try:
            completed = subprocess.run(  # noqa: S603
                [_OSASCRIPT, "-l", "JavaScript", "-e", source, *[str(arg) for arg in args]],
                capture_output=True,
                text=True,
                timeout=self._timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DialogError("OSASCRIPT_FAILED", f"osascript did not complete: {exc}") from exc
        output = completed.stdout.strip()
        try:
            return json.loads(output)
        except ValueError as exc:
            detail = re.sub(r"\s+", " ", completed.stderr.strip())[:400]
            raise DialogError("OSASCRIPT_FAILED", f"osascript returned no JSON: {detail}") from exc

    def _windows(self, process_id: Optional[int]) -> List[Dict[str, Any]]:
        info = self._jxa(_JXA_WINDOWS, int(process_id or 0))
        if info.get("screen_locked"):
            raise DialogError(
                "SCREEN_LOCKED",
                "The macOS session is locked, so the ZBrush window cannot be captured or clicked",
                prompt="Unlock the Mac, then retry.",
            )
        return list(info.get("windows") or [])

    def find_window(self, process_id: Optional[int] = None) -> Dict[str, Any]:
        """Return a native ZBrush alert window when one exists, else the main window."""
        windows = self._windows(process_id)
        process_ids = sorted({int(w.get("process_id") or 0) for w in windows})
        if not process_id and len(process_ids) > 1:
            raise DialogError(
                "MULTIPLE_ZBRUSH_PROCESSES",
                f"{len(process_ids)} ZBrush processes have windows, so the dialog's owner is ambiguous",
                prompt="Pass process_id for the ZBrush this session controls.",
                process_ids=process_ids,
            )
        large = [w for w in windows if w.get("width", 0) >= _MIN_WINDOW_SIDE and w.get("height", 0) >= _MIN_WINDOW_SIDE]
        if not large:
            raise DialogError("ZBRUSH_WINDOW_NOT_FOUND", "No ZBrush main window was found", process_id=process_id)
        main = max(large, key=lambda window: window["width"] * window["height"])
        # NSAlert panels are small untitled windows; ZBrush's splash screen is titled.
        # A closed alert leaves the window list. A live one is not "onscreen" while ZBrush is
        # hidden or on another Space, so do not filter on visibility; the newest alert wins.
        alerts = [
            window
            for window in windows
            if window is not main
            and not window.get("title")
            and window.get("width", 0) >= _MIN_ALERT_SIDE
            and window.get("height", 0) >= _MIN_ALERT_SIDE
            and window["width"] * window["height"] < 0.25 * main["width"] * main["height"]
        ]
        if alerts:
            alert = max(alerts, key=lambda window: window.get("window_id", 0))
            return dict(alert, kind=_DIALOG_WINDOW)
        return dict(main, kind=_MAIN_WINDOW)

    def window_exists(self, window: Dict[str, Any]) -> bool:
        windows = self._windows(window.get("process_id"))
        return any(item.get("window_id") == window.get("window_id") for item in windows)

    @contextmanager
    def foreground(self, window: Dict[str, Any]) -> Iterator[None]:
        """Bring ZBrush forward once for a capture/click sequence, then give focus back.

        macOS hands out the last backing store of a window that is not on screen
        (behind other apps or on another Space): a frame from before the note
        opened. A click also needs the window on the current Space.
        """
        if self._front_depth:
            self._front_depth += 1
            try:
                yield
            finally:
                self._front_depth -= 1
            return
        activation = self._jxa(_JXA_ACTIVATE, int(window["process_id"]), int(window["window_id"]))
        previous = int(activation.get("previous_pid") or 0)
        failure: Optional[BaseException] = None
        try:
            if not activation.get("ok"):
                raise DialogError(
                    str(activation.get("error") or "ACTIVATION_FAILED"),
                    "ZBrush could not be brought to the front",
                    prompt="Keep the Mac unlocked and let the sidecar app control the computer, then retry.",
                )
            self._front_depth = 1
            time.sleep(0.5)  # let ZBrush redraw its canvas, including an open note
            yield
        except BaseException as exc:
            failure = exc
            raise
        finally:
            self._front_depth = 0
            if previous:
                try:
                    self._jxa(_JXA_RESTORE_FOCUS, previous)
                except DialogError:
                    if failure is None:
                        raise
                    # Keep the reason the operation stopped (such as a covered
                    # button); only record that the focus was not given back.
                    if isinstance(failure, DialogError):
                        failure.context["focus_restored"] = False

    def capture(self, window: Dict[str, Any], output_path: str) -> None:
        with self.foreground(window):
            self._screencapture(window, output_path)

    def _require_uncovered(self, window: Dict[str, Any]) -> None:
        """Refuse a message box that any window in front of it overlaps, even in part.

        Its capture is screen pixels: a window over the warning would hide it
        from OCR while the buttons stay visible, and the click guard only
        checks the click point.
        """
        bounds = [float(window[key]) for key in ("x", "y", "width", "height")]
        info = self._jxa(_JXA_COVERED, int(window["window_id"]), *bounds)
        if not info.get("found"):
            raise _covered_error([], "The ZBrush message box", "is not on screen, so its text cannot be read")
        covering = list(info.get("covering") or [])
        if covering:
            raise _covered_error(covering, "The ZBrush message box")

    def _screencapture(self, window: Dict[str, Any], output_path: str) -> None:
        if window.get("kind") == _DIALOG_WINDOW:
            self._require_uncovered(window)
            # A message box is a child of the main window, and "-l <id>" hands back the
            # whole main window. Capture its screen rectangle; ZBrush is in front here.
            region = ",".join(str(int(round(float(window[key])))) for key in ("x", "y", "width", "height"))
            command = [_SCREENCAPTURE, "-x", f"-R{region}", output_path]
        else:
            command = [_SCREENCAPTURE, "-x", "-o", f"-l{int(window['window_id'])}", output_path]
        try:
            completed = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)  # noqa: S603
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DialogError("CAPTURE_FAILED", f"screencapture did not complete: {exc}") from exc
        if not os.path.isfile(output_path) or os.path.getsize(output_path) == 0:
            raise DialogError(
                "CAPTURE_FAILED",
                f"screencapture could not capture the ZBrush window: {completed.stderr.strip()}",
                prompt="Grant Screen Recording to the app that runs the sidecar and keep the Mac unlocked.",
            )
        _check_capture_matches(output_path, window)

    def recognize_text(self, image_path: str) -> Dict[str, Any]:
        result = self._jxa(_JXA_OCR, image_path)
        if result.get("error"):
            raise DialogError(str(result["error"]), "macOS Vision could not read the ZBrush window")
        return result

    def click(self, window: Dict[str, Any], x: float, y: float) -> Dict[str, Any]:
        with self.foreground(window):
            result = self._jxa(_JXA_CLICK, x, y, int(window["window_id"]))
        if not result.get("ok"):
            code = str(result.get("error") or "CLICK_FAILED")
            if code == "DIALOG_NOT_FRONTMOST":
                raise _covered_error(
                    list(result.get("covering") or []),
                    "The ZBrush dialog",
                    "is not the top window at the click point",
                    topmost_window_id=result.get("topmost_window_id"),
                )
            prompts = {
                "ACCESSIBILITY_PERMISSION_REQUIRED": "Grant Accessibility to the app that runs the sidecar, then retry.",
            }
            raise DialogError(
                code,
                "The click was not posted to ZBrush",
                prompt=prompts.get(code),
                **{key: value for key, value in result.items() if key not in {"ok", "error"}},
            )
        return result
