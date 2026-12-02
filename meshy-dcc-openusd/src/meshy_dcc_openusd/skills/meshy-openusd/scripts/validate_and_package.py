"""Validate a stage, package it as a self-contained USDZ and read the package back."""

from __future__ import annotations

from meshy_dcc_core.skill import run_main, skill_entry, skill_error, skill_success

from meshy_dcc_openusd.meshy_import import MeshyOpenUsdError, validate_and_package


@skill_entry
def main(**kwargs) -> dict:
    try:
        result = validate_and_package(**kwargs)
    except MeshyOpenUsdError as exc:
        return skill_error(str(exc), exc.code, possible_solutions=exc.solutions or None, **exc.context)
    return skill_success(f"Packaged {result['stage_file']} as {result['package_file']}", **result)


if __name__ == "__main__":
    run_main(main)
