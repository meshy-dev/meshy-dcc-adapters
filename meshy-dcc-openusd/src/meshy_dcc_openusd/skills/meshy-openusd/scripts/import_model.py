"""Import a Meshy USDZ or USD model into an OpenUSD stage and read it back."""

from __future__ import annotations

from meshy_dcc_core.skill import run_main, skill_entry, skill_error, skill_success

from meshy_dcc_openusd.meshy_import import MeshyOpenUsdError, import_model


@skill_entry
def main(**kwargs) -> dict:
    try:
        result = import_model(**kwargs)
    except MeshyOpenUsdError as exc:
        return skill_error(str(exc), exc.code, possible_solutions=exc.solutions or None, **exc.context)
    return skill_success(f"Imported {result['model_file']} as {result['prim_path']}", **result)


if __name__ == "__main__":
    run_main(main)
