"""Import a local model file; kept for one release, the same as touchdesigner_scripting__import_model."""

from __future__ import annotations

from typing import Any, Optional

from meshy_dcc_touchdesigner.api import skill_entry
from meshy_dcc_touchdesigner.model_import import run_import_tool


@skill_entry
def main(path: str, parent_path: str = "/project1", name: Optional[str] = None) -> dict[str, Any]:
    arguments: dict[str, Any] = {"path": path, "parent_path": parent_path}
    if name is not None:
        arguments["name"] = name
    return run_import_tool(**arguments)
