from meshy_dcc_core.skill import run_main

from meshy_dcc_sketchup.skill_tools import bridge_main

main = bridge_main("model.inspect", "SketchUp model inspected.")

if __name__ == "__main__":
    run_main(main)
