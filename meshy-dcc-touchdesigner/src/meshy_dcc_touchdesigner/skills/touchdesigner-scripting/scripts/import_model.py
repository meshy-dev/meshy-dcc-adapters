"""Import a local model file with TouchDesigner's importer component and read it back."""

from __future__ import annotations

from typing import Any

from meshy_dcc_touchdesigner.api import skill_entry
from meshy_dcc_touchdesigner.model_import import run_import_tool


@skill_entry
def main(**kwargs: Any) -> dict[str, Any]:
    return run_import_tool(**kwargs)
