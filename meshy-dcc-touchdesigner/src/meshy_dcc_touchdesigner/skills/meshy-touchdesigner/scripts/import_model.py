"""Import a local Meshy model with TouchDesigner's importer component and read it back."""

from __future__ import annotations

from typing import Any, Optional

from meshy_dcc_touchdesigner.api import skill_entry, skill_error, skill_exception, skill_success
from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, import_meshy_model


@skill_entry
def main(path: str, parent_path: str = "/project1", name: Optional[str] = None) -> dict[str, Any]:
    try:
        result = import_meshy_model(path, parent_path=parent_path, name=name)
    except MeshyModelError as exc:
        return skill_error("Model import failed.", str(exc), code=exc.code, possible_solutions=exc.solutions or None)
    except Exception as exc:
        return skill_exception(exc, message="Model import failed.", include_traceback=False)
    return skill_success(f"Imported {result['format']} model as {result['operator']['path']}.", **result)
