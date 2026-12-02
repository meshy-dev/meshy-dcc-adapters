"""Click one labelled button on the modal ZBrush note and verify it closed."""

from __future__ import annotations

from typing import Any, Optional

from meshy_dcc_core.skill import skill_entry

from meshy_dcc_zbrush.api import with_zbrush, zb_error, zb_success


@skill_entry
@with_zbrush
def click_dialog_button(
    button_name: str = "",
    match: str = "exact",
    force: bool = False,
    allow_destructive: bool = False,
    process_id: Optional[int] = None,
    output_dir: Optional[str] = None,
    probe_timeout_secs: float = 3.0,
    **kwargs: Any,
) -> dict:
    from meshy_dcc_zbrush import _dialogs  # noqa: PLC0415

    try:
        target = _dialogs.target_process_id(process_id)
        result = _dialogs.click_dialog_button(
            _dialogs.sidecar_bridge(),
            str(button_name or ""),
            process_id=target,
            match=str(match or "exact"),
            force=bool(force),
            allow_destructive=bool(allow_destructive),
            output_dir=output_dir,
            probe_timeout=float(probe_timeout_secs),
        )
    except _dialogs.DialogError as exc:
        exc.context.setdefault("click_sent", False)
        return zb_error(exc.message, exc.code, prompt=exc.prompt, **exc.context)
    message, prompt = _outcome(result)
    return zb_success(message, prompt=prompt, **result)


def _outcome(result: dict) -> tuple:
    """Describe what the click is known to have done: the dialog and the bridge are separate facts."""
    button = repr(result["button"])
    if result["dialog_closed"] and result["zbrush_answers"]:
        return (
            f"Clicked {button}; the dialog closed and ZBrush answers again",
            "Call zbrush_dialog__get_active_dialog to confirm ZBrush is free before any other ZBrush tool. "
            "Queued calls that timed out may now run; read the scene state before retrying any call.",
        )
    if result["dialog_closed"]:
        return (
            f"Clicked {button}; the dialog closed, but ZBrush does not answer yet",
            "Another dialog may be open, or ZBrush is busy or not listening yet. Call "
            "zbrush_dialog__get_active_dialog; do not call other ZBrush tools until it reports ZBrush is not blocked.",
        )
    answers = "ZBrush answers" if result["zbrush_answers"] else "ZBrush does not answer"
    return (
        f"Clicked {button}; {answers}, but whether the note closed cannot be seen from the bridge",
        "Call zbrush_dialog__get_active_dialog with force_capture=true to check the note before anything else.",
    )


def main(**kwargs: Any) -> dict:
    return click_dialog_button(**kwargs)


if __name__ == "__main__":
    from meshy_dcc_core.skill import run_main

    run_main(main)
