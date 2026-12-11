"""Kept for one release: the same as roblox_scene__import_model with the older arguments."""

from meshy_dcc_core.skill import skill_entry

from meshy_dcc_roblox.meshy_import import MAX_TEXTURE, STUDS_PER_METER
from meshy_dcc_roblox.model_import import import_path


@skill_entry
def main(
    path: str,
    name: str = "",
    parent: str = "Workspace",
    position: list = None,
    scale: float = STUDS_PER_METER,
    flip_v: bool = False,
    max_texture_size: int = MAX_TEXTURE,
    publish: bool = False,
    **_kwargs,
):
    return import_path(
        path,
        name=name,
        parent=parent,
        position=position,
        scale=scale,
        flip_v=flip_v,
        max_texture_size=max_texture_size,
        publish=publish,
    )


if __name__ == "__main__":
    from meshy_dcc_core.skill import run_main

    run_main(main)
