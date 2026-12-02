from meshy_dcc_core.skill import run_main

from meshy_dcc_sketchup.skill_tools import bridge_main

main = bridge_main("entity.select", "SketchUp selection updated.")

if __name__ == "__main__":
    run_main(main)
