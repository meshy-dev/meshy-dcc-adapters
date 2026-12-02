"""Select a variant on a prim (pxr-required)."""

from __future__ import annotations

from meshy_dcc_core.skill import run_main, skill_entry, skill_success

from meshy_dcc_openusd.runtime import set_variant_selection


@skill_entry
def main(**kwargs) -> dict:
    return skill_success("Variant selection set", **set_variant_selection(**kwargs))


if __name__ == "__main__":
    run_main(main)
