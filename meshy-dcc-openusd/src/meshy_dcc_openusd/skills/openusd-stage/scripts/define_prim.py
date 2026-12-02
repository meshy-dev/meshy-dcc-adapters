"""Define a typed prim in an OpenUSD stage."""

from __future__ import annotations

from meshy_dcc_core.skill import run_main, skill_entry, skill_success

from meshy_dcc_openusd.runtime import define_prim


@skill_entry
def main(**kwargs) -> dict:
    return skill_success("USD prim defined", **define_prim(**kwargs))


if __name__ == "__main__":
    run_main(main)
