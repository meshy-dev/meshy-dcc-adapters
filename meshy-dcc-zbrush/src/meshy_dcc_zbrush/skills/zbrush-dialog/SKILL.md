---
name: zbrush-dialog
description: >-
  Recovery skill — detect, read, and answer a blocking ZBrush note or popup
  dialog (OK, Cancel, Yes, No, or any labelled note button) so an automated
  workflow can continue. Use when ZBrush tool calls return ZBRUSH_BLOCKED,
  time out, or return ZBRUSH_TIMEOUT_STILL_RUNNING, or a script may have
  opened a confirmation note. Not for modelling, export, or general UI automation — use the typed
  ZBrush skills or the shared ui-control skill for those.
license: MIT
compatibility: "ZBrush 2026.1+; meshy-dcc-core 0.2.x, 0.3.x or 0.4.x; macOS, sidecar mode"
allowed-tools: Bash Read
metadata:
  meshy-dcc:
    dcc: zbrush
    layer: domain
    stage: recovery
    version: "1.0.0"
    tags: [zbrush, dialog, popup, note, modal, recovery]
    search-hint: "popup, dialog, note, modal, message box, OK, Cancel, Yes, No, blocked, frozen, timeout, click button"
    tools: tools.yaml
---

# zbrush-dialog

A ZBrush note or system message runs its own input loop on the ZBrush main
thread and holds the Python GIL. While it is open, every bridge call waits, so
these tools never send work to ZBrush. They run in the sidecar process:

1. `get_active_dialog` probes the socket bridge with a short timeout
   (`SocketBridge.probe()`). A `blocked` status means ZBrush cannot answer.
   Only then does the tool capture the ZBrush window and read its text with
   on-device OCR. It returns the `dialog_text`, `button_candidates`, and a
   screenshot path.
2. `click_dialog_button` re-reads the window, finds one exact label, posts one
   mouse click on its centre, then reports two facts separately:
   `dialog_closed` (the clicked dialog is gone; `null` when that cannot be
   seen, as after a forced click on a note in the main window) and
   `zbrush_answers` (the bridge answers again). `dismissed` is true only when
   both hold. It refuses to click when ZBrush is not blocked, unless
   `force=true`.

## Safe use

- ZBrush draws its own notes inside the main window (for example the OBJ
  n-gon import question), so the tool reads that window. Script message boxes
  (`message_ok_cancel` and friends) open in a small separate window; the tool
  reads those too, from screen pixels, so it refuses one that another window
  covers even in part (`DIALOG_NOT_FRONTMOST`).
- A system or third-party overlay that stays in front of every app, such as a
  screenshot or screen-recording tool, often with a window the user cannot
  see, makes reading and clicking a dialog under it fail with
  `DIALOG_NOT_FRONTMOST`. The error names the app, its window layer and the
  covered rectangle (`covering_windows`, never the window title). Ask the user
  to close that app, then retry.
- If a click closes the dialog but ZBrush still does not answer
  (`dialog_closed: true`, `zbrush_answers: false`), another dialog may have
  opened: call `get_active_dialog` again before anything else.
- Read the dialog first and choose the button from `button_candidates`.
  `dialog_kind` is `informational`, `question`, or
  `destructive_confirmation`. On a destructive note every button except
  Cancel needs `allow_destructive=true`; pass it only after the user approves.
- `dialog_text` holds every line in the note's font from its heading down to
  the lowest button row, including a warning in its own paragraph. Smaller
  text in that area is palette text showing through the note; it is listed in
  `other_labels`. Destructive wording in any of these lines, or in a button
  label, makes the note destructive. Text on the lowest button row or under
  it that is not a button is listed in `other_labels` too, but does not
  count: it is usually palette text outside the note.
- While ZBrush is blocked, call only the tools of this skill. After a click,
  call `get_active_dialog` again and use other ZBrush tools only once it
  reports that ZBrush is not blocked: they wait behind an open note.
- Every `click_dialog_button` result says whether a click went out:
  `click_sent: false` means nothing was clicked. If it fails with
  `click_sent: true` (the click was posted, then ZBrush stayed blocked
  (`DIALOG_STILL_BLOCKING`), the message box stayed open
  (`DIALOG_STILL_OPEN`), or giving the focus back or checking the result
  failed) or `click_sent: "unknown"` (osascript failed
  while posting it), do not click again: call `get_active_dialog` to see
  whether ZBrush is still blocked. `focus_restored: false` means the app
  that was in front did not get the focus back.
