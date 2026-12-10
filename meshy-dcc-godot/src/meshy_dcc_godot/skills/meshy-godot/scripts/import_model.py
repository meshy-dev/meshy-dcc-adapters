"""Kept for one release: the same as godot_scene__import_model with path and name."""

from meshy_dcc_core.skill import skill_entry

from meshy_dcc_godot.model_import import run_import_tool


@skill_entry
def main(path: str, name: str = "", **_kwargs):
    return run_import_tool(path=path, name=name)


if __name__ == "__main__":
    from meshy_dcc_core.skill import run_main

    run_main(main)
