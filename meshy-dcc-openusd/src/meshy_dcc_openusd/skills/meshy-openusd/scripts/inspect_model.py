"""Read back the meshes, UVs, materials and textures a stage composes."""

from __future__ import annotations

from meshy_dcc_core.skill import run_main, skill_entry, skill_error, skill_success

from meshy_dcc_openusd.meshy_import import MeshyOpenUsdError, inspect_model


@skill_entry
def main(**kwargs) -> dict:
    try:
        result = inspect_model(**kwargs)
    except MeshyOpenUsdError as exc:
        return skill_error(str(exc), exc.code, possible_solutions=exc.solutions or None, **exc.context)
    state = "complete" if result["complete"] else "incomplete"
    return skill_success(
        f"{result['mesh_count']} meshes, {result['texture_count']} textures; model is {state}", **result
    )


if __name__ == "__main__":
    run_main(main)
