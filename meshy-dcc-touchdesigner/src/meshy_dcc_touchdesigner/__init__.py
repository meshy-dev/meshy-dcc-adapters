"""meshy-dcc-touchdesigner — MCP Streamable HTTP server embedded in TouchDesigner."""

# The core compatibility check must run before imports that bind core integrations.
# ruff: noqa: E402

from __future__ import annotations

from meshy_dcc_touchdesigner._core_compat import require_compatible_core

require_compatible_core()

from meshy_dcc_touchdesigner.__version__ import __version__
from meshy_dcc_touchdesigner.api import skill_entry, skill_error, skill_exception, skill_success
from meshy_dcc_touchdesigner.capabilities import touchdesigner_capabilities, touchdesigner_capabilities_dict
from meshy_dcc_touchdesigner.host import (
    TouchDesignerHost,
    TouchDesignerTimerPump,
    TouchDesignerUiDispatcher,
)
from meshy_dcc_touchdesigner.server import (
    DEFAULT_PORT,
    SERVER_NAME,
    TouchDesignerMcpServer,
    TouchDesignerServerOptions,
    get_server,
    start_server,
    stop_server,
)

__all__ = [
    "__version__",
    "skill_entry",
    "skill_error",
    "skill_exception",
    "skill_success",
    "touchdesigner_capabilities",
    "touchdesigner_capabilities_dict",
    "TouchDesignerHost",
    "TouchDesignerTimerPump",
    "TouchDesignerUiDispatcher",
    "TouchDesignerMcpServer",
    "TouchDesignerServerOptions",
    "DEFAULT_PORT",
    "SERVER_NAME",
    "get_server",
    "start_server",
    "stop_server",
]
