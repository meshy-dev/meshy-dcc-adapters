from meshy_dcc_core.skill import run_main, skill_entry, skill_error

from meshy_dcc_sketchup.meshy_import import prepare_session_import
from meshy_dcc_sketchup.scene_import import import_to_scene, is_standard_request
from meshy_dcc_sketchup.skill_tools import bridge_main

import_file = bridge_main(
    "model.import", "Model imported into SketchUp.", prepare=prepare_session_import
)


@skill_entry
def main(**kwargs):
    """A standard scene import request (descriptor ...) or the older path and options."""
    if is_standard_request(kwargs):
        return import_to_scene(kwargs)
    if not kwargs.get("path"):
        return skill_error("Pass path or descriptor.", "invalid_arguments")
    return import_file(**kwargs)


if __name__ == "__main__":
    run_main(main)
