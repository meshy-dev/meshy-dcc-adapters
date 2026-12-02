from meshy_dcc_core.skill import run_main

from meshy_dcc_sketchup.skill_tools import bridge_main

main = bridge_main("model.save_copy", "SketchUp model copy saved.")

if __name__ == "__main__":
    run_main(main)
