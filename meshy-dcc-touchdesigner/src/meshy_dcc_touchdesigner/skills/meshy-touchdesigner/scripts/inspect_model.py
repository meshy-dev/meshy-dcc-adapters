"""Read back the geometry, PBR material maps and textures of an imported model."""

from __future__ import annotations

from typing import Any

from meshy_dcc_touchdesigner.api import skill_entry, skill_error, skill_exception, skill_success
from meshy_dcc_touchdesigner.meshy_ops import MeshyModelError, inspect_meshy_model


@skill_entry
def main(path: str) -> dict[str, Any]:
    try:
        report = inspect_meshy_model(path)
    except MeshyModelError as exc:
        return skill_error("Model readback failed.", str(exc), code=exc.code, possible_solutions=exc.solutions or None)
    except Exception as exc:
        return skill_exception(exc, message="Model readback failed.", include_traceback=False)
    state = "complete" if report["complete"] else "incomplete"
    return skill_success(f"Read back {report['operator']['path']}: material wiring {state}.", **report)
