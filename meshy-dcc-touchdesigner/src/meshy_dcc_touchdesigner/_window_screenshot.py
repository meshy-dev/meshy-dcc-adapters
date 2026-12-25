"""``dcc_diagnostics__screenshot`` in TouchDesigner: refuse at once.

Core's handler looks the DCC window up on a worker thread while holding the
GIL. On Windows that asks TouchDesigner's main thread for the window title,
and the main thread is waiting for the GIL, so TouchDesigner freezes until it
is killed. This handler replaces it: it touches no window and does not wait
for the main thread.

Unloading the ``dcc-diagnostics`` skill drops the handler of every tool the
skill names, this one included, so it is registered again after an unload.
"""

from __future__ import annotations

import json
from typing import Any, Dict

SCREENSHOT_TOOL = "dcc_diagnostics__screenshot"
REPLACEMENT_TOOL = "touchdesigner_scripting__capture_top"

_DESCRIPTION = (
    f"Not supported in TouchDesigner: returns an error without capturing. Use {REPLACEMENT_TOOL} "
    "to save one TOP to a PNG file."
)
_MESSAGE = (
    "Full-window screenshots are not supported in TouchDesigner. "
    f"Use {REPLACEMENT_TOOL} (skill touchdesigner-scripting) to save one TOP to a PNG file."
)


def _refuse(_params: Any) -> Dict[str, Any]:
    return {
        "success": False,
        "message": _MESSAGE,
        "error_kind": "unsupported_on_host",
        "context": {"use_tool": REPLACEMENT_TOOL},
    }


def replace_window_screenshot(server: Any) -> None:
    """Make the screenshot tool of a Core skill server answer with the refusal."""

    def _register_handler(_event: Any = None) -> None:
        server.register_handler(SCREENSHOT_TOOL, _refuse)

    _register_handler()
    server.registry.register(
        name=SCREENSHOT_TOOL,
        description=_DESCRIPTION,
        input_schema=json.dumps({"type": "object"}),
        dcc="touchdesigner",
        category="diagnostics",
    )
    server.event_bus().subscribe("skill.unloaded", _register_handler)
