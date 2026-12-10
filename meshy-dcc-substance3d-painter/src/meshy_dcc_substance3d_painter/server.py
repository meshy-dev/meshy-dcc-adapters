"""Embedded Substance 3D Painter MCP server."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

from meshy_dcc_core import DccServerOptions, HostExecutionBridge
from meshy_dcc_core.server_base import DccServerBase

from meshy_dcc_substance3d_painter.__version__ import __version__
from meshy_dcc_substance3d_painter._scene_import_capability import publish_scene_import

DEFAULT_PORT = 0
SERVER_NAME = "meshy-dcc-substance3d-painter"
_SKILLS_DIR = Path(__file__).resolve().parent / "skills"
_server: Optional["SubstancePainterMcpServer"] = None


class SubstancePainterMcpServer(DccServerBase):
    """Meshy DCC server hosted by a running Substance 3D Painter process."""

    def __init__(self, host_dispatcher: object, port: int = DEFAULT_PORT) -> None:
        options = DccServerOptions.from_env(
            "substance3d_painter",
            _SKILLS_DIR,
            port=port,
            server_name=SERVER_NAME,
            server_version=__version__,
            execution_bridge=HostExecutionBridge(dispatcher=host_dispatcher),
            enable_file_logging=True,
            enable_telemetry=True,
        )
        super().__init__(options=options)

    def register_builtin_actions(
        self,
        extra_skill_paths: Optional[list[str]] = None,
        include_bundled: bool = True,
        minimal_mode: Optional[Any] = None,
    ) -> None:
        """Register Core actions and keep the install readiness probe loaded."""
        super().register_builtin_actions(
            extra_skill_paths=extra_skill_paths,
            include_bundled=include_bundled,
            minimal_mode=minimal_mode,
        )
        if not self.load_skill("painter-diagnostics"):
            raise RuntimeError("Painter diagnostics skill could not be loaded")

    def start(self, *args: Any, **kwargs: Any) -> Any:
        """Start the server and declare scene import as soon as the instance is registered."""
        handle = super().start(*args, **kwargs)
        self._gateway_capabilities = publish_scene_import(handle, getattr(self, "_gateway_capabilities", None))
        return handle

    def _version_string(self) -> str:
        return painter_version()


def painter_version() -> str:
    """The running Painter's version, e.g. "11.0.2", or "unknown" outside Painter."""
    try:
        import substance_painter.application as application  # Lazy import: provided by Painter.

        return str(application.version())
    except Exception:
        return "unknown"


def start_server(host_dispatcher: object, port: Optional[int] = None) -> SubstancePainterMcpServer:
    """Start the singleton server after the host Qt dispatcher is installed."""
    global _server
    if _server is not None and _server.is_running:
        return _server
    _server = None
    resolved_port = int(os.environ.get("MESHY_DCC_SUBSTANCE3D_PAINTER_PORT", DEFAULT_PORT)) if port is None else port
    candidate = SubstancePainterMcpServer(host_dispatcher, resolved_port)
    try:
        candidate.register_builtin_actions()
        candidate.start()
    except BaseException:
        try:
            candidate.stop()
        except BaseException:
            pass
        raise
    _server = candidate
    return candidate


def stop_server() -> None:
    global _server
    if _server is not None:
        _server.stop()
        _server = None


def get_server() -> Optional[SubstancePainterMcpServer]:
    return _server
