"""Build a GLB into the open place: the older path arguments or a standard scene import request."""

from meshy_dcc_core.skill import skill_entry

from meshy_dcc_roblox.model_import import run_import_tool


@skill_entry
def main(_action_name: str = "", **params):
    return run_import_tool(**params)


if __name__ == "__main__":
    from meshy_dcc_core.skill import run_main

    run_main(main)