- A long native operation (for example a big remesh) also stops ping replies.
  Check the returned text: if no dialog text is visible, wait instead of
  clicking.
- A call that timed out still runs after the note is dismissed. Do not resend
  it; read the scene state first.
- Some notes have no title; use the visible message text to identify them.
- `output_dir` must be an existing directory (`OUTPUT_DIR_MISSING`
  otherwise). Without it, the screenshot is one rolling file in the system
  temp directory.

## English interface only

The destructive word list (undo, delete, remove, overwrite, replace, discard,
erase, lose/lost, clear, unsaved, save, reset, permanent, irreversible,
revert, quit, exit) and the Cancel exemption only recognise English text.
With ZBrush in another language a destructive note is not recognised, so
every button can be clicked without `allow_destructive`, and the local word
for Cancel is not exempt. Use the English interface, or treat every note as
destructive and ask the user before answering it.

## What the user sees

The capture and the click need ZBrush on screen (macOS hands out a stale frame
for a window that is not), so ZBrush briefly jumps to the front, for about a
second: when `get_active_dialog` finds ZBrush blocked (or `force_capture=true`)
and on every `click_dialog_button`. Afterwards the tools give the focus back
to the app that was in front. Only a click moves the mouse pointer: it goes
to the button and then back to where it was.
Tell the user before the first call so the window switch is not a surprise.

## Refusals

The click is refused, and nothing is clicked, when:

- the note is destructive and the button is not Cancel, without
  `allow_destructive=true` (`DESTRUCTIVE_CONFIRMATION`). This holds when OCR
  reads only one button;
- ZBrush answers the bridge, without `force=true` (`DIALOG_NOT_DETECTED`);
- no visible label matches `button_name` (`BUTTON_NOT_FOUND`) or more than one
  does (`AMBIGUOUS_BUTTON`), or no dialog text is visible
  (`DIALOG_TEXT_NOT_FOUND`);
- another window covers the button, or any part of a message box
  (`DIALOG_NOT_FRONTMOST`, with the covering app in `covering_windows`);
- `process_id` names a ZBrush other than the one this sidecar serves
  (`PROCESS_ID_MISMATCH`);
- the Mac is locked (`SCREEN_LOCKED`), or the capture does not have the
  window's shape (`CAPTURE_MISMATCH`);
- several ZBrush processes have windows and the session does not know which
  one it serves (`MULTIPLE_ZBRUSH_PROCESSES`; pass `process_id`).

Only windows whose owner is exactly `ZBrush`, in the process this sidecar
serves (or the given `process_id`), are read or clicked.

## Requirements

- Sidecar mode (the default). The tools return `SIDECAR_REQUIRED` inside
  ZBrush, because an open note blocks code there. For the same reason they
  declare `affinity: any`, unlike the other ZBrush tools: they never call
  `zbrush.commands`.
- macOS only. Other platforms return `UNSUPPORTED_PLATFORM`; use the shared
  `ui-control` skill to snapshot the ZBrush window and click the button there.
- One ZBrush per sidecar. The tools judge a dialog by this sidecar's bridge, so
  a `process_id` of another ZBrush instance is refused
  (`PROCESS_ID_MISMATCH`); use that instance's own sidecar.
- Not for dialogs shown while ZBrush starts, before its bridge listens (for
  example the notice after an abnormal exit). With
  `meshy-dcc start-instance`, the bridge starts the sidecar only once it
  listens, so there is no sidecar to call yet: close such a dialog by hand.
- Keep the Mac unlocked (`SCREEN_LOCKED`).

### macOS permissions (first use)

Grant two permissions in System Settings → Privacy & Security to the app that
runs the sidecar (the app that runs `meshy-dcc-zbrush`, for example the
terminal or the agent app), then restart that app:

- **Screen Recording**, for the capture. macOS may ask the first time a
  capture runs. Until it is granted, the capture fails with `CAPTURE_FAILED`
  (the prompt says to grant Screen Recording), or macOS returns an image
  without ZBrush's contents, so no dialog text is found.
- **Accessibility**, for the click. macOS does not ask for it: grant it by
  hand. Until it is granted, `click_dialog_button` returns
  `ACCESSIBILITY_PERMISSION_REQUIRED` before any mouse event is posted.
