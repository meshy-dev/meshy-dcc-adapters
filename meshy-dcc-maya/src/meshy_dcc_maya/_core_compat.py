"""Refuse a meshy-dcc-core that is older than this adapter needs."""

from __future__ import annotations

import os

import meshy_dcc_core

from meshy_dcc_maya.module_install import require_core


def require_compatible_core() -> None:
    """Raise, with both versions, when the Core that is imported is too old."""
    require_core(str(meshy_dcc_core.__version__), os.path.dirname(meshy_dcc_core.__file__ or "") or "memory")
