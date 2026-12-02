"""Validate the core runtime before importing adapter integrations."""

from __future__ import annotations

import re
from typing import Optional

MIN_CORE_VERSION = "0.2.0"


def _release_tuple(version: str) -> tuple[int, int, int]:
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", version)
    if match is None:
        raise RuntimeError(f"Invalid meshy-dcc-core version: {version!r}")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def require_compatible_core(version: Optional[str] = None, *, module_path: Optional[str] = None) -> None:
    """Reject a host-preloaded core that is older than the adapter contract."""
    if version is None:
        import meshy_dcc_core

        version = str(meshy_dcc_core.__version__)
        module_path = str(getattr(meshy_dcc_core, "__file__", "unknown"))

    if _release_tuple(version) >= _release_tuple(MIN_CORE_VERSION):
        return

    raise RuntimeError(
        f"meshy-dcc-touchdesigner requires meshy-dcc-core>={MIN_CORE_VERSION}, but TouchDesigner "
        f"preloaded meshy-dcc-core {version} from {module_path or 'unknown'}. "
        "Restart TouchDesigner with the bundled extension ahead of host site-packages."
    )


__all__ = ["MIN_CORE_VERSION", "require_compatible_core"]
