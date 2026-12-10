"""Kept for one release: the same as unity_scene__import_model with path."""

from meshy_dcc_core.skill import skill_entry

from meshy_dcc_unity.model_import import run_import_tool


@skill_entry
def main(path, material_root=None, material_textures=None, **_kwargs):
    return run_import_tool(
        path=path, material_root=material_root, material_textures=material_textures
    )


if __name__ == "__main__":
    from meshy_dcc_core.skill import run_main

    run_main(main)
