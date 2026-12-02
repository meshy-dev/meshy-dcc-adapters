from meshy_dcc_core.skill import run_main

from meshy_dcc_sketchup.meshy_import import prepare_import
from meshy_dcc_sketchup.skill_tools import bridge_main

main = bridge_main(
    "meshy.import_model", "Meshy model imported into SketchUp.", prepare=prepare_import
)

if __name__ == "__main__":
    run_main(main)
