from meshy_dcc_core.skill import skill_entry

from meshy_dcc_godot.model_import import run_import_tool


@skill_entry
def main(**kwargs):
    return run_import_tool(**kwargs)


if __name__ == "__main__":
    from meshy_dcc_core.skill import run_main

    run_main(main)
