"""Portable fail-closed regressions for the macOS dialog backend.

The JXA programs run only in a Node VM with fake CoreGraphics objects. These
tests exercise the shipped JavaScript policy, not native macOS behavior.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from meshy_dcc_zbrush import _dialogs

_NODE = shutil.which("node")

# A cold `node -e` boot on a fresh Windows runner can exceed the strict policy
# timeout below (V8 init, DLL paging, Defender real-time scan), while later
# spawns reuse warm caches and finish in well under a second. Boot the real
# harness once with a generous ceiling OUTSIDE any test's assertion window so
# every policy evaluation runs on a warm runtime and keeps the fail-closed
# bound. Splitting process startup from policy execution keeps the owner filter
# assertions intact and never skips/xfails a safety test.
_NODE_BOOT_TIMEOUT = 60
_JXA_TIMEOUT = 10
_WARMUP_SOURCE = "function run(argv) { return JSON.stringify({ok: true}); }"
_runtime_warmed = False
_HARNESS = r"""
const vm = require('node:vm');
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
function dictionary(values) {
  return {objectForKey: key => {
    const value = values[key];
    return value && typeof value === 'object' ? dictionary(value) : value;
  }};
}
const windows = input.windows.map(dictionary);
const posted = [];
const context = {
  ObjC: {import: () => {}, unwrap: x => x, castRefToObject: x => x},
  $: {
    CGWindowListCopyWindowInfo: () => ({count: windows.length, objectAtIndex: i => windows[i]}),
    CGSessionCopyCurrentDictionary: () => dictionary({CGSSessionScreenIsLocked: !!input.locked}),
    AXIsProcessTrusted: () => input.trusted !== false,
    CGEventGetLocation: () => input.cursor || ({x: 0, y: 0}),
    CGEventCreate: () => ({}),
    CGEventCreateMouseEvent: (unused, type, point) => ({type, point}),
    CGEventPost: (tap, event) => posted.push(event),
    kCGEventMouseMoved: 'move', kCGEventLeftMouseDown: 'down', kCGEventLeftMouseUp: 'up'
  },
  delay: () => {}, argv: input.argv, posted
};
const output = vm.runInNewContext(input.source + '\nJSON.stringify({result: JSON.parse(run(argv)), posted})', context);
process.stdout.write(output);
"""


def _line(text: str, x: int = 10, y: int = 10) -> dict:
    return {
        "text": text,
        "confidence": 1.0,
        "bounds": {"x": x, "y": y, "width": 100, "height": 20},
        "center": {"x": x + 50, "y": y + 10},
    }


def _window(window_id: int = 7, pid: int = 4321, owner: str = "ZBrush", layer: int = 0, alpha=1) -> dict:
    return {
        "kCGWindowNumber": window_id,
        "kCGWindowOwnerPID": pid,
        "kCGWindowOwnerName": owner,
        "kCGWindowLayer": layer,
        "kCGWindowAlpha": alpha,
        "kCGWindowName": "ZBrush",
        "kCGWindowIsOnscreen": True,
        "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 800, "Height": 600},
    }


def _warm_runtime() -> None:
    """Absorb the one-time Node/JXA mock cold start before any timed assertion.

    The first ``node -e`` process on Windows can spend >10s in V8 startup,
    DLL paging and Defender scanning; subsequent spawns reuse warm caches and
    finish in well under a second. Warming here uses a generous ceiling that
    is not part of any test's policy timeout, so a hung JXA policy still fails
    closed under ``_JXA_TIMEOUT`` and no owner filter assertion is relaxed.
    """
    global _runtime_warmed
    if _runtime_warmed or _NODE is None:
        return
    warm = subprocess.run(
        [_NODE, "-e", _HARNESS],
        input=json.dumps({"source": _WARMUP_SOURCE, "windows": [], "argv": []}),
        capture_output=True,
        text=True,
        check=True,
        timeout=_NODE_BOOT_TIMEOUT,
    )
    envelope = json.loads(warm.stdout)
    if not envelope.get("result", {}).get("ok"):
        raise RuntimeError("JXA mock harness warmup did not return a usable envelope")
    _runtime_warmed = True


def _jxa(source: str, windows: list, *argv, **extra) -> dict:
    _warm_runtime()
    result = subprocess.run(
        [_NODE, "-e", _HARNESS],
        input=json.dumps({"source": source, "windows": windows, "argv": list(map(str, argv)), **extra}),
        capture_output=True,
        text=True,
        check=True,
        timeout=_JXA_TIMEOUT,
    )
    return json.loads(result.stdout)


class DialogConfirmationTests(unittest.TestCase):
    def test_ci_requires_the_jxa_policy_test_runtime(self):
        if os.environ.get("CI"):
            self.assertIsNotNone(_NODE, "CI must provide Node; JXA safety coverage must not silently skip")

    def observed(self, message="Delete SubTool. This cannot be undone.", labels=("OK",)):
        dialog = _dialogs._dialog_result([_line(message)], [_line(label, y=100) for label in labels], [])
        return {"dialog": dialog, "screenshot_path": "synthetic.png"}

    def test_single_recognized_button_keeps_destructive_message_guard(self):
        observed = self.observed()
        self.assertTrue(observed["dialog"]["destructive"])
        with self.assertRaises(_dialogs.DialogError) as raised:
            _dialogs._choose_button(observed, "OK", "exact", False, "blocked")
        self.assertEqual(raised.exception.code, "DESTRUCTIVE_CONFIRMATION")

    def test_low_confidence_cancel_does_not_make_remaining_ok_safe(self):
        message = _line("Delete SubTool. This cannot be undone.", y=100)
        message["bounds"]["width"] = 400
        cancel, ok = _line("Cancel", y=160), _line("OK", x=160, y=160)
        cancel["confidence"] = 0.59
        dialog = _dialogs.locate_dialog([message, cancel, ok])
        self.assertEqual([button["text"] for button in dialog["buttons"]], ["OK"])
        with self.assertRaises(_dialogs.DialogError) as raised:
            _dialogs._choose_button({"dialog": dialog}, "OK", "exact", False, "blocked")
        self.assertEqual(raised.exception.code, "DESTRUCTIVE_CONFIRMATION")

    def test_dedicated_window_single_button_preserves_destructive_guard(self):
        dialog = _dialogs.locate_window_dialog(
            [_line("Delete SubTool. This cannot be undone.", y=100), _line("OK", y=160)]
        )
        self.assertEqual([button["text"] for button in dialog["buttons"]], ["OK"])
        with self.assertRaises(_dialogs.DialogError) as raised:
            _dialogs._choose_button({"dialog": dialog}, "OK", "exact", False, "blocked")
        self.assertEqual(raised.exception.code, "DESTRUCTIVE_CONFIRMATION")

    def test_single_button_refusal_never_reaches_backend_click(self):
        class Bridge:
            def probe(self, timeout):
                return {"status": "blocked"}

        class Backend:
            def find_window(self, pid):
                return {"window_id": 7, "process_id": 4321}

            def click(self, *args):
                raise AssertionError("a refused destructive answer reached click")

        with patch.object(_dialogs, "_observe", return_value=self.observed()):
            with self.assertRaises(_dialogs.DialogError) as raised:
                _dialogs.click_dialog_button(Bridge(), "OK", backend=Backend(), settle_seconds=0)
        self.assertEqual(raised.exception.code, "DESTRUCTIVE_CONFIRMATION")

    def test_explicit_destructive_confirmation_remains_available(self):
        target, dialog = _dialogs._choose_button(self.observed(), "OK", "exact", True, "blocked")
        self.assertEqual(target["text"], "OK")
        self.assertTrue(dialog["destructive"])

    def test_cancel_remains_safe_on_destructive_note(self):
        target, dialog = _dialogs._choose_button(self.observed(labels=("Cancel",)), "Cancel", "exact", False, "blocked")
        self.assertEqual(target["text"], "Cancel")
        self.assertTrue(dialog["destructive"])

    def test_informational_single_button_is_unchanged(self):
        observed = self.observed(message="Import complete.")
        target, dialog = _dialogs._choose_button(observed, "OK", "exact", False, "blocked")
        self.assertEqual(target["text"], "OK")
        self.assertFalse(dialog["destructive"])


@unittest.skipUnless(_NODE, "Node is required for the isolated JXA policy mocks")
class DialogJxaSafetyTests(unittest.TestCase):
    def test_explicit_pid_does_not_admit_other_application(self):
        output = _jxa(_dialogs._JXA_WINDOWS, [_window(owner="OtherApp")], 4321)
        self.assertEqual(output["result"]["windows"], [])
        self.assertEqual(output["posted"], [])

    def test_explicit_pid_and_zbrush_owner_must_both_match(self):
        output = _jxa(_dialogs._JXA_WINDOWS, [_window(pid=9999), _window(), _window(owner="OtherApp")], 4321)
        self.assertEqual([w["window_id"] for w in output["result"]["windows"]], [7])
        self.assertEqual(len(output["result"]["windows"]), 1)

    def test_automatic_selection_still_rejects_other_owner(self):
        output = _jxa(_dialogs._JXA_WINDOWS, [_window(owner="OtherApp")], 0)
        self.assertEqual(output["result"]["windows"], [])

    def test_floating_window_occlusion_refuses_without_posting_events(self):
        for layer in (0, 3, 25):
            with self.subTest(layer=layer):
                output = _jxa(_dialogs._JXA_CLICK, [_window(99, owner="OtherApp", layer=layer), _window()], 100, 100, 7)
                self.assertEqual(output["result"].get("error"), "DIALOG_NOT_FRONTMOST")
                self.assertEqual(output["result"]["topmost_window_id"], 99)
                # The app, layer and the covered part of the target; never the title.
                self.assertEqual(
                    output["result"]["covering"],
                    [
                        {
                            "window_id": 99,
                            "owner": "OtherApp",
                            "layer": layer,
                            "overlap": {"x": 0, "y": 0, "width": 800, "height": 600},
                        }
                    ],
                )
                self.assertEqual(output["posted"], [])

    def test_transparent_window_does_not_block_visible_target(self):
        output = _jxa(_dialogs._JXA_CLICK, [_window(99, layer=3, alpha=0), _window()], 100, 100, 7)
        self.assertTrue(output["result"]["ok"])
        self.assertEqual([event["type"] for event in output["posted"]], ["move", "down", "up", "move"])

    def test_nonoverlapping_floating_window_does_not_block_target(self):
        overlay = _window(99, layer=3)
        overlay["kCGWindowBounds"]["X"] = 900
        output = _jxa(_dialogs._JXA_CLICK, [overlay, _window()], 100, 100, 7)
        self.assertTrue(output["result"]["ok"])
        self.assertEqual(len(output["posted"]), 4)

    def test_window_behind_target_does_not_block_target(self):
        output = _jxa(_dialogs._JXA_CLICK, [_window(), _window(99, layer=3)], 100, 100, 7)
        self.assertTrue(output["result"]["ok"])
        self.assertEqual(len(output["posted"]), 4)

    def test_same_application_floating_window_still_blocks_click(self):
        output = _jxa(_dialogs._JXA_CLICK, [_window(99, layer=3), _window()], 100, 100, 7)
        self.assertEqual(output["result"].get("error"), "DIALOG_NOT_FRONTMOST")
        self.assertEqual(output["posted"], [])

    def test_unoccluded_target_preserves_click_event_sequence(self):
        output = _jxa(_dialogs._JXA_CLICK, [_window()], 100, 100, 7)
        self.assertTrue(output["result"]["ok"])
        self.assertEqual([event["type"] for event in output["posted"]], ["move", "down", "up", "move"])

    def test_missing_target_refuses_without_posting_events(self):
        output = _jxa(_dialogs._JXA_CLICK, [], 100, 100, 7)
        self.assertEqual(output["result"].get("error"), "DIALOG_NOT_FRONTMOST")
        self.assertEqual(output["posted"], [])

    def _alert_and_cover(self, cover_bounds, *, alpha=1, cover_in_front=True):
        alert = _window(7)
        alert["kCGWindowBounds"] = {"X": 100, "Y": 100, "Width": 260, "Height": 143}
        cover = _window(99, owner="OtherApp", layer=3, alpha=alpha)
        cover["kCGWindowBounds"] = cover_bounds
        return [cover, alert] if cover_in_front else [alert, cover]

    def test_a_window_over_the_warning_refuses_although_the_buttons_are_clear(self):
        # The cover hides the warning line; OK at (130, 220) and Cancel at
        # (300, 220) stay clear, so the click-point check alone would let
        # either click through.
        windows = self._alert_and_cover({"X": 100, "Y": 110, "Width": 260, "Height": 40})
        for x in (130, 300):
            with self.subTest(x=x):
                click = _jxa(_dialogs._JXA_CLICK, windows, x, 220, 7)
                self.assertTrue(click["result"]["ok"])
        covered = _jxa(_dialogs._JXA_COVERED, windows, 7, 100, 100, 260, 143)
        overlap = {"x": 100, "y": 110, "width": 260, "height": 40}
        self.assertEqual(
            covered["result"],
            {"found": True, "covering": [{"window_id": 99, "owner": "OtherApp", "layer": 3, "overlap": overlap}]},
        )
        self.assertEqual(covered["posted"], [])

    def test_cover_check_names_an_invisible_full_screen_overlay(self):
        # A screenshot tool can keep a full-screen window at layer 24 in front of
        # every app; the refusal must name it so the user can close it.
        cover = _window(117226, owner="Screenshot", layer=24)
        cover["kCGWindowName"] = "private title"
        cover["kCGWindowBounds"] = {"X": 0, "Y": 0, "Width": 1800, "Height": 1169}
        alert = _window(7)
        alert["kCGWindowBounds"] = {"X": 770, "Y": 480, "Width": 260, "Height": 143}
        covered = _jxa(_dialogs._JXA_COVERED, [cover, alert], 7, 770, 480, 260, 143)
        self.assertEqual(
            covered["result"]["covering"],
            [
                {
                    "window_id": 117226,
                    "owner": "Screenshot",
                    "layer": 24,
                    "overlap": {"x": 770, "y": 480, "width": 260, "height": 143},
                }
            ],
        )
        self.assertNotIn("private title", json.dumps(covered["result"]))

    def test_cover_check_ignores_clear_windows_behind_or_beside_the_box(self):
        cases = {
            "transparent": self._alert_and_cover({"X": 100, "Y": 110, "Width": 260, "Height": 40}, alpha=0),
            "behind": self._alert_and_cover({"X": 100, "Y": 110, "Width": 260, "Height": 40}, cover_in_front=False),
            "beside": self._alert_and_cover({"X": 360, "Y": 100, "Width": 100, "Height": 143}),
        }
        for label, windows in cases.items():
            with self.subTest(case=label):
                covered = _jxa(_dialogs._JXA_COVERED, windows, 7, 100, 100, 260, 143)
                self.assertEqual(covered["result"], {"found": True, "covering": []})

    def test_cover_check_reports_a_box_that_is_not_on_screen(self):
        covered = _jxa(_dialogs._JXA_COVERED, [_window(5)], 7, 100, 100, 260, 143)
        self.assertEqual(covered["result"]["found"], False)

    def test_owner_name_must_equal_zbrush_exactly(self):
        for owner in ("ZBrush Helper", "Fake ZBrush", "zbrush", "ZBrush ", "ZBrushCore"):
            with self.subTest(owner=owner):
                output = _jxa(_dialogs._JXA_WINDOWS, [_window(owner=owner)], 4321)
                self.assertEqual(output["result"]["windows"], [])
        output = _jxa(_dialogs._JXA_WINDOWS, [_window(owner="ZBrush")], 4321)
        self.assertEqual([w["owner"] for w in output["result"]["windows"]], ["ZBrush"])

    def test_locked_session_is_reported(self):
        output = _jxa(_dialogs._JXA_WINDOWS, [_window()], 4321, locked=True)
        self.assertIs(output["result"]["screen_locked"], True)

    def test_missing_accessibility_refuses_without_posting_events(self):
        output = _jxa(_dialogs._JXA_CLICK, [_window()], 100, 100, 7, trusted=False)
        self.assertEqual(output["result"].get("error"), "ACCESSIBILITY_PERMISSION_REQUIRED")
        self.assertEqual(output["posted"], [])

    def test_click_puts_the_pointer_back_where_it_was(self):
        output = _jxa(_dialogs._JXA_CLICK, [_window()], 100, 100, 7, cursor={"x": 5, "y": 6})
        self.assertTrue(output["result"]["ok"])
        self.assertEqual([event["point"] for event in output["posted"][:3]], [{"x": 100, "y": 100}] * 3)
        self.assertEqual(output["posted"][-1], {"type": "move", "point": {"x": 5, "y": 6}})


def _png(path: str, width: int, height: int) -> None:
    with open(path, "wb") as handle:
        handle.write(b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", width, height))


_MAIN = {"window_id": 1, "process_id": 4321, "owner": "ZBrush", "title": "ZBrush 2026.2.1", "onscreen": True}
_MAIN.update(x=0, y=0, width=1708, height=1006)
_ALERT = {"window_id": 9, "process_id": 4321, "owner": "ZBrush", "title": "", "onscreen": True}
_ALERT.update(x=734, y=234, width=260, height=143)


def _alert_ocr(message: str, labels: tuple) -> dict:
    def obs(text: str, x: float, y: float, w: float, h: float) -> dict:
        return {"text": text, "confidence": 1.0, "x": x / 260, "y": 1 - (y + h) / 143, "w": w / 260, "h": h / 143}

    lines = [obs(message, 20, 40, 220, 12)]
    lines += [obs(label, 40 + 110 * index, 100, 60, 14) for index, label in enumerate(labels)]
    return {"lines": lines}


class _Bridge:
    def __init__(self, *states):
        self.states = list(states)

    def probe(self, timeout):
        return {"status": self.states.pop(0) if len(self.states) > 1 else self.states[0]}


class MacOSBackendGuardTests(unittest.TestCase):
    """Drive MacOSDialogBackend with osascript and screencapture replaced."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.backend = _dialogs.MacOSDialogBackend()
        self.jxa_calls = []
        self.commands = []
        self.ocr = _alert_ocr("Delete SubTool. This cannot be undone.", ("OK", "Cancel"))
        self.capture_size = (520, 286)
        self.windows = {"screen_locked": False, "windows": [_MAIN, _ALERT]}
        self.covered = {"found": True, "covering": []}
        # What the click does to the window list: by default the message box closes.
        self.after_click = [_MAIN]
        names = {
            _dialogs._JXA_WINDOWS: "windows",
            _dialogs._JXA_ACTIVATE: "activate",
            _dialogs._JXA_RESTORE_FOCUS: "restore_focus",
            _dialogs._JXA_COVERED: "covered",
            _dialogs._JXA_OCR: "ocr",
            _dialogs._JXA_CLICK: "click",
        }

        def fake_jxa(source, *args):
            name = names[source]
            self.jxa_calls.append((name, args))
            if name == "click":
                self.windows = dict(self.windows, windows=list(self.after_click))
            return {
                "windows": self.windows,
                "activate": {"ok": True, "previous_pid": 111},
                "restore_focus": {"ok": True},
                "covered": self.covered,
                "ocr": self.ocr,
                "click": {"ok": True},
            }[name]

        def fake_run(command, **kwargs):
            self.commands.append((command, kwargs))
            if self.capture_size:
                _png(command[-1], *self.capture_size)
            return subprocess.CompletedProcess(command, 0, "", "")

        for patcher in (
            patch.object(self.backend, "_jxa", side_effect=fake_jxa),
            patch.object(_dialogs.subprocess, "run", side_effect=fake_run),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def calls(self, name):
        return [args for called, args in self.jxa_calls if called == name]

    def click(self, button, *states, **kwargs):
        return _dialogs.click_dialog_button(
            _Bridge(*(states or ("blocked", "ready"))),
            button,
            backend=self.backend,
            output_dir=self.tmp.name,
            settle_seconds=0,
            **kwargs,
        )

    def test_click_restores_the_previous_front_app_once_after_the_click(self):
        self.ocr = _alert_ocr("Remesh finished. Keep the new mesh?", ("OK", "Cancel"))
        result = self.click("OK")
        self.assertTrue(result["dismissed"])
        order = [name for name, _args in self.jxa_calls if name != "windows"]
        # The cover check runs before the capture.
        self.assertEqual(order, ["activate", "covered", "ocr", "click", "restore_focus"])
        self.assertEqual(self.calls("restore_focus"), [(111,)])
        self.assertEqual(self.calls("click")[0][2], 9)

    def test_refused_destructive_answer_posts_no_click_and_still_restores_focus(self):
        with self.assertRaises(_dialogs.DialogError) as raised:
            self.click("OK")
        self.assertEqual(raised.exception.code, "DESTRUCTIVE_CONFIRMATION")
        self.assertEqual(self.calls("click"), [])
        self.assertEqual(self.calls("restore_focus"), [(111,)])

    def test_explicitly_allowed_destructive_answer_is_clicked(self):
        result = self.click("OK", allow_destructive=True)
        self.assertEqual(result["button"], "OK")
        self.assertEqual(len(self.calls("click")), 1)

    def test_locked_session_refuses_before_any_capture(self):
        self.windows = {"screen_locked": True, "windows": [_MAIN, _ALERT]}
        with self.assertRaises(_dialogs.DialogError) as raised:
            self.click("Cancel")
        self.assertEqual(raised.exception.code, "SCREEN_LOCKED")
        self.assertEqual(self.commands, [])
        self.assertEqual(self.calls("activate"), [])
        self.assertEqual(self.calls("click"), [])

    def test_capture_with_the_wrong_shape_is_refused_before_ocr_and_click(self):
        self.capture_size = (520, 520)
        with self.assertRaises(_dialogs.DialogError) as raised:
            self.click("Cancel")
        self.assertEqual(raised.exception.code, "CAPTURE_MISMATCH")
        self.assertEqual(self.calls("ocr"), [])
        self.assertEqual(self.calls("click"), [])
        self.assertEqual(self.calls("restore_focus"), [(111,)])

    def test_missing_capture_reports_screen_recording(self):
        self.capture_size = None
        with self.assertRaises(_dialogs.DialogError) as raised:
            self.click("Cancel")
        self.assertEqual(raised.exception.code, "CAPTURE_FAILED")
        self.assertIn("Screen Recording", raised.exception.prompt)
        self.assertEqual(self.calls("click"), [])

    def test_unknown_and_ambiguous_labels_are_refused(self):
        with self.assertRaises(_dialogs.DialogError) as raised:
            self.click("Delete All")
        self.assertEqual(raised.exception.code, "BUTTON_NOT_FOUND")
        self.ocr = _alert_ocr("Remesh finished. Keep the new mesh?", ("Keep Mesh", "Keep Both"))
        with self.assertRaises(_dialogs.DialogError) as raised:
            self.click("Keep", match="contains")
        self.assertEqual(raised.exception.code, "AMBIGUOUS_BUTTON")
        self.assertEqual(self.calls("click"), [])

    def test_ready_bridge_refuses_unless_forced(self):
        self.ocr = _alert_ocr("Remesh finished. Keep the new mesh?", ("OK", "Cancel"))
        for state in ("ready", "busy"):
            with self.assertRaises(_dialogs.DialogError) as raised:
                self.click("OK", state)
            self.assertEqual(raised.exception.code, "DIALOG_NOT_DETECTED")
        self.assertEqual(self.jxa_calls, [])
        result = self.click("OK", "ready", force=True)
        self.assertEqual(result["bridge_state_before"], "ready")
        self.assertEqual(len(self.calls("click")), 1)
        # A forced click on a message box still checks that box.
        self.assertIs(result["dialog_closed"], True)
        self.assertEqual(len(self.calls("windows")), 2)

    def test_missing_accessibility_is_a_typed_refusal(self):
        self.ocr = _alert_ocr("Remesh finished. Keep the new mesh?", ("OK", "Cancel"))
        original = self.backend._jxa.side_effect

        def no_accessibility(source, *args):
            result = original(source, *args)
            return (
                {"ok": False, "error": "ACCESSIBILITY_PERMISSION_REQUIRED"} if source is _dialogs._JXA_CLICK else result
            )

        self.backend._jxa.side_effect = no_accessibility
        with self.assertRaises(_dialogs.DialogError) as raised:
            self.click("OK")
        self.assertEqual(raised.exception.code, "ACCESSIBILITY_PERMISSION_REQUIRED")
        self.assertIn("Accessibility", raised.exception.prompt)
        self.assertEqual(self.calls("restore_focus"), [(111,)])

    def test_failed_focus_restore_after_the_click_reports_click_sent(self):
        self.ocr = _alert_ocr("Remesh finished. Keep the new mesh?", ("OK", "Cancel"))
        original = self.backend._jxa.side_effect

        def restore_fails(source, *args):
            result = original(source, *args)
            if source is _dialogs._JXA_RESTORE_FOCUS:
                raise _dialogs.DialogError("OSASCRIPT_FAILED", "osascript did not complete")
            return result

        self.backend._jxa.side_effect = restore_fails
        with self.assertRaises(_dialogs.DialogError) as raised:
            self.click("OK")
        self.assertEqual(raised.exception.code, "OSASCRIPT_FAILED")
        self.assertIs(raised.exception.context["click_sent"], True)
        self.assertEqual(raised.exception.context["button"], "OK")
        self.assertIn("do not click again", raised.exception.prompt)
        self.assertEqual(len(self.calls("click")), 1)

    def test_refused_click_keeps_its_reason_when_giving_focus_back_also_fails(self):
        self.ocr = _alert_ocr("Remesh finished. Keep the new mesh?", ("OK", "Cancel"))
        self.after_click = [_MAIN, _ALERT]  # a refused click leaves the box open
        original = self.backend._jxa.side_effect
        for refusal in ("DIALOG_NOT_FRONTMOST", "ACCESSIBILITY_PERMISSION_REQUIRED"):
            with self.subTest(refusal=refusal):

                def refused_then_restore_fails(source, *args, refusal=refusal):
                    result = original(source, *args)
                    if source is _dialogs._JXA_CLICK:
                        return {"ok": False, "error": refusal}
                    if source is _dialogs._JXA_RESTORE_FOCUS:
                        raise _dialogs.DialogError("OSASCRIPT_FAILED", "osascript did not complete")
                    return result

                self.backend._jxa.side_effect = refused_then_restore_fails
                with self.assertRaises(_dialogs.DialogError) as raised:
                    self.click("OK")
                self.assertEqual(raised.exception.code, refusal)
                self.assertIs(raised.exception.context["click_sent"], False)
                self.assertIs(raised.exception.context["focus_restored"], False)

    def test_failed_window_check_after_the_click_reports_click_sent(self):
        self.ocr = _alert_ocr("Remesh finished. Keep the new mesh?", ("OK", "Cancel"))
        original = self.backend._jxa.side_effect

        def second_window_lookup_fails(source, *args):
            if source is _dialogs._JXA_WINDOWS and self.calls("windows"):
                self.jxa_calls.append(("windows", args))
                raise _dialogs.DialogError("OSASCRIPT_FAILED", "osascript did not complete")
            return original(source, *args)

        self.backend._jxa.side_effect = second_window_lookup_fails
        with self.assertRaises(_dialogs.DialogError) as raised:
            self.click("OK", "blocked", "blocked")
        self.assertEqual(raised.exception.code, "OSASCRIPT_FAILED")
        self.assertIs(raised.exception.context["click_sent"], True)
        self.assertEqual(len(self.calls("click")), 1)
        self.assertEqual(self.calls("restore_focus"), [(111,)])
        self.assertEqual(len(self.calls("windows")), 2)

    def test_a_covered_message_box_is_refused_before_capture(self):
        # What OCR would read with the warning hidden: a plain question.
        self.ocr = _alert_ocr("Are you sure you want to continue?", ("OK", "Cancel"))
        screenshot = {
            "window_id": 117226,
            "owner": "Screenshot",
            "layer": 24,
            "overlap": {"x": 734, "y": 234, "width": 260, "height": 223},
        }
        for covered in ({"found": True, "covering": [screenshot]}, {"found": False, "covering": []}):
            with self.subTest(covered=covered):
                self.covered = covered
                self.jxa_calls.clear()
                with self.assertRaises(_dialogs.DialogError) as raised:
                    self.click("OK")
                self.assertEqual(raised.exception.code, "DIALOG_NOT_FRONTMOST")
                self.assertEqual(
                    raised.exception.context["covering_windows"], covered["covering"] if covered["found"] else []
                )
                if covered["found"]:
                    self.assertIn(
                        "a window of Screenshot (layer 24) over x=734, y=234, 260x223 pt", raised.exception.message
                    )
                    self.assertIn("Close Screenshot", raised.exception.prompt)
                else:
                    self.assertIn("not on screen", raised.exception.message)
                self.assertEqual(self.commands, [])
                self.assertEqual(self.calls("ocr"), [])
                self.assertEqual(self.calls("click"), [])
                self.assertEqual(self.calls("restore_focus"), [(111,)])
                with self.assertRaises(_dialogs.DialogError) as raised:
                    _dialogs.get_active_dialog(_Bridge("blocked"), backend=self.backend, output_dir=self.tmp.name)
                self.assertEqual(raised.exception.code, "DIALOG_NOT_FRONTMOST")
                self.assertEqual(self.commands, [])

    def test_a_covered_click_point_names_the_covering_app(self):
        self.ocr = _alert_ocr("Remesh finished. Keep the new mesh?", ("OK", "Cancel"))
        self.covered = {"found": True, "covering": []}
        cover = {
            "window_id": 55,
            "owner": "Recorder",
            "layer": 25,
            "overlap": {"x": 734, "y": 400, "width": 260, "height": 57},
        }
        original = self.backend._jxa.side_effect

        def click_refused(source, *args):
            result = original(source, *args)
            if source is _dialogs._JXA_CLICK:
                return {"ok": False, "error": "DIALOG_NOT_FRONTMOST", "topmost_window_id": 55, "covering": [cover]}
            return result

        self.backend._jxa.side_effect = click_refused
        with self.assertRaises(_dialogs.DialogError) as raised:
            self.click("OK")
        self.assertEqual(raised.exception.code, "DIALOG_NOT_FRONTMOST")
        self.assertIn("a window of Recorder (layer 25)", raised.exception.message)
        self.assertIn("Close Recorder", raised.exception.prompt)
        self.assertEqual(raised.exception.context["covering_windows"], [cover])
        self.assertEqual(raised.exception.context["topmost_window_id"], 55)
        self.assertIs(raised.exception.context["click_sent"], False)

    def test_a_second_message_box_after_the_click_is_not_reported_as_recovery(self):
        self.ocr = _alert_ocr("Remesh finished. Keep the new mesh?", ("OK", "Cancel"))
        self.after_click = [_MAIN, dict(_ALERT, window_id=10)]
        result = self.click("OK", "blocked", "blocked")
        self.assertIs(result["dialog_closed"], True)
        self.assertIs(result["zbrush_answers"], False)
        self.assertIs(result["dismissed"], False)
        self.assertEqual(result["bridge_state_after"], "blocked")

    def test_a_forced_click_that_leaves_the_box_open_is_reported(self):
        self.ocr = _alert_ocr("Remesh finished. Keep the new mesh?", ("OK", "Cancel"))
        self.after_click = [_MAIN, _ALERT]
        with self.assertRaises(_dialogs.DialogError) as raised:
            self.click("OK", "ready", force=True)
        self.assertEqual(raised.exception.code, "DIALOG_STILL_OPEN")
        self.assertIs(raised.exception.context["dialog_closed"], False)
        self.assertIs(raised.exception.context["zbrush_answers"], True)
        self.assertIs(raised.exception.context["click_sent"], True)

    def test_capture_runs_screencapture_by_absolute_path_without_a_shell(self):
        self.ocr = _alert_ocr("Remesh finished. Keep the new mesh?", ("OK", "Cancel"))
        self.click("OK")
        ((command, kwargs),) = self.commands
        self.assertIsInstance(command, list)
        self.assertEqual(command[0], "/usr/sbin/screencapture")
        self.assertNotIn("shell", kwargs)


class SubprocessBoundaryTests(unittest.TestCase):
    def test_osascript_runs_by_absolute_path_without_a_shell(self):
        seen = []

        def fake_run(command, **kwargs):
            seen.append((command, kwargs))
            return subprocess.CompletedProcess(command, 0, json.dumps({"windows": []}), "")

        with patch.object(_dialogs.subprocess, "run", side_effect=fake_run):
            _dialogs.MacOSDialogBackend()._windows(4321)
        ((command, kwargs),) = seen
        self.assertIsInstance(command, list)
        self.assertEqual(command[:3], ["/usr/bin/osascript", "-l", "JavaScript"])
        self.assertNotIn("shell", kwargs)

    def test_dialog_code_has_no_network_shell_or_dynamic_code(self):
        root = os.path.dirname(_dialogs.__file__)
        scripts = os.path.join(root, "skills", "zbrush-dialog", "scripts")
        paths = [_dialogs.__file__] + [
            os.path.join(scripts, name) for name in sorted(os.listdir(scripts)) if name.endswith(".py")
        ]
        self.assertEqual(len(paths), 3)
        for path in paths:
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), path)
            imported = {
                alias.name.split(".")[0]
                for node in ast.walk(tree)
                if isinstance(node, ast.Import)
                for alias in node.names
            }
            imported |= {
                (node.module or "").split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
            }
            self.assertFalse(imported & {"socket", "urllib", "http", "requests", "ssl", "ftplib"}, path)
            calls = {
                node.func.id
                for node in ast.walk(tree)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            }
            self.assertFalse(calls & {"eval", "exec", "compile", "__import__"}, path)
            for node in ast.walk(tree):
                if isinstance(node, ast.keyword):
                    self.assertNotEqual(node.arg, "shell", path)
        self.assertTrue(os.path.isabs(_dialogs._OSASCRIPT) and os.path.isabs(_dialogs._SCREENCAPTURE))


if __name__ == "__main__":
    unittest.main()
