"""Refuse a meshy-dcc-core that is older than this connector needs."""

from __future__ import annotations

import re
from typing import Optional, Tuple

MIN_CORE_VERSION = "0.4.3"


def _release(version: str) -> Tuple[int, ...]:
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    if match is None:
        raise RuntimeError(f"Invalid meshy-dcc-core version: {version!r}")
    return tuple(int(part) for part in match.groups())


def require_compatible_core(version: Optional[str] = None, where: str = "") -> None:
    """Raise when *version*, or without it the Core that is imported, is too old."""
    if version is None:
        import meshy_dcc_core  # noqa: PLC0415

        version, where = str(meshy_dcc_core.__version__), str(getattr(meshy_dcc_core, "__file__", ""))
    if _release(version) < _release(MIN_CORE_VERSION):
        raise RuntimeError(
            f"meshy-dcc-unreal requires meshy-dcc-core>={MIN_CORE_VERSION}, but this is {version} "
            f"({where or 'unknown location'}). Install the plugin again from a package with a newer Meshy DCC Core."
        )
